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
    "P10": [352.58, 69.997, 112.94, 64],
    "P11": [220, 72, -6, -119],
    "P12": [297, 72, -6, -119],
    "P13": [250.20, 140.88, 182.32, 64],
    "P14": [344.64, 184.38, 112.94, -36],
    "P15": [164, 371, -80, -202],
    "P16": [351, 72, 74, -283],
    "P17": [220, 72, -6, -283],
}


def pose(point):
    if point == "P17":
        return [110, 14, 89, -16]  # P11 XYZ with P16 rotation in the teaching fixture.
    number = int(point[1:])
    return [10 * number, number + 3, 100 - number, -number]


def bow_approach(contact, clearance):
    x, y, z, r = contact
    return (x, y, z + clearance, r)


class RecordingRobot:
    def __init__(self, test):
        self.test = test

    def open(self):
        pass

    def move(self, kind, target, speed_percent=None):
        event = (kind, tuple(target))
        if speed_percent is not None:
            event += (speed_percent,)
        self.test.trace.append(event)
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

        robot_patch = patch("backend.SimulationRobot", lambda _position: RecordingRobot(self))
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

    def assert_transfer_route(self, pickup_points, point_pose=pose):
        expected = []
        for point in pickup_points:
            expected.extend(tuple(point_pose(name)) for name in (point, "P14", "P10", "P14"))
        expected.extend((tuple(point_pose("P13")), bow_approach(point_pose("P15"), 30)))
        expected.extend(tuple(point_pose(name)) for name in
                        ("P13", "P17", "P16", "P17", "P11", "P12", "P11", "P13"))
        expected.append(bow_approach(point_pose("P15"), 10))
        expected.append(tuple(point_pose("P13")))
        self.assertEqual([event[1] for event in self.trace if event[0] == "MovJ"], expected)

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
        expected.extend([
            ("MovJ", tuple(pose("P13"))), ("MovJ", bow_approach(pose("P15"), 30)),
            ("MovL", tuple(pose("P15"))),
            ("DO", 9, True), ("wait", 0.5), ("DO", 9, False),
            ("MovJ", tuple(pose("P13"))), ("MovJ", tuple(pose("P17"))), ("MovJ", tuple(pose("P16"))),
            ("MovJ", tuple(pose("P17")), 30),
            ("MovJ", tuple(pose("P11"))), ("MovJ", tuple(pose("P12")), 30),
            ("wait", 1), ("MovJ", tuple(pose("P11"))), ("MovJ", tuple(pose("P13"))),
            ("DO", 6, True),
            ("MovJ", bow_approach(pose("P15"), 10)), ("MovL", tuple(pose("P15"))),
            ("DO", 10, True), ("wait", 0.5), ("DO", 10, False),
            ("MovL", bow_approach(pose("P15"), 10)),
            ("MovJ", tuple(pose("P13"))),
        ])
        # Conveyor expiry runs independently of the arm, so its OFF edge may
        # occur at any point after ON. All motion and valve edges stay ordered.
        conveyor_off = ("DO", 6, False)
        self.assertEqual(self.trace.count(conveyor_off), 1)
        self.assertGreater(self.trace.index(conveyor_off), self.trace.index(("DO", 6, True)))
        self.assertEqual([event for event in self.trace if event != conveyor_off
                          and not (event[0] == "wait" and event[1] > 1)], expected)
        self.assertEqual(self.trace.count(("MovJ", tuple(pose("P14")))), 6)
        self.assertEqual(state["next_points"], {1: "P1", 2: "P4", 3: "P3", 4: "P6", 5: "P8", 6: "P9"})
        self.assertEqual(state["history"][0]["status"], "completed")
        self.assertEqual(state["history"][0]["point"], "P13")
        self.assertEqual(state["outputs"], {9: False, 10: False, 6: False})

    def test_bag_bow_is_only_visible_after_p16_move_returns(self):
        seen = []
        def inspect_move(kind, target):
            if list(target) in (pose("P16"), pose("P17")):
                seen.append((list(target), self.station.twin_payload.snapshot()["bow_on_bag"]))
        self.on_move = inspect_move
        self.submit("BOW-ON-BAG", [1])
        self.station.start()
        self.wait_state(lambda s: s["history"])
        self.assertEqual(seen, [(pose("P17"), False), (pose("P16"), False), (pose("P17"), True)])
        payload = self.station.twin_payload.snapshot()
        self.assertEqual(payload["bow"], "P15")
        self.assertTrue(payload["bow_on_bag"])

    def test_p16_move_interrupted_before_arrival_leaves_bag_undecorated(self):
        def stop_at_p16(kind, target):
            if list(target) == pose("P16"):
                self.station.stop()
        self.on_move = stop_at_p16
        self.submit("BOW-INTERRUPTED", [1])
        self.station.start()
        state = self.wait_state(lambda s: s["history"])
        self.assertEqual(state["history"][0]["status"], "interrupted")
        self.assertFalse(self.station.twin_payload.snapshot()["bow_on_bag"])

    def test_quick_bow_return_waits_for_conveyor_before_completing(self):
        waiting, expire = threading.Event(), threading.Event()

        def hold_conveyor(run, seconds):
            if 9 < seconds <= 10:
                waiting.set()
                if not expire.wait(3):
                    raise RuntimeError("Test did not release conveyor timer")

        self.on_wait = hold_conveyor
        self.submit("EARLY", [1])
        self.station.start()
        try:
            self.assertTrue(waiting.wait(2))
            state = self.station.state()
            self.assertTrue(state["outputs"][6])
            self.assertFalse(state["history"])
            self.assertEqual(self.trace[-2], ("MovJ", tuple(pose("P13"))))
            self.assertEqual(state["active"]["point"], "P13")
        finally:
            expire.set()
        state = self.wait_state(lambda s: s["history"])
        self.assertFalse(state["outputs"][6])
        self.assertEqual(state["history"][0]["status"], "completed")

    def test_conveyor_expires_while_arm_is_still_returning_bow(self):
        arrived, allow_descent = threading.Event(), threading.Event()

        def hold_descent(kind, target):
            if (kind == "MovL" and list(target) == pose("P15")
                    and ("DO", 6, True) in self.trace):
                arrived.set()
                if not allow_descent.wait(3):
                    raise RuntimeError("Test did not release arm")

        self.on_move = hold_descent
        with patch("backend.CONVEYOR_SECONDS", 0.1):
            self.submit("LATE", [1])
            self.station.start()
            try:
                self.assertTrue(arrived.wait(2))
                state = self.wait_state(lambda s: ("DO", 6, False) in self.trace
                                        and s["outputs"][6] is False)
                self.assertFalse(state["history"])
                self.assertEqual(state["active"]["order_id"], "LATE")
                edges = self.trace[self.trace.index(("DO", 6, True)):]
                self.assertNotIn(("DO", 10, True), edges)
            finally:
                allow_descent.set()
            state = self.wait_state(lambda s: s["history"])
        self.assertEqual(state["history"][0]["status"], "completed")
        after_belt_on = self.trace[self.trace.index(("DO", 6, True)):]
        self.assertLess(after_belt_on.index(("DO", 6, False)), after_belt_on.index(("DO", 10, True)))
        self.assertEqual(after_belt_on[-1], ("MovJ", tuple(pose("P13"))))

    def test_final_park_failure_after_conveyor_expires_preserves_next_order(self):
        parking, reject = threading.Event(), threading.Event()

        def hold_final_park(kind, target):
            if kind == "MovJ" and tuple(target) == tuple(pose("P13")) and ("DO", 6, True) in self.trace:
                parking.set()
                if not reject.wait(3):
                    raise RuntimeError("Test did not release final move")
                raise RuntimeError("P13 park rejected")

        self.on_move = hold_final_park
        self.submit("PARK", [1])
        self.submit("WAITING", [2])
        with patch("backend.CONVEYOR_SECONDS", 0.1):
            self.station.start()
            try:
                self.assertTrue(parking.wait(2))
                state = self.wait_state(lambda s: ("DO", 6, False) in self.trace and not s["outputs"][6])
                self.assertEqual(state["active"]["order_id"], "PARK")
                self.assertFalse(state["history"])
            finally:
                reject.set()
            state = self.wait_state(lambda s: s["phase"] == "fault")
        self.assertEqual(state["history"][0]["status"], "failed")
        self.assertIn("P13 park rejected", state["error"])
        self.assertEqual([order["order_id"] for order in state["queue"]], ["WAITING"])

    def test_failed_return_to_p15_stops_belt_and_does_not_release_bow(self):
        def fail_on_return(kind, target):
            if kind == "MovL" and list(target) == pose("P15") and ("DO", 6, True) in self.trace:
                raise RuntimeError("P15 descent rejected")

        self.on_move = fail_on_return
        self.submit("FAILED-RETURN", [1])
        self.submit("WAITING", [2])
        self.station.start()
        state = self.wait_state(lambda s: s["phase"] == "fault")
        after_belt_on = self.trace[self.trace.index(("DO", 6, True)):]
        self.assertIn(("DO", 6, False), after_belt_on)
        self.assertNotIn(("DO", 10, True), after_belt_on)
        self.assertNotIn(("MovJ", tuple(pose("P13"))), after_belt_on)
        self.assertEqual(state["history"][0]["status"], "failed")
        self.assertIn("P15 descent rejected", state["error"])
        self.assertEqual([order["order_id"] for order in state["queue"]], ["WAITING"])

    def test_stop_during_bow_return_preserves_queue_and_turns_off_belt(self):
        entered, halted = threading.Event(), threading.Event()

        def hold_return(kind, target):
            if kind == "MovJ" and tuple(target) == bow_approach(pose("P15"), 10) and ("DO", 6, True) in self.trace:
                entered.set()
                if not halted.wait(3):
                    raise RuntimeError("Halt did not interrupt the bow return")
                raise Interrupted("Stopped returning bow")

        self.on_move = hold_return
        self.submit("STOP-RETURN", [1])
        self.submit("WAITING", [2])
        with patch.object(RecordingRobot, "halt", side_effect=halted.set):
            self.station.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertTrue(self.station.state()["outputs"][6])
                self.station.stop()
                state = self.wait_state(lambda s: s["phase"] == "stopped")
            finally:
                halted.set()
        after_belt_on = self.trace[self.trace.index(("DO", 6, True)):]
        self.assertIn(("DO", 6, False), after_belt_on)
        self.assertNotIn(("DO", 10, True), after_belt_on)
        self.assertNotIn(("MovJ", tuple(pose("P13"))), after_belt_on)
        self.assertEqual(state["history"][0]["status"], "interrupted")
        self.assertEqual([order["order_id"] for order in state["queue"]], ["WAITING"])

    def test_all_slots_preserve_independent_next_point_across_restart(self):
        self.submit("FIRST", [1, 2, 3, 4, 5, 6])
        self.station.start()
        state = self.wait_state(lambda s: s["history"])
        self.assertEqual(state["next_points"], {1: "P2", 2: "P5", 3: "P3", 4: "P7", 5: "P8", 6: "P9"})
        self.assert_transfer_route(("P1", "P4", "P3", "P6", "P8", "P9"))
        self.restart()
        with self.assertRaises(StateConflict):
            self.submit("FIRST", [1])
        self.trace.clear()
        self.submit("NEXT", [3, 2, 1, 4, 5, 6])
        self.station.start()
        state = self.wait_state(lambda s: len(s["history"]) == 2)
        self.assert_transfer_route(("P3", "P5", "P2", "P7", "P8", "P9"))
        self.assertEqual(state["next_points"], {1: "P1", 2: "P4", 3: "P3", 4: "P6", 5: "P8", 6: "P9"})

    def test_old_slot_cursors_migrate_once_without_changing_queue_or_teaching(self):
        self.submit("NEW-TRAY", [2, 2, 3, 3, 4, 4])
        before = self.station.state()
        with self.station.store.db as db:
            db.execute("PRAGMA user_version=10")
            db.execute("UPDATE cursors SET position=1 WHERE slot IN (1, 2, 3)")
        self.restart()
        after = self.station.state()
        self.assertEqual(after["queue"], before["queue"])
        self.assertEqual(after["config"], before["config"])
        self.assertEqual(after["next_points"], {1: "P2", 2: "P4", 3: "P3", 4: "P6", 5: "P8", 6: "P9"})
        self.station.start()
        self.wait_state(lambda state: state["history"])
        self.assert_transfer_route(("P4", "P5", "P3", "P3", "P6", "P7"))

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

    def test_manual_moves_use_saved_pose_and_do_not_process_orders_or_outputs(self):
        self.station.close()
        self.station = Station(self.db_path, hardware=True)
        config = self.station.state()["config"]
        config["firebase_enabled"] = True
        config["points"]["P12"] = [294, 76, -4, -103]
        self.station.configure(config)
        self.submit("WAITING", [1, 6])
        before = self.station.state()
        with (patch("backend.HardwareRobot", return_value=RecordingRobot(self)) as driver,
              patch("backend.LATEST_URL", "https://example.invalid/latest.json"), patch("backend.fetch_latest") as poll):
            for point in ("P10", "P12", "P13", "P15", "P16", "P17"):
                self.station.move_to_point(point)
                state = self.wait_state(lambda s: s["phase"] == "stopped")
                self.assertEqual(state["manual_result"], {"point": point, "status": "completed"})
                driver.assert_called_with(self.station.robot_ip, config["conveyor_do"], motion_only=True)
            poll.assert_not_called()
        self.assertEqual(self.trace, [("MovJ", tuple(pose("P10"))), ("MovJ", (294, 76, -4, -103), 30),
                                     ("MovJ", tuple(pose("P13"))), ("MovJ", tuple(pose("P15"))),
                                     ("MovJ", tuple(pose("P16"))), ("MovJ", tuple(pose("P17")))])
        for key in ("queue", "history", "next_points", "outputs", "active"):
            self.assertEqual(state[key], before[key])
        self.assertIsNone(state["manual_point"])

    def test_manual_move_excludes_other_motion_and_can_be_stopped(self):
        entered, halted = threading.Event(), threading.Event()

        def block_move(kind, target):
            entered.set()
            if not halted.wait(3):
                raise RuntimeError("Halt did not interrupt the manual move")
            raise Interrupted("Stopped mid-move")

        self.on_move = block_move
        with patch.object(RecordingRobot, "halt", side_effect=halted.set):
            self.station.move_to_point("P1")
            try:
                self.assertTrue(entered.wait(2))
                state = self.station.state()
                self.assertEqual((state["phase"], state["manual_point"]), ("manual", "P1"))
                with self.assertRaises(StateConflict):
                    self.station.move_to_point("P2")
                with self.assertRaises(StateConflict):
                    self.station.start()
                with self.assertRaises(StateConflict):
                    self.station.configure(state["config"])
                self.station.stop()
                self.assertTrue(halted.is_set())
                state = self.wait_state(lambda s: s["phase"] == "stopped")
                self.assertEqual(state["manual_result"], {"point": "P1", "status": "stopped"})
            finally:
                halted.set()
        self.assertEqual(self.trace, [("MovJ", tuple(pose("P1")))])
        self.station.start()
        self.wait_state(lambda s: s["phase"] == "idle")
        with self.assertRaises(StateConflict):
            self.station.move_to_point("P2")

    def test_manual_fault_can_be_retried_without_claiming_queued_order(self):
        self.submit("WAITING", [3])

        def fail(kind, target):
            raise RuntimeError("controller rejected move")

        self.on_move = fail
        self.station.move_to_point("P4")
        state = self.wait_state(lambda s: s["phase"] == "fault")
        self.assertIn("controller rejected move", state["error"])
        self.assertEqual(state["manual_result"], {"point": "P4", "status": "failed"})
        self.on_move = lambda kind, target: None
        self.station.move_to_point("P4")
        state = self.wait_state(lambda s: s["phase"] == "stopped")
        self.assertEqual(state["manual_result"], {"point": "P4", "status": "completed"})
        self.assertIsNone(state["error"])
        self.assertEqual([order["order_id"] for order in state["queue"]], ["WAITING"])
        self.assertFalse(state["history"])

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
        claimed = self.station.store.claim()
        self.station.store.progress(claimed["seq"], 1, "DO9 ON", "P5")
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
        for point in ("P12", "P13", "P14", "P15", "P16"):
            with self.subTest(point=point), patch("backend.HardwareRobot") as hardware:
                points = {**cfg["points"], point: None}
                self.station.configure({**cfg, "points": points})
                with self.assertRaisesRegex(StateConflict, point):
                    self.station.start()
                hardware.assert_not_called()
        self.assertEqual(self.station.state()["phase"], "stopped")

    def test_single_item_hardware_cycle_uses_saved_transfer_points(self):
        self.station.close()
        self.station = Station(self.db_path, hardware=True)
        self.submit("SINGLE-ITEM", [6])
        with patch("backend.HardwareRobot", return_value=RecordingRobot(self)) as driver:
            self.station.start()
            state = self.wait_state(lambda s: s["history"])
            driver.assert_called_once()
        self.assertEqual(state["history"][0]["status"], "completed")
        self.assertEqual(state["history"][0]["point"], "P13")
        self.assert_transfer_route(("P9",))
        self.assertEqual([event for event in self.trace if event[0] == "MovJ" and len(event) == 3],
                         [("MovJ", tuple(pose("P17")), 30), ("MovJ", tuple(pose("P12")), 30)])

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
        additions = {name: TRANSFER_POSES[name] for name in ("P14", "P15", "P16")}
        additions["P17"] = [110, 14, 89, -283]
        self.assertEqual(config, {**old_config, "points": {**old_points, **additions}})

    def test_new_station_uses_the_mapped_pickup_and_transfer_coordinates(self):
        self.station.close()
        self.station = Station(self.db_path.with_name("fresh.sqlite3"))
        config = self.station.state()["config"]
        points = config["points"]
        self.assertEqual(set(points), {f"P{i}" for i in range(1, 18)})
        for i, (x, y) in enumerate(PICKUP_XY, 1):
            self.assertEqual(points[f"P{i}"], [x, y, -62, -33 if i <= 5 else -119])
        for name, coords in TRANSFER_POSES.items():
            self.assertEqual(points[name], coords)
        config["firebase_enabled"] = False
        self.station.configure(config)
        self.submit("DEFAULT-COORDINATES", [2, 2])
        self.station.start()
        state = self.wait_state(lambda s: s["history"])
        self.assertEqual(state["history"][0]["status"], "completed")
        self.assertEqual([event for event in self.trace if event[0] == "MovL"], [
            ("MovL", (201.27, 292.20, -72, -33)), ("MovL", (201.27, 292.20, -62, -33)),
            ("MovL", (241.27, 292.20, -72, -33)), ("MovL", (241.27, 292.20, -62, -33)),
            ("MovL", (164, 371, -80, -202)),
            ("MovL", (164, 371, -80, -202)), ("MovL", (164, 371, -70, -202)),
        ])
        self.assert_transfer_route(("P4", "P5"), points.__getitem__)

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
                expected_points[f"P{i}"] = [x, y, -62, -33 if i <= 5 else -119]
        for name in ("P11", "P12", "P13", "P14", "P15", "P16", "P17"):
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

    def test_existing_station_updates_only_old_finishing_poses_once(self):
        old_config = self.station.state()["config"]
        old_poses = {"P11": [238.95, 72.691, 38.935, -216.2],
                     "P12": [380.11, 63.045, 17.760, -243.4]}
        old_config["points"].update(old_poses)
        self.station.configure(old_config)
        with self.station.store.db:
            self.station.store.db.execute("PRAGMA user_version=2")
        self.restart()
        points = {**old_config["points"], "P11": TRANSFER_POSES["P11"], "P12": TRANSFER_POSES["P12"]}
        points["P17"] = [220, 72, -6, -16]
        self.assertEqual(self.station.state()["config"], {**old_config, "points": points})

        self.station.configure(old_config)
        self.restart()
        restored = {**old_config["points"], "P17": [238.95, 72.691, 38.935, -16]}
        self.assertEqual(self.station.state()["config"], {**old_config, "points": restored})

    def test_version_three_updates_only_old_rotations_once_and_preserves_taught_xyz(self):
        old_config = self.station.state()["config"]
        points = old_config["points"]
        # All XYZ here are operator-taught and intentionally differ from factory XYZ.
        for i in range(1, 10):
            points[f"P{i}"][3] = -219.3
        for name, r in {"P10": -221, "P11": -216.2, "P12": -243.4, "P14": -205.1}.items():
            points[name][3] = r
        points["P2"][3] = 27
        points["P7"] = None
        self.station.configure(old_config)
        with self.station.store.db:
            self.station.store.db.execute("PRAGMA user_version=3")
        self.restart()

        expected = dict(points)
        expected_angles = {"P1": -33, "P3": -33, "P4": -33, "P5": -33,
                           "P6": -119, "P8": -119, "P9": -119, "P10": 64,
                           "P11": -119, "P12": -119, "P14": 64}
        for name, angle in expected_angles.items():
            expected[name] = [*points[name][:3], angle]
        self.assertEqual(self.station.state()["config"], {**old_config, "points": expected})

        self.station.configure(old_config)
        self.restart()
        self.assertEqual(self.station.state()["config"], old_config)

    def test_transfer_upgrade_updates_old_defaults_once_and_preserves_custom_teaching(self):
        old_p14 = TRANSFER_POSES["P13"]
        new_p14 = TRANSFER_POSES["P14"]
        custom_p14 = [340, 190, 115, 64]
        cases = [
            (3, {"P13": None, "P14": [*old_p14[:3], -205.1]}, old_p14, new_p14),
            (4, {"P14": old_p14}, old_p14, new_p14),
            (4, {"P13": None, "P14": custom_p14}, old_p14, custom_p14),
            (4, {"P13": pose("P13"), "P14": None}, pose("P13"), None),
        ]
        for version, overrides, expected_p13, expected_p14 in cases:
            with self.subTest(version=version, overrides=overrides):
                config = self.station.state()["config"]
                config["points"].pop("P13", None)
                config["points"].update(overrides)
                with self.station.store.db:
                    self.station.store.db.execute(f"PRAGMA user_version={version}")
                    self.station.store.db.execute("UPDATE settings SET config=? WHERE id=1", (json.dumps(config),))
                self.restart()
                expected = {**config["points"], "P13": expected_p13, "P14": expected_p14}
                self.assertEqual(self.station.state()["config"], {**config, "points": expected})

        changed = self.station.state()["config"]
        changed["points"].update(P13=None, P14=old_p14)
        self.station.configure(changed)
        self.restart()
        self.assertEqual(self.station.state()["config"], changed)

    def test_bow_points_upgrade_preserves_existing_calibration_and_runs_once(self):
        prior = self.station.state()["config"]
        prior["points"].pop("P15")
        prior["points"]["P16"] = [353, 70, 72, -279]
        with self.station.store.db:
            self.station.store.db.execute("PRAGMA user_version=5")
            self.station.store.db.execute("UPDATE settings SET config=? WHERE id=1", (json.dumps(prior),))
        self.restart()
        expected = {**prior, "points": {**prior["points"], "P15": TRANSFER_POSES["P15"],
                                        "P17": [110, 14, 89, -279]}}
        self.assertEqual(self.station.state()["config"], expected)
        expected["points"]["P15"] = None
        self.station.configure(expected)
        self.restart()
        self.assertEqual(self.station.state()["config"], expected)

    def test_version_eight_upgrade_restores_derived_point_and_preserves_station_data(self):
        legacy = self.station.state()["config"]
        del legacy["points"]["P17"]
        legacy["points"].update(P4=None, P11=[220, 72, 0, -119], P16=[330, 51.449, 83.426, 66.0425033569336])
        expected = {**legacy, "points": {**legacy["points"], "P17": [220, 72, 0, 66.0425033569336]}}
        self.submit("WAITING", [2, 1])
        self.station.store.picked(1)
        before = self.station.state()
        with self.station.store.db:
            self.station.store.db.execute("PRAGMA user_version=8")
            self.station.store.db.execute("UPDATE settings SET config=? WHERE id=1", (json.dumps(legacy),))
        self.restart()
        after = self.station.state()
        self.assertEqual(after["config"], expected)
        self.assertEqual(after["queue"], before["queue"])
        self.assertEqual(after["next_points"], before["next_points"])
        self.assertEqual(self.station.store.config(), expected)

    def test_reteaching_sources_recomputes_p17_and_cleared_source_disables_move(self):
        config = self.station.state()["config"]
        config["points"].update(P11=[217, 68, -2, -116], P16=[352, 78, 74, -281],
                                P17=[300, 300, 300, 0])
        self.station.configure(config)
        self.restart()
        self.assertEqual(self.station.state()["config"]["points"]["P17"], [217, 68, -2, -281])
        for source in ("P11", "P16"):
            with self.subTest(source=source):
                self.station.configure({**config, "points": {**config["points"], source: None}})
                self.assertIsNone(self.station.state()["config"]["points"]["P17"])
                with self.assertRaises(StateConflict):
                    self.station.move_to_point("P17")

    def test_reused_paid_id_migrates_and_runs_new_slots_once_across_restart(self):
        previous = {"order_id": "ORD-001", "status": "paid", "timestamp": "2026-12-04T07:59:45Z", "slots": [5]}
        current = {**previous, "timestamp": "2026-12-06T08:34:04Z", "slots": [6, 1, 2, 1]}
        config = self.station.state()["config"]
        config["firebase_enabled"] = True
        self.station.configure(config)
        # Use the production v9 schema, whose order_id column was globally unique.
        db = self.station.store.db
        with db:
            db.execute("DROP TABLE IF EXISTS firebase_finishes")
            db.execute("DROP TABLE orders")
            db.execute("""CREATE TABLE orders (
                seq INTEGER PRIMARY KEY, order_id TEXT UNIQUE NOT NULL, source TEXT NOT NULL,
                payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
                item_index INTEGER NOT NULL DEFAULT 0, step TEXT NOT NULL DEFAULT '', point TEXT, error TEXT)""")
            db.execute("""INSERT INTO orders(seq, order_id, source, payload, status, item_index, step, point, error)
                          VALUES(12, 'ORD-001', 'firebase', ?, 'interrupted', 1, 'old pickup', 'P8', 'old fault')""",
                       (json.dumps(previous),))
            db.execute("""INSERT INTO orders(seq, order_id, source, payload, status)
                          VALUES(11, 'OLDER', 'firebase', ?, 'completed')""",
                       (json.dumps({**previous, "order_id": "OLDER"}),))
            db.execute("PRAGMA user_version=9")
        self.restart()
        archive = self.station.state()["history"][0]
        self.assertEqual((archive["seq"], archive["timestamp"], archive["status"]),
                         (12, previous["timestamp"], "interrupted"))
        self.assertEqual(self.station.state()["config"], config)
        self.assertFalse(self.station.store.enqueue(previous, "firebase"))
        self.assertIsNone(self.station.store.pending_firebase_finish())

        def respond(_request, timeout):
            return io.BytesIO(json.dumps(current).encode())

        with patch("backend.LATEST_URL", "https://example.invalid/latest.json"), patch("backend.urlopen", respond):
            self.station.start()
            finished = self.wait_state(lambda s: len(s["history"]) == 3)
            new, old, earlier = finished["history"]
            self.assertEqual(old, archive)
            self.assertEqual((earlier["order_id"], earlier["status"]), ("OLDER", "completed"))
            self.assertGreater(new["seq"], old["seq"])
            self.assertEqual((new["order_id"], new["timestamp"], new["status"], new["source"], new["slots"]),
                             ("ORD-001", current["timestamp"], "completed", "firebase", [6, 1, 2, 1]))
            self.assert_transfer_route(("P9", "P1", "P4", "P2"))
            self.restart()
            self.trace.clear()
            self.station.start()
            reloaded = self.wait_state(lambda s: s["firebase"]["last_seen"] == "ORD-001")
            self.assertEqual(reloaded["history"], finished["history"])
            self.assertEqual(reloaded["queue"], [])
            self.assertIsNone(reloaded["active"])
            self.assertIsNone(self.station.store.pending_firebase_finish())
            self.assertFalse(self.trace)
            self.station.stop()

    def test_ingress_dedup_preserves_untimed_and_dashboard_order_ids(self):
        order = {"order_id": "LEGACY", "status": "paid", "slots": [6]}
        store = self.station.store
        self.assertTrue(store.enqueue(order, "firebase"))
        self.assertFalse(store.enqueue({**order, "timestamp": "  "}, "firebase"))
        self.assertFalse(store.enqueue({**order, "timestamp": "2026-12-06T08:34:04Z"}, "firebase"))
        with self.assertRaises(StateConflict):
            self.submit("LEGACY", [2])

        self.submit("MANUAL", [3])
        self.assertFalse(store.enqueue({**order, "order_id": "MANUAL", "timestamp": "2026-12-06T08:34:04Z"},
                                       "firebase"))
        dated = {**order, "order_id": "DATED", "timestamp": "2026-12-06T09:00:00Z"}
        self.assertTrue(store.enqueue(dated, "firebase"))
        self.assertFalse(store.enqueue({**dated, "slots": [2, 5]}, "firebase"))
        self.assertFalse(store.enqueue({**order, "order_id": "DATED"}, "firebase"))

    def test_only_publishable_completed_orders_survive_restart_for_firebase_acknowledgement(self):
        payload = {"order_id": "ORD-001", "status": "paid", "timestamp": "2026-12-06T08:34:04Z",
                   "slots": [6, 1, 2, 1], "items": [{"slot": n} for n in (6, 1, 2, 1)]}
        store = self.station.store
        for index, (source, result, publish) in enumerate((
                ("firebase", "completed", False), ("firebase", "interrupted", True),
                ("firebase", "failed", True), ("dashboard", "completed", True))):
            self.assertTrue(store.enqueue({**payload, "order_id": f"OTHER-{index}"}, source))
            store.finish(store.claim()["seq"], result, publish=publish)
            self.assertIsNone(store.pending_firebase_finish())

        self.assertTrue(store.enqueue(payload, "firebase"))
        seq = store.claim()["seq"]
        store.finish(seq, "completed", publish=True)
        self.assertEqual(store.pending_firebase_finish(), (seq, payload))
        self.restart()
        self.assertEqual(self.station.store.pending_firebase_finish(), (seq, payload))
        self.station.store.ack_firebase_finish(seq)
        self.restart()
        self.assertIsNone(self.station.store.pending_firebase_finish())
        self.assertEqual(self.station.state()["history"][0]["status"], "completed")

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
