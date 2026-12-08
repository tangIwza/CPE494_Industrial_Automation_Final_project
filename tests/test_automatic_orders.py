"""Run the production order policy with an isolated queue and a fake MG400."""

import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import backend


class AutomaticOrderTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "station.sqlite3"
        self.driver = self.enterContext(patch.object(backend, "HardwareRobot", autospec=True))
        self.enterContext(patch.object(backend, "LATEST_URL", ""))
        self.enterContext(patch.object(backend, "FIREBASE_BASE", ""))
        self.enterContext(patch.object(backend, "MAINTENANCE_URL", "https://example.invalid/control.json"))
        self.station = None
        self.addCleanup(self.close_station)

    def boot(self):
        self.close_station()
        self.station = backend.Station(self.path, hardware=True, automatic_orders=True)
        return self.station

    def close_station(self):
        if self.station is not None:
            self.station.close()
            self.station = None

    def wait_phase(self, phase):
        with self.station.cv:
            self.assertTrue(self.station.cv.wait_for(lambda: self.station.phase == phase, timeout=3),
                            self.station.state())

    def test_server_boot_activates_only_hardware(self):
        (self.path.parent / "simulator_points.json").write_bytes((backend.ROOT / "simulator_points.json").read_bytes())
        self.enterContext(patch.object(backend, "ROOT", self.path.parent))
        self.enterContext(patch.object(backend, "MAINTENANCE_URL", ""))
        self.enterContext(patch.object(backend.socket, "socket"))
        self.enterContext(patch.object(backend.uvicorn, "Server"))
        self.enterContext(patch("builtins.print"))
        for mode, expected in (("simulation", "stopped"), ("hardware", "idle")):
            with self.subTest(mode=mode):
                def app_created(station, _port):
                    with station.cv:
                        self.assertTrue(station.cv.wait_for(lambda: station.phase == expected, 3),
                                        station.state())
                    self.assertEqual(station.state()["automatic_orders"], mode == "hardware")

                with patch.object(backend, "create_app", side_effect=app_created) as create:
                    backend.serve_station(mode, 0, "localhost")
                    create.assert_called_once()
        self.driver.assert_called_once()

    def test_pause_finishes_current_order_preserves_queue_and_excludes_other_owners(self):
        station = self.boot()
        self.wait_phase("idle")
        started, release = Event(), Event()
        executed = []

        def cycle(run, order):
            executed.append(order["order_id"])
            if order["order_id"] == "first":
                started.set()
                if not release.wait(3):
                    raise RuntimeError("Test timed out waiting for first order")

        station._cycle = cycle
        station.manual_order({"order_id": "first", "slots": [1]})
        self.assertTrue(started.wait(3))
        try:
            station.manual_order({"order_id": "second", "slots": [2]})
            station.pause_for_config()
            station.pause_for_config()
            self.assertEqual(station.state()["config_pause"], "pending")
            self.assertFalse(station.run.stop.is_set())
            with self.assertRaises(backend.StateConflict):
                station.configure(station.config)
        finally:
            release.set()

        self.wait_phase("stopped")
        paused = station.state()
        self.assertEqual(paused["config_pause"], "paused")
        self.assertEqual(executed, ["first"])
        self.assertEqual(paused["history"][0]["status"], "completed")
        self.assertEqual([order["order_id"] for order in paused["queue"]], ["second"])
        with self.assertRaises(backend.StateConflict):
            station.arm_maintenance("local")
        station.configure({**station.config, "conveyor_do": 7})

        station.resume_orders()
        station.resume_orders()
        with station.cv:
            self.assertTrue(station.cv.wait_for(lambda: len(station.state()["history"]) == 2, 3))
        self.assertEqual(station.state()["config_pause"], "none")
        self.assertEqual(executed, ["first", "second"])
        self.assertEqual(self.driver.call_count, 2)

    def test_persisted_pause_blocks_quest_and_survives_reopening_database(self):
        self.boot().pause_for_config()
        self.wait_phase("stopped")
        station = self.boot()
        self.assertEqual(station.state()["config_pause"], "paused")
        self.assertIsNone(station.run)
        with patch.object(station, "quest_order_status", return_value="finish"):
            with self.assertRaises(backend.StateConflict):
                station.arm_quest()
        station.resume_orders()
        self.wait_phase("idle")
        self.boot()
        self.wait_phase("idle")
        self.assertEqual(self.station.state()["config_pause"], "none")

    def test_operator_stop_and_startup_failure_require_explicit_recovery(self):
        self.boot()
        self.wait_phase("idle")
        self.station.stop()
        self.wait_phase("stopped")
        self.boot()
        self.assertIsNone(self.station.run)
        self.driver.return_value.open.side_effect = OSError("MG400 offline")
        self.station.resume_orders()
        self.wait_phase("fault")
        self.assertIn("MG400 offline", self.station.state()["error"])
        self.driver.return_value.open.side_effect = None
        self.boot()
        self.assertIsNone(self.station.run)
        self.assertEqual(self.driver.call_count, 2)
        self.station.resume_orders()
        self.wait_phase("idle")
