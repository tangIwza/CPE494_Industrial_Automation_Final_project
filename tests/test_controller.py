import io
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend import POINTS, Interrupted, Run, StateConflict, Station


PICKUP_XY = ((241.27, 252.20), (201.27, 252.20), (161.27, 252.20),
             (201.27, 292.20), (241.27, 292.20), (241.27, 332.20),
             (201.27, 332.20), (161.27, 332.20), (241.27, 372.20))
TRANSFER_POSES = {
    "P10": [352.58, 69.997, 112.94, -221.0],
    "P11": [238.95, 72.691, 38.935, -216.2],
    "P12": [380.11, 63.045, 17.760, -243.4],
    "P14": [250.20, 140.88, 182.32, -205.1],
}


def pose(point):
    number = int(point[1:])
    return [10 * number, number + 3, 100 - number, -number]


class RecordingRobot:
    def __init__(self, test):
        self.test = test

    def open(self):
        pass

    def move(self, kind, target):
        self.test.trace.append((kind, tuple(target)))
        self.test.on_move(kind, target)

    def output(self, channel, on):
        self.test.trace.append(("DO", channel, on))

    def halt(self):
        pass

    def close(self):
        pass


class StationTests(unittest.TestCase):
    """Run the real worker, poller and SQLite store without moving any equipment."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = Path(directory.name) / "station.sqlite3"
        self.trace = []
        self.on_move = lambda kind, target: None
        self.on_wait = lambda run, seconds: None

        def virtual_wait(run, seconds=0):
            if seconds:
                self.trace.append(("wait", seconds))
                self.on_wait(run, seconds)
            if run.stop.is_set():
                raise Interrupted("Stopped during virtual cycle")

        robot_patch = patch("backend.SimulationRobot", lambda: RecordingRobot(self))
        robot_patch.start()
        self.addCleanup(robot_patch.stop)
        wait_patch = patch.object(Run, "wait", virtual_wait)
        wait_patch.start()
        self.addCleanup(wait_patch.stop)
        self.station = Station(self.db_path)
        self.addCleanup(lambda: self.station.close())
        self.station.configure({"points": {name: pose(name) for name in POINTS},
                                "firebase_enabled": False, "conveyor_do": 6})

    def wait_state(self, predicate, timeout=6):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state = self.station.state()
            if predicate(state):
                return state
            time.sleep(0.005)
        self.fail(f"Station did not reach expected state: {self.station.state()}")

    def submit(self, oid, slots):
        return self.station.manual_order({"order_id": oid, "slots": slots})

    def restart(self):
        self.station.close()
        self.station = Station(self.db_path)

    def hold_first_pulse(self):
        entered, release = threading.Event(), threading.Event()

        def hold(run, seconds):
            if seconds == 0.5 and not entered.is_set():
                entered.set()
                while not run.stop.is_set() and not release.wait(0.01):
                    pass

        self.on_wait = hold
        return entered, release

    def assert_transfer_route(self, pickup_points):
        route = []
        for point in pickup_points:
            route.extend((point, "P14", "P10", "P14"))
        route.extend(("P11", "P12", "P11"))
        self.assertEqual([event[1] for event in self.trace if event[0] == "MovJ"],
                         [tuple(pose(point)) for point in route])

    def test_repeated_slots_follow_exact_pick_drop_and_finishing_sequence(self):
        self.submit("ORD-001", [1, 1, 5])
        self.station.start()
        state = self.wait_state(lambda s: s["history"])
        expected = []
        for point in ("P1", "P2", "P8"):
            xyzr = tuple(pose(point))
            x, y, z, r = xyzr
            expected.extend([
                ("MovJ", xyzr), ("MovL", (x, y, z - 10, r)),
                ("DO", 9, True), ("wait", 0.5), ("DO", 9, False),
                ("MovL", xyzr), ("MovJ", tuple(pose("P14"))), ("MovJ", tuple(pose("P10"))),
                ("DO", 10, True), ("wait", 0.5), ("DO", 10, False),
                ("MovJ", tuple(pose("P14"))),
            ])
        expected.extend([("MovJ", tuple(pose("P11"))), ("MovJ", tuple(pose("P12"))),
                         ("wait", 1), ("MovJ", tuple(pose("P11"))),
                         ("DO", 6, True), ("wait", 10), ("DO", 6, False)])
        self.assertEqual(self.trace, expected)
        self.assertEqual(self.trace.count(("MovJ", tuple(pose("P14")))), 6)
        self.assertNotIn(("MovJ", tuple(pose("P13"))), self.trace)
        self.assertEqual(state["history"][0]["status"], "completed")
        self.assertEqual(state["history"][0]["point"], "P11")
        self.assertEqual(state["outputs"], {9: False, 10: False, 6: False})

    def test_all_slots_preserve_independent_next_point_across_restart(self):
        self.submit("FIRST", [1, 2, 3, 4, 5, 6])
        self.station.start()
        state = self.wait_state(lambda s: s["history"])
        self.assertEqual(state["next_points"], {1: "P2", 2: "P4", 3: "P6", 4: "P7", 5: "P8", 6: "P9"})
        self.assert_transfer_route(("P1", "P3", "P5", "P7", "P8", "P9"))
        self.restart()
        with self.assertRaises(StateConflict):
            self.submit("FIRST", [1])
        self.trace.clear()
        self.submit("NEXT", [3, 2, 1, 4, 5, 6])
        self.station.start()
        state = self.wait_state(lambda s: len(s["history"]) == 2)
        self.assert_transfer_route(("P6", "P4", "P2", "P7", "P8", "P9"))
        self.assertEqual(state["next_points"], {1: "P1", 2: "P3", 3: "P5", 4: "P7", 5: "P8", 6: "P9"})

    def test_stop_during_suction_preserves_next_queued_order(self):
        entered, _release = self.hold_first_pulse()
        self.submit("ACTIVE", [1])
        self.submit("QUEUED", [2])
        self.station.start()
        self.assertTrue(entered.wait(2))
        self.assertTrue(self.station.state()["outputs"][9])
        self.station.stop()
        state = self.wait_state(lambda s: s["phase"] == "stopped")
        self.assertEqual([(o["order_id"], o["status"]) for o in state["history"]],
                         [("ACTIVE", "interrupted")])
        self.assertIn(("DO", 9, False), self.trace)
        self.assertEqual(state["next_points"][1], "P1")
        self.assertEqual([o["order_id"] for o in state["queue"]], ["QUEUED"])
        self.assertFalse(any(state["outputs"].values()))
        with self.assertRaises(StateConflict):
            self.submit("ACTIVE", [1])
        self.station.start()
        state = self.wait_state(lambda s: len(s["history"]) == 2)
        self.assertEqual(state["history"][0]["order_id"], "QUEUED")
        self.assertEqual(state["history"][0]["status"], "completed")

    def test_failure_after_pick_keeps_advanced_cursor_and_waiting_order(self):
        def fail_on_retract(kind, target):
            if kind == "MovL" and list(target) == pose("P1"):
                raise RuntimeError("test retract fault")

        self.on_move = fail_on_retract
        self.submit("FAILED", [1, 6])
        self.submit("WAITING", [1])
        self.station.start()
        state = self.wait_state(lambda s: s["phase"] == "fault")
        self.assertIn("retract fault", state["error"])
        self.assertEqual(state["history"][0]["status"], "failed")
        self.assertEqual(state["history"][0]["item_index"], 1)
        self.assertEqual(state["next_points"][1], "P2")
        self.assertEqual([o["order_id"] for o in state["queue"]], ["WAITING"])
        self.restart()
        self.trace.clear()
        self.station.start()
        state = self.wait_state(lambda s: len(s["history"]) == 2)
        self.assertEqual(self.trace[0], ("MovJ", tuple(pose("P2"))))
        self.assertEqual(state["history"][0]["status"], "completed")

    def test_restart_recovers_claimed_order_without_automatic_replay(self):
        self.submit("CLAIMED", [3])
        self.submit("STILL-PENDING", [5])
        self.station.store.claim()
        self.station.store.progress("CLAIMED", 1, "DO9 ON", "P5")
        self.restart()
        state = self.station.state()
        self.assertEqual(state["phase"], "stopped")
        self.assertEqual(state["history"][0]["status"], "interrupted")
        self.assertEqual(state["history"][0]["step"], "DO9 ON")
        self.assertEqual([o["order_id"] for o in state["queue"]], ["STILL-PENDING"])
        with self.assertRaises(StateConflict):
            self.submit("CLAIMED", [3])

    def test_untaught_hardware_point_blocks_start_before_creating_driver(self):
        self.station.close()
        self.station = Station(self.db_path, hardware=True)
        cfg = self.station.state()["config"]
        cfg["points"]["P12"] = None
        self.station.configure(cfg)
        with patch("backend.HardwareRobot") as hardware:
            with self.assertRaisesRegex(StateConflict, "P12"):
                self.station.start()
            hardware.assert_not_called()
        self.assertEqual(self.station.state()["phase"], "stopped")

    def test_hardware_cycle_can_complete_with_untaught_p13(self):
        self.station.close()
        self.station = Station(self.db_path, hardware=True)
        cfg = self.station.state()["config"]
        cfg["points"]["P13"] = None
        self.station.configure(cfg)
        self.submit("UNUSED-P13", [6])
        with patch("backend.HardwareRobot", return_value=RecordingRobot(self)) as driver:
            self.station.start()
            state = self.wait_state(lambda s: s["history"])
            driver.assert_called_once()
        self.assertEqual(state["history"][0]["status"], "completed")
        self.assertEqual(state["history"][0]["point"], "P11")
        self.assert_transfer_route(("P9",))

    def test_upgrade_preserves_taught_poses_and_adds_newly_mapped_p14(self):
        # Model the actual SQLite settings row produced by the 13-point version.
        old_points = {f"P{i}": pose(f"P{i}") for i in range(1, 14)}
        old_config = {"points": old_points, "conveyor_do": 7, "firebase_enabled": False}
        with self.station.store.db:
            self.station.store.db.execute("PRAGMA user_version=0")
            self.station.store.db.execute("UPDATE settings SET config=? WHERE id=1",
                                          (json.dumps(old_config),))
        self.station.close()
        self.station = Station(self.db_path, hardware=True)
        config = self.station.state()["config"]
        self.assertEqual(config, {**old_config, "points": {**old_points, "P14": TRANSFER_POSES["P14"]}})

    def test_new_station_uses_the_mapped_pickup_and_transfer_coordinates(self):
        self.station.close()
        self.station = Station(self.db_path.with_name("fresh.sqlite3"))
        config = self.station.state()["config"]
        points = config["points"]
        for i, (x, y) in enumerate(PICKUP_XY, 1):
            self.assertEqual(points[f"P{i}"], [x, y, -62, -219.3])
        for name, coords in TRANSFER_POSES.items():
            self.assertEqual(points[name], coords)
        self.assertIsNone(points["P13"])
        config["firebase_enabled"] = False
        self.station.configure(config)
        self.submit("DEFAULT-COORDINATES", [2, 2])
        self.station.start()
        state = self.wait_state(lambda s: s["history"])
        self.assertEqual(state["history"][0]["status"], "completed")
        self.assertEqual([event for event in self.trace if event[0] == "MovL"], [
            ("MovL", (161.27, 252.20, -72, -219.3)), ("MovL", (161.27, 252.20, -62, -219.3)),
            ("MovL", (201.27, 292.20, -72, -219.3)), ("MovL", (201.27, 292.20, -62, -219.3)),
        ])
        route = ("P3", "P14", "P10", "P14", "P4", "P14", "P10", "P14", "P11", "P12", "P11")
        self.assertEqual([event[1] for event in self.trace if event[0] == "MovJ"],
                         [tuple(points[name]) for name in route])

    def test_legacy_upgrade_fills_only_empty_pickups_and_transfer_points_once(self):
        old_points = dict.fromkeys(POINTS)
        old_points["P2"] = [175, 252, -45, -160]
        old_points["P10"] = [300, 200, -15, -20]
        old_config = {"points": old_points, "conveyor_do": 7, "firebase_enabled": False}
        with self.station.store.db:
            self.station.store.db.execute("PRAGMA user_version=0")
            self.station.store.db.execute("UPDATE settings SET config=? WHERE id=1",
                                          (json.dumps(old_config),))
        self.restart()
        config = self.station.state()["config"]
        expected_points = dict(old_points)
        for i, (x, y) in enumerate(PICKUP_XY, 1):
            if i != 2:
                expected_points[f"P{i}"] = [x, y, -62, -219.3]
        for name in ("P11", "P12", "P14"):
            expected_points[name] = TRANSFER_POSES[name]
        self.assertEqual(config, {**old_config, "points": expected_points})
        config["points"]["P4"] = None
        self.station.configure(config)
        self.restart()
        self.assertEqual(self.station.state()["config"], config)

    def test_version_one_upgrade_fills_only_the_new_points_once(self):
        old_config = self.station.state()["config"]
        old_points = old_config["points"]
        # The operator previously cleared P4, and taught custom P11 and P13.
        for name in ("P4", "P10", "P12", "P14"):
            old_points[name] = None
        self.station.configure(old_config)
        with self.station.store.db:
            self.station.store.db.execute("PRAGMA user_version=1")
        self.restart()
        expected_points = dict(old_points)
        for name in ("P10", "P12", "P14"):
            expected_points[name] = TRANSFER_POSES[name]
        config = self.station.state()["config"]
        self.assertEqual(config, {**old_config, "points": expected_points})
        config["points"]["P12"] = None
        self.station.configure(config)
        self.restart()
        self.assertEqual(self.station.state()["config"], config)

    def test_poller_recovers_from_invalid_input_and_deduplicates_while_busy(self):
        count = 0
        allow_valid_response = threading.Event()
        third_read = threading.Event()

        def http_read(_request, timeout):
            nonlocal count
            count += 1
            payload = {"order_id": "REMOTE", "status": "paid", "slots": [4, 4]}
            if count == 1:
                payload["slots"] = [7]
            elif count == 2:
                allow_valid_response.wait(6)
            if count >= 3:
                third_read.set()
            return io.BytesIO(json.dumps(payload).encode())

        cfg = self.station.state()["config"]
        cfg["firebase_enabled"] = True
        self.station.configure(cfg)
        entered, release = self.hold_first_pulse()
        self.submit("LOCAL", [1])
        with patch("backend.LATEST_URL", "https://example.invalid/robot_queue/latest.json"), patch("backend.urlopen", http_read):
            try:
                self.station.start()
                self.assertTrue(entered.wait(2))
                self.wait_state(lambda s: "1 through 6" in s["firebase"]["status"])
                allow_valid_response.set()
                state = self.wait_state(lambda s: s["firebase"]["last_seen"] == "REMOTE")
                self.assertEqual(state["active"]["order_id"], "LOCAL")
                self.assertEqual([(o["order_id"], o["source"]) for o in state["queue"]],
                                 [("REMOTE", "firebase")])
                self.assertTrue(third_read.wait(3))
                release.set()
                state = self.wait_state(lambda s: len(s["history"]) == 2)
                self.assertEqual([(o["order_id"], o["status"]) for o in state["history"]],
                                 [("REMOTE", "completed"), ("LOCAL", "completed")])
                self.assertEqual(state["queue"], [])
            finally:
                allow_valid_response.set()
                self.station.stop()
