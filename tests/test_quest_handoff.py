import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from time import monotonic, time_ns
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import backend


class FakeMaintenance:
    def __init__(self, robot, read_remote, *, source, home_pose, headset_owned,
                 capture_lower_bound=False):
        self.source = source
        self.headset_owned = headset_owned
        self.ending = Event()
        self.start_ms = time_ns() // 1_000_000
        self.phase = "ready"
        self.quest_requested_exit = False

    def run(self):
        self.ending.wait()

    def status(self):
        return {"source": self.source, "phase": self.phase, "message": self.phase,
                "quest_requested_exit": self.quest_requested_exit}

    def stop(self, reason="Stop"):
        self.phase = "stopped"
        self.ending.set()


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.driver = Mock()
        for item in (patch.object(backend, "HardwareRobot", self.driver),
                     patch.object(backend, "PhysicalMaintenance", FakeMaintenance),
                     patch.object(backend, "MAINTENANCE_URL", "https://example.invalid/control.json"),
                     patch.object(backend, "LATEST_URL", "https://example.invalid/latest.json")):
            item.start()
            self.addCleanup(item.stop)
        self.station = backend.Station(":memory:", hardware=True)
        self.addCleanup(self.station.close)
        self.station.configure({**self.station.config, "firebase_enabled": False})
        self.latest = Mock(return_value="finish")
        self.station.quest_order_status = self.latest

    def idle(self):
        self.station.start()
        with self.station.cv:
            self.assertTrue(self.station.cv.wait_for(lambda: self.station.phase == "idle", 2))

    def wait_finished(self):
        with self.station.cv:
            self.assertTrue(self.station.cv.wait_for(lambda: not self.station.maintenance, 2))

    def test_unfinished_unavailable_and_busy_cannot_take_over(self):
        for station_phase in ("stopped", "idle"):
            if station_phase == "idle":
                self.idle()
            for latest in (None, "paid", "completed"):
                self.latest.return_value = latest
                with self.assertRaises(backend.StateConflict):
                    self.station.arm_quest()
                self.assertEqual(self.station.phase, station_phase)
            self.latest.side_effect = OSError("offline")
            with self.assertRaises(OSError):
                self.station.arm_quest()
            self.latest.side_effect = None
            self.assertEqual(self.station.phase, station_phase)
        self.driver.return_value.close.assert_not_called()

    def test_clean_quest_exit_restores_only_previous_order_mode(self):
        for was_running in (False, True):
            if was_running:
                self.idle()
            with self.subTest(was_running=was_running):
                session = self.station.arm_quest()
                self.assertTrue(self.station.maintenance.headset_owned)
                self.assertEqual(self.station.state()["maintenance_owner"], "quest")
                generation = self.station.maintenance_state()["quest_generation"]
                with self.assertRaises(backend.StateConflict):
                    self.station.stop_quest_from_web(generation - 1)
                if was_running:
                    self.driver.return_value.close.assert_called_once()
                self.station.release_quest(session, resume_orders=True)
                self.wait_finished()
                self.assertEqual(self.station.run is not None, was_running)
        self.assertEqual(self.latest.call_count, 3)

    def test_automatic_station_resumes_on_y_off_and_yields_to_config_pause(self):
        with patch.object(backend, "LATEST_URL", ""):
            station = backend.Station(":memory:", hardware=True, automatic_orders=True)
        self.addCleanup(station.close)
        station.quest_order_status = Mock(return_value="finish")
        for enter_settings in (False, True):
            with self.subTest(enter_settings=enter_settings):
                with station.cv:
                    self.assertTrue(station.cv.wait_for(lambda: station.phase == "idle", 3))
                token = station.arm_quest()
                with station.cv:
                    if enter_settings:
                        station.pause_for_config()
                    station.release_quest(token, resume_orders=True)
                    self.assertTrue(station.cv.wait_for(lambda: station.maintenance is None, 3))
                self.assertEqual(station.run is None, enter_settings)
        self.assertEqual(station.state()["config_pause"], "paused")

    def test_web_maintenance_returns_to_orders_only_on_clean_exit(self):
        with patch.object(backend, "LATEST_URL", ""):
            station = backend.Station(":memory:", hardware=True, automatic_orders=True)
        self.addCleanup(station.close)
        for cause, expected in (("operator", "idle"), ("blur", "stopped")):
            with self.subTest(cause=cause):
                with station.cv:
                    self.assertTrue(station.cv.wait_for(lambda: station.phase == "idle", 3))
                token = station.arm_maintenance("local")
                self.assertIsNone(station.run)
                self.assertEqual(station.state()["maintenance_owner"], "web")
                station.disarm_maintenance(token, cause)
                with station.cv:
                    self.assertTrue(station.cv.wait_for(lambda: station.phase == expected, 3))
        with self.assertRaises(backend.StateConflict):
            station.arm_maintenance("local")

    def test_new_paid_at_commit_leaves_orders_running(self):
        self.idle()
        self.latest.side_effect = ["finish", "paid"]
        with self.assertRaises(backend.StateConflict):
            self.station.arm_quest()
        self.assertIsNone(self.station.quest_session_id())
        self.assertIsNotNone(self.station.run)
        self.assertTrue(all(call.kwargs.get("maintenance") is not True for call in self.driver.call_args_list))

    def test_toggle_must_still_be_on_when_order_controller_finishes_closing(self):
        self.idle()
        self.station.quest_sample = Mock(return_value={
            "status": "ready", "input_format": "quest_sticks", "quest_y": False,
            "control": {"estop": False}})
        with self.assertRaises(backend.StateConflict):
            self.station.arm_quest(valid_until=monotonic() + 2)
        self.station.quest_sample.assert_called_once()
        self.assertIsNone(self.station.quest_session_id())
        self.assertIsNotNone(self.station.run)
        self.assertTrue(all(call.kwargs.get("maintenance") is not True for call in self.driver.call_args_list))

    def test_handoff_requires_the_request_capture_or_newer_on_second_read(self):
        self.idle()
        capture = time_ns() // 1_000_000
        sample = {"status": "ready", "input_format": "quest_sticks", "quest_y": True,
                  "control": {"estop": False, "timestamp_ms": capture - 1}}
        self.station.quest_sample = Mock(return_value=sample)
        with self.assertRaises(backend.StateConflict):
            self.station.arm_quest(valid_until=monotonic() + 2, requested_capture_ms=capture)
        self.assertIsNone(self.station.quest_session_id())
        self.assertIsNotNone(self.station.run)
        with self.station.cv:
            self.assertTrue(self.station.cv.wait_for(lambda: self.station.phase == "idle", 2))
        sample["control"]["timestamp_ms"] = capture
        token = self.station.arm_quest(valid_until=monotonic() + 2, requested_capture_ms=capture)
        self.assertEqual(self.station.quest_session_id(), token)

    def test_fresh_toggle_checks_tracking_and_estop_but_allows_deflected_stick(self):
        frame = {"status": "ready", "input_format": "quest_sticks", "quest_y": True,
                 "control": {"estop": False, "jog": {"x": 1, "y": 0, "z": 0, "r": 0}}}
        for blocked in ({"status": "stale"}, {"status": "untracked"}, {"input_format": "other"},
                        {"quest_y": 1}, {"control": {"estop": True}}):
            self.station.quest_sample = Mock(return_value={**frame, **blocked})
            with self.assertRaises(backend.StateConflict):
                self.station.arm_quest(valid_until=monotonic() + 2)
        self.station.quest_sample = Mock(return_value=frame)
        owner = self.station.arm_quest(valid_until=monotonic() + 2)
        self.assertEqual(owner, self.station.quest_session_id())

    def test_safety_frame_after_idle_orders_close_does_not_reenable_hardware(self):
        for status in ("untracked", "estop"):
            with self.subTest(status=status):
                self.idle()
                now = time_ns() // 1_000_000
                sample = ({"status": "untracked", "timestamp_ms": now, "control": None}
                          if status == "untracked" else {"status": "ready", "input_format": "quest_sticks",
                              "control": {"estop": True, "timestamp_ms": now}, "quest_y": True})
                self.station.quest_sample = Mock(return_value=sample)
                opened = self.driver.call_count
                with self.assertRaises(backend.StateConflict):
                    self.station.arm_quest(valid_until=monotonic() + 2)
                self.assertEqual(self.station.phase, "fault")
                self.assertIsNone(self.station.run)
                self.assertIsNone(self.station.quest_session_id())
                self.assertEqual(self.driver.call_count, opened)

    def test_mid_order_and_new_order_during_snapshot_cannot_be_interrupted(self):
        busy, finish_cycle = Event(), Event()
        def do_work(run, order):
            busy.set()
            finish_cycle.wait(2)
        self.station._cycle = do_work
        self.idle()
        self.station.manual_order({"slots": [6]})
        self.assertTrue(busy.wait(2))
        with self.assertRaises(backend.StateConflict):
            self.station.arm_quest()
        self.latest.assert_not_called()
        self.assertFalse(self.station.run.stop.is_set())
        finish_cycle.set()

        # A dashboard order accepted during our Firebase GET also wins admission.
        with self.station.cv:
            self.station.cv.wait_for(lambda: self.station.phase == "idle", 2)
        def enqueue_during_read():
            self.station.manual_order({"slots": [1]})
            return "finish"
        finish_cycle.clear()
        self.latest.side_effect = enqueue_during_read
        try:
            with self.assertRaises(backend.StateConflict):
                self.station.arm_quest()
            self.assertFalse(self.station.run.stop.is_set())
            self.driver.return_value.close.assert_not_called()
        finally:
            finish_cycle.set()

    def test_global_stop_during_firebase_read_cannot_be_overridden(self):
        self.idle()
        epoch = self.station.quest_stop_epoch()
        entered, release = Event(), Event()
        def read_status():
            entered.set()
            self.assertTrue(release.wait(3))
            return "finish"
        self.latest.side_effect = read_status
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self.station.arm_quest, expected_epoch=epoch)
            self.assertTrue(entered.wait(2))
            try:
                self.station.stop()
            finally:
                release.set()
            with self.assertRaises(backend.StateConflict):
                pending.result(2)
        self.assertIsNone(self.station.quest_session_id())
        with self.assertRaises(backend.StateConflict):
            self.station.arm_quest(expected_epoch=epoch)

    def test_expired_edge_or_queued_order_cannot_arm_stopped_station(self):
        with self.assertRaises(backend.StateConflict):
            self.station.arm_quest(valid_until=monotonic() - 0.1)
        self.station.manual_order({"slots": [1, 1]})
        with self.assertRaises(backend.StateConflict):
            self.station.arm_quest()
        self.latest.assert_not_called()
        self.driver.assert_not_called()

    def test_operator_stop_and_driver_fault_do_not_rearm_orders(self):
        self.idle()
        self.station.arm_quest()
        self.station.stop_quest_from_web(self.station.maintenance_state()["quest_generation"])
        self.wait_finished()
        self.assertIsNone(self.station.run)
        self.idle()
        self.station.arm_quest()
        self.station.maintenance.phase = "fault"
        self.station.maintenance.ending.set()
        self.wait_finished()
        self.assertIsNone(self.station.run)
        with self.assertRaises(backend.StateConflict):
            self.station.arm_quest()

    def test_driver_first_toggle_off_restores_orders_unless_stop_wins(self):
        for stop in ("dashboard", "targeted", None):
            with self.subTest(stop=stop):
                self.idle()
                self.station.arm_quest()
                with self.station.cv:
                    session = self.station.maintenance
                    session.quest_requested_exit = True
                    session.stop("Y OFF")
                    if stop == "dashboard":
                        self.station.stop()
                    elif stop == "targeted":
                        self.station.stop_quest_from_web(self.station.quest_generation)
                self.wait_finished()
                self.assertEqual(self.station.run is not None, stop is None)

    def test_supervisor_stop_is_scoped_to_live_owner_and_survives_clean_exit_race(self):
        self.idle()
        token = self.station.arm_quest()
        with self.station.cv:
            session = self.station.maintenance
            now = time_ns() // 1_000_000
            session.start_ms = now - 3000
            for other_token, stamp in (("prior-owner", now), (token, now - 1000),
                                       (token, now + 400), (token, session.start_ms - 1)):
                self.station.fault_quest(other_token, stamp, "old observation")
            self.assertFalse(session.ending.is_set())
            session.start_ms = now
            self.station.fault_quest(token, now + 100, "possible pre-session frame from fast Quest")
            self.assertFalse(session.ending.is_set())
            session.start_ms = now - 500
            session.quest_requested_exit = True
            self.station.release_quest(token, resume_orders=True)
            self.station.fault_quest(token, now, "Quest E-stop")
        self.wait_finished()
        self.assertEqual(self.station.phase, "fault")
        self.assertEqual(self.station.error, "Quest E-stop")
        self.assertIsNone(self.station.run)

    def test_newer_safety_capture_than_grant_stops_even_during_first_clock_skew_window(self):
        acquired = time_ns() // 1_000_000
        self.station.quest_sample = Mock(return_value={
            "status": "ready", "input_format": "quest_sticks", "quest_y": True,
            "control": {"estop": False, "timestamp_ms": acquired}})
        token = self.station.arm_quest(valid_until=monotonic() + 2)
        self.station.fault_quest(token, acquired - 1, "before granting")
        self.assertFalse(self.station.maintenance.ending.is_set())
        self.station.fault_quest(token, acquired + 1, "Quest E-stop")
        self.wait_finished()
        self.assertEqual(self.station.error, "Quest E-stop")
