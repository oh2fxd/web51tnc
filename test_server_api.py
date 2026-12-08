"""
Integration tests for Web51TNC FastAPI endpoints and Explicit State Machines.
"""

import json
import os
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from fastapi.testclient import TestClient
from server import app, tnc
from net51tnc_protocol import (
    ConnectionState,
    ConfigSyncState,
    build_eeprom,
    parse_eeprom,
)


class TestServerStateMachines(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        tnc.heard_stations.clear()
        tnc.longest_stations.clear()
        tnc.state = ConnectionState.DISCONNECTED
        tnc.connected = False
        tnc.connecting = False
        tnc.config_state = ConfigSyncState.UNKNOWN
        tnc.reboot_seconds_remaining = None
        tnc.reconnect_suspended = False
        tnc.raw_template = None
        tnc.last_config = None

    def test_status_endpoint_state_fields(self):
        res = self.client.get("/api/status")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertIn("state", data)
        self.assertIn("config_state", data)
        self.assertIn("reboot_seconds_remaining", data)
        self.assertIn("connected", data)
        self.assertIn("connecting", data)
        self.assertEqual(data["state"], "disconnected")
        self.assertEqual(data["config_state"], "unknown")
        self.assertIsNone(data["reboot_seconds_remaining"])

    def test_agent_state_endpoint(self):
        res = self.client.get("/api/state")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["connection_state"], "disconnected")
        self.assertEqual(data["config_state"], "unknown")
        self.assertFalse(data["is_ready"])
        self.assertEqual(data["total_stations"], 0)
        self.assertEqual(data["active_stations"], 0)

    def test_stations_endpoint_freshness_filtering(self):
        now = datetime.now(timezone.utc)
        tnc.heard_stations["N0CALL-9"] = {
            "callsign": "N0CALL-9",
            "last_heard": (now - timedelta(minutes=3)).isoformat(),
            "packet_count": 5,
            "is_server": False,
        }
        tnc.heard_stations["N0CALL-7"] = {
            "callsign": "N0CALL-7",
            "last_heard": (now - timedelta(minutes=25)).isoformat(),
            "packet_count": 2,
            "is_server": False,
        }
        tnc.heard_stations["N0CALL-10"] = {
            "callsign": "N0CALL-10",
            "last_heard": (now - timedelta(minutes=90)).isoformat(),
            "packet_count": 10,
            "is_server": True,
        }

        res_all = self.client.get("/api/stations")
        self.assertEqual(res_all.status_code, 200)
        self.assertEqual(len(res_all.json()), 3)

        res_active = self.client.get("/api/stations?freshness=active")
        self.assertEqual(res_active.status_code, 200)
        data_active = res_active.json()
        self.assertEqual(len(data_active), 1)
        self.assertEqual(data_active[0]["callsign"], "N0CALL-9")
        self.assertEqual(data_active[0]["freshness"], "active")

        res_rf = self.client.get("/api/stations?rf_only=true")
        self.assertEqual(res_rf.status_code, 200)
        data_rf = res_rf.json()
        self.assertEqual(len(data_rf), 2)
        callsigns = [s["callsign"] for s in data_rf]
        self.assertIn("N0CALL-9", callsigns)
        self.assertIn("N0CALL-7", callsigns)
        self.assertNotIn("N0CALL-10", callsigns)

    def test_reboot_state_guards_against_conflicting_calls(self):
        tnc.state = ConnectionState.REBOOTING
        tnc.reboot_seconds_remaining = 5

        res_cfg = self.client.get("/api/config")
        self.assertEqual(res_cfg.status_code, 409)
        self.assertIn("rebooting", res_cfg.json()["detail"])

        res_cmd = self.client.post("/api/command/gate_rf_test")
        self.assertEqual(res_cmd.status_code, 409)
        self.assertIn("rebooting", res_cmd.json()["detail"])

    def test_write_config_refused_without_template(self):
        tnc.state = ConnectionState.CONNECTED
        tnc.connected = True
        tnc.writer = object()  # Dummy non-None writer
        tnc.raw_template = None

        res = self.client.post("/api/config", json={"callsign": "N0CALL", "ssid": 10})
        self.assertEqual(res.status_code, 409)
        self.assertIn("EEPROM template", res.json()["detail"])

    def test_write_config_validation_rejects_bad_input(self):
        res = self.client.post(
            "/api/config", json={"callsign": "INVALID_CALLSIGN_TOO_LONG", "ssid": 99}
        )
        self.assertEqual(res.status_code, 422)

    def test_save_config_text_alias_overrides_cached_code(self):
        from unittest.mock import AsyncMock, patch

        tnc.last_config = {
            "callsign": "N0CALL",
            "ssid": 10,
            "gateway_path": "- - -",
            "gateway_path_idx": 0,
            "weather_path": "- - -",
            "weather_path_idx": 0,
            "gps_path": "- - -",
            "gps_path_idx": 0,
            "lcd_type": "Close",
            "lcd_type_code": 0,
        }
        mock_write = AsyncMock(return_value={"status": "success"})

        with patch.object(tnc, "write_config", mock_write):
            res = self.client.post(
                "/api/config",
                json={
                    "callsign": "N0CALL",
                    "ssid": 10,
                    "gateway_path": "WIDE1-1,WIDE2-1",
                    "weather_path": "WIDE1-1",
                    "gps_path": "WIDE1-1",
                    "lcd_type": "Color 320x240",
                },
            )

        self.assertEqual(res.status_code, 200)
        merged = mock_write.await_args.args[0]
        self.assertEqual(merged["gateway_path"], "WIDE1-1,WIDE2-1")
        self.assertEqual(merged["weather_path"], "WIDE1-1")
        self.assertEqual(merged["gps_path"], "WIDE1-1")
        self.assertEqual(merged["lcd_type"], "Color 320x240")
        for coded_field in (
            "gateway_path_idx",
            "weather_path_idx",
            "gps_path_idx",
            "lcd_type_code",
        ):
            self.assertNotIn(coded_field, merged)

    def test_passcode_and_raw_eeprom_endpoints(self):
        res_pass = self.client.get("/api/passcode/N0CALL-10")
        self.assertEqual(res_pass.status_code, 200)
        self.assertEqual(res_pass.json(), {"callsign": "N0CALL", "passcode": "13023"})

        res_no_eeprom = self.client.get("/api/eeprom/raw")
        self.assertEqual(res_no_eeprom.status_code, 404)

        tnc.raw_template = b"\x55" * 512
        res_eeprom = self.client.get("/api/eeprom/raw")
        self.assertEqual(res_eeprom.status_code, 200)
        self.assertEqual(len(res_eeprom.content), 512)
        self.assertEqual(res_eeprom.content, b"\x55" * 512)

    def test_first_eeprom_download_safekept_write_once(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tnc.backup_dir = tmpdir

            # 1. First download from device: callsign FIRST1
            first_bytes = build_eeprom({"callsign": "FIRST1", "ssid": 10})
            tnc._safekeep_eeprom(first_bytes, parse_eeprom(first_bytes))

            # 2. Second download/write: callsign SECOND
            second_bytes = build_eeprom({"callsign": "SECOND", "ssid": 5})
            tnc._safekeep_eeprom(second_bytes, parse_eeprom(second_bytes))

            # Verify eeprom_initial.bin was NEVER overwritten and still holds FIRST1
            res_init_json = self.client.get("/api/eeprom/initial")
            self.assertEqual(res_init_json.status_code, 200)
            self.assertEqual(res_init_json.json()["callsign"], "FIRST1")
            self.assertEqual(res_init_json.json()["ssid"], 10)

            res_init_raw = self.client.get("/api/eeprom/initial?raw=true")
            self.assertEqual(res_init_raw.status_code, 200)
            self.assertEqual(res_init_raw.content, first_bytes)

            # Verify eeprom_latest.bin has the newest state (SECOND)
            with open(os.path.join(tmpdir, "eeprom_latest.bin"), "rb") as f:
                latest_on_disk = f.read()
            self.assertEqual(parse_eeprom(latest_on_disk)["callsign"], "SECOND")

    def test_eeprom_backup_repairs_missing_or_stale_json_sidecars(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            original_backup_dir = tnc.backup_dir
            tnc.backup_dir = tmpdir
            try:
                first_bytes = build_eeprom({"callsign": "FIRST1", "ssid": 10})
                second_bytes = build_eeprom({"callsign": "SECOND", "ssid": 5})
                initial_json = os.path.join(tmpdir, "eeprom_initial.json")
                latest_json = os.path.join(tmpdir, "eeprom_latest.json")

                tnc._safekeep_eeprom(first_bytes, parse_eeprom(first_bytes))
                # Simulate a crash after each binary was stored but before its
                # JSON sidecar was written.
                os.remove(initial_json)
                os.remove(latest_json)

                tnc._safekeep_eeprom(second_bytes, parse_eeprom(second_bytes))
                with open(initial_json, "r", encoding="utf-8") as f:
                    self.assertEqual(json.load(f)["callsign"], "FIRST1")
                with open(latest_json, "r", encoding="utf-8") as f:
                    self.assertEqual(json.load(f)["callsign"], "SECOND")

                # A stale sidecar must be rewritten even though the binary is
                # already identical to the current payload.
                with open(latest_json, "w", encoding="utf-8") as f:
                    json.dump({"callsign": "STALE"}, f)
                tnc._safekeep_eeprom(second_bytes, parse_eeprom(second_bytes))
                with open(latest_json, "r", encoding="utf-8") as f:
                    self.assertEqual(json.load(f)["callsign"], "SECOND")
            finally:
                tnc.backup_dir = original_backup_dir

    def test_status_text_parser_ignores_arbitrary_v(self):
        tnc.latest_status = {
            "voltage": None,
            "server_ip": None,
            "server_port": None,
            "server_status": None,
        }
        updated = tnc._parse_status_text("Random comment with Version 2")
        self.assertFalse(updated)
        self.assertIsNone(tnc.latest_status["voltage"])

        updated_ok = tnc._parse_status_text("13.8V\r\n218.104.177.211\r\n14580\r\n5")
        self.assertTrue(updated_ok)
        self.assertEqual(tnc.latest_status["voltage"], "13.8V")
        self.assertEqual(tnc.latest_status["server_ip"], "218.104.177.211")
        self.assertEqual(tnc.latest_status["server_status"], "Connected / Login OK")

    def test_websocket_init_message(self):
        with self.client.websocket_connect("/ws") as websocket:
            data = websocket.receive_json()
            self.assertEqual(data["type"], "init")
            self.assertIn("state", data)
            self.assertIn("config_state", data)
            self.assertIn("stations", data)
            self.assertIn("longest_stations", data)

    def test_station_distance_and_longest_stations_hall_of_fame(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_backup_dir = tnc.backup_dir
            tnc.backup_dir = tmpdir
            try:
                tnc.last_config = {
                    "callsign": "OH2FXD",
                    "gateway_lat": "6010.20N",
                    "gateway_lon": "02456.30E",
                }
                now = datetime.now(timezone.utc).isoformat()
                tnc.heard_stations["OH3TEST-9"] = {
                    "callsign": "OH3TEST-9",
                    "last_heard": now,
                    "packet_count": 1,
                    "is_server": False,
                    "lat": 61.4978,
                    "lon": 23.7610,
                }
                res_stations = self.client.get("/api/stations")
                self.assertEqual(res_stations.status_code, 200)
                st_list = res_stations.json()
                self.assertEqual(len(st_list), 1)
                self.assertIn("distance_km", st_list[0])
                self.assertGreater(st_list[0]["distance_km"], 155.0)
                self.assertIn("bearing_deg", st_list[0])

                # Record RF and IS entries in Hall of Fame
                pkt_rf = {
                    "source": "OH3TEST-9",
                    "is_server": False,
                    "lat": 61.4978,
                    "lon": 23.7610,
                    "path": "WIDE1-1",
                    "comment": "Tampere mobile",
                }
                self.assertTrue(
                    tnc._record_longest_station(
                        "OH3TEST-9",
                        pkt_rf,
                        tnc.heard_stations["OH3TEST-9"],
                        160.5,
                        336,
                        now,
                    )
                )
                # Shorter distance for same RF station should not overwrite
                self.assertFalse(
                    tnc._record_longest_station(
                        "OH3TEST-9",
                        pkt_rf,
                        tnc.heard_stations["OH3TEST-9"],
                        50.0,
                        336,
                        now,
                    )
                )

                res_hof = self.client.get("/api/stations/longest?rf_only=true")
                self.assertEqual(res_hof.status_code, 200)
                hof = res_hof.json()
                self.assertEqual(len(hof), 1)
                self.assertEqual(hof[0]["callsign"], "OH3TEST-9")
                self.assertEqual(hof[0]["max_distance_km"], 160.5)

                res_del = self.client.delete("/api/stations/longest")
                self.assertEqual(res_del.status_code, 200)
                self.assertEqual(self.client.get("/api/stations/longest").json(), [])
            finally:
                tnc.backup_dir = orig_backup_dir

    def test_system_update_check_endpoint(self):
        from unittest.mock import patch

        def fake_git(args, timeout=15.0):
            if args[:2] == ["rev-parse", "--short"] and args[2] == "HEAD":
                return (0, "abc1234", "")
            if args[:2] == ["fetch", "origin"]:
                return (0, "", "")
            if args[:2] == ["rev-list", "--count"]:
                return (0, "2", "")
            if args[:2] == ["rev-parse", "--short"] and args[2] == "origin/main":
                return (0, "def5678", "")
            if args[:2] == ["log", "-1"]:
                return (0, "Add cool feature", "")
            if args[:2] == ["show", "origin/main:pyproject.toml"]:
                return (0, 'version = "1.3.0"', "")
            return (1, "", "unexpected")

        tnc.update_info = None
        tnc._last_update_check_ts = 0.0
        with patch.object(tnc, "_run_git_sync", side_effect=fake_git):
            res = self.client.get("/api/system/update?refresh=true")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertTrue(data["is_git_repo"])
        self.assertTrue(data["update_available"])
        self.assertEqual(data["commits_behind"], 2)
        self.assertEqual(data["remote_version"], "1.3.0")
        self.assertEqual(data["remote_commit"], "def5678")

    def test_wifi_status_endpoint(self):
        res = self.client.get("/api/wifi/status")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertIn("mode", data)
        self.assertIn("ap_ssid", data)
        self.assertEqual(data["ap_ssid"], "Web51TNC-Setup")
        self.assertIn("needs_setup", data)

    def test_wifi_saved_save_delete_test_all(self):
        from unittest.mock import patch

        with patch(
            "server._list_saved_wifi_sync",
            return_value=[
                {
                    "name": "HomeWiFi",
                    "ssid": "HomeWiFi",
                    "autoconnect": True,
                    "priority": 200,
                    "active": True,
                }
            ],
        ):
            res = self.client.get("/api/wifi/saved")
            self.assertEqual(res.status_code, 200)
            self.assertEqual(len(res.json()["profiles"]), 1)

        with patch(
            "server._save_wifi_profile_sync",
            return_value={
                "saved": True,
                "ssid": "FieldNet",
                "priority": 100,
                "profiles": [],
            },
        ):
            res = self.client.post(
                "/api/wifi/save",
                json={"ssid": "FieldNet", "password": "secret", "priority": 100},
            )
            self.assertEqual(res.status_code, 200)
            self.assertTrue(res.json()["saved"])

        with patch(
            "server._delete_wifi_profile_sync",
            return_value={"deleted": "FieldNet", "profiles": []},
        ):
            res = self.client.post("/api/wifi/delete", json={"name": "FieldNet"})
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.json()["deleted"], "FieldNet")

        with patch(
            "server._test_all_saved_wifi_sync",
            return_value={
                "connected": True,
                "connected_ssid": "HomeWiFi",
                "results": [],
                "wifi": {},
                "profiles": [],
            },
        ):
            res = self.client.post("/api/wifi/test-all")
            self.assertEqual(res.status_code, 200)
            self.assertTrue(res.json()["connected"])
            self.assertEqual(res.json()["connected_ssid"], "HomeWiFi")


if __name__ == "__main__":
    unittest.main()
