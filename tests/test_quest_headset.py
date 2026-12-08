import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from quest_headset import QuestModeSwitch, run_quest_supervisor


def frame(seq, y, *, stamp=None, **overrides):
    return dict(input_format="quest_sticks", status="ready", quest_y=y,
                control=dict(seq=seq, timestamp_ms=seq * 200 if stamp is None else stamp, estop=False), **overrides)


class QuestModeSwitchTests(unittest.TestCase):
    def test_fresh_high_activates_without_release_or_hold_timer(self):
        switch = QuestModeSwitch()
        self.assertIs(switch.update(frame(10, True, stamp=2000)), True)
        self.assertIs(switch.update(frame(10, True, stamp=2200)), True)
        self.assertIs(switch.update(frame(0, False, stamp=2400)), False)
        self.assertIs(switch.update(frame(0, True, stamp=2600)), True)

    def test_cached_invalid_and_estop_frames_cannot_grant(self):
        for kind in ("cached", "empty", "stale", "legacy", "missing_y", "estop", "backwards"):
            with self.subTest(kind=kind):
                switch = QuestModeSwitch()
                switch.update(frame(20, False))
                sample = frame(21, True)
                if kind == "cached":
                    sample = frame(100, True, stamp=4000)
                elif kind == "backwards":
                    sample = frame(19, True)
                elif kind in ("empty", "stale"):
                    sample["status"] = kind
                elif kind == "legacy":
                    sample["input_format"] = "legacy"
                elif kind == "missing_y":
                    sample.pop("quest_y")
                else:
                    sample["control"]["estop"] = True
                self.assertIsNone(switch.update(sample))
                self.assertIsNone(switch.update(frame(101, True, stamp=4000)))

    def test_true_waits_through_paid_until_finish_and_false_restores_order_mode(self):
        station = Mock()
        event = Mock()
        event.wait.return_value = None
        clock = [0]
        owner = [None]
        admitted = []
        stopped = []
        event.is_set.side_effect = lambda: clock[0] >= 20
        station.quest_stop_epoch.return_value = 0
        station.quest_session_id.side_effect = lambda: owner[0]
        station.quest_order_status.return_value = "finish"

        def read():
            clock[0] += 1
            return frame(clock[0], clock[0] < 18)

        def arm(**_):
            if clock[0] < 8:
                raise ValueError("paid")
            admitted.append(clock[0])
            owner[0] = "quest"

        def release(token, *, resume_orders):
            stopped.append((clock[0], token, resume_orders))
            owner[0] = None

        station.quest_sample.side_effect = read
        station.arm_quest.side_effect = arm
        station.release_quest.side_effect = release
        with patch("quest_headset.monotonic", side_effect=lambda: clock[0] * .2):
            run_quest_supervisor(station, event)
        self.assertEqual(len(admitted), 1)
        self.assertTrue(8 <= admitted[0] < 18)
        self.assertEqual(stopped, [(18, "quest", True)])

    def test_operator_stop_with_y_still_on_requires_off_then_on(self):
        switch = QuestModeSwitch()
        switch.update(frame(100, True, stamp=1230))
        with patch("quest_headset.time_ns", return_value=1240 * 1_000_000):
            switch.local_stop()
        self.assertIsNone(switch.update(frame(103, False, stamp=1239)))
        self.assertIsNone(switch.update(frame(0, True, stamp=1241)))
        self.assertIs(switch.update(frame(0, False, stamp=1242)), False)
        self.assertIs(switch.update(frame(0, True, stamp=1243)), True)

    def test_order_status_change_with_unhealthy_controls_never_restarts_orders(self):
        for status, sample, resume in (("paid", frame(1, True), True), ("pending", frame(1, True), False),
                                      (None, frame(1, True), False), ("paid", {"status": "stale"}, False)):
            with self.subTest(status=status, sample=sample):
                event = Mock()
                event.is_set.return_value = False
                station = Mock()
                station.quest_session_id.return_value = "active"
                station.quest_order_status.return_value = status
                station.quest_sample.return_value = sample
                station.release_quest.side_effect = lambda *_a, **_k: setattr(event.is_set, "return_value", True)
                run_quest_supervisor(station, event)
                station.release_quest.assert_called_once_with("active", resume_orders=resume)
                station.arm_quest.assert_not_called()

    def test_stop_frame_seen_only_by_supervisor_faults_owner_before_order_check(self):
        estop = frame(37, True)
        estop["control"]["estop"] = True
        stamp = estop["control"]["timestamp_ms"]
        for sample in (estop, {"status": "untracked", "timestamp_ms": stamp, "control": None}):
            with self.subTest(status=sample["status"]):
                event = Mock()
                event.is_set.return_value = False
                event.wait.side_effect = lambda _delay: setattr(event.is_set, "return_value", True)
                station = Mock()
                station.quest_session_id.return_value = "quest-owner"
                station.quest_sample.return_value = sample
                run_quest_supervisor(station, event)
                station.fault_quest.assert_called_once()
                self.assertEqual(station.fault_quest.call_args.args[:2], ("quest-owner", stamp))
                station.quest_order_status.assert_not_called()
                station.release_quest.assert_not_called()


if __name__ == "__main__":
    unittest.main()
