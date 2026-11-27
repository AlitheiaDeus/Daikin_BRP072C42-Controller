"""
Automated unit & regression tests for Asynchronous uasyncio Daikin Bridge.
Validates configuration integrity, data structures, protocol translations,
coroutine signatures, and memory patterns for MicroPython ESP32 deployment.
"""

import sys
import os
import json
import importlib.util
import inspect
import tempfile
import unittest

# Add micropython directory to search path
repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(repo_root, "micropython"))

import config
import daikin
import discover
import presence as mp_presence
import main


def _load_root_module(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(repo_root, filename))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


desktop_daikin = _load_root_module("desktop_daikin", "daikin.py")
desktop_presence = _load_root_module("desktop_presence", "presence.py")


class TestDaikinAsyncArchitecture(unittest.TestCase):
    def setUp(self):
        self.dev = daikin.DaikinController(
            device_id="ac_test",
            name="Test AC",
            ip="192.168.1.99",
            key="0123456789012"
        )

    def test_config_defaults(self):
        """Verify configuration provides 4 default Daikin endpoints and correct timing intervals."""
        self.assertEqual(len(config.DEFAULT_DEVICES), 4)
        self.assertEqual(config.HTTP_PORT, 80)
        self.assertEqual(config.GC_INTERVAL_SECS, 30)
        self.assertEqual(config.SOCKET_TIMEOUT_SECS, 5.0)
        self.assertEqual(config.POLL_CYCLE_TARGET_SECS, 30.0)
        self.assertEqual(config.POLL_STAGGER_MIN_SECS, 3.0)

        # Check endpoints
        expected_ids = ["ac_1", "ac_2", "ac_3", "ac_4"]
        actual_ids = [d["id"] for d in config.DEFAULT_DEVICES]
        self.assertEqual(actual_ids, expected_ids)

    def test_default_state_structure(self):
        """Verify default state dictionary contains all required telemetry keys for frontend UI."""
        state = self.dev.get_default_state()
        self.assertEqual(state["id"], "ac_test")
        self.assertEqual(state["name"], "Test AC")
        self.assertEqual(state["ip"], "192.168.1.99")
        self.assertTrue(state["configured"])
        self.assertIn("power", state)
        self.assertIn("mode", state)
        self.assertIn("target_temp", state)
        self.assertIn("indoor_temp", state)
        self.assertIn("outdoor_temp", state)
        self.assertIn("supported_modes", state)
        self.assertIn("fan_rate", state)
        self.assertIn("fan_dir", state)
        self.assertIn("compressor_freq", state)

    def test_mode_mappings(self):
        """Verify mode translations between human labels and Daikin hardware codes."""
        self.assertEqual(daikin.MODE_MAP["cool"], "3")
        self.assertEqual(daikin.MODE_MAP["heat"], "4")
        self.assertEqual(daikin.MODE_MAP["dry"], "2")
        self.assertEqual(daikin.MODE_MAP["fan"], "6")
        self.assertEqual(daikin.MODE_MAP["auto"], "1")

        self.assertEqual(daikin.MODE_REV_MAP["3"], "cool")
        self.assertEqual(daikin.MODE_REV_MAP["4"], "heat")
        self.assertEqual(daikin.MODE_REV_MAP["2"], "dry")
        self.assertEqual(daikin.MODE_REV_MAP["6"], "fan")

    def test_unquote_url_decoder(self):
        """Verify custom percent-encoding decoder without urllib dependency."""
        self.assertEqual(daikin.unquote("Living%20Room"), "Living Room")
        self.assertEqual(daikin.unquote("%21%40%23"), "!@#")
        self.assertEqual(daikin.unquote("NoEncoding"), "NoEncoding")
        self.assertEqual(daikin.unquote(""), "")

    def test_parse_temp(self):
        """Verify temperature parser handles Daikin dash/null values correctly."""
        self.assertEqual(daikin._parse_temp("24.5"), 24.5)
        self.assertEqual(daikin._parse_temp("--", default=25.0), 25.0)
        self.assertEqual(daikin._parse_temp("M", default=22.0), 22.0)
        self.assertEqual(daikin._parse_temp(None, default=26.0), 26.0)

    def test_generate_uuid(self):
        """Verify UUID generator produces 32-character hexadecimal strings."""
        u1 = daikin.generate_uuid()
        u2 = daikin.generate_uuid()
        self.assertEqual(len(u1), 32)
        self.assertEqual(len(u2), 32)
        self.assertNotEqual(u1, u2)

    def test_manager_and_in_memory_cache(self):
        """Verify DaikinDeviceManager correctly initializes units and in-memory app_state cache."""
        self.assertGreaterEqual(len(main.app_state["units"]), 4)
        for dev_id, state in main.app_state["units"].items():
            self.assertIn("id", state)
            self.assertIn("status", state)
            self.assertIn("configured", state)

    def test_coroutine_signatures(self):
        """Verify that all network and server routines are non-blocking coroutines."""
        # Main entry points & background tasks
        self.assertTrue(inspect.iscoroutinefunction(main.client_handler))
        self.assertTrue(inspect.iscoroutinefunction(main.poll_units_task))
        self.assertTrue(inspect.iscoroutinefunction(main.gc_task))
        self.assertTrue(inspect.iscoroutinefunction(main.main))
        self.assertTrue(inspect.iscoroutinefunction(main.send_json))
        self.assertTrue(inspect.iscoroutinefunction(main.send_cors))
        self.assertTrue(inspect.iscoroutinefunction(main.serve_file))

        # Daikin engine routines
        self.assertTrue(inspect.iscoroutinefunction(daikin.async_daikin_request))
        self.assertTrue(inspect.iscoroutinefunction(daikin.DaikinController.get_full_state))
        self.assertTrue(inspect.iscoroutinefunction(daikin.DaikinController.update_settings))
        self.assertTrue(inspect.iscoroutinefunction(daikin.DaikinController.register))
        self.assertTrue(inspect.iscoroutinefunction(daikin.DaikinController.query_endpoint))
        self.assertTrue(inspect.iscoroutinefunction(daikin.DaikinController._request))
        self.assertTrue(inspect.iscoroutinefunction(daikin.DaikinDeviceManager.poll_all))

        # UDP discovery
        self.assertTrue(inspect.iscoroutinefunction(discover.async_discover_units))

        # MicroPython presence coroutines
        self.assertTrue(inspect.iscoroutinefunction(mp_presence.async_probe_ip))
        self.assertTrue(inspect.iscoroutinefunction(mp_presence.async_mdns_resolve))
        self.assertTrue(inspect.iscoroutinefunction(mp_presence.async_sync_sntp))
        self.assertTrue(inspect.iscoroutinefunction(mp_presence.PresenceManager.async_poll_once))
        self.assertTrue(inspect.iscoroutinefunction(main.presence_task))

    def test_mime_type_resolution(self):
        """Verify HTTP server accurately resolves MIME types for embedded assets."""
        self.assertIn("text/html", main.get_mime_type("index.html"))
        self.assertIn("text/css", main.get_mime_type("style.css"))
        self.assertIn("application/javascript", main.get_mime_type("app.js"))
        self.assertIn("application/json", main.get_mime_type("api.json"))


class TestPresenceAutomation(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.cfg_path = os.path.join(self.tmpdir.name, "daikin_config.json")
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            json.dump({
                "wifi": {"networks": [["TestNet", "TestPass"]]},
                "devices": [
                    {"id": "ac_1", "name": "Bedroom", "ip": "192.168.1.10", "key": "1234567890123", "uuid": "abc"}
                ],
                "presence": {
                    "enabled": True,
                    "quiet_enabled": True,
                    "quiet_start": "22:30",
                    "quiet_end": "08:00",
                    "tz_offset_hours": 8,
                    "rules": [
                        {
                            "id": "r1",
                            "name": "Phone 1",
                            "unit_id": "ac_1",
                            "ip": "192.168.1.55",
                            "mac": "aa:bb:cc:dd:ee:ff",
                            "enabled": True,
                            "auto_on": True,
                            "auto_off": True,
                            "only_if_auto_owned": False,
                            "away_timeout_sec": 900,
                        }
                    ],
                },
            }, f)

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_desktop_save_config_preserves_unknown_keys(self):
        mgr = desktop_daikin.DaikinDeviceManager(self.cfg_path)
        mgr.upsert_device("ac_1", "Master Bedroom", "192.168.1.10", "1234567890123")
        with open(self.cfg_path, "r", encoding="utf-8") as f:
            saved = json.load(f)
        self.assertIn("wifi", saved)
        self.assertIn("presence", saved)
        self.assertEqual(saved["devices"][0]["name"], "Master Bedroom")

    def test_quiet_hours_overnight_and_daytime(self):
        for fn in (desktop_presence.is_in_quiet_hours, mp_presence.is_in_quiet_hours):
            self.assertTrue(fn("22:30", "22:30", "08:00"))
            self.assertTrue(fn("02:15", "22:30", "08:00"))
            self.assertFalse(fn("08:00", "22:30", "08:00"))
            self.assertFalse(fn("14:00", "22:30", "08:00"))
            self.assertTrue(fn("13:00", "12:00", "15:00"))
            self.assertFalse(fn("16:00", "12:00", "15:00"))

    def test_rise_fall_state_machine_and_sleep_guard(self):
        pm = desktop_presence.PresenceManager(self.cfg_path)
        rule = pm._config["rules"][0]

        # 1. Boot init while away: must NOT trigger
        self.assertIsNone(pm.evaluate_rule(rule, False, 1000.0, "14:00", True))

        # 2. Rising edge (away -> home): triggers ON once
        self.assertEqual(pm.evaluate_rule(rule, True, 1030.0, "14:00", True), "on")
        # Staying home never re-triggers even if user turned AC off manually
        self.assertIsNone(pm.evaluate_rule(rule, True, 1060.0, "14:01", True))

        # 3. Missing before timeout (1060 + 300 < 1060 + 900): stays home
        self.assertIsNone(pm.evaluate_rule(rule, False, 1360.0, "14:06", True))

        # 4. Missing past timeout during Quiet Hours: blocks Auto-OFF!
        self.assertIsNone(pm.evaluate_rule(rule, False, 2000.0, "02:15", True))

        # 5. Re-arrive & leave during daytime past timeout: triggers OFF
        self.assertEqual(pm.evaluate_rule(rule, True, 2100.0, "14:00", True), "on")
        self.assertEqual(pm.evaluate_rule(rule, False, 3005.0, "14:15", True), "off")

        # 6. Unsynced clock blocks Auto-OFF when Quiet Hours enabled
        self.assertEqual(pm.evaluate_rule(rule, True, 3100.0, "14:20", False), "on")
        self.assertIsNone(pm.evaluate_rule(rule, False, 4050.0, "14:35", False))

    def test_only_if_auto_owned_respects_manual_override(self):
        pm = desktop_presence.PresenceManager(self.cfg_path)
        pm._config["rules"][0]["only_if_auto_owned"] = True
        rule = pm._config["rules"][0]

        # Boot at home -> manual override -> leave -> should skip OFF
        self.assertIsNone(pm.evaluate_rule(rule, True, 100.0, "12:00", True))
        pm._runtime[rule["id"]]["auto_owned"] = True
        pm.notify_manual_power("ac_1")
        self.assertIsNone(pm.evaluate_rule(rule, False, 1100.0, "12:17", True))

    def test_parse_arp_output_windows_and_linux(self):
        sample = """
Interface: 192.168.1.10 --- 0x5
  Internet Address      Physical Address      Type
  192.168.1.1           11-22-33-44-55-66     dynamic
  192.168.1.55          AA-BB-CC-DD-EE-FF     dynamic
  192.168.1.255         ff-ff-ff-ff-ff-ff     static
  224.0.0.22            01-00-5e-00-00-16     static
"""
        parsed = desktop_presence.parse_arp_output(sample)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[1], {"ip": "192.168.1.55", "mac": "aa:bb:cc:dd:ee:ff"})


if __name__ == "__main__":
    unittest.main()
