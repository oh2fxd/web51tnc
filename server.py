"""
FastAPI Server & Web UI for NET51TNC APRS Gateway / Digipeater
"""

import asyncio
from collections import OrderedDict, deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from typing import Dict, Any, List, Optional, Union

from fastapi import (
    Depends,
    FastAPI,
    Header,
    HTTPException,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, field_validator

from net51tnc_protocol import (
    parse_eeprom,
    build_eeprom,
    compute_aprs_passcode,
    parse_aprs_packet,
    parse_weather_telemetry,
    compute_station_freshness,
    aprs_coord_to_decimal,
    haversine_km,
    bearing_deg,
    ConnectionState,
    ConfigSyncState,
    StationFreshness,
    StreamFramer,
    StreamFramerState,
    CMD_READ,
    CMD_RESET,
    CMD_INSTALL,
    CMD_GATE_RF_TEST,
    CMD_GATE_IS_TEST,
    CMD_WX_RF_TEST,
    CMD_WX_IS_TEST,
    DEFAULT_PORT,
    DEFAULT_IP,
)

LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").strip().upper()
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("web51tnc")


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


MAX_HEARD_STATIONS = int(os.environ.get("MAX_HEARD_STATIONS", "500"))
MAX_LONGEST_STATIONS = int(os.environ.get("MAX_LONGEST_STATIONS", "50"))
APP_DIR = os.path.dirname(os.path.abspath(__file__))
MAX_STATION_AGE_SEC = int(
    os.environ.get("MAX_STATION_AGE_SEC", "7200")
)  # 2 hours live map retention

# --- RX / link observability knobs -------------------------------------------
# Keepalive + watchdog: the NET-51TNC firmware (and its W5100 socket) can stop
# streaming while the TCP connection still looks open. TCP keepalive detects a
# dead peer, the stall watchdog detects a live-but-silent peer.
RX_LOG_RAW = _env_bool("RX_LOG_RAW", False)  # log every raw line at INFO
RX_HEARTBEAT_SEC = int(os.environ.get("RX_HEARTBEAT_SEC", "300"))
RX_STALL_SEC = int(os.environ.get("RX_STALL_SEC", "900"))  # 0 disables
TCP_KEEPALIVE_IDLE = int(os.environ.get("TCP_KEEPALIVE_IDLE", "30"))
TCP_KEEPALIVE_INTVL = int(os.environ.get("TCP_KEEPALIVE_INTVL", "10"))
TCP_KEEPALIVE_CNT = int(os.environ.get("TCP_KEEPALIVE_CNT", "3"))
BROADCAST_QUEUE_MAX = int(os.environ.get("BROADCAST_QUEUE_MAX", "2000"))
STATIONS_FLUSH_SEC = float(os.environ.get("STATIONS_FLUSH_SEC", "5"))
DEFAULT_BACKUP_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "backups")
RAM_STATIONS_PATH = (
    "/dev/shm/web51tnc_stations.json"
    if os.path.isdir("/dev/shm")
    else "/tmp/web51tnc_stations.json"
)
VOLTAGE_RE = re.compile(r"^\d{1,2}\.\d{1,2}V$", re.IGNORECASE)
IPV4_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")
CALLSIGN_RE = re.compile(r"^[A-Z0-9]{1,6}$")

# Human-readable EEPROM selectors mirror numeric aliases parsed from the device.
# Serialization prefers the numeric alias (it preserves unknown firmware codes),
# so a save must drop the cached alias when the text field is submitted.
CONFIG_ALIAS_FIELDS = (
    ("gateway_path", "gateway_path_idx"),
    ("weather_path", "weather_path_idx"),
    ("gps_path", "gps_path_idx"),
    ("lcd_type", "lcd_type_code"),
)


def _atomic_write(path: str, payload: Union[str, bytes]) -> None:
    """Writes a sibling temp file and renames it, so a crash cannot truncate state."""
    tmp_path = f"{path}.tmp"
    if isinstance(payload, bytes):
        with open(tmp_path, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
    else:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
    os.replace(tmp_path, path)


def verify_api_token(x_api_token: Optional[str] = Header(default=None)):
    """Optional API token guard configured via WEB51TNC_TOKEN environment variable."""
    expected = os.environ.get("WEB51TNC_TOKEN", "").strip()
    if expected and x_api_token != expected:
        raise HTTPException(
            status_code=401, detail="Invalid or missing X-API-Token header"
        )


class ConnectRequest(BaseModel):
    ip: str = DEFAULT_IP
    port: int = Field(default=DEFAULT_PORT, ge=1, le=65535)


class WifiConnectRequest(BaseModel):
    ssid: str = Field(..., min_length=1, max_length=64)
    password: str = Field(default="", max_length=128)
    priority: int = Field(default=150, ge=0, le=999)


class WifiDeleteRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)


class WifiApRequest(BaseModel):
    action: str = Field(default="start", pattern="^(start|stop)$")


class TNCConfigModel(BaseModel):
    """Validated EEPROM configuration schema for NET-51TNC."""

    model_config = ConfigDict(extra="allow")

    callsign: str = Field(default="NOCALL", min_length=1, max_length=6)
    ssid: int = Field(default=10, ge=0, le=15)
    passcode: Union[str, int] = Field(default="-1")

    ip_address: str = Field(default="192.168.1.120")
    netmask: str = Field(default="255.255.255.0")
    gateway: str = Field(default="192.168.1.1")
    mac_address: Optional[str] = None

    server_a: str = Field(default="218.104.177.211")
    server_b: str = Field(default="0.0.0.0")
    server_c: str = Field(default="0.0.0.0")
    server_mode: str = Field(default="rotate")
    aprs_filter: str = Field(default="", max_length=64)
    lcd_type: Union[str, int] = Field(default="Close")
    lcd_type_code: Optional[int] = Field(default=None, ge=0, le=2)
    allow_is_to_rf: bool = False
    timeout_restart: bool = True
    hellocq_enabled: bool = False
    pm25_enabled: bool = False

    baud_mode: str = Field(default="Clever 9600")
    tx_level: str = Field(default="YAESU_LOW")
    ptt_delay_code: int = Field(default=1, ge=0, le=5)
    min_tx_interval_code: int = Field(default=1, ge=0, le=3)
    tx_waiting_code: int = Field(default=1, ge=0, le=3)
    digi_wide1: bool = False
    digi_wide2: bool = False
    insert_gateway_call: bool = False
    wait_channel_idle: bool = True
    sql_hardware_detect: bool = False
    rf_lcd_display: bool = False

    gateway_beacon_is_sec: int = Field(default=120, ge=0, le=65535)
    gateway_beacon_rf_sec: int = Field(default=0, ge=0, le=65535)
    gateway_path: Union[str, int] = Field(default="WIDE1-1")
    gateway_path_idx: Optional[int] = Field(default=None, ge=0, le=2)
    gateway_ssid: int = Field(default=10, ge=0, le=15)
    gateway_packet_type: str = Field(default="!", max_length=1)
    gateway_lat: str = Field(default="", max_length=8)
    gateway_symbol_table: str = Field(default="/", max_length=1)
    gateway_lon: str = Field(default="", max_length=9)
    gateway_symbol_code: str = Field(default="&", max_length=1)
    gateway_comment: str = Field(default="", max_length=70)
    gateway_report_voltage: bool = False

    weather_beacon_is_sec: int = Field(default=0, ge=0, le=65535)
    weather_beacon_rf_sec: int = Field(default=0, ge=0, le=65535)
    weather_path: Union[str, int] = Field(default="WIDE1-1")
    weather_path_idx: Optional[int] = Field(default=None, ge=0, le=2)
    weather_ssid: int = Field(default=13, ge=0, le=15)
    weather_packet_type: str = Field(default="=", max_length=1)
    weather_lat: str = Field(default="", max_length=8)
    weather_symbol_table: str = Field(default="/", max_length=1)
    weather_lon: str = Field(default="", max_length=9)
    weather_symbol_code: str = Field(default="_", max_length=1)
    weather_telemetry_format: str = Field(
        default="c000s000g000t050r000p000h50b10050", max_length=33
    )
    weather_comment: str = Field(default="", max_length=50)
    weather_report_voltage: bool = False
    weather_use_gps_coords: bool = False
    weather_lcd_display: bool = False

    gps_baud: int = Field(default=4800)
    gps_beacon_interval: int = Field(default=0, ge=0, le=65535)
    gps_beacon_mode: str = Field(default="Close")
    gps_ssid: int = Field(default=9, ge=0, le=15)
    gps_path: Union[str, int] = Field(default="- - -")
    gps_path_idx: Optional[int] = Field(default=None, ge=0, le=2)
    gps_packet_type: str = Field(default="!", max_length=1)
    gps_symbol_table: str = Field(default="/", max_length=1)
    gps_symbol_code: str = Field(default="#", max_length=1)
    report_voltage: bool = False
    gps_tracks: bool = False
    gps_lcd_display: bool = False
    gps_offset_enabled: bool = False
    gps_lat_offset_neg: bool = False
    gps_lat_offset: int = Field(default=0, ge=0, le=255)
    gps_lon_offset_neg: bool = False
    gps_lon_offset: int = Field(default=0, ge=0, le=255)
    gps_custom_info: str = Field(default="", max_length=60)

    @field_validator("callsign")
    @classmethod
    def validate_callsign(cls, v: str) -> str:
        clean = v.strip().upper()
        if not CALLSIGN_RE.match(clean):
            raise ValueError(
                f"Invalid amateur callsign (1-6 alphanumeric characters): {v!r}"
            )
        return clean

    @field_validator(
        "ip_address", "netmask", "gateway", "server_a", "server_b", "server_c"
    )
    @classmethod
    def validate_ipv4(cls, v: str) -> str:
        clean = v.strip()
        try:
            ipaddress.IPv4Address(clean)
        except ipaddress.AddressValueError as exc:
            raise ValueError(f"Invalid IPv4 address: {v!r}") from exc
        return clean


class TNCManager:
    def __init__(self):
        self.ip = os.environ.get("TNC_IP", DEFAULT_IP)
        self.port = int(os.environ.get("TNC_PORT", str(DEFAULT_PORT)))
        self.auto_reconnect = os.environ.get("AUTO_CONNECT", "1").lower() in (
            "1",
            "true",
            "yes",
        )
        # A deliberate disconnect from the UI must stay disconnected; only an
        # explicit connect (or an operator action) resumes the supervisor.
        self.reconnect_suspended = False
        # Invalidates a connection attempt that is still inside open_connection()
        # when the operator disconnects or starts a newer attempt.
        self._connect_generation = 0
        self.reader: Optional[asyncio.StreamReader] = None
        self.writer: Optional[asyncio.StreamWriter] = None
        self._io_lock = asyncio.Lock()

        # Explicit State Machines (Connection & Lifecycle, EEPROM Sync, Stream Framer)
        self.state: ConnectionState = ConnectionState.DISCONNECTED
        self.config_state: ConfigSyncState = ConfigSyncState.UNKNOWN
        self.reboot_seconds_remaining: Optional[int] = None
        self.reboot_task: Optional[asyncio.Task] = None
        self.framer: StreamFramer = StreamFramer()

        # Backward compatibility attributes
        self.connected = False
        self.connecting = False

        self.listen_task: Optional[asyncio.Task] = None
        self.active_websockets: List[WebSocket] = []
        self.heard_stations: OrderedDict[str, Dict[str, Any]] = OrderedDict()
        self.longest_stations: Dict[str, Dict[str, Any]] = {}
        self.last_config: Optional[Dict[str, Any]] = None
        self.raw_template: Optional[bytes] = None
        self.backup_dir: str = os.environ.get("WEB51TNC_BACKUP_DIR", DEFAULT_BACKUP_DIR)
        self.latest_weather: Optional[Dict[str, Any]] = None
        self.latest_status: Dict[str, Any] = {
            "voltage": None,
            "server_ip": None,
            "server_port": None,
            "server_status": None,
        }
        self.update_info: Optional[Dict[str, Any]] = None
        self._last_update_check_ts: float = 0.0
        self._config_event = asyncio.Event()

        # --- RX / link diagnostics -------------------------------------------
        # Counters are cumulative for the process lifetime; per-session deltas
        # are logged when a listener stops so a silent link is immediately
        # distinguishable from a quiet radio channel.
        self.rx_bytes = 0
        self.rx_chunks = 0
        self.rx_lines = 0
        self.rx_packets = 0
        self.rx_rf_packets = 0
        self.rx_unparsed = 0
        self.rx_config_frames = 0
        self.rx_handler_errors = 0
        self.rx_started_at: Optional[str] = None
        self.last_rx_monotonic: Optional[float] = None
        self.last_packet_monotonic: Optional[float] = None
        self.last_rx_iso: Optional[str] = None
        self.last_packet_iso: Optional[str] = None
        self.link_started_monotonic: Optional[float] = None
        self.link_established_at: Optional[str] = None
        self.reconnect_count = 0
        self.last_link_error: Optional[str] = None
        self.rx_events: deque = deque(maxlen=200)

        # Persisting heard_stations on every packet is extremely expensive once
        # tracks accumulate (megabytes of JSON per packet). The live map only
        # needs a few seconds of resolution, so writes are coalesced.
        self._heard_dirty = False
        self._last_stations_flush = 0.0
        self._longest_dirty = False

        # WebSocket fan-out is decoupled from the RX loop: a slow browser tab
        # (e.g. over a remote tunnel) must never stall packet reception.
        self._broadcast_queue: asyncio.Queue = asyncio.Queue(
            maxsize=max(10, BROADCAST_QUEUE_MAX)
        )
        self._broadcast_dropped = 0
        self._broadcast_task: Optional[asyncio.Task] = None
        self._rx_watchdog_task: Optional[asyncio.Task] = None

        self._load_persisted_state()

    async def _close_writer(self):
        if self.writer:
            writer = self.writer
            self.writer = None
            self.reader = None
            try:
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), timeout=2.0)
            except (OSError, asyncio.TimeoutError) as ex:
                logger.debug("Socket close warning: %s", ex)

    async def transition_state(self, new_state: ConnectionState, reason: str = ""):
        old_state = self.state
        if old_state == new_state and self.reboot_seconds_remaining is None:
            return
        self.state = new_state
        self.connected = new_state == ConnectionState.CONNECTED
        self.connecting = new_state == ConnectionState.CONNECTING
        logger.info(
            "[State Machine] Connection: %s -> %s (reason: %s)",
            old_state.value,
            new_state.value,
            reason,
        )

        event_payload = {
            "type": "state_change",
            "state": self.state.value,
            "previous_state": old_state.value,
            "config_state": self.config_state.value,
            "reason": reason,
            "reboot_seconds": self.reboot_seconds_remaining,
            "connected": self.connected,
            "connecting": self.connecting,
            "ip": self.ip,
            "port": self.port,
        }
        await self.broadcast(event_payload)
        await self.broadcast(
            {
                "type": "connection",
                "connected": self.connected,
                "connecting": self.connecting,
                "state": self.state.value,
                "ip": self.ip,
                "port": self.port,
            }
        )

    def trigger_reboot_lifecycle(self, reason: str, wait_seconds: int = 8):
        """
        Initiates the hardware reboot supervisor state machine.
        Gracefully handles the transient TCP drop and auto-reconnects when boot completes.
        """
        if self.reboot_task and not self.reboot_task.done():
            self.reboot_task.cancel()
        self.reboot_task = asyncio.create_task(
            self._reboot_supervisor(reason, wait_seconds)
        )

    async def _reboot_supervisor(self, reason: str, wait_seconds: int):
        logger.info(
            "[State Machine] Reboot supervisor initiated: %s (est. %ds)",
            reason,
            wait_seconds,
        )
        await self.transition_state(ConnectionState.REBOOTING, reason)

        if self.listen_task:
            self.listen_task.cancel()
            self.listen_task = None

        # Keep TCP socket open during the first 3 seconds so the 8051 MCU on the
        # NET-51TNC has time to read all 518 EEPROM bytes from its W5100 buffer,
        # program flash, and trigger its own hardware reset before we close our side.
        hold_socket_sec = min(3, max(1, wait_seconds - 1))

        try:
            for elapsed, remaining in enumerate(range(wait_seconds, 0, -1)):
                if elapsed == hold_socket_sec:
                    await self._close_writer()
                self.reboot_seconds_remaining = remaining
                await self.broadcast(
                    {
                        "type": "state_change",
                        "state": ConnectionState.REBOOTING.value,
                        "reason": reason,
                        "reboot_seconds": remaining,
                        "connected": False,
                        "connecting": False,
                        "ip": self.ip,
                        "port": self.port,
                    }
                )
                await asyncio.sleep(1.0)
        finally:
            await self._close_writer()
            self.reboot_seconds_remaining = None

        logger.info(
            "[State Machine] Reboot countdown complete. Auto-reconnecting to NET51TNC..."
        )
        success = await self.try_connect(self.ip, self.port)
        if success:
            await asyncio.sleep(1.0)
            try:
                await self.read_config()
            except HTTPException as ex:
                logger.debug("Config poll after reboot failed: %s", ex.detail)
        else:
            if self.config_state == ConfigSyncState.SAVING:
                self.config_state = ConfigSyncState.UNKNOWN
                await self.broadcast(
                    {
                        "type": "state_change",
                        "state": self.state.value,
                        "config_state": self.config_state.value,
                        "reason": "reconnect_after_reboot_failed",
                        "connected": False,
                        "connecting": False,
                        "ip": self.ip,
                        "port": self.port,
                    }
                )

    @staticmethod
    def _configure_keepalive(sock) -> None:
        """Enables TCP keepalive so a wedged/half-open TNC link is detected."""
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        except OSError as ex:
            logger.debug("SO_KEEPALIVE not set: %s", ex)
            return
        for opt_name, value in (
            ("TCP_KEEPIDLE", TCP_KEEPALIVE_IDLE),
            ("TCP_KEEPINTVL", TCP_KEEPALIVE_INTVL),
            ("TCP_KEEPCNT", TCP_KEEPALIVE_CNT),
        ):
            opt = getattr(socket, opt_name, None)
            if opt is None:
                continue
            try:
                sock.setsockopt(socket.IPPROTO_TCP, opt, value)
            except OSError as ex:
                logger.debug("%s not set: %s", opt_name, ex)

    async def try_connect(
        self, ip: Optional[str] = None, port: Optional[int] = None
    ) -> bool:
        if (
            self.state == ConnectionState.REBOOTING
            and self.reboot_seconds_remaining
            and self.reboot_seconds_remaining > 0
        ):
            logger.info("Connection attempt deferred: TNC is in reboot sequence.")
            return False

        if self.connected:
            await self.disconnect()

        if ip:
            self.ip = ip
        if port:
            self.port = port

        self._connect_generation += 1
        generation = self._connect_generation
        await self.transition_state(ConnectionState.CONNECTING, "initiating_socket")
        try:
            logger.info("Connecting to NET51TNC at %s:%d...", self.ip, self.port)
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self.ip, self.port), timeout=5.0
            )
            if generation != self._connect_generation:
                # A disconnect or newer attempt superseded us while the TCP
                # handshake was in progress. Close this socket instead of
                # publishing a link the operator already cancelled.
                logger.info(
                    "Discarding superseded connection to NET51TNC at %s:%d",
                    self.ip,
                    self.port,
                )
                try:
                    writer.close()
                    await asyncio.wait_for(writer.wait_closed(), timeout=2.0)
                except (OSError, asyncio.TimeoutError) as ex:
                    logger.debug("Superseded socket close warning: %s", ex)
                return False
            self.reader, self.writer = reader, writer
            sock = self.writer.get_extra_info("socket")
            local_addr = peer_addr = None
            if sock is not None:
                try:
                    local_addr = sock.getsockname()
                    peer_addr = sock.getpeername()
                except OSError:
                    pass
                try:
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except OSError:
                    pass
                self._configure_keepalive(sock)
            self.framer = StreamFramer()
            self.last_rx_monotonic = None
            self.last_rx_iso = None
            self.last_packet_monotonic = None
            self.last_packet_iso = None
            self.link_started_monotonic = time.monotonic()
            self.link_established_at = datetime.now(timezone.utc).isoformat(
                timespec="seconds"
            )
            self.last_link_error = None
            self.listen_task = asyncio.create_task(self._listen_loop())
            logger.info(
                "Connected to NET51TNC at %s:%d (local %s, peer %s, TCP keepalive %ds/%ds/%d)",
                self.ip,
                self.port,
                local_addr,
                peer_addr,
                TCP_KEEPALIVE_IDLE,
                TCP_KEEPALIVE_INTVL,
                TCP_KEEPALIVE_CNT,
            )
            await self.transition_state(ConnectionState.CONNECTED, "socket_opened")
            if generation != self._connect_generation:
                # The operator disconnected while the state change was being
                # broadcast; disconnect() already closed this link.
                return False
            return True
        except (OSError, asyncio.TimeoutError) as e:
            logger.warning(
                "Connection to NET51TNC at %s:%d failed: %s", self.ip, self.port, e
            )
            await self.transition_state(
                ConnectionState.DISCONNECTED, f"connection_failed: {e}"
            )
            return False

    async def connect(self, ip: str, port: int = DEFAULT_PORT):
        self.reconnect_suspended = False
        success = await self.try_connect(ip, port)
        if not success:
            raise HTTPException(
                status_code=500, detail=f"Failed to connect to {ip}:{port}"
            )
        return True

    async def auto_reconnect_loop(self):
        while True:
            try:
                await self._auto_reconnect_tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Auto-reconnect iteration failed")
            await asyncio.sleep(10.0)

    async def _auto_reconnect_tick(self):
        """Supervisor pass: heal a dead listener task, then reconnect if down."""
        # Belt and braces: if the listener task is gone while we still believe
        # the link is up, nothing would ever notice a silent stream. Reset it.
        if self.state == ConnectionState.CONNECTED and (
            self.listen_task is None or self.listen_task.done()
        ):
            logger.warning(
                "Listener task is not running while state=connected; resetting link"
            )
            await self._force_reconnect("listener_task_gone")
            return

        if (
            self.state
            not in (
                ConnectionState.CONNECTED,
                ConnectionState.CONNECTING,
                ConnectionState.REBOOTING,
            )
            and self.auto_reconnect
            and not self.reconnect_suspended
        ):
            logger.info(
                "Auto-connect daemon attempting link to %s:%d...",
                self.ip,
                self.port,
            )
            success = await self.try_connect(self.ip, self.port)
            if success:
                await asyncio.sleep(1.0)
                try:
                    await self.read_config()
                except HTTPException as ex:
                    logger.debug(
                        "Initial config poll after auto-connect: %s", ex.detail
                    )

    async def disconnect(self, manual: bool = False):
        if manual:
            # The supervisor respects this until an explicit connect arrives.
            self.reconnect_suspended = True
        # Invalidate any connection attempt still waiting in open_connection().
        self._connect_generation += 1
        if self.reboot_task and not self.reboot_task.done():
            self.reboot_task.cancel()
            self.reboot_task = None
        if self.listen_task:
            self.listen_task.cancel()
            self.listen_task = None
        await self._close_writer()
        logger.info(
            "Disconnected from NET51TNC%s",
            " (auto-reconnect suspended)" if manual else "",
        )
        await self.transition_state(ConnectionState.DISCONNECTED, "manual_disconnect")

    def _parse_status_text(self, text: str) -> bool:
        """
        Parses TNC status/telemetry lines strictly:
        - Voltage lines like '12.6V' or '13.8V'
        - Multi-line status dumps after #HELLO
        - Explicit server connection banners
        Returns True if any status field was updated.
        """
        updated = False
        lines = [
            line.strip()
            for line in text.replace("\r\n", "\n").split("\n")
            if line.strip()
        ]
        if not lines:
            return False

        # Multi-line status block format: [voltage, server_ip, server_port, status_code]
        if len(lines) >= 4 and VOLTAGE_RE.match(lines[0]) and IPV4_RE.match(lines[1]):
            self.latest_status["voltage"] = lines[0].upper()
            self.latest_status["server_ip"] = lines[1]
            self.latest_status["server_port"] = lines[2]
            code = lines[3]
            self.latest_status["server_status"] = (
                "Connected / Login OK" if code == "5" else f"Status {code}"
            )
            updated = True

        for line in lines:
            if VOLTAGE_RE.match(line):
                self.latest_status["voltage"] = line.upper()
                updated = True
            elif line.startswith("Server is connected") or line.startswith("Login OK"):
                self.latest_status["server_status"] = "Connected / Login OK"
                updated = True
            elif line.startswith("# aprsc") or line.startswith("# javAPRSSrvr"):
                # Example: "# aprsc 3.0.1-g79fe075 15 Nov 2026 03:58:23 GMT T2PRT 193.137.237.12:14580"
                m_srv = re.search(
                    r"(?:(\b[A-Z0-9_]{3,12})\s+)?(\d{1,3}(?:\.\d{1,3}){3}):(\d{2,5})\b",
                    line,
                )
                if m_srv:
                    srv_name, srv_ip, srv_port = m_srv.groups()
                    self.latest_status["server_ip"] = srv_ip
                    self.latest_status["server_port"] = srv_port
                    self.latest_status["server_status"] = (
                        f"Connected ({srv_name})"
                        if srv_name
                        else "Connected / Login OK"
                    )
                else:
                    self.latest_status["server_status"] = "Connected / Login OK"
                updated = True
            elif IPV4_RE.match(line):
                self.latest_status["server_ip"] = line
                updated = True

        return updated

    def _prune_expired_stations(self, now_dt: Optional[datetime] = None) -> bool:
        """Removes stations older than MAX_STATION_AGE_SEC (default 2 hours)."""
        if now_dt is None:
            now_dt = datetime.now(timezone.utc)
        expired = []
        for call, st in list(self.heard_stations.items()):
            _, age_sec = compute_station_freshness(st.get("last_heard"), now_dt)
            if age_sec > MAX_STATION_AGE_SEC:
                expired.append(call)
        for call in expired:
            self.heard_stations.pop(call, None)
        return len(expired) > 0

    def _record_station(self, src: str, station: Dict[str, Any]):
        """Maintains a bounded 2-hour LRU of heard stations.

        Persistence is deferred to _heard_flush_loop: serialising every station
        (with up to 50 track points each) on every packet costs megabytes of
        JSON per packet and starves the event loop / TNC socket.
        """
        self._prune_expired_stations()
        if src in self.heard_stations:
            self.heard_stations.move_to_end(src)
        self.heard_stations[src] = station
        while len(self.heard_stations) > MAX_HEARD_STATIONS:
            self.heard_stations.popitem(last=False)
        self._heard_dirty = True

    def _save_heard_stations(self) -> bool:
        """Persists live stations in RAM tmpfs (/dev/shm or /tmp) to avoid SD/USB flash wear.

        Called at most once per STATIONS_FLUSH_SEC (see _heard_flush_loop).
        Returns False on failure so the dirty flag survives for a retry.
        """
        try:
            _atomic_write(
                RAM_STATIONS_PATH, json.dumps(list(self.heard_stations.values()))
            )
        except OSError as ex:
            logger.debug("Could not persist heard_stations to RAM tmpfs: %s", ex)
            return False
        return True

    def _load_persisted_state(self):
        """Restores last known EEPROM config from disk and live stations from RAM tmpfs."""
        try:
            latest_bin = os.path.join(self.backup_dir, "eeprom_latest.bin")
            if os.path.isfile(latest_bin):
                with open(latest_bin, "rb") as f:
                    raw = f.read(512)
                if len(raw) == 512:
                    self.raw_template = raw
                    self.last_config = parse_eeprom(raw)
                    self.config_state = ConfigSyncState.SYNCED
        except (OSError, ValueError) as ex:
            logger.debug("Could not restore cached EEPROM config: %s", ex)

        try:
            if os.path.isfile(RAM_STATIONS_PATH):
                with open(RAM_STATIONS_PATH, "r", encoding="utf-8") as f:
                    items = json.load(f)
                if isinstance(items, list):
                    now_dt = datetime.now(timezone.utc)
                    for st in items[-MAX_HEARD_STATIONS:]:
                        call = st.get("callsign", "")
                        if not call or call.endswith("-"):
                            continue
                        _, age_sec = compute_station_freshness(
                            st.get("last_heard"), now_dt
                        )
                        if age_sec <= MAX_STATION_AGE_SEC:
                            self.heard_stations[call] = st
        except (OSError, ValueError) as ex:
            logger.debug("Could not restore persisted stations: %s", ex)

        try:
            longest_path = self._longest_stations_path()
            if os.path.isfile(longest_path):
                with open(longest_path, "r", encoding="utf-8") as f:
                    items = json.load(f)
                if isinstance(items, list):
                    for entry in items:
                        if not isinstance(entry, dict):
                            continue
                        call = entry.get("callsign", "")
                        dist = entry.get("max_distance_km")
                        if not call or dist is None:
                            continue
                        key = f"{call}|{'IS' if entry.get('is_server') else 'RF'}"
                        self.longest_stations[key] = entry
        except (OSError, ValueError) as ex:
            logger.debug("Could not restore longest stations history: %s", ex)

    def _longest_stations_path(self) -> str:
        return os.path.join(self.backup_dir, "longest_stations.json")

    def _get_gateway_coords(self) -> Optional[tuple[float, float]]:
        if not self.last_config:
            return None
        lat = aprs_coord_to_decimal(
            self.last_config.get("gateway_lat", ""), is_lon=False
        )
        lon = aprs_coord_to_decimal(
            self.last_config.get("gateway_lon", ""), is_lon=True
        )
        if lat is None or lon is None:
            return None
        return (lat, lon)

    def _enrich_station_distance(
        self,
        station: Dict[str, Any],
        gw_coords: Optional[tuple[float, float]] = None,
    ) -> None:
        if gw_coords is None:
            gw_coords = self._get_gateway_coords()
        if gw_coords is None:
            return
        lat = station.get("lat")
        lon = station.get("lon")
        if lat is None or lon is None:
            return
        station["distance_km"] = haversine_km(
            gw_coords[0], gw_coords[1], float(lat), float(lon)
        )
        station["bearing_deg"] = bearing_deg(
            gw_coords[0], gw_coords[1], float(lat), float(lon)
        )

    def _save_longest_stations(self) -> bool:
        """Persists Hall of Fame longest-distance stations to backup_dir only on record updates.

        Returns False on failure so the dirty flag survives for a retry.
        """
        try:
            os.makedirs(self.backup_dir, exist_ok=True)
            _atomic_write(
                self._longest_stations_path(),
                json.dumps(self.get_longest_stations(), indent=2),
            )
        except OSError as ex:
            logger.warning("Failed to persist longest_stations.json: %s", ex)
            return False
        return True

    def _record_longest_station(
        self,
        src: str,
        packet: Dict[str, Any],
        station: Dict[str, Any],
        dist_km: float,
        bearing: int,
        now_iso: str,
    ) -> bool:
        """Updates Hall of Fame if this packet sets a new distance record for the station."""
        is_server = bool(packet.get("is_server", False))
        local_call = (self.last_config or {}).get("callsign", "").strip().upper()
        if local_call and src.split("-")[0].upper() == local_call and dist_km < 0.05:
            return False

        key = f"{src}|{'IS' if is_server else 'RF'}"
        existing = self.longest_stations.get(key)
        if existing and dist_km <= float(existing.get("max_distance_km", -1.0)):
            return False

        entry = {
            "callsign": src,
            "max_distance_km": dist_km,
            "bearing_deg": bearing,
            "lat": packet.get("lat"),
            "lon": packet.get("lon"),
            "is_server": is_server,
            "path": packet.get("path") or station.get("path", ""),
            "comment": packet.get("comment") or station.get("comment", ""),
            "symbol_table": packet.get(
                "symbol_table", station.get("symbol_table", "/")
            ),
            "symbol_code": packet.get("symbol_code", station.get("symbol_code", "")),
            "recorded_at": now_iso,
        }
        self.longest_stations[key] = entry

        # Cap RF and IS buckets separately so APRS-IS traffic cannot evict RF DX records
        rf_items = sorted(
            (
                (k, v)
                for k, v in self.longest_stations.items()
                if not v.get("is_server")
            ),
            key=lambda kv: float(kv[1].get("max_distance_km", 0.0)),
            reverse=True,
        )[:MAX_LONGEST_STATIONS]
        is_items = sorted(
            ((k, v) for k, v in self.longest_stations.items() if v.get("is_server")),
            key=lambda kv: float(kv[1].get("max_distance_km", 0.0)),
            reverse=True,
        )[:MAX_LONGEST_STATIONS]

        new_map = dict(rf_items + is_items)
        kept = key in new_map
        self.longest_stations = new_map
        if kept:
            # Written by _heard_flush_loop, never on the packet reception path.
            self._longest_dirty = True
        return kept

    def get_longest_stations(self, rf_only: bool = False) -> List[Dict[str, Any]]:
        items = [
            v
            for v in self.longest_stations.values()
            if not (rf_only and v.get("is_server"))
        ]
        items.sort(key=lambda s: float(s.get("max_distance_km", 0.0)), reverse=True)
        return items

    def _safekeep_eeprom(self, raw_512: bytes, parsed_config: Dict[str, Any]):
        """
        Safekeeps the raw 512-byte EEPROM binary and parsed JSON to disk:
        - `eeprom_initial.bin` and `eeprom_initial.json` are WRITE-ONCE (never overwritten),
          preserving the exact pristine state of the first download from the device.
        - `eeprom_latest.bin` and `eeprom_latest.json` are ONLY written when the 512 bytes
          actually change, preventing unnecessary SD/USB flash wear on routine #HELLO reads.
        """
        if len(raw_512) < 512:
            return
        try:
            os.makedirs(self.backup_dir, exist_ok=True)
            initial_bin = os.path.join(self.backup_dir, "eeprom_initial.bin")
            initial_json = os.path.join(self.backup_dir, "eeprom_initial.json")
            latest_bin = os.path.join(self.backup_dir, "eeprom_latest.bin")
            latest_json = os.path.join(self.backup_dir, "eeprom_latest.json")

            payload_512 = bytes(raw_512[:512])
            json_text = json.dumps(parsed_config, indent=2, sort_keys=True)

            initial_bin_existed = os.path.isfile(initial_bin)
            if not initial_bin_existed:
                _atomic_write(initial_bin, payload_512)
                logger.info(
                    "Safekept first EEPROM download to %s (write-once golden backup)",
                    initial_bin,
                )
            if not os.path.isfile(initial_json):
                # Repair a JSON sidecar lost after its write-once binary was
                # stored, deriving it from that binary so the pair stays valid.
                initial_payload = payload_512
                if initial_bin_existed:
                    try:
                        with open(initial_bin, "rb") as f:
                            initial_payload = f.read(512)
                    except OSError as ex:
                        logger.warning(
                            "Cannot rebuild initial EEPROM JSON from %s: %s",
                            initial_bin,
                            ex,
                        )
                        initial_payload = b""
                if len(initial_payload) == 512:
                    try:
                        initial_text = json.dumps(
                            parse_eeprom(initial_payload), indent=2, sort_keys=True
                        )
                    except ValueError as ex:
                        logger.warning(
                            "Cannot parse %s to rebuild its JSON sidecar: %s",
                            initial_bin,
                            ex,
                        )
                    else:
                        _atomic_write(initial_json, initial_text)

            existing_latest = None
            if os.path.isfile(latest_bin):
                try:
                    with open(latest_bin, "rb") as f:
                        existing_latest = f.read(512)
                except OSError:
                    existing_latest = None

            latest_json_matches = False
            if os.path.isfile(latest_json):
                try:
                    with open(latest_json, "r", encoding="utf-8") as f:
                        latest_json_matches = f.read() == json_text
                except OSError:
                    latest_json_matches = False

            if existing_latest != payload_512:
                _atomic_write(latest_bin, payload_512)
            if not latest_json_matches:
                # Also repairs a stale sidecar when a previous run stored the
                # binary but failed before writing its JSON.
                _atomic_write(latest_json, json_text)
            if existing_latest != payload_512 or not latest_json_matches:
                logger.info("Updated %s (EEPROM bytes or JSON changed)", latest_bin)
        except OSError as ex:
            logger.warning("Failed to safekeep EEPROM backup on disk: %s", ex)

    def get_initial_eeprom_bytes(self) -> Optional[bytes]:
        initial_bin = os.path.join(self.backup_dir, "eeprom_initial.bin")
        if os.path.isfile(initial_bin):
            try:
                with open(initial_bin, "rb") as f:
                    data = f.read(512)
                if len(data) == 512:
                    return data
            except OSError as ex:
                logger.warning("Failed to read initial EEPROM backup: %s", ex)
        return None

    # ------------------------------------------------------------------
    # RX diagnostics helpers
    # ------------------------------------------------------------------
    def _note_rx_event(self, kind: str, detail: str = "") -> None:
        """Records a small ring buffer of link/RX events for remote debugging."""
        self.rx_events.append(
            {
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "kind": kind,
                "detail": detail,
            }
        )

    def rx_diagnostics(self) -> Dict[str, Any]:
        """Snapshot of link health, byte/packet counters and recent RX events."""
        now = time.monotonic()
        idle = None
        if self.last_rx_monotonic is not None:
            idle = round(max(0.0, now - self.last_rx_monotonic), 1)
        pkt_idle = None
        if self.last_packet_monotonic is not None:
            pkt_idle = round(max(0.0, now - self.last_packet_monotonic), 1)
        return {
            "link_established_at": self.link_established_at,
            "rx_started_at": self.rx_started_at,
            "last_data_at": self.last_rx_iso,
            "last_packet_at": self.last_packet_iso,
            "idle_sec": idle,
            "packet_idle_sec": pkt_idle,
            "bytes": self.rx_bytes,
            "chunks": self.rx_chunks,
            "lines": self.rx_lines,
            "packets": self.rx_packets,
            "rf_packets": self.rx_rf_packets,
            "unparsed_lines": self.rx_unparsed,
            "config_frames": self.rx_config_frames,
            "handler_errors": self.rx_handler_errors,
            "reconnect_count": self.reconnect_count,
            "last_link_error": self.last_link_error,
            "listen_task_alive": bool(self.listen_task and not self.listen_task.done()),
            "ws_queue_depth": self._broadcast_queue.qsize(),
            "ws_queue_dropped": self._broadcast_dropped,
            "recent_events": list(self.rx_events)[-20:],
        }

    async def _force_reconnect(self, reason: str) -> None:
        """Drops the current socket so the auto-reconnect loop re-establishes it."""
        self.last_link_error = reason
        self.reconnect_count += 1
        self._note_rx_event("forced_reconnect", reason)
        logger.warning("[RX] Forcing link reset (%s)", reason)
        if self.listen_task and not self.listen_task.done():
            self.listen_task.cancel()
        await self._close_writer()
        await self.transition_state(
            ConnectionState.DISCONNECTED, f"forced_reconnect: {reason}"
        )

    async def _rx_watchdog_loop(self) -> None:
        """Heartbeat + stall detector: a live-but-silent TNC link cannot hide."""
        last_heartbeat = time.monotonic()
        while True:
            try:
                await asyncio.sleep(15.0)
                if not self.connected:
                    continue
                last_heartbeat = await self._rx_health_tick(last_heartbeat)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("[RX] watchdog iteration failed")

    async def _rx_health_tick(self, last_heartbeat: float) -> float:
        """One watchdog pass: heartbeat log + forced reconnect on RX silence."""
        now = time.monotonic()
        reference = self.last_rx_monotonic or self.link_started_monotonic
        idle = max(0.0, now - reference) if reference else 0.0

        if RX_HEARTBEAT_SEC and now - last_heartbeat >= RX_HEARTBEAT_SEC:
            last_heartbeat = now
            pkt_idle = (
                round(now - self.last_packet_monotonic, 0)
                if self.last_packet_monotonic
                else None
            )
            logger.info(
                "[RX] link alive %s:%d - %d B / %d lines / %d packets total, "
                "last byte %.0fs ago, last packet %s; ws queue %d (dropped %d)",
                self.ip,
                self.port,
                self.rx_bytes,
                self.rx_lines,
                self.rx_packets,
                idle,
                f"{pkt_idle:.0f}s ago" if pkt_idle is not None else "never",
                self._broadcast_queue.qsize(),
                self._broadcast_dropped,
            )

        if RX_STALL_SEC and idle >= RX_STALL_SEC:
            await self._force_reconnect(
                f"no RX data for {idle:.0f}s (limit {RX_STALL_SEC}s)"
            )
        return last_heartbeat

    async def _heard_flush_loop(self) -> None:
        """Coalesces station + Hall of Fame persistence to one write per interval."""
        while True:
            try:
                await asyncio.sleep(max(1.0, STATIONS_FLUSH_SEC))
                # Clear the flag only after a successful write, otherwise a
                # transient disk error would silently drop the record.
                if self._heard_dirty and self._save_heard_stations():
                    self._heard_dirty = False
                if self._longest_dirty and self._save_longest_stations():
                    self._longest_dirty = False
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Periodic station persistence flush failed")

    async def _broadcast_worker(self) -> None:
        """Drains the fan-out queue so RX never waits on a slow WebSocket client."""
        while True:
            message = await self._broadcast_queue.get()
            try:
                await self._deliver_broadcast(message)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("[WS] broadcast delivery failed")

    async def _process_rx_chunk(self, chunk: bytes) -> int:
        """Frames and dispatches one TCP chunk. Returns parsed packet count.

        Raises nothing on malformed input: the caller isolates exceptions so a
        single bad frame can never kill the listener.
        """
        parsed_packets = 0
        framed = self.framer.feed(chunk)

        # 1. Config Payload Handling
        if framed["config_ready"]:
            payload = framed["config_ready"]
            self.raw_template = payload[6:518]
            self.rx_config_frames += 1
            try:
                self.last_config = parse_eeprom(self.raw_template)
                self._safekeep_eeprom(self.raw_template, self.last_config)
                self.config_state = ConfigSyncState.SYNCED
                self._config_event.set()
                logger.info(
                    "EEPROM config frame received (%d B, callsign=%s-%s)",
                    len(payload),
                    self.last_config.get("callsign"),
                    self.last_config.get("ssid"),
                )
                self._note_rx_event(
                    "config_frame",
                    f"{self.last_config.get('callsign')}-{self.last_config.get('ssid')}",
                )
                await self.broadcast(
                    {
                        "type": "config_update",
                        "config": self.last_config,
                        "status": self.latest_status,
                        "weather": self.latest_weather,
                        "config_state": self.config_state.value,
                    }
                )
            except ValueError as ex:
                self.config_state = ConfigSyncState.ERROR
                logger.error("Error parsing EEPROM: %s", ex)

        # 2. Complete Lines Handling (Split packets cleanly assembled)
        for line in framed["lines"]:
            self.rx_lines += 1
            if RX_LOG_RAW:
                logger.info("RX %s", line)
            else:
                logger.debug("RX %s", line)

            packet = parse_aprs_packet(line)
            if packet and packet.get("is_packet"):
                parsed_packets += 1
                self.rx_packets += 1
                self.last_packet_monotonic = time.monotonic()
                self.last_packet_iso = datetime.now(timezone.utc).isoformat(
                    timespec="seconds"
                )
                if packet.get("is_server"):
                    logger.debug(
                        "RX IS/GATE [%s] %s",
                        packet.get("tnc_tag") or "-",
                        line,
                    )
                else:
                    self.rx_rf_packets += 1
                    logger.info("RX RF [%s] %s", packet.get("tnc_tag") or "-", line)

                src = packet["source"]
                now_dt = datetime.now(timezone.utc)
                now_iso = now_dt.isoformat()
                freshness, age_sec = compute_station_freshness(now_iso, now_dt)

                existing = self.heard_stations.get(src)
                prev_heard_iso = existing.get("last_heard") if existing else None
                is_echo = False
                if existing and packet.get("tnc_tag") == "TNC->IS" and prev_heard_iso:
                    _, prev_age = compute_station_freshness(prev_heard_iso, now_dt)
                    if prev_age < 3.0:
                        is_echo = True

                station = existing or {
                    "callsign": src,
                    "first_heard": now_iso,
                    "packet_count": 0,
                    "lat": None,
                    "lon": None,
                    "comment": "",
                    "path": packet.get("path", ""),
                }
                station["last_heard"] = now_iso
                if not is_echo:
                    station["packet_count"] += 1
                station["last_raw"] = line
                station["is_server"] = packet.get("is_server", False)
                station["freshness"] = freshness.value
                station["age_sec"] = round(age_sec, 1)

                if packet.get("lat") is not None:
                    station["lat"] = packet["lat"]
                    station["lon"] = packet["lon"]
                    station["symbol_table"] = packet.get("symbol_table", "/")
                    station["symbol_code"] = packet.get("symbol_code", "")
                    track = station.setdefault("track", [])
                    if (
                        not track
                        or track[-1]["lat"] != packet["lat"]
                        or track[-1]["lon"] != packet["lon"]
                    ):
                        track.append(
                            {
                                "lat": packet["lat"],
                                "lon": packet["lon"],
                                "time": now_iso,
                            }
                        )
                        if len(track) > 50:
                            track.pop(0)
                if packet.get("comment"):
                    station["comment"] = packet["comment"]
                if packet.get("weather"):
                    station["weather"] = packet["weather"]
                    # Only update local gateway weather if packet matches configured local callsign
                    local_call = (self.last_config or {}).get("callsign", "").upper()
                    if local_call and src.split("-")[0] == local_call:
                        self.latest_weather = packet["weather"]

                gw_coords = self._get_gateway_coords()
                self._enrich_station_distance(station, gw_coords)
                hof_updated = False
                if (
                    gw_coords is not None
                    and packet.get("lat") is not None
                    and packet.get("lon") is not None
                ):
                    dist_km = haversine_km(
                        gw_coords[0],
                        gw_coords[1],
                        float(packet["lat"]),
                        float(packet["lon"]),
                    )
                    brng = bearing_deg(
                        gw_coords[0],
                        gw_coords[1],
                        float(packet["lat"]),
                        float(packet["lon"]),
                    )
                    packet["distance_km"] = dist_km
                    packet["bearing_deg"] = brng
                    hof_updated = self._record_longest_station(
                        src, packet, station, dist_km, brng, now_iso
                    )

                self._record_station(src, station)

                await self.broadcast(
                    {
                        "type": "packet",
                        "packet": packet,
                        "station": station,
                    }
                )
                if hof_updated:
                    await self.broadcast(
                        {
                            "type": "longest_stations_update",
                            "longest_stations": self.get_longest_stations(),
                        }
                    )
            else:
                # Non-packet raw telemetry / status line from TNC hardware
                self.rx_unparsed += 1
                wx_check = (
                    packet.get("weather") if packet else parse_weather_telemetry(line)
                )
                if wx_check:
                    self.latest_weather = wx_check
                    await self.broadcast(
                        {
                            "type": "weather",
                            "weather": wx_check,
                        }
                    )

                self._parse_status_text(line)

                await self.broadcast(
                    {
                        "type": "raw_line",
                        "line": line,
                        "status": self.latest_status,
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                    }
                )
        return parsed_packets

    async def _listen_loop(self):
        """Reads the TNC byte stream. Never dies silently.

        Any unexpected exception is logged with a traceback; the link is marked
        down so the auto-reconnect supervisor can recover it. A silent-but-open
        socket is handled by the separate RX watchdog.
        """
        self.rx_started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        session_bytes = 0
        session_packets = 0
        end_reason = "unknown"
        self._note_rx_event("listen_start", f"{self.ip}:{self.port}")
        logger.info(
            "TNC listener started (%s:%d); waiting for stream bytes",
            self.ip,
            self.port,
        )

        while self.connected and self.reader:
            try:
                chunk = await self.reader.read(4096)
            except asyncio.CancelledError:
                end_reason = "cancelled"
                break
            except OSError as e:
                end_reason = f"socket_error: {e}"
                logger.error("Socket error in TNC listener: %s", e)
                break
            except Exception:
                end_reason = "reader_exception"
                logger.exception("Unexpected error while reading from TNC socket")
                break

            if not chunk:
                end_reason = "remote_closed"
                if self.state != ConnectionState.REBOOTING:
                    logger.warning(
                        "Connection closed by remote NET51TNC after %d B / %d packets",
                        session_bytes,
                        session_packets,
                    )
                    self._note_rx_event(
                        "remote_closed", f"{session_bytes}B/{session_packets}pkt"
                    )
                break

            session_bytes += len(chunk)
            self.rx_bytes += len(chunk)
            self.rx_chunks += 1
            self.last_rx_monotonic = time.monotonic()
            self.last_rx_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
            logger.debug("RX chunk: %d bytes", len(chunk))

            try:
                session_packets += await self._process_rx_chunk(chunk)
            except asyncio.CancelledError:
                end_reason = "cancelled"
                break
            except Exception:
                # A single malformed frame must never stop reception.
                self.rx_handler_errors += 1
                self._note_rx_event("handler_error", f"chunk {len(chunk)}B")
                logger.exception(
                    "Error processing %d RX bytes (frame dropped, listener continues)",
                    len(chunk),
                )

        if self.state == ConnectionState.REBOOTING:
            logger.info("TNC listener ended during reboot (%s)", end_reason)
            return

        summary = (
            f"{end_reason}: {session_bytes} B, {session_packets} packets this session "
            f"(total {self.rx_bytes} B, {self.rx_packets} packets)"
        )
        self._note_rx_event("listen_stop", summary)

        if end_reason == "cancelled":
            # disconnect() / _force_reconnect() / reboot supervisor own the state
            # transition; never clobber the recorded link error here.
            logger.info(
                "TNC listener cancelled (%d B, %d packets this session)",
                session_bytes,
                session_packets,
            )
            return

        if self.state == ConnectionState.DISCONNECTED:
            logger.info("TNC listener ended (%s)", summary)
            return

        logger.warning("TNC listener ended (%s); marking link down", summary)
        self.last_link_error = end_reason
        await self.transition_state(
            ConnectionState.DISCONNECTED, f"listener_stopped: {end_reason}"
        )

    async def send_command(self, cmd: bytes):
        if self.state == ConnectionState.REBOOTING:
            raise HTTPException(
                status_code=409,
                detail=f"TNC is rebooting ({self.reboot_seconds_remaining or 0}s remaining). Please wait.",
            )
        if not self.connected or not self.writer:
            raise HTTPException(status_code=400, detail="Not connected to NET51TNC")

        async with self._io_lock:
            self.writer.write(cmd)
            await asyncio.wait_for(self.writer.drain(), timeout=5.0)
            logger.info("Sent command: %s", cmd)

        if cmd in (CMD_RESET, CMD_INSTALL):
            wait_sec = 10 if cmd == CMD_INSTALL else 8
            reason = "factory_reset" if cmd == CMD_INSTALL else "reboot_command"
            self.trigger_reboot_lifecycle(reason, wait_seconds=wait_sec)

    async def read_config(self) -> Dict[str, Any]:
        if self.state == ConnectionState.REBOOTING:
            raise HTTPException(
                status_code=409,
                detail=f"TNC is rebooting ({self.reboot_seconds_remaining or 0}s remaining). Please wait.",
            )
        if not self.connected or not self.writer or not self.reader:
            raise HTTPException(status_code=400, detail="Not connected to NET51TNC")

        async with self._io_lock:
            self._config_event.clear()
            self.config_state = ConfigSyncState.SYNCING
            self.framer.set_state(StreamFramerState.READING_CONFIG)

            self.writer.write(CMD_READ)
            await asyncio.wait_for(self.writer.drain(), timeout=5.0)
            logger.info("Sent #HELLO command to read configuration...")

            try:
                await asyncio.wait_for(self._config_event.wait(), timeout=6.0)
            except asyncio.TimeoutError as exc:
                self.framer.set_state(StreamFramerState.STREAM)
                self.config_state = ConfigSyncState.ERROR
                raise HTTPException(
                    status_code=504,
                    detail="Timeout waiting for #HELLO config response from TNC",
                ) from exc

        if not self.last_config:
            self.config_state = ConfigSyncState.ERROR
            raise HTTPException(
                status_code=500, detail="Failed to parse configuration response"
            )

        self.config_state = ConfigSyncState.SYNCED
        return self.last_config

    async def write_config(
        self, new_config: Dict[str, Any], allow_uninitialized: bool = False
    ) -> Dict[str, Any]:
        if self.state == ConnectionState.REBOOTING:
            raise HTTPException(
                status_code=409,
                detail=f"TNC is already rebooting ({self.reboot_seconds_remaining or 0}s remaining).",
            )
        if not self.connected or not self.writer:
            raise HTTPException(status_code=400, detail="Not connected to NET51TNC")

        if self.raw_template is None and not allow_uninitialized:
            raise HTTPException(
                status_code=409,
                detail="EEPROM template has not been read from the TNC yet. Read configuration (#HELLO) before writing to preserve factory/undocumented bytes.",
            )

        try:
            eeprom_512 = build_eeprom(new_config, template=self.raw_template)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        payload = CMD_READ + eeprom_512
        if len(payload) != 518:
            raise HTTPException(
                status_code=500, detail=f"Invalid payload length {len(payload)}"
            )

        async with self._io_lock:
            self.config_state = ConfigSyncState.SAVING
            self.writer.write(payload)
            await asyncio.wait_for(self.writer.drain(), timeout=5.0)
            logger.info(
                "Wrote 518 bytes config payload to NET51TNC for %s",
                new_config.get("callsign"),
            )
            self.last_config = parse_eeprom(eeprom_512)
            self.raw_template = eeprom_512
            self._safekeep_eeprom(eeprom_512, self.last_config)

        self.trigger_reboot_lifecycle("config_saved", wait_seconds=8)

        return {
            "status": "success",
            "message": "Configuration written to EEPROM. TNC is restarting.",
            "state": self.state.value,
            "reboot_seconds": 8,
            "config": self.last_config,
        }

    async def broadcast(self, message: Dict[str, Any]):
        """Queues a WebSocket message; never blocks the caller (RX path)."""
        if not self.active_websockets:
            return
        try:
            self._broadcast_queue.put_nowait(message)
        except asyncio.QueueFull:
            # Drop the oldest queued frame rather than stalling packet reception.
            self._broadcast_dropped += 1
            try:
                self._broadcast_queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            try:
                self._broadcast_queue.put_nowait(message)
            except asyncio.QueueFull:
                pass

    async def _deliver_broadcast(self, message: Dict[str, Any]):
        if not self.active_websockets:
            return
        snapshot = list(self.active_websockets)

        async def _send_one(ws: WebSocket) -> Optional[WebSocket]:
            try:
                await asyncio.wait_for(ws.send_json(message), timeout=2.0)
                return None
            except (WebSocketDisconnect, RuntimeError, OSError, asyncio.TimeoutError):
                return ws

        results = await asyncio.gather(*(_send_one(ws) for ws in snapshot))
        for dead_ws in results:
            if dead_ws is not None and dead_ws in self.active_websockets:
                self.active_websockets.remove(dead_ws)

    @staticmethod
    def _read_version_from_text(text: str) -> str:
        m = re.search(r'^version\s*=\s*"([^"]+)"', text, re.MULTILINE)
        return m.group(1) if m else "unknown"

    def _get_local_version(self) -> str:
        try:
            with open(
                os.path.join(APP_DIR, "pyproject.toml"), "r", encoding="utf-8"
            ) as f:
                return self._read_version_from_text(f.read())
        except OSError:
            return "unknown"

    @staticmethod
    def _run_git_sync(args: List[str], timeout: float = 15.0) -> tuple[int, str, str]:
        proc = subprocess.run(
            ["git", *args],
            cwd=APP_DIR,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()

    async def check_for_updates(self, force_fetch: bool = False) -> Dict[str, Any]:
        """Checks git origin/main for newer commits/version without modifying the working tree."""
        now_ts = asyncio.get_running_loop().time()
        if (
            not force_fetch
            and self.update_info is not None
            and (now_ts - self._last_update_check_ts) < 300.0
        ):
            return self.update_info

        def _check_sync() -> Dict[str, Any]:
            current_ver = self._get_local_version()
            if not os.path.isdir(os.path.join(APP_DIR, ".git")):
                return {
                    "is_git_repo": False,
                    "current_version": current_ver,
                    "update_available": False,
                    "error": "Not a git repository",
                }
            try:
                rc, local_sha, _ = self._run_git_sync(
                    ["rev-parse", "--short", "HEAD"], timeout=5.0
                )
                if rc != 0:
                    local_sha = ""

                rc_fetch, _, err_fetch = self._run_git_sync(
                    ["fetch", "origin", "main", "--quiet"], timeout=15.0
                )
                if rc_fetch != 0:
                    return {
                        "is_git_repo": True,
                        "current_version": current_ver,
                        "current_commit": local_sha,
                        "update_available": False,
                        "error": err_fetch or "Failed to fetch origin/main",
                    }

                rc_cnt, cnt_out, _ = self._run_git_sync(
                    ["rev-list", "--count", "HEAD..origin/main"], timeout=5.0
                )
                behind = int(cnt_out) if rc_cnt == 0 and cnt_out.isdigit() else 0

                _, remote_sha, _ = self._run_git_sync(
                    ["rev-parse", "--short", "origin/main"], timeout=5.0
                )
                _, remote_msg, _ = self._run_git_sync(
                    ["log", "-1", "--format=%s", "origin/main"], timeout=5.0
                )
                rc_pyp, remote_pyp, _ = self._run_git_sync(
                    ["show", "origin/main:pyproject.toml"], timeout=5.0
                )
                remote_ver = (
                    self._read_version_from_text(remote_pyp)
                    if rc_pyp == 0
                    else current_ver
                )

                return {
                    "is_git_repo": True,
                    "current_version": current_ver,
                    "current_commit": local_sha,
                    "remote_version": remote_ver,
                    "remote_commit": remote_sha,
                    "commits_behind": behind,
                    "update_available": behind > 0,
                    "latest_message": remote_msg,
                }
            except (subprocess.SubprocessError, OSError) as ex:
                return {
                    "is_git_repo": True,
                    "current_version": current_ver,
                    "update_available": False,
                    "error": str(ex),
                }

        info = await asyncio.to_thread(_check_sync)
        self.update_info = info
        self._last_update_check_ts = now_ts
        return info

    async def apply_git_update(self) -> Dict[str, Any]:
        """Fast-forward pulls origin/main and schedules a clean process restart."""
        if not os.path.isdir(os.path.join(APP_DIR, ".git")):
            raise HTTPException(status_code=400, detail="Not a git repository")

        def _pull_sync() -> tuple[int, str, str]:
            return self._run_git_sync(
                ["pull", "--ff-only", "origin", "main"], timeout=30.0
            )

        try:
            rc, out, err = await asyncio.to_thread(_pull_sync)
        except (subprocess.SubprocessError, OSError) as ex:
            raise HTTPException(status_code=500, detail=f"git pull failed: {ex}")

        if rc != 0:
            raise HTTPException(
                status_code=409,
                detail=f"git pull --ff-only failed: {err or out}",
            )

        already_up_to_date = "Already up to date" in out
        new_ver = self._get_local_version()
        if not already_up_to_date or not os.path.exists(
            "/etc/systemd/system/web51tnc-bt-beacon.timer"
        ):
            await asyncio.to_thread(self._sync_rpi_appliance_units_sync)
        if not already_up_to_date:
            asyncio.create_task(self._restart_after_delay(0.8))

        return {
            "status": "up_to_date" if already_up_to_date else "updated",
            "restarting": not already_up_to_date,
            "version": new_ver,
            "output": out,
        }

    def _sync_rpi_appliance_units_sync(self) -> None:
        """Best-effort sync of RPi helper scripts and systemd units on OTA update."""
        if not os.path.exists("/etc/systemd/system/web51tnc.service"):
            return
        try:
            chk = subprocess.run(
                ["sudo", "-n", "true"],
                capture_output=True,
                timeout=3.0,
                check=False,
            )
            if chk.returncode != 0:
                return
            rpi_dir = os.path.join(APP_DIR, "rpi")
            ap_src = os.path.join(rpi_dir, "web51tnc-ap-ctl.sh")
            if os.path.isfile(ap_src):
                subprocess.run(
                    [
                        "sudo",
                        "-n",
                        "install",
                        "-m",
                        "0755",
                        ap_src,
                        "/usr/local/sbin/web51tnc-ap-ctl",
                    ],
                    capture_output=True,
                    timeout=5.0,
                    check=False,
                )
            bt_src = os.path.join(rpi_dir, "web51tnc-bt-beacon.sh")
            bt_svc = os.path.join(rpi_dir, "web51tnc-bt-beacon.service")
            bt_tmr = os.path.join(rpi_dir, "web51tnc-bt-beacon.timer")
            if os.path.isfile(bt_src):
                if not shutil.which("btmgmt"):
                    subprocess.run(
                        ["sudo", "-n", "apt-get", "update", "-qq"],
                        capture_output=True,
                        timeout=30.0,
                        check=False,
                    )
                    subprocess.run(
                        [
                            "sudo",
                            "-n",
                            "apt-get",
                            "install",
                            "-y",
                            "--no-install-recommends",
                            "bluez",
                        ],
                        capture_output=True,
                        timeout=60.0,
                        check=False,
                    )
                subprocess.run(
                    ["sudo", "-n", "systemctl", "enable", "--now", "bluetooth"],
                    capture_output=True,
                    timeout=8.0,
                    check=False,
                )
                subprocess.run(
                    [
                        "sudo",
                        "-n",
                        "install",
                        "-m",
                        "0755",
                        bt_src,
                        "/usr/local/sbin/web51tnc-bt-beacon",
                    ],
                    capture_output=True,
                    timeout=5.0,
                    check=False,
                )
            if os.path.isfile(bt_svc) and os.path.isfile(bt_tmr):
                subprocess.run(
                    [
                        "sudo",
                        "-n",
                        "install",
                        "-m",
                        "0644",
                        bt_svc,
                        "/etc/systemd/system/web51tnc-bt-beacon.service",
                    ],
                    capture_output=True,
                    timeout=5.0,
                    check=False,
                )
                subprocess.run(
                    [
                        "sudo",
                        "-n",
                        "install",
                        "-m",
                        "0644",
                        bt_tmr,
                        "/etc/systemd/system/web51tnc-bt-beacon.timer",
                    ],
                    capture_output=True,
                    timeout=5.0,
                    check=False,
                )
                subprocess.run(
                    ["sudo", "-n", "systemctl", "daemon-reload"],
                    capture_output=True,
                    timeout=8.0,
                    check=False,
                )
                subprocess.run(
                    [
                        "sudo",
                        "-n",
                        "systemctl",
                        "enable",
                        "--now",
                        "web51tnc-bt-beacon.timer",
                    ],
                    capture_output=True,
                    timeout=8.0,
                    check=False,
                )
                subprocess.run(
                    ["sudo", "-n", "/usr/local/sbin/web51tnc-bt-beacon"],
                    capture_output=True,
                    timeout=8.0,
                    check=False,
                )
        except (OSError, subprocess.SubprocessError) as ex:
            logger.warning("RPi unit sync warning during OTA update: %s", ex)

    async def _restart_after_delay(self, delay_sec: float = 0.8):
        await asyncio.sleep(delay_sec)
        await self.disconnect()
        logger.info("Restarting Web51TNC process after git update...")
        os.execv(
            sys.executable,
            [sys.executable, os.path.abspath(__file__)] + sys.argv[1:],
        )

    async def auto_update_check_loop(self):
        """Periodically checks origin/main for updates and notifies connected dashboards."""
        await asyncio.sleep(15)
        while True:
            try:
                info = await self.check_for_updates(force_fetch=True)
                if info.get("update_available"):
                    await self.broadcast({"type": "update_available", "update": info})
            except asyncio.CancelledError:
                break
            except (OSError, subprocess.SubprocessError) as ex:
                logger.debug("Background update check failed: %s", ex)
            await asyncio.sleep(21600)  # 6 hours


tnc = TNCManager()


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info(
        "Web51TNC v%s starting (python %s, log level %s, RX stall limit %ss, keepalive %ds/%ds/%d)",
        tnc._get_local_version(),
        sys.version.split()[0],
        LOG_LEVEL,
        RX_STALL_SEC,
        TCP_KEEPALIVE_IDLE,
        TCP_KEEPALIVE_INTVL,
        TCP_KEEPALIVE_CNT,
    )
    reconnect_task = asyncio.create_task(tnc.auto_reconnect_loop())
    update_task = asyncio.create_task(tnc.auto_update_check_loop())
    tnc._rx_watchdog_task = asyncio.create_task(tnc._rx_watchdog_loop())
    tnc._broadcast_task = asyncio.create_task(tnc._broadcast_worker())
    stations_task = asyncio.create_task(tnc._heard_flush_loop())
    if os.path.exists("/etc/systemd/system/web51tnc.service") and (
        not shutil.which("btmgmt")
        or not os.path.exists("/etc/systemd/system/web51tnc-bt-beacon.timer")
    ):
        asyncio.create_task(asyncio.to_thread(tnc._sync_rpi_appliance_units_sync))
    yield
    reconnect_task.cancel()
    update_task.cancel()
    stations_task.cancel()
    if tnc._rx_watchdog_task:
        tnc._rx_watchdog_task.cancel()
    if tnc._broadcast_task:
        tnc._broadcast_task.cancel()
    await tnc.disconnect()
    if tnc.heard_stations:
        tnc._save_heard_stations()
    if tnc._longest_dirty:
        tnc._save_longest_stations()


app = FastAPI(
    title="Web51TNC Controller", version=tnc._get_local_version(), lifespan=lifespan
)

cors_origins_env = os.environ.get("CORS_ORIGINS", "").strip()
if cors_origins_env:
    allowed_origins = [o.strip() for o in cors_origins_env.split(",") if o.strip()]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "DELETE"],
        allow_headers=["Content-Type", "X-API-Token"],
    )


@app.get("/api/status")
async def get_status():
    return {
        # Backward-compatible keys
        "connected": tnc.connected,
        "connecting": tnc.connecting,
        "ip": tnc.ip,
        "port": tnc.port,
        "station_count": len(tnc.heard_stations),
        "has_config": tnc.last_config is not None,
        "status": tnc.latest_status,
        "weather": tnc.latest_weather,
        # Explicit State Machines for UX / DX / AX
        "state": tnc.state.value,
        "config_state": tnc.config_state.value,
        "reboot_seconds_remaining": tnc.reboot_seconds_remaining,
        "auto_reconnect_suspended": tnc.reconnect_suspended,
        # Link/RX health: proves whether bytes still arrive from the TNC
        "rx": tnc.rx_diagnostics(),
    }


@app.get("/api/state")
async def get_state_summary():
    """
    Concise, high-density state endpoint specifically tailored for autonomous agents (AX).
    Returns active state machines without heavy telemetry or station dumps.
    """
    now_dt = datetime.now(timezone.utc)
    active_cnt = 0
    rf_cnt = 0
    for s in tnc.heard_stations.values():
        f_state, _ = compute_station_freshness(s.get("last_heard"), now_dt)
        if f_state == StationFreshness.ACTIVE:
            active_cnt += 1
        if not s.get("is_server"):
            rf_cnt += 1

    return {
        "connection_state": tnc.state.value,
        "config_state": tnc.config_state.value,
        "reboot_seconds_remaining": tnc.reboot_seconds_remaining,
        "auto_reconnect_suspended": tnc.reconnect_suspended,
        "is_ready": tnc.state == ConnectionState.CONNECTED
        and tnc.config_state != ConfigSyncState.SAVING,
        "ip": tnc.ip,
        "port": tnc.port,
        "total_stations": len(tnc.heard_stations),
        "active_stations": active_cnt,
        "rf_stations": rf_cnt,
        "has_weather": tnc.latest_weather is not None,
        "rx_idle_sec": tnc.rx_diagnostics()["idle_sec"],
        "rx_packet_idle_sec": tnc.rx_diagnostics()["packet_idle_sec"],
    }


@app.get("/api/diagnostics")
async def get_diagnostics():
    """Link/RX diagnostics for remote troubleshooting.

    Answers the key question on a silent dashboard: is the TNC still sending
    bytes (rx.idle_sec small) or has the stream died (large/None) while the
    socket still reports connected?
    """
    return {
        "version": tnc._get_local_version(),
        "python": sys.version.split()[0],
        "now": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "state": tnc.state.value,
        "config_state": tnc.config_state.value,
        "connected": tnc.connected,
        "target": {"ip": tnc.ip, "port": tnc.port},
        "auto_reconnect": tnc.auto_reconnect,
        "config": {
            "rx_stall_sec": RX_STALL_SEC,
            "rx_heartbeat_sec": RX_HEARTBEAT_SEC,
            "rx_log_raw": RX_LOG_RAW,
            "log_level": LOG_LEVEL,
            "keepalive": {
                "idle": TCP_KEEPALIVE_IDLE,
                "intvl": TCP_KEEPALIVE_INTVL,
                "cnt": TCP_KEEPALIVE_CNT,
            },
        },
        "rx": tnc.rx_diagnostics(),
        "ws_clients": len(tnc.active_websockets),
        "stations": {
            "tracked": len(tnc.heard_stations),
            "persist_interval_sec": STATIONS_FLUSH_SEC,
            "persist_dirty": tnc._heard_dirty,
        },
    }


@app.get("/api/weather")
async def get_weather():
    return tnc.latest_weather or {}


@app.post("/api/connect", dependencies=[Depends(verify_api_token)])
async def connect_tnc(req: ConnectRequest):
    await tnc.connect(req.ip, req.port)
    return {
        "status": "connected",
        "state": tnc.state.value,
        "ip": req.ip,
        "port": req.port,
    }


@app.post("/api/disconnect", dependencies=[Depends(verify_api_token)])
async def disconnect_tnc():
    await tnc.disconnect(manual=True)
    return {
        "status": "disconnected",
        "state": tnc.state.value,
        "auto_reconnect_suspended": tnc.reconnect_suspended,
    }


@app.get("/api/config", dependencies=[Depends(verify_api_token)])
async def get_config():
    if tnc.state == ConnectionState.REBOOTING:
        raise HTTPException(
            status_code=409,
            detail=f"TNC is rebooting ({tnc.reboot_seconds_remaining or 0}s remaining). Please wait.",
        )
    if not tnc.connected:
        if tnc.last_config:
            cached = dict(tnc.last_config)
            cached["_cached"] = True
            return cached
        raise HTTPException(status_code=400, detail="Not connected to NET51TNC")
    config = await tnc.read_config()
    return config


@app.post("/api/config", dependencies=[Depends(verify_api_token)])
async def save_config(config: TNCConfigModel, force: bool = False):
    incoming = config.model_dump(exclude_unset=True)
    merged: Dict[str, Any] = {}
    if tnc.last_config:
        merged.update(tnc.last_config)
    merged.update(incoming)
    # Serialization prefers the numeric *_idx/*_code aliases parsed from the
    # device. When the operator submits the human-readable field, drop the
    # stale cached alias so the new selection is not silently ignored.
    for textual_field, coded_field in CONFIG_ALIAS_FIELDS:
        if textual_field in incoming:
            merged.pop(coded_field, None)
    return await tnc.write_config(merged, allow_uninitialized=force)


@app.get("/api/passcode/{callsign}")
async def get_passcode(callsign: str):
    """Calculates the standard APRS-IS passcode for the given callsign."""
    clean = callsign.strip().upper().split("-")[0]
    if not CALLSIGN_RE.match(clean):
        raise HTTPException(
            status_code=422, detail=f"Invalid amateur callsign: {callsign!r}"
        )
    return {"callsign": clean, "passcode": str(compute_aprs_passcode(clean))}


def _query_wifi_status_sync() -> Dict[str, Any]:
    mode = "disconnected"
    ssid = ""
    ip_addr = ""
    try:
        res = subprocess.run(
            ["nmcli", "-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "dev", "status"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        for line in res.stdout.splitlines():
            parts = line.split(":", 3)
            if len(parts) >= 4 and parts[0].startswith(("wlan", "wlp")):
                state, conn = parts[2], parts[3]
                if state == "connected":
                    if conn == "Web51TNC-AP":
                        mode = "ap"
                        ssid = "Web51TNC-Setup"
                    else:
                        mode = "client"
                        ssid = conn
                break
        ip_res = subprocess.run(
            ["ip", "-4", "-o", "addr", "show", "dev", "wlan0"],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        for line in ip_res.stdout.splitlines():
            tokens = line.split()
            for idx, tok in enumerate(tokens):
                if tok == "inet" and idx + 1 < len(tokens):
                    ip_addr = tokens[idx + 1].split("/")[0]
                    break
        if ip_addr == "10.42.0.1":
            mode = "ap"
            if not ssid:
                ssid = "Web51TNC-Setup"
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("Wi-Fi status check warning: %s", exc)

    cur_call = str((tnc.last_config or {}).get("callsign", "")).strip().upper()
    unconfigured_call = cur_call in ("", "NOCALL", "N0CALL", "BG5FCH", "CALL")
    return {
        "mode": mode,
        "ssid": ssid,
        "ip": ip_addr,
        "ap_ssid": "Web51TNC-Setup",
        "ap_ip": "10.42.0.1",
        "needs_setup": (mode == "ap") or unconfigured_call,
    }


def _scan_wifi_sync() -> List[Dict[str, Any]]:
    networks: Dict[str, Dict[str, Any]] = {}
    try:
        res = subprocess.run(
            [
                "sudo",
                "-n",
                "nmcli",
                "-t",
                "-e",
                "no",
                "-f",
                "ACTIVE,SSID,SIGNAL,SECURITY",
                "dev",
                "wifi",
                "list",
                "--rescan",
                "auto",
            ],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
        if res.returncode != 0:
            res = subprocess.run(
                [
                    "nmcli",
                    "-t",
                    "-e",
                    "no",
                    "-f",
                    "ACTIVE,SSID,SIGNAL,SECURITY",
                    "dev",
                    "wifi",
                    "list",
                ],
                capture_output=True,
                text=True,
                timeout=8.0,
                check=False,
            )
        for line in res.stdout.splitlines():
            parts = line.split(":", 3)
            if len(parts) < 4:
                continue
            active_str, net_ssid, sig_str, sec = (
                parts[0],
                parts[1].strip(),
                parts[2].strip(),
                parts[3].strip(),
            )
            if not net_ssid or net_ssid == "Web51TNC-Setup":
                continue
            try:
                sig = int(sig_str)
            except ValueError:
                sig = 0
            is_act = active_str == "yes"
            prev = networks.get(net_ssid)
            if prev is None or sig > prev["signal"] or is_act:
                networks[net_ssid] = {
                    "ssid": net_ssid,
                    "signal": sig,
                    "security": sec or "Open",
                    "active": is_act or (prev["active"] if prev else False),
                }
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Wi-Fi scan failed: %s", exc)
    return sorted(networks.values(), key=lambda x: (not x["active"], -x["signal"]))


def _connect_wifi_sync(ssid: str, password: str) -> Dict[str, Any]:
    clean_ssid = ssid.strip()
    if not clean_ssid:
        raise ValueError("SSID cannot be empty")
    # Stop Hotspot AP if active so wlan0 can associate as client
    if os.path.exists("/usr/local/sbin/web51tnc-ap-ctl"):
        subprocess.run(
            ["sudo", "-n", "/usr/local/sbin/web51tnc-ap-ctl", "stop"],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
    cmd = [
        "sudo",
        "-n",
        "nmcli",
        "--wait",
        "20",
        "dev",
        "wifi",
        "connect",
        clean_ssid,
        "ifname",
        "wlan0",
    ]
    if password:
        cmd.extend(["password", password])
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=25.0, check=False)
    if res.returncode != 0:
        # Fallback: create/update profile directly and bring it up
        subprocess.run(
            ["sudo", "-n", "nmcli", "connection", "delete", clean_ssid],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        add_cmd = [
            "sudo",
            "-n",
            "nmcli",
            "connection",
            "add",
            "type",
            "wifi",
            "ifname",
            "wlan0",
            "con-name",
            clean_ssid,
            "ssid",
            clean_ssid,
            "connection.autoconnect",
            "yes",
            "connection.autoconnect-priority",
            "150",
            "802-11-wireless.powersave",
            "2",
        ]
        if password:
            add_cmd.extend(["wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", password])
        subprocess.run(
            add_cmd, capture_output=True, text=True, timeout=8.0, check=False
        )
        up_res = subprocess.run(
            ["sudo", "-n", "nmcli", "--wait", "20", "connection", "up", clean_ssid],
            capture_output=True,
            text=True,
            timeout=25.0,
            check=False,
        )
        if up_res.returncode != 0:
            if os.path.exists("/usr/local/sbin/web51tnc-ap-ctl"):
                subprocess.run(
                    ["sudo", "-n", "/usr/local/sbin/web51tnc-ap-ctl", "start"],
                    capture_output=True,
                    text=True,
                    timeout=10.0,
                    check=False,
                )
            err_msg = (
                up_res.stderr or up_res.stdout or res.stderr or "Connection failed"
            ).strip()
            raise RuntimeError(f"Failed to connect to '{clean_ssid}': {err_msg}")
    else:
        subprocess.run(
            [
                "sudo",
                "-n",
                "nmcli",
                "connection",
                "modify",
                clean_ssid,
                "connection.autoconnect",
                "yes",
                "connection.autoconnect-priority",
                "150",
                "802-11-wireless.powersave",
                "2",
            ],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
    return _query_wifi_status_sync()


def _list_saved_wifi_sync() -> List[Dict[str, Any]]:
    """List saved NetworkManager Wi-Fi client profiles (never exposing PSKs)."""
    profiles: List[Dict[str, Any]] = []
    try:
        res = subprocess.run(
            [
                "nmcli",
                "-t",
                "-e",
                "no",
                "-f",
                "NAME,TYPE,AUTOCONNECT,AUTOCONNECT-PRIORITY,ACTIVE",
                "connection",
                "show",
            ],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        for line in res.stdout.splitlines():
            parts = line.split(":", 4)
            if len(parts) < 5:
                continue
            name, ctype, autoconn, prio_str, active_str = parts
            if ctype != "802-11-wireless" or name == "Web51TNC-AP":
                continue
            try:
                prio = int(prio_str)
            except ValueError:
                prio = 0
            ssid_val = name
            ssid_res = subprocess.run(
                ["nmcli", "-g", "802-11-wireless.ssid", "connection", "show", name],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            if ssid_res.returncode == 0 and ssid_res.stdout.strip():
                ssid_val = ssid_res.stdout.strip()
            profiles.append(
                {
                    "name": name,
                    "ssid": ssid_val,
                    "autoconnect": autoconn == "yes",
                    "priority": prio,
                    "active": active_str == "yes",
                }
            )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Failed to list saved Wi-Fi profiles: %s", exc)
    return sorted(profiles, key=lambda p: (not p["active"], -p["priority"], p["name"]))


def _save_wifi_profile_sync(
    ssid: str, password: str, priority: int = 150
) -> Dict[str, Any]:
    """Save or update a NetworkManager Wi-Fi profile without dropping current link."""
    clean_ssid = ssid.strip()
    if not clean_ssid:
        raise ValueError("SSID cannot be empty")
    if clean_ssid == "Web51TNC-AP":
        raise ValueError("Cannot overwrite internal hotspot profile")

    exists_res = subprocess.run(
        ["nmcli", "-t", "-f", "NAME", "connection", "show", clean_ssid],
        capture_output=True,
        text=True,
        timeout=5.0,
        check=False,
    )
    if exists_res.returncode == 0:
        mod_cmd = [
            "sudo",
            "-n",
            "nmcli",
            "connection",
            "modify",
            clean_ssid,
            "802-11-wireless.ssid",
            clean_ssid,
            "connection.autoconnect",
            "yes",
            "connection.autoconnect-priority",
            str(priority),
            "802-11-wireless.powersave",
            "2",
        ]
        if password:
            mod_cmd.extend(["wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", password])
        res = subprocess.run(
            mod_cmd, capture_output=True, text=True, timeout=8.0, check=False
        )
    else:
        add_cmd = [
            "sudo",
            "-n",
            "nmcli",
            "connection",
            "add",
            "type",
            "wifi",
            "ifname",
            "wlan0",
            "con-name",
            clean_ssid,
            "ssid",
            clean_ssid,
            "connection.autoconnect",
            "yes",
            "connection.autoconnect-priority",
            str(priority),
            "802-11-wireless.powersave",
            "2",
        ]
        if password:
            add_cmd.extend(["wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", password])
        res = subprocess.run(
            add_cmd, capture_output=True, text=True, timeout=8.0, check=False
        )

    if res.returncode != 0:
        err_msg = (res.stderr or res.stdout or "Failed to save Wi-Fi profile").strip()
        raise RuntimeError(err_msg)
    return {
        "saved": True,
        "ssid": clean_ssid,
        "priority": priority,
        "profiles": _list_saved_wifi_sync(),
    }


def _delete_wifi_profile_sync(name: str) -> Dict[str, Any]:
    clean_name = name.strip()
    if not clean_name:
        raise ValueError("Profile name cannot be empty")
    if clean_name == "Web51TNC-AP":
        raise ValueError("Cannot delete internal hotspot profile")
    res = subprocess.run(
        ["sudo", "-n", "nmcli", "connection", "delete", clean_name],
        capture_output=True,
        text=True,
        timeout=8.0,
        check=False,
    )
    if res.returncode != 0:
        err_msg = (res.stderr or res.stdout or "Failed to delete Wi-Fi profile").strip()
        raise RuntimeError(err_msg)
    return {"deleted": clean_name, "profiles": _list_saved_wifi_sync()}


def _test_all_saved_wifi_sync() -> Dict[str, Any]:
    """Scan nearby Wi-Fi and try saved profiles in priority order until one connects."""
    profiles = _list_saved_wifi_sync()
    if not profiles:
        raise ValueError("No saved Wi-Fi profiles to test")

    visible_nets = {n["ssid"] for n in _scan_wifi_sync()}
    if os.path.exists("/usr/local/sbin/web51tnc-ap-ctl"):
        subprocess.run(
            ["sudo", "-n", "/usr/local/sbin/web51tnc-ap-ctl", "stop"],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )

    ordered = sorted(profiles, key=lambda p: (-p["priority"], p["name"]))
    results: List[Dict[str, Any]] = []
    connected_ssid = ""

    for prof in ordered:
        pname = prof["name"]
        pssid = prof["ssid"]
        if visible_nets and pssid not in visible_nets:
            results.append(
                {
                    "name": pname,
                    "ssid": pssid,
                    "priority": prof["priority"],
                    "status": "not_in_range",
                }
            )
            continue

        up_res = subprocess.run(
            ["sudo", "-n", "nmcli", "--wait", "15", "connection", "up", pname],
            capture_output=True,
            text=True,
            timeout=20.0,
            check=False,
        )
        if up_res.returncode == 0:
            connected_ssid = pssid
            results.append(
                {
                    "name": pname,
                    "ssid": pssid,
                    "priority": prof["priority"],
                    "status": "connected",
                }
            )
            break
        err = (up_res.stderr or up_res.stdout or "failed").strip()
        results.append(
            {
                "name": pname,
                "ssid": pssid,
                "priority": prof["priority"],
                "status": "failed",
                "error": err,
            }
        )

    if not connected_ssid and os.path.exists("/usr/local/sbin/web51tnc-ap-ctl"):
        subprocess.run(
            ["sudo", "-n", "/usr/local/sbin/web51tnc-ap-ctl", "start"],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )

    return {
        "connected": bool(connected_ssid),
        "connected_ssid": connected_ssid,
        "results": results,
        "wifi": _query_wifi_status_sync(),
        "profiles": _list_saved_wifi_sync(),
    }


@app.get("/api/wifi/status")
async def get_wifi_status():
    return await asyncio.to_thread(_query_wifi_status_sync)


@app.get("/api/bt/status")
async def get_bt_status():
    def _bt_info() -> Dict[str, Any]:
        try:
            btmgmt_path = shutil.which("btmgmt") or (
                "/usr/bin/btmgmt" if os.path.exists("/usr/bin/btmgmt") else ""
            )
            last_label = ""
            if os.path.isfile("/run/web51tnc-bt-beacon.last"):
                with open("/run/web51tnc-bt-beacon.last", "r", encoding="utf-8") as f:
                    last_label = f.read().strip()

            def _run_short(cmd: List[str], t: float = 5.0) -> str:
                try:
                    r = subprocess.run(
                        cmd,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=t,
                        check=False,
                    )
                    return (r.stdout or r.stderr or "").strip()
                except (OSError, subprocess.SubprocessError) as exc:
                    return f"ERR: {exc}"

            sys_bt = (
                os.listdir("/sys/class/bluetooth")
                if os.path.isdir("/sys/class/bluetooth")
                else []
            )
            bt_svc = _run_short(["systemctl", "is-active", "bluetooth"])
            tmr_svc = _run_short(["systemctl", "is-active", "web51tnc-bt-beacon.timer"])
            hci_out = (
                _run_short(["sudo", "-n", btmgmt_path, "info"])
                if btmgmt_path
                else "missing"
            )
            return {
                "btmgmt_installed": bool(btmgmt_path),
                "btmgmt_path": btmgmt_path,
                "sys_class_bluetooth": sys_bt,
                "bluetooth_service": bt_svc,
                "beacon_timer": tmr_svc,
                "last_label": last_label,
                "btmgmt_info": hci_out[:600],
            }
        except (OSError, subprocess.SubprocessError) as exc:
            return {"error": str(exc)}

    return await asyncio.to_thread(_bt_info)


@app.get("/api/wifi/saved")
async def list_saved_wifi():
    profiles = await asyncio.to_thread(_list_saved_wifi_sync)
    return {"profiles": profiles}


@app.post("/api/wifi/save", dependencies=[Depends(verify_api_token)])
async def save_wifi_profile(req: WifiConnectRequest):
    try:
        return await asyncio.to_thread(
            _save_wifi_profile_sync, req.ssid, req.password, req.priority
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/wifi/delete", dependencies=[Depends(verify_api_token)])
async def delete_wifi_profile(req: WifiDeleteRequest):
    try:
        return await asyncio.to_thread(_delete_wifi_profile_sync, req.name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/wifi/test-all", dependencies=[Depends(verify_api_token)])
async def test_all_saved_wifi():
    try:
        return await asyncio.to_thread(_test_all_saved_wifi_sync)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/wifi/scan", dependencies=[Depends(verify_api_token)])
async def scan_wifi_networks():
    nets = await asyncio.to_thread(_scan_wifi_sync)
    return {"networks": nets}


@app.post("/api/wifi/connect", dependencies=[Depends(verify_api_token)])
async def connect_wifi_network(req: WifiConnectRequest):
    try:
        status = await asyncio.to_thread(_connect_wifi_sync, req.ssid, req.password)
        return {"status": "connected", "wifi": status}
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/wifi/ap", dependencies=[Depends(verify_api_token)])
async def control_wifi_ap(req: WifiApRequest):
    def _run_ap():
        if os.path.exists("/usr/local/sbin/web51tnc-ap-ctl"):
            subprocess.run(
                ["sudo", "-n", "/usr/local/sbin/web51tnc-ap-ctl", req.action],
                capture_output=True,
                text=True,
                timeout=15.0,
                check=False,
            )
        return _query_wifi_status_sync()

    status = await asyncio.to_thread(_run_ap)
    return {"status": req.action, "wifi": status}


@app.get("/api/eeprom/raw", dependencies=[Depends(verify_api_token)])
async def download_raw_eeprom():
    """Downloads the current raw 512-byte EEPROM binary image for backup/restore."""
    if tnc.raw_template is None or len(tnc.raw_template) < 512:
        raise HTTPException(
            status_code=404,
            detail="No EEPROM image cached yet. Read from TNC (#HELLO) first.",
        )
    call = (tnc.last_config or {}).get("callsign", "NET51TNC")
    return Response(
        content=bytes(tnc.raw_template[:512]),
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f'attachment; filename="{call}_eeprom_512b.bin"'
        },
    )


@app.get("/api/eeprom/initial", dependencies=[Depends(verify_api_token)])
async def get_initial_eeprom(raw: bool = False):
    """
    Returns the safekept first EEPROM download from the device (write-once golden backup).
    Pass ?raw=true to download the raw 512-byte binary, or omit for parsed JSON.
    """
    initial_bytes = tnc.get_initial_eeprom_bytes()
    if initial_bytes is None:
        raise HTTPException(
            status_code=404, detail="No initial EEPROM backup has been recorded yet."
        )
    parsed = parse_eeprom(initial_bytes)
    if raw:
        call = parsed.get("callsign", "NET51TNC")
        return Response(
            content=initial_bytes,
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": f'attachment; filename="{call}_eeprom_initial_512b.bin"'
            },
        )
    return parsed


@app.post("/api/command/{cmd_name}", dependencies=[Depends(verify_api_token)])
async def run_command(cmd_name: str):
    cmd_map = {
        "reset": CMD_RESET,
        "install": CMD_INSTALL,
        "gate_rf_test": CMD_GATE_RF_TEST,
        "gate_is_test": CMD_GATE_IS_TEST,
        "wx_rf_test": CMD_WX_RF_TEST,
        "wx_is_test": CMD_WX_IS_TEST,
        "hello": CMD_READ,
    }
    if cmd_name not in cmd_map:
        raise HTTPException(status_code=404, detail=f"Unknown command: {cmd_name}")

    if cmd_name == "hello":
        cfg = await tnc.read_config()
        return {
            "status": "sent",
            "command": cmd_name,
            "state": tnc.state.value,
            "config": cfg,
        }

    await tnc.send_command(cmd_map[cmd_name])
    return {"status": "sent", "command": cmd_name, "state": tnc.state.value}


@app.get("/api/stations")
async def get_stations(freshness: Optional[str] = None, rf_only: bool = False):
    now_dt = datetime.now(timezone.utc)
    if tnc._prune_expired_stations(now_dt) and not tnc._save_heard_stations():
        tnc._heard_dirty = True
    gw_coords = tnc._get_gateway_coords()
    result = []
    for s in tnc.heard_stations.values():
        f_state, age_sec = compute_station_freshness(s.get("last_heard"), now_dt)
        s["freshness"] = f_state.value
        s["age_sec"] = round(age_sec, 1)
        tnc._enrich_station_distance(s, gw_coords)

        if rf_only and s.get("is_server"):
            continue
        if freshness and s["freshness"] != freshness:
            continue
        result.append(s)
    return result


@app.delete("/api/stations", dependencies=[Depends(verify_api_token)])
async def clear_stations():
    tnc.heard_stations.clear()
    if not tnc._save_heard_stations():
        tnc._heard_dirty = True
    await tnc.broadcast({"type": "stations_cleared"})
    return {"status": "cleared"}


@app.get("/api/stations/longest")
async def get_longest_stations(rf_only: bool = False):
    return tnc.get_longest_stations(rf_only=rf_only)


@app.delete("/api/stations/longest", dependencies=[Depends(verify_api_token)])
async def clear_longest_stations():
    tnc.longest_stations.clear()
    if not tnc._save_longest_stations():
        tnc._longest_dirty = True
    await tnc.broadcast({"type": "longest_stations_cleared"})
    return {"status": "cleared"}


@app.get("/api/system/update")
async def get_system_update(refresh: bool = False):
    return await tnc.check_for_updates(force_fetch=refresh)


@app.post("/api/system/update", dependencies=[Depends(verify_api_token)])
async def post_system_update():
    return await tnc.apply_git_update()


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    tnc.active_websockets.append(websocket)
    try:
        now_dt = datetime.now(timezone.utc)
        if tnc._prune_expired_stations(now_dt) and not tnc._save_heard_stations():
            tnc._heard_dirty = True
        gw_coords = tnc._get_gateway_coords()
        stations = []
        for s in tnc.heard_stations.values():
            f_state, age_sec = compute_station_freshness(s.get("last_heard"), now_dt)
            s["freshness"] = f_state.value
            s["age_sec"] = round(age_sec, 1)
            tnc._enrich_station_distance(s, gw_coords)
            stations.append(s)

        await websocket.send_json(
            {
                "type": "init",
                "state": tnc.state.value,
                "connected": tnc.connected,
                "connecting": tnc.connecting,
                "config_state": tnc.config_state.value,
                "reboot_seconds": tnc.reboot_seconds_remaining,
                "ip": tnc.ip,
                "port": tnc.port,
                "stations": stations,
                "longest_stations": tnc.get_longest_stations(),
                "config": tnc.last_config,
                "status": tnc.latest_status,
                "weather": tnc.latest_weather,
                "update": tnc.update_info,
            }
        )
        while True:
            await websocket.receive_text()
    except (WebSocketDisconnect, RuntimeError, OSError):
        pass
    finally:
        if websocket in tnc.active_websockets:
            tnc.active_websockets.remove(websocket)


# Mount static files if present
static_dir = os.path.join(os.path.dirname(__file__), "static")
if os.path.isdir(static_dir):
    app.mount("/static", StaticFiles(directory=static_dir), name="static")


@app.get("/")
async def root():
    index_file = os.path.join(static_dir, "index.html")
    if os.path.exists(index_file):
        return FileResponse(
            index_file, headers={"Cache-Control": "no-cache, no-store, must-revalidate"}
        )
    return HTMLResponse("<h1>Web51TNC UI is building...</h1>")


def main():
    import argparse
    import uvicorn

    parser = argparse.ArgumentParser(
        description="Web51TNC APRS Controller & Web Server"
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("HOST", "0.0.0.0"),
        help="Web bind host (default: 0.0.0.0)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("PORT", "8000")),
        help="Web bind port (default: 8000)",
    )
    parser.add_argument(
        "--tnc-ip",
        default=os.environ.get("TNC_IP", DEFAULT_IP),
        help="NET-51TNC IP address (default: 192.168.1.120)",
    )
    parser.add_argument(
        "--tnc-port",
        type=int,
        default=int(os.environ.get("TNC_PORT", str(DEFAULT_PORT))),
        help="NET-51TNC port (default: 60000)",
    )
    parser.add_argument(
        "--no-auto-connect",
        action="store_true",
        help="Disable background auto-reconnect",
    )
    parser.add_argument(
        "--reload",
        action="store_true",
        help="Enable uvicorn hot-reload (development only)",
    )

    args = parser.parse_args()

    # Export CLI args to environment so uvicorn reload workers inherit them
    os.environ["TNC_IP"] = args.tnc_ip
    os.environ["TNC_PORT"] = str(args.tnc_port)
    if args.no_auto_connect:
        os.environ["AUTO_CONNECT"] = "0"
        tnc.auto_reconnect = False

    tnc.ip = args.tnc_ip
    tnc.port = args.tnc_port

    logger.info("Starting Web51TNC on http://%s:%d", args.host, args.port)
    logger.info(
        "Target NET-51TNC: %s:%d (auto-reconnect: %s)",
        tnc.ip,
        tnc.port,
        tnc.auto_reconnect,
    )

    if args.reload:
        uvicorn.run("server:app", host=args.host, port=args.port, reload=True)
    else:
        uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
