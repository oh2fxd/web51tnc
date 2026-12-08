"""RX pipeline robustness tests.

These cover the failure mode reported from the field: a live TCP socket that
stops delivering packets with no visible error. The listener must survive
malformed frames, count what it receives, and mark the link down (so the
auto-reconnect supervisor recovers it) instead of dying silently.
"""

import asyncio
from contextlib import suppress
import socket
import time
import unittest
from unittest import mock

from fastapi.testclient import TestClient

import server
from net51tnc_protocol import ConnectionState, ConfigSyncState
from server import TNCManager, app


RF_LINE = b"RF ->TNC : OH2ABC-9>APRS,WIDE1-1:!6010.50N/02456.20E-Test\r\n"


class TestRxPipeline(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tnc = TNCManager()
        self.tnc.auto_reconnect = False
        self.tnc.state = ConnectionState.CONNECTED
        self.tnc.config_state = ConfigSyncState.UNKNOWN
        self.sock = None

    async def asyncTearDown(self):
        if self.tnc.listen_task:
            self.tnc.listen_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self.tnc.listen_task
        if self.sock is not None:
            with suppress(OSError):
                self.sock.close()
        await self.tnc._close_writer()

    async def _start_listener(self):
        rsock, self.sock = socket.socketpair()
        reader, writer = await asyncio.open_connection(sock=rsock)
        self.tnc.reader = reader
        self.tnc.writer = writer
        self.tnc.connected = True
        self.tnc.link_started_monotonic = time.monotonic()
        self.tnc.listen_task = asyncio.create_task(self.tnc._listen_loop())
        return self.sock

    async def test_fragmented_line_is_reassembled(self):
        sock = await self._start_listener()
        sock.sendall(b"RF ->TNC : OH2ABC-9>APRS,WIDE1-1:!6010.50N")
        await asyncio.sleep(0.05)
        sock.sendall(b"/02456.20E-Test\r\n")
        await asyncio.sleep(0.1)

        self.assertEqual(self.tnc.rx_packets, 1)
        self.assertEqual(self.tnc.rx_rf_packets, 1)
        self.assertEqual(self.tnc.rx_lines, 1)
        self.assertGreater(self.tnc.rx_bytes, 0)
        self.assertIsNotNone(self.tnc.last_packet_iso)

    async def test_handler_error_does_not_kill_listener(self):
        sock = await self._start_listener()
        original = server.parse_aprs_packet

        def flaky(line):
            if "BOOM" in line:
                raise RuntimeError("synthetic parser failure")
            return original(line)

        with mock.patch.object(server, "parse_aprs_packet", flaky):
            sock.sendall(b"OH2BAD>APRS:BOOM\r\n")
            await asyncio.sleep(0.1)
            sock.sendall(RF_LINE)
            await asyncio.sleep(0.1)

        self.assertEqual(self.tnc.rx_handler_errors, 1)
        self.assertEqual(self.tnc.rx_packets, 1)  # good packet still processed
        self.assertTrue(self.tnc.connected)
        self.assertFalse(self.tnc.listen_task.done())

    async def test_remote_close_marks_link_down(self):
        sock = await self._start_listener()
        sock.sendall(RF_LINE)
        await asyncio.sleep(0.1)
        sock.close()
        self.sock = None
        await asyncio.sleep(0.1)

        self.assertEqual(self.tnc.state, ConnectionState.DISCONNECTED)
        self.assertEqual(self.tnc.last_link_error, "remote_closed")
        self.assertTrue(self.tnc.listen_task.done())

    async def test_watchdog_forces_reconnect_on_silence(self):
        await self._start_listener()
        # Simulate: connected, but not a single byte since the link came up.
        self.tnc.last_rx_monotonic = None
        self.tnc.link_started_monotonic = time.monotonic() - 120.0

        with mock.patch.object(server, "RX_STALL_SEC", 60):
            await self.tnc._rx_health_tick(time.monotonic())

        await asyncio.sleep(0.05)  # let the cancelled listener finish its cleanup
        self.assertEqual(self.tnc.reconnect_count, 1)
        self.assertEqual(self.tnc.state, ConnectionState.DISCONNECTED)
        self.assertIn("no RX data", self.tnc.last_link_error or "")

    async def test_watchdog_tolerates_quiet_channel(self):
        await self._start_listener()
        self.tnc.last_rx_monotonic = time.monotonic() - 30.0

        with mock.patch.object(server, "RX_STALL_SEC", 600):
            await self.tnc._rx_health_tick(time.monotonic())

        self.assertEqual(self.tnc.reconnect_count, 0)
        self.assertEqual(self.tnc.state, ConnectionState.CONNECTED)

    async def test_supervisor_heals_dead_listener_task(self):
        await self._start_listener()
        # Simulate the listener task vanishing without updating any state.
        assert self.tnc.listen_task is not None
        self.tnc.listen_task.cancel()
        with suppress(asyncio.CancelledError):
            await self.tnc.listen_task
        self.tnc.state = ConnectionState.CONNECTED

        await self.tnc._auto_reconnect_tick()

        self.assertEqual(self.tnc.reconnect_count, 1)
        self.assertEqual(self.tnc.state, ConnectionState.DISCONNECTED)
        self.assertEqual(self.tnc.last_link_error, "listener_task_gone")

    async def test_broadcast_queue_drops_instead_of_blocking(self):
        self.tnc.active_websockets = [object()]
        self.tnc._broadcast_queue = asyncio.Queue(maxsize=2)

        await self.tnc.broadcast({"type": "a"})
        await self.tnc.broadcast({"type": "b"})
        await self.tnc.broadcast({"type": "c"})

        self.assertEqual(self.tnc._broadcast_queue.qsize(), 2)
        self.assertEqual(self.tnc._broadcast_dropped, 1)

    async def test_record_station_defers_persistence(self):
        with mock.patch.object(self.tnc, "_save_heard_stations") as save:
            self.tnc._record_station("OH2ABC-9", {"callsign": "OH2ABC-9"})
        save.assert_not_called()
        self.assertTrue(self.tnc._heard_dirty)
        self.assertIn("OH2ABC-9", self.tnc.heard_stations)

    async def test_longest_station_persistence_is_deferred(self):
        with mock.patch.object(self.tnc, "_save_longest_stations") as save:
            kept = self.tnc._record_longest_station(
                "OH2ABC-9",
                {
                    "source": "OH2ABC-9",
                    "is_server": False,
                    "lat": 61.0,
                    "lon": 24.0,
                },
                {"callsign": "OH2ABC-9"},
                50.0,
                180,
                "2026-12-08T00:00:00+00:00",
            )
        save.assert_not_called()
        self.assertTrue(kept)
        self.assertTrue(self.tnc._longest_dirty)

    async def test_manual_disconnect_suspends_auto_reconnect(self):
        self.tnc.auto_reconnect = True
        self.tnc.state = ConnectionState.DISCONNECTED

        await self.tnc.disconnect(manual=True)
        self.assertTrue(self.tnc.reconnect_suspended)

        unreachable = mock.AsyncMock(return_value=True)
        with mock.patch.object(self.tnc, "try_connect", new=unreachable):
            await self.tnc._auto_reconnect_tick()
        unreachable.assert_not_awaited()

        with mock.patch.object(
            self.tnc, "try_connect", new=mock.AsyncMock(return_value=True)
        ):
            await self.tnc.connect("127.0.0.1", 60000)
        self.assertFalse(self.tnc.reconnect_suspended)

    async def test_manual_disconnect_cancels_in_flight_connection(self):
        started = asyncio.Event()
        release = asyncio.Event()
        writer = mock.Mock()
        writer.get_extra_info.return_value = None
        writer.wait_closed = mock.AsyncMock()

        async def delayed_open(*args, **kwargs):
            started.set()
            await release.wait()
            return mock.Mock(), writer

        with (
            mock.patch.object(
                server.asyncio, "open_connection", side_effect=delayed_open
            ),
            mock.patch.object(self.tnc, "_listen_loop", new=mock.AsyncMock()),
        ):
            attempt = asyncio.create_task(self.tnc.try_connect("127.0.0.1", 60000))
            await asyncio.wait_for(started.wait(), timeout=1.0)
            await self.tnc.disconnect(manual=True)
            release.set()
            self.assertFalse(await asyncio.wait_for(attempt, timeout=1.0))

        self.assertEqual(self.tnc.state, ConnectionState.DISCONNECTED)
        self.assertTrue(self.tnc.reconnect_suspended)
        self.assertIsNone(self.tnc.writer)
        writer.close.assert_called_once()

    async def test_failed_persistence_keeps_dirty_flag_for_retry(self):
        self.tnc._heard_dirty = True
        self.tnc._longest_dirty = True
        iterations = 0

        async def sleep_until_third_iteration(_seconds):
            nonlocal iterations
            iterations += 1
            if iterations > 2:
                raise asyncio.CancelledError

        with (
            mock.patch.object(
                server.asyncio, "sleep", side_effect=sleep_until_third_iteration
            ),
            mock.patch.object(
                self.tnc, "_save_heard_stations", side_effect=[False, True]
            ) as save_heard,
            mock.patch.object(
                self.tnc, "_save_longest_stations", side_effect=[False, True]
            ) as save_longest,
        ):
            with self.assertRaises(asyncio.CancelledError):
                await self.tnc._heard_flush_loop()

        self.assertEqual(save_heard.call_count, 2)
        self.assertEqual(save_longest.call_count, 2)
        self.assertFalse(self.tnc._heard_dirty)
        self.assertFalse(self.tnc._longest_dirty)


class TestDiagnosticsEndpoint(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def test_diagnostics_reports_rx_health(self):
        res = self.client.get("/api/diagnostics")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertIn("rx", data)
        for key in (
            "bytes",
            "lines",
            "packets",
            "idle_sec",
            "listen_task_alive",
            "recent_events",
        ):
            self.assertIn(key, data["rx"])
        self.assertIn("keepalive", data["config"])
        self.assertIn("rx_stall_sec", data["config"])

    def test_status_includes_rx_block(self):
        res = self.client.get("/api/status")
        self.assertEqual(res.status_code, 200)
        self.assertIn("rx", res.json())
