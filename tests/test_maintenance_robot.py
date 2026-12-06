import math
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import maintenance_robot as maintenance


class FakeMG400:
    def __init__(self):
        self.measured = (200.0, 70.0, 80.0, 10.0)
        self.moves = []
        self.outputs = []
        self.halted = threading.Event()
        self.closed = False
        self.block = False
        self.cancel_called = threading.Event()
        self.finish_step = threading.Event()

    def open(self):
        pass

    def close(self):
        self.closed = True

    def halt(self):
        self.halted.set()
        self.finish_step.set()

    def cancel_jog(self):
        self.cancel_called.set()
        self.block = False
        self.finish_step.set()

    def queue_jog(self, pose, speed_percent, *, cancelled):
        if cancelled.is_set():
            return False
        self.moves.append(("Jog", tuple(pose), speed_percent))
        if not self.block:
            self.measured = tuple(pose)
        return True

    def pose(self):
        return self.measured

    def move(self, kind, pose, speed_percent, *, cancelled=None):
        if cancelled is not None and cancelled.is_set():
            return
        self.moves.append((kind, pose, speed_percent))
        if self.block:
            if not self.finish_step.wait(3):
                raise AssertionError("watchdog failed to interrupt Sync")
            if self.halted.is_set():
                raise RuntimeError("motion interrupted")
            # The stopped increment may end between its start and target.
            self.measured = tuple((a + b) / 2 for a, b in zip(self.measured, pose))
            self.block = False
            return
        self.measured = tuple(pose)

    def output(self, channel, on):
        self.outputs.append((channel, on))


class PhysicalMaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.robot = FakeMG400()
        self.seq = 0
        self.axes = dict.fromkeys(("x", "y", "z", "r"), 0)
        short_period = patch.object(maintenance, "STEP_PERIOD", 0.01)
        short_period.start()
        self.addCleanup(short_period.stop)

    def command(self, **overrides):
        self.seq += 1
        return {"seq": self.seq, "timestamp_ms": time.time_ns() // 1_000_000,
                "mode": "jog", "clutch": False, "estop": False, "home": False, "suction": False,
                "speed_pct": 20, "jog": dict(self.axes), "hand_mm": {**self.axes, "calibrated": True}, **overrides}

    def until(self, predicate, timeout=2):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if predicate():
                return
            time.sleep(0.004)
        self.fail("timeout waiting for maintenance state")

    def start(self, source="local", remote=None, home=None, *, headset_owned=False):
        session = maintenance.PhysicalMaintenance(self.robot, remote, source=source, home_pose=home,
                                                 headset_owned=headset_owned)
        worker = threading.Thread(target=session.run)
        worker.start()
        def close():
            session.stop()
            worker.join(3)
            self.assertFalse(worker.is_alive())
        self.addCleanup(close)
        self.until(lambda: session.status()["phase"] == "ready")
        return session

    def test_headset_owner_releases_to_neutral_then_controls_jog_and_valve_without_browser(self):
        moving, trigger, y = threading.Event(), threading.Event(), threading.Event()
        y.set()
        moving.set()
        trigger.set()
        def remote():
            return {"status": "ready", "input_format": "quest_sticks", "quest_y": y.is_set(),
                    "control": self.command(jog={**self.axes, "x": int(moving.is_set())}, suction=trigger.is_set())}

        session = self.start("firebase", remote, headset_owned=True)
        with self.assertRaises(ValueError):
            session.permit(True, 0)
        self.until(lambda: session.status()["accepted_mode"] == "jog")
        self.assertTrue(session.status()["headset_owned"])
        # Turning Y on while steering or gripping the trigger cannot start either.
        self.until(lambda: session.command and session.command["suction"])
        self.assertFalse(session.neutral_seen)
        self.assertEqual(self.robot.outputs, [])
        self.assertEqual(self.robot.moves, [])
        moving.clear()
        trigger.clear()
        self.until(lambda: session.neutral_seen)
        moving.set()
        self.until(lambda: self.robot.moves)
        moving.clear()
        self.until(lambda: self.robot.cancel_called.is_set() and session.jog_stream is None)
        trigger.set()
        self.until(lambda: session.status()["suction"] is True)
        trigger.clear()
        self.until(lambda: session.status()["suction"] is False)
        self.assertEqual(self.robot.outputs, [(9, True), (9, False), (10, True), (10, False)])
        self.assertFalse(session.ending.is_set())
        y.clear()
        self.until(lambda: self.robot.closed)
        self.assertTrue(session.status()["quest_requested_exit"])
        self.assertEqual(session.status()["phase"], "stopped")
        self.assertTrue(self.robot.halted.is_set())

    def test_headset_owner_requires_both_new_sequence_and_new_capture_for_lease(self):
        with self.assertRaises(ValueError):
            maintenance.PhysicalMaintenance(self.robot, None, source="local", headset_owned=True)
        session = maintenance.PhysicalMaintenance(self.robot, None, source="firebase", headset_owned=True)
        session.entry = self.robot.pose()
        with patch.object(maintenance, "time_ns") as clock, patch.object(maintenance, "monotonic") as ticking:
            base = session.start_ms
            capture = base + 300
            session.permit_ms = base
            ticking.return_value = 100
            session.operator_deadline = 104
            clock.return_value = capture * 1_000_000
            session._accept(self.command(timestamp_ms=capture), raw_sticks=True, quest_y=True)
            self.assertTrue(session.neutral_seen)
            deadline = session.operator_deadline
            ticking.return_value = 100.2
            clock.return_value += 200_000_000
            session._accept(self.command(timestamp_ms=capture), raw_sticks=True, quest_y=False)
            session._accept(self.command(seq=session.seq, timestamp_ms=capture + 200), raw_sticks=True, quest_y=False)
            self.assertEqual(session.operator_deadline, deadline)
            self.assertFalse(session.ending.is_set())
            ticking.return_value = deadline
            session._accept(self.command(timestamp_ms=capture + 201), raw_sticks=True, quest_y=False)
            self.assertTrue(session.ending.is_set())
            self.assertFalse(session.error)
            self.assertFalse(session.status()["quest_requested_exit"])

    def test_headset_owner_ends_on_feed_loss_legacy_tracking_or_estop(self):
        for condition in ("stale", "empty", "clock_ahead", "unavailable", "untracked", "legacy", "estop", "missing-y"):
            with self.subTest(condition=condition):
                self.robot = FakeMG400()
                change = threading.Event()
                def remote():
                    if change.is_set() and condition == "unavailable":
                        raise OSError("offline")
                    if change.is_set() and condition in ("stale", "empty", "clock_ahead", "untracked"):
                        return {"status": condition}
                    return {"status": "ready", "control": self.command(estop=change.is_set() and condition == "estop"),
                            "quest_y": None if change.is_set() and condition == "missing-y" else not change.is_set(),
                            "input_format": "legacy" if change.is_set() and condition == "legacy" else "quest_sticks"}

                session = self.start("firebase", remote, headset_owned=True)
                self.until(lambda: session.neutral_seen)
                change.set()
                self.until(lambda: self.robot.closed)
                self.assertTrue(self.robot.halted.is_set())
                clean = condition in ("stale", "empty", "clock_ahead", "unavailable")
                self.assertEqual(session.status()["phase"], "stopped" if clean else "fault")
                self.assertFalse(session.status()["quest_requested_exit"])
                session._accept(self.command(jog={**self.axes, "x": 1}), raw_sticks=True)
                self.assertEqual(self.robot.moves, [])
                self.assertEqual(self.robot.outputs, [])

    def test_jog_needs_postarm_neutral_release_and_never_replays_a_packet(self):
        session = self.start()
        held = dict(clutch=True, jog={**self.axes, "x": 0.5})
        session.submit(self.command(**held))
        session.submit(self.command(timestamp_ms=session.start_ms - 50))
        time.sleep(0.03)
        self.assertEqual(self.robot.moves, [])
        session.submit(self.command())
        command = self.command(**held)
        session.submit(command)
        self.until(lambda: self.robot.moves)
        self.assertEqual(self.robot.moves[0], ("Jog", (204, 70, 80, 10), 47))
        session.submit(self.command())
        self.until(lambda: session.status()["phase"] == "ready")
        count = len(self.robot.moves)
        session.submit(command)
        time.sleep(0.04)
        self.assertEqual(len(self.robot.moves), count)
        self.assertEqual(session.status()["jog_speed_pct"], 0)
        self.assertEqual(self.robot.outputs, [])

    def test_deadband_speed_mapping_and_cartesian_normalization(self):
        for x, value in ((0, 0), (.09999, 0), (.1, 20), (-.25, 30), (.55, 50), (.775, 65), (1, 80)):
            with self.subTest(x=x):
                direction, speed = maintenance.jog_velocity({**self.axes, "x": x})
                self.assertEqual(speed, value)
                self.assertEqual(direction[0], math.copysign(1, x) if speed else 0)
        direction, speed = maintenance.jog_velocity({**self.axes, "x": .33, "y": -.44, "r": .275})
        self.assertEqual(speed, 50)
        for actual, expected in zip(direction, (.6, -.8, 0, .5)):
            self.assertAlmostEqual(actual, expected)
        direction, speed = maintenance.jog_velocity(dict.fromkeys(self.axes, 1))
        self.assertEqual(speed, 80)
        self.assertAlmostEqual(math.hypot(*direction[:3]), 1)
        self.assertEqual(maintenance.jog_velocity({**self.axes, "r": -.1}), ((0, 0, 0, -1), 20))

    def test_prefill_and_feedback_bound_in_translation_and_wrist(self):
        for axis in ("x", "r"):
            with self.subTest(axis=axis):
                self.robot.block = True
                session = self.start()
                origin = self.robot.pose()
                start_count = len(self.robot.moves)
                session.submit(self.command())
                session.submit(self.command(clutch=True, jog={**self.axes, axis: 1}))
                self.until(lambda: len(self.robot.moves) == start_count + 2)
                time.sleep(.055)
                steps = self.robot.moves[start_count:]
                self.assertEqual(len(steps), 2)
                offset = maintenance.AXES.index(axis)
                self.assertEqual([row[1][offset]-origin[offset] for row in steps], [4, 8])
                self.assertEqual(session.status()["pose"], origin)
                self.assertEqual(session.status()["jog_speed_pct"], 80)
                self.robot.measured = steps[0][1]
                self.until(lambda: len(self.robot.moves) == start_count + 3)
                self.assertEqual(self.robot.moves[-1][1][offset]-origin[offset], 12)
                session.stop()
                self.until(lambda: session.status()["phase"] == "stopped")

    def test_frozen_feedback_faults_without_queue_growth(self):
        self.robot.block = True
        with patch.object(maintenance, "MOVE_TIMEOUT", .15):
            session = self.start()
            session.submit(self.command())
            session.submit(self.command(clutch=True, jog={**self.axes, "r": -.7}))
            self.until(lambda: self.robot.closed)
            self.assertTrue(self.robot.halted.is_set())
            self.assertEqual(len(self.robot.moves), 2)
            self.assertEqual(session.status()["phase"], "fault")
            self.assertEqual(session.status()["jog_speed_pct"], 0)

    def test_mixed_translation_and_wrist_reject_off_path_feedback(self):
        stream = maintenance.JogStream((0, 0, 0, 0))
        direction = (1, 0, 0, .5)
        for _ in range(2):
            stream.points.append(stream.next_point(direction, stream.head_start))
        self.assertFalse(stream.advance((4, 2, 0, 2)))
        self.assertFalse(stream.advance((4, 0, 0, 0)))
        self.assertTrue(stream.advance((4, 0, 0, 2)))

    def test_held_stick_changes_requested_speed_in_flight(self):
        session = self.start()
        session.submit(self.command())
        for magnitude, speed in ((.1, 20), (.55, 50), (1, 80), (.25, 30)):
            session.submit(self.command(clutch=True, jog={**self.axes, "x": magnitude}, speed_pct=10))
            self.until(lambda: session.status()["jog_speed_pct"] == speed)
            self.assertEqual(self.robot.moves[-1][2], speed)
        self.assertFalse(self.robot.cancel_called.is_set())
        self.assertTrue(all(kind == "Jog" for kind, _, _ in self.robot.moves))

    def test_wrapped_measured_wrist_stops_without_refilling(self):
        self.robot.block = True
        self.robot.measured = (200, 70, 80, 178)
        session = self.start()
        session.submit(self.command())
        session.submit(self.command(clutch=True, jog={**self.axes, "r": 1}))
        self.until(lambda: len(self.robot.moves) == 2)
        self.robot.measured = (200, 70, 80, -178)
        self.until(lambda: session.status()["phase"] == "fault")
        self.assertTrue(self.robot.halted.is_set())
        self.assertEqual(len(self.robot.moves), 2)
        self.assertEqual(session.status()["jog_speed_pct"], 0)

    def test_held_jog_passes_old_fence_and_steers_into_hand_at_measured_pose(self):
        session = self.start()
        origin = self.robot.pose()
        session.submit(self.command())
        session.submit(self.command(clutch=True, jog={**self.axes, "x": 1}))
        self.until(lambda: self.robot.pose()[0] >= origin[0] + 40)
        session.submit(self.command(clutch=True, jog={**self.axes, "y": -0.5}))
        self.until(lambda: self.robot.pose()[1] <= origin[1] - 3)
        session.submit(self.command(mode="hand"))
        self.until(lambda: session.status()["phase"] == "ready")
        time.sleep(.005)
        session.submit(self.command(mode="hand"))
        resting = self.robot.pose()
        session.submit(self.command(mode="hand", clutch=True))
        self.until(lambda: session.anchor is not None)
        self.assertEqual(self.robot.pose(), resting)
        session.submit(self.command(mode="hand", clutch=True, speed_pct=80,
                                    hand_mm={**self.axes, "x": 100, "calibrated": True}))
        self.until(lambda: self.robot.pose()[0] >= resting[0] + maintenance.TRAVEL_LIMIT)
        self.assertEqual(self.robot.pose(), (resting[0] + maintenance.TRAVEL_LIMIT, *resting[1:]))

    def test_centered_jog_flushes_both_targets_and_demands_fresh_center(self):
        self.robot.block = True
        session = self.start()
        direction = dict(clutch=True, jog={**self.axes, "x": 1})
        session.submit(self.command())
        session.submit(self.command(**direction))
        self.until(lambda: len(self.robot.moves) == 2)
        session.submit(self.command(clutch=True, jog={**self.axes, "x": .09}))
        self.assertTrue(self.robot.cancel_called.wait(.25))
        self.until(lambda: session.status()["phase"] == "ready")
        self.assertTrue(session.status()["centering_jog"])
        self.assertEqual(session.status()["jog_speed_pct"], 0)
        session.submit(self.command(**direction))
        time.sleep(.03)
        self.assertEqual(len(self.robot.moves), 2)
        session.submit(self.command(clutch=True))
        self.assertTrue(session.neutral_seen)
        stopped = self.robot.pose()
        session.submit(self.command(clutch=True, jog={**self.axes, "z": .55}))
        self.until(lambda: len(self.robot.moves) > 2)
        self.assertEqual(self.robot.moves[2], ("Jog", (stopped[0], stopped[1], stopped[2]+4, stopped[3]), 50))

    def test_reversal_flushes_before_new_path_from_measured_pose(self):
        self.robot.block = True
        session = self.start()
        session.submit(self.command())
        session.submit(self.command(clutch=True, jog={**self.axes, "x": 1}))
        self.until(lambda: len(self.robot.moves) == 2)
        observed, allow = threading.Event(), threading.Event()
        flush = self.robot.cancel_jog
        def delayed_flush():
            observed.set()
            if not allow.wait(.5):
                raise RuntimeError("unconfirmed flush")
            flush()
        with patch.object(self.robot, "cancel_jog", side_effect=delayed_flush):
            try:
                session.submit(self.command(clutch=True, jog={**self.axes, "x": -.8}))
                self.assertTrue(observed.wait(.25))
                session.submit(self.command(clutch=True, jog={**self.axes, "y": -.55}))
                self.assertEqual(len(self.robot.moves), 2)
            finally:
                allow.set()
            self.until(lambda: len(self.robot.moves) > 2)
        self.assertEqual(self.robot.moves[2], ("Jog", (200, 66, 80, 10), 50))

    def test_release_while_first_queue_call_pending_prevents_late_enqueue(self):
        session = self.start()
        started, resume = threading.Event(), threading.Event()
        queue = self.robot.queue_jog
        def delayed_queue(pose, speed_percent, *, cancelled):
            started.set()
            if not resume.wait(.5):
                raise RuntimeError("queue did not return")
            return queue(pose, speed_percent, cancelled=cancelled)
        with patch.object(self.robot, "queue_jog", side_effect=delayed_queue):
            try:
                session.submit(self.command())
                session.submit(self.command(clutch=True, jog={**self.axes, "x": 1}))
                self.assertTrue(started.wait(.25))
                session.submit(self.command())
                session.submit(self.command(clutch=True))
                session.submit(self.command(clutch=True, jog={**self.axes, "x": 1}))
            finally:
                resume.set()
            self.until(lambda: session.status()["phase"] == "ready")
            self.assertEqual(self.robot.moves, [])
            self.assertEqual(session.status()["moves_sent"], 0)
            self.assertFalse(session.neutral_seen)
            self.assertFalse(session.status()["centering_jog"])

    def test_distant_taught_home_steps_stop_at_grip_release_then_recenter_free_jog(self):
        origin = self.robot.pose()
        home = (260, 70, 80, 365)
        session = self.start(home=home)
        session.submit(self.command())
        def hold_home_until_release_point():
            session.submit(self.command(clutch=True, home=True, speed_pct=40))
            return self.robot.measured[0] >= 239

        self.until(hold_home_until_release_point)
        session.submit(self.command())
        self.assertGreater(self.robot.measured[0], origin[0] + maintenance.TRAVEL_LIMIT)
        previous = origin
        for kind, point, speed in self.robot.moves:
            self.assertEqual((kind, speed), ("MovL", 40))
            self.assertLessEqual(math.dist(point[:3], previous[:3]), 1.00001)
            self.assertLessEqual(abs(point[3] - previous[3]), 1.00001)
            previous = point
        self.assertLess(previous[3], origin[3])  # nearest equivalent to the taught angle
        time.sleep(0.04)
        stopped = self.robot.measured
        self.assertLess(stopped[0], home[0])
        session.submit(self.command(clutch=True, jog={**self.axes, "x": 1}))
        self.until(lambda: self.robot.measured != stopped)
        self.assertGreater(self.robot.measured[0], stopped[0])

    def test_uncalibrated_hand_freezes_and_calibrated_hand_anchors_to_measured_pose(self):
        session = self.start()
        def hand(x, calibrated=True, held=True):
            session.submit(self.command(mode="hand", clutch=held,
                                        hand_mm={**self.axes, "x": x, "calibrated": calibrated}))
        hand(0, held=False)
        hand(124, calibrated=False)
        time.sleep(0.03)
        hand(125)
        self.until(lambda: session.anchor is not None)
        self.assertEqual(self.robot.moves, [])
        hand(150)
        self.until(lambda: self.robot.moves)
        self.assertEqual(self.robot.moves[0][1], (200.5, 70, 80, 10))

    def test_held_home_reaches_saved_p13_beyond_free_jog_limits(self):
        home = (238, 74, 80, 28)
        session = self.start(home=home)
        session.submit(self.command())
        self.assertEqual(session.status()["home"], home)
        session.submit(self.command(clutch=True, home=True, speed_pct=40))
        self.until(lambda: math.dist(self.robot.measured, home) < 0.001)
        count = len(self.robot.moves)
        self.assertGreater(count, 30)
        time.sleep(0.04)
        self.assertEqual(len(self.robot.moves), count)

    def test_suction_only_on_requested_transition_and_release_does_not_drop(self):
        session = self.start()
        session.submit(self.command())
        session.submit(self.command(clutch=True, suction=True))
        self.until(lambda: self.robot.outputs == [(9, True)])
        session.submit(self.command(suction=True))
        self.until(lambda: session.status()["suction"] is True)
        self.assertEqual(self.robot.outputs, [(9, True), (9, False)])
        session.submit(self.command(clutch=True))
        self.until(lambda: self.robot.outputs[-1] == (10, False))
        self.assertEqual(self.robot.outputs, [(9, True), (9, False), (10, True), (10, False)])

    def test_raw_trigger_pulses_once_per_edge_at_rest_without_grip(self):
        trigger = threading.Event()
        trigger.set()  # Already held as the station is armed.
        remote = lambda: {"status": "ready", "input_format": "quest_sticks",
                          "control": self.command(suction=trigger.is_set())}
        session = self.start("firebase", remote)
        session.permit(False, 0)
        session.permit(True, 1)
        self.until(lambda: session.command and session.command["suction"])
        self.assertFalse(session.neutral_seen)
        self.assertEqual(self.robot.outputs, [])

        trigger.clear()
        self.until(lambda: session.neutral_seen)
        self.assertEqual(self.robot.outputs, [])
        session.permit(True, 2)
        trigger.set()
        self.until(lambda: session.status()["suction"] is True)
        self.assertFalse(session.status()["accepted_clutch"])
        self.assertEqual(self.robot.outputs, [(9, True), (9, False)])
        session.permit(True, 3)
        trigger.clear()
        self.until(lambda: session.status()["suction"] is False)
        self.assertEqual(self.robot.outputs, [(9, True), (9, False), (10, True), (10, False)])
        self.assertEqual(self.robot.moves, [])

    def test_lost_raw_trigger_and_recovery_do_not_release_a_held_item(self):
        trigger, offline = threading.Event(), threading.Event()
        def remote():
            if offline.is_set():
                return {"status": "unavailable"}
            return {"status": "ready", "input_format": "quest_sticks", "control": self.command(suction=trigger.is_set())}

        session = self.start("firebase", remote)
        session.permit(False, 0)
        session.permit(True, 1)
        self.until(lambda: session.neutral_seen)
        session.permit(True, 2)
        trigger.set()
        self.until(lambda: session.status()["suction"] is True)
        session.permit(True, 3)
        offline.set()
        self.until(lambda: session.status()["phase"] == "waiting_feed")
        offline.clear()
        trigger.clear()  # This is the new neutral baseline after the outage.
        self.until(lambda: session.neutral_seen)
        session.stop()
        self.until(lambda: self.robot.closed)
        self.assertEqual(self.robot.outputs, [(9, True), (9, False)])

    def test_raw_trigger_during_center_brake_pulses_after_idle_confirmation(self):
        moving, trigger = threading.Event(), threading.Event()
        def remote():
            return {"status": "ready", "input_format": "quest_sticks", "control": self.command(
                jog={**self.axes, "x": float(moving.is_set())}, suction=trigger.is_set())}

        self.robot.block = True
        session = self.start("firebase", remote)
        session.permit(False, 0)
        session.permit(True, 1)
        self.until(lambda: session.neutral_seen)
        session.permit(True, 2)
        moving.set()
        self.until(lambda: len(self.robot.moves) == maintenance.JOG_LOOKAHEAD)
        braking, resume = threading.Event(), threading.Event()
        cancel = self.robot.cancel_jog
        def confirm_idle():
            braking.set()
            if not resume.wait(.8):
                raise RuntimeError("test failed to confirm stop")
            cancel()
        with patch.object(self.robot, "cancel_jog", side_effect=confirm_idle):
            moving.clear()
            try:
                self.assertTrue(braking.wait(.5))
                seq = session.seq
                trigger.set()
                self.until(lambda: session.seq >= seq + 2)
                self.assertEqual(self.robot.outputs, [])
                session.permit(True, 3)
            finally:
                resume.set()
            self.until(lambda: session.status()["suction"] is True)
            self.assertEqual(self.robot.outputs, [(9, True), (9, False)])

    def test_estop_interrupts_blocking_sync_and_latches(self):
        self.robot.block = True
        session = self.start(home=(230, 70, 80, 10))
        session.submit(self.command())
        session.submit(self.command(clutch=True, home=True))
        self.until(lambda: self.robot.moves)
        session.submit(self.command(estop=True))
        self.until(lambda: self.robot.closed)
        self.assertTrue(self.robot.halted.is_set())
        self.assertEqual(session.status()["phase"], "fault")
        session.submit(self.command(clutch=True))
        self.assertEqual(len(self.robot.moves), 1)

    def test_duplicate_local_commands_do_not_renew_deadman(self):
        with patch.object(maintenance, "LEASE", 0.12):
            session = self.start()
            session.submit(self.command())
            command = self.command(clutch=True, jog={**self.axes, "r": 1})
            for _ in range(10):
                session.submit(command)
                time.sleep(0.02)
            self.assertTrue(self.robot.halted.is_set())
            self.assertEqual(session.status()["phase"], "fault")

    def test_grip_release_flushes_queue_and_requires_new_neutral_and_grip(self):
        self.robot.block = True
        session = self.start()
        jog = dict(clutch=True, jog={**self.axes, "r": 1})
        session.submit(self.command())
        session.submit(self.command(**jog))
        self.until(lambda: len(self.robot.moves) == maintenance.JOG_LOOKAHEAD)
        pending_count = len(self.robot.moves)
        stamp_before_cancel = self.command()["timestamp_ms"]
        session.submit(self.command())
        session.submit(self.command(**jog))  # Already held while the previous step is being stopped.
        self.assertTrue(self.robot.cancel_called.wait(0.6))
        self.until(lambda: session.status()["phase"] == "ready" and not self.robot.block)
        self.assertFalse(session.status()["neutral_seen"])
        session.submit(self.command(timestamp_ms=stamp_before_cancel))
        self.assertFalse(session.status()["neutral_seen"])
        session.submit(self.command(**jog))
        time.sleep(0.04)
        self.assertEqual(len(self.robot.moves), pending_count)
        self.assertFalse(self.robot.halted.is_set())
        self.assertFalse(self.robot.closed)
        self.assertEqual(session.status()["pose"], self.robot.pose())
        stopped_r = self.robot.pose()[3]
        session.submit(self.command())
        session.submit(self.command(**jog))
        self.until(lambda: len(self.robot.moves) > pending_count)
        session.submit(self.command())
        self.assertAlmostEqual(self.robot.moves[pending_count][1][3], stopped_r + maintenance.JOG_SEGMENT)
        self.assertFalse(self.robot.outputs)

    def test_grip_release_with_unconfirmed_cancel_faults_and_rejects_new_grip(self):
        self.robot.block = True
        session = self.start(home=(250, 100, 50, 33))
        session.submit(self.command())
        session.submit(self.command(clutch=True, home=True))
        self.until(lambda: self.robot.moves)
        with patch.object(self.robot, "cancel_jog", side_effect=RuntimeError("controller reset unconfirmed")) as cancel:
            session.submit(self.command())
            self.until(lambda: self.robot.closed)
            cancel.assert_called_once()
        self.assertTrue(self.robot.halted.is_set())
        self.assertEqual(session.status()["phase"], "fault")
        session.submit(self.command())
        session.submit(self.command(clutch=True, home=True))
        self.assertEqual(len(self.robot.moves), 1)

    def test_loss_of_heartbeat_after_cancel_still_closes_session(self):
        self.robot.block = True
        with patch.object(maintenance, "LEASE", 0.40):
            session = self.start()
            session.submit(self.command())
            session.submit(self.command(clutch=True, jog={**self.axes, "x": 1}))
            self.until(lambda: len(self.robot.moves) == maintenance.JOG_LOOKAHEAD)
            session.submit(self.command())
            self.assertTrue(self.robot.cancel_called.wait(0.35))
            self.until(lambda: session.status()["phase"] == "ready" and not self.robot.block)
            self.until(lambda: self.robot.halted.is_set())
        self.until(lambda: self.robot.closed)
        self.assertEqual(len(self.robot.moves), maintenance.JOG_LOOKAHEAD)
        self.assertEqual(session.status()["phase"], "fault")

    def test_estop_during_jog_cancellation_wins_over_late_reset_confirmation(self):
        self.robot.block = True
        session = self.start()
        session.submit(self.command())
        session.submit(self.command(clutch=True, jog={**self.axes, "z": 1}))
        self.until(lambda: len(self.robot.moves) == maintenance.JOG_LOOKAHEAD)
        cancelling, confirm = threading.Event(), threading.Event()

        def late_confirmation():
            cancelling.set()
            if not confirm.wait(1):
                raise RuntimeError("cancel confirmation timed out")
            self.robot.finish_step.set()

        with patch.object(self.robot, "cancel_jog", side_effect=late_confirmation):
            session.submit(self.command())
            self.assertTrue(cancelling.wait(0.6))
            try:
                session.submit(self.command(estop=True))
                self.assertTrue(self.robot.halted.wait(0.3))
            finally:
                confirm.set()
            self.until(lambda: self.robot.closed)
        self.assertIn("E-stop", session.status()["message"])
        self.assertEqual(session.status()["phase"], "fault")
        self.assertEqual(len(self.robot.moves), maintenance.JOG_LOOKAHEAD)

    def test_reset_acknowledgement_without_sync_still_trips_move_deadline(self):
        self.robot.block = True
        with patch.object(maintenance, "MOVE_TIMEOUT", 0.45):
            session = self.start(home=(235, 80, 60, 12))
            session.submit(self.command())
            session.submit(self.command(clutch=True, home=True))
            self.until(lambda: self.robot.moves)
            # Dashboard reports a successful reset. Motion Sync never returns until halt.
            with patch.object(self.robot, "cancel_jog", side_effect=self.robot.cancel_called.set):
                session.submit(self.command())
                self.assertTrue(self.robot.cancel_called.wait(0.34))
                session.submit(self.command())
                session.submit(self.command(clutch=True, home=True))
                self.until(lambda: self.robot.closed)
        self.assertTrue(self.robot.halted.is_set())
        self.assertEqual(session.status()["phase"], "fault")
        self.assertIn("MG400", session.status()["message"])
        self.assertEqual(len(self.robot.moves), 1)

    def test_firebase_needs_independent_permit_and_new_remote_grip(self):
        remote = {"status": "ready", "control": self.command(clutch=True, jog={**self.axes, "z": 1})}
        session = self.start("firebase", lambda: remote)
        session.permit(False, 0)
        time.sleep(.10)
        self.assertEqual(self.robot.moves, [])
        session.permit(True, 1)
        remote["control"] = self.command(clutch=True, jog={**self.axes, "z": 1})
        self.until(lambda: session.seq == self.seq)
        self.assertEqual(self.robot.moves, [])
        remote["control"] = self.command()
        self.until(lambda: session.neutral_seen)
        remote["control"] = self.command(clutch=True, jog={**self.axes, "z": 1})
        self.until(lambda: self.robot.moves)
        permit_expiry = session.operator_deadline
        session.permit(True, 1)
        self.assertEqual(session.operator_deadline, permit_expiry)
        remote["status"] = "unavailable"
        self.until(lambda: session.status()["phase"] == "waiting_feed")
        self.assertFalse(self.robot.closed)
        self.until(lambda: self.robot.closed)
        self.assertEqual(session.status()["phase"], "fault")
        self.assertIn("ผู้ควบคุม", session.status()["message"])

    def test_transient_feed_states_wait_while_permit_heartbeat_remains(self):
        remote = {"status": "ready", "control": self.command()}
        session = self.start("firebase", lambda: remote)
        session.permit(False, 0)
        session.permit(True, 1)
        remote["control"] = self.command()
        self.until(lambda: session.neutral_seen)
        for seq, status in enumerate(("stale", "empty", "clock_ahead", "unavailable", "stale"), start=2):
            with self.subTest(status=status):
                remote["status"] = status
                session.permit(True, seq)
                time.sleep(.11)
                self.assertEqual(session.status()["phase"], "waiting_feed")
                self.assertFalse(session.neutral_seen)
                self.assertEqual(self.robot.moves, [])
                self.assertEqual(self.robot.outputs, [])
                self.assertFalse(self.robot.halted.is_set())
        remote["status"] = "invalid"
        self.until(lambda: self.robot.closed)
        self.assertEqual(session.status()["phase"], "fault")

    def test_loss_cancels_blocked_home_in_waiting_without_replaying_it(self):
        remote = {"status": "ready", "control": self.command()}
        session = self.start("firebase", lambda: remote, home=(237, 75, 80, 12))
        session.permit(False, 0)
        session.permit(True, 1)
        remote["control"] = self.command()
        self.until(lambda: session.neutral_seen)
        self.robot.block = True
        remote["control"] = self.command(clutch=True, home=True)
        self.until(lambda: len(self.robot.moves) == 1)
        remote["status"] = "unavailable"
        self.assertTrue(self.robot.cancel_called.wait(.65))
        self.until(lambda: session.status()["phase"] == "waiting_feed")
        remote["status"] = "ready"
        for seq in range(2, 7):
            session.permit(True, seq)
            remote["control"] = self.command(clutch=True, home=True, suction=True)
            time.sleep(.08)
        self.assertFalse(session.neutral_seen)
        self.assertEqual(len(self.robot.moves), 1)
        self.assertEqual(self.robot.outputs, [])
        remote["control"] = self.command()
        self.until(lambda: session.neutral_seen)
        self.assertEqual(session.status()["phase"], "ready")
        self.assertEqual(len(self.robot.moves), 1)

    def test_one_frame_firebase_home_completes_with_fresh_grip_frames(self):
        gripping, request_home = threading.Event(), threading.Event()
        def read_remote():
            home = request_home.is_set()
            if home:
                request_home.clear()
            return {"status": "ready", "control": self.command(clutch=gripping.is_set(), home=home, speed_pct=40)}
        home = (237, 75, 80, 12)
        session = self.start("firebase", remote=read_remote, home=home)
        session.permit(False, 0)
        session.permit(True, 1)
        self.until(lambda: session.neutral_seen)
        gripping.set()
        request_home.set()
        self.until(lambda: bool(self.robot.moves) and session.command and not session.command["home"])
        self.assertLess(self.robot.measured[0], home[0])
        session.permit(True, 2)
        self.until(lambda: math.dist(self.robot.measured, home) < 0.001)
        self.until(lambda: not session.remote_home)

    def test_raw_home_requires_a_new_press_with_grip(self):
        remote = {"status": "ready", "input_format": "quest_sticks", "control": self.command()}
        session = self.start("firebase", lambda: remote, home=(237, 75, 80, 12))
        session.permit(False, 0)
        session.permit(True, 1)

        def send(**values):
            remote["control"] = self.command(**values)
            self.until(lambda: session.seq == remote["control"]["seq"])

        def stream_neutral():
            remote["control"] = self.command()
            return session.neutral_seen

        self.until(stream_neutral)
        session.permit(True, 2)
        send(home=True)
        send(home=True, clutch=True)
        self.assertFalse(session.remote_home)
        self.assertEqual(self.robot.moves, [])
        send(clutch=True)
        send(home=True, clutch=True)
        self.until(lambda: bool(self.robot.moves))
        self.assertEqual(self.robot.moves[0][0], "MovL")
        send()
        self.until(lambda: not session.remote_home)

    def test_fast_headset_neutral_captured_before_permit_cannot_arm_raw_jog(self):
        remote = {"status": "ready", "input_format": "quest_sticks", "control": self.command()}
        session = self.start("firebase", lambda: remote)
        session.permit(False, 0)
        # Capture a neutral frame just before the operator clicks, with a clock
        # 200 ms ahead. Only deliver it after the station grants permission.
        cached = self.command(timestamp_ms=time.time_ns() // 1_000_000 + 200)
        session.permit(True, 1)
        remote["control"] = cached
        self.until(lambda: session.seq == cached["seq"])
        self.assertFalse(session.neutral_seen)
        remote["control"] = self.command(timestamp_ms=cached["timestamp_ms"] + 5, jog={**self.axes, "x": 1})
        self.until(lambda: session.seq == remote["control"]["seq"])
        self.assertFalse(session.neutral_seen)
        self.assertEqual(self.robot.moves, [])

    def test_home_and_vacuum_wait_for_confirmed_jog_stop(self):
        for action in ("home", "suction"):
            with self.subTest(action=action):
                self.robot = FakeMG400()
                self.robot.block = True
                origin = self.robot.pose()
                home = (origin[0], origin[1] + 7, *origin[2:])
                session = self.start(home=home)
                pending, acknowledged = threading.Event(), threading.Event()
                cancel = self.robot.cancel_jog

                def confirm_idle():
                    pending.set()
                    if not acknowledged.wait(1):
                        raise RuntimeError("idle confirmation timed out")
                    cancel()

                with patch.object(self.robot, "cancel_jog", side_effect=confirm_idle):
                    session.submit(self.command())
                    session.submit(self.command(clutch=True, jog={**self.axes, "x": 1}))
                    self.until(lambda: len(self.robot.moves) == maintenance.JOG_LOOKAHEAD)
                    session.submit(self.command(clutch=True, **{action: True}))
                    try:
                        self.assertTrue(pending.wait(0.5))
                        self.assertEqual(len(self.robot.moves), maintenance.JOG_LOOKAHEAD)
                        self.assertEqual(self.robot.outputs, [])
                    finally:
                        acknowledged.set()
                    if action == "home":
                        self.until(lambda: len(self.robot.moves) > maintenance.JOG_LOOKAHEAD)
                        kind, target, _ = self.robot.moves[maintenance.JOG_LOOKAHEAD]
                        self.assertEqual(kind, "MovL")
                        self.assertEqual(target[0], origin[0])
                        self.assertGreater(target[1], origin[1])
                    else:
                        self.until(lambda: self.robot.outputs == [(9, True)])
                        self.assertEqual(len(self.robot.moves), maintenance.JOG_LOOKAHEAD)
                session.stop()
                self.until(lambda: self.robot.closed)

    def test_firebase_permit_loss_flushes_jog_and_requires_new_remote_neutral(self):
        self.robot.block = True
        remote = {"status": "ready", "control": self.command()}
        session = self.start("firebase", lambda: remote)
        session.permit(False, 0)
        session.permit(True, 1)
        remote["control"] = self.command()
        self.until(lambda: session.neutral_seen)
        held = dict(clutch=True, jog={**self.axes, "x": 1})
        remote["control"] = self.command(**held)
        self.until(lambda: len(self.robot.moves) == maintenance.JOG_LOOKAHEAD)
        session.permit(False, 2)
        self.assertTrue(self.robot.cancel_called.wait(0.4))
        self.until(lambda: session.status()["phase"] == "ready")
        session.permit(True, 3)
        time.sleep(0.003)
        remote["control"] = self.command(**held)
        self.until(lambda: session.seq == remote["control"]["seq"])
        self.assertFalse(session.neutral_seen)
        self.assertEqual(len(self.robot.moves), maintenance.JOG_LOOKAHEAD)
        remote["control"] = self.command()
        self.until(lambda: session.neutral_seen)
        remote["control"] = self.command(**held)
        self.until(lambda: len(self.robot.moves) > maintenance.JOG_LOOKAHEAD)

    def test_rounded_right_angle_refills_only_as_feedback_crosses_corner(self):
        self.robot.block = True
        session = self.start()
        x, y, z, r = self.robot.pose()
        session.submit(self.command())
        session.submit(self.command(clutch=True, jog={**self.axes, "x": 1}))
        self.until(lambda: len(self.robot.moves) == 2)
        session.submit(self.command(clutch=True, jog={**self.axes, "y": 1}))
        self.robot.measured = (x + 4, y, z, r)
        self.until(lambda: len(self.robot.moves) == 3)
        self.assertEqual(self.robot.moves[-1][1], (x + 8, y + 4, z, r))
        # A controller with CP enabled can leave the X leg without visiting the corner.
        self.robot.measured = (x + 6.8, y + 0.3, z, r)
        self.until(lambda: session.status()["pose"] == self.robot.measured)
        self.assertEqual(len(self.robot.moves), 3)
        self.robot.measured = (x + 7.7, y + 1.2, z, r)
        self.until(lambda: len(self.robot.moves) == 4)
        self.assertEqual(self.robot.moves[-1][1], (x + 8, y + 8, z, r))
        self.assertLessEqual(maintenance.pose_gap(self.robot.moves[-1][1], self.robot.measured), 8)
        time.sleep(maintenance.JOG_PERIOD * 3)
        self.assertEqual(len(self.robot.moves), 4)
        self.assertFalse(self.robot.cancel_called.is_set())

    def test_feedback_at_previously_queued_tail_can_refill_two_segments_at_once(self):
        self.robot.block = True
        session = self.start()
        origin_x = self.robot.pose()[0]
        session.submit(self.command())
        session.submit(self.command(clutch=True, jog={**self.axes, "x": 1}))
        self.until(lambda: len(self.robot.moves) == 2)
        self.robot.measured = self.robot.moves[-1][1]
        self.until(lambda: len(self.robot.moves) == 4)
        self.assertEqual([m[1][0] - origin_x for m in self.robot.moves], [4, 8, 12, 16])
        time.sleep(maintenance.JOG_PERIOD * 3)
        self.assertEqual(len(self.robot.moves), 4)
