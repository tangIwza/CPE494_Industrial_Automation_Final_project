import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import backend


class MaintenanceFeedTests(unittest.TestCase):
    now = 1_764_747_123_456
    url = "https://example.invalid/maintenance/control.json"

    def setUp(self):
        self.control = {
            "seq": 47, "timestamp_ms": self.now, "mode": "jog", "clutch": True,
            "estop": False, "home": False, "suction": True, "speed_pct": 20,
            "jog": {"x": 0, "y": 1, "z": -0.5, "r": 0},
            "hand_mm": {"x": 124.5, "y": -32, "z": 48.2, "r": 12, "calibrated": True},
        }
        for mocked in (patch.object(backend, "MAINTENANCE_URL", self.url),
                       patch.object(backend, "QUEST_CLOCK_LEAD_MS", 0),
                       patch.object(backend, "time_ns", return_value=self.now * 1_000_000)):
            mocked.start()
            self.addCleanup(mocked.stop)

    def snapshot(self, payload, *, physical=False):
        with patch.object(backend, "urlopen", return_value=io.BytesIO(json.dumps(payload).encode())):
            return backend.maintenance_snapshot(physical=physical)

    def raw_jog(self):
        # Shape of /maintenance/control in the Quest export, including the sender's
        # placeholder legacy controls. It does not include a hand_mm object.
        return {
            "seq": 5445, "timestamp_ms": self.now, "mode": "jog", "speed_pct": 20,
            "clutch": False, "home": False, "suction": False, "estop": False,
            "jog": {"x": 0, "y": 0, "z": 0, "r": 0},
            "left": {"tracked": True, "stick": {"x": -.3, "y": .8}, "grip": .5,
                     "trigger": 0, "btn_x": False, "btn_y": False, "btn_menu": False,
                     "stick_click": False},
            "right": {"tracked": True, "stick": {"x": -.7, "y": .4}, "trigger": .5,
                      "grip": 0, "btn_a": False, "btn_b": False, "stick_click": False},
        }

    def test_raw_sticks_and_buttons_take_precedence_in_jog(self):
        frame = self.raw_jog()
        for physical in (False, True):
            with self.subTest(physical=physical):
                result = self.snapshot(frame, physical=physical)
                self.assertEqual(result["status"], "ready")
                self.assertEqual(result["input_format"], "quest_sticks")
                cmd = result["control"]
                self.assertEqual(cmd["jog"], {"x": -.3, "y": .8, "z": .4, "r": -.7})
                self.assertEqual((cmd["seq"], cmd["timestamp_ms"]), (frame["seq"], self.now))
                self.assertEqual((cmd["clutch"], cmd["suction"], cmd["home"], cmd["estop"]),
                                 (True, True, False, False))
                self.assertFalse(cmd["hand_mm"]["calibrated"])
        frame.update(clutch=True, home=True, suction=True)
        frame["left"].update(grip=.499, trigger=1)
        frame["right"]["trigger"] = .499
        cmd = self.snapshot(frame)["control"]
        self.assertEqual((cmd["clutch"], cmd["suction"], cmd["home"]), (False, False, False))

    def test_raw_quest_sequence_is_optional_but_capture_time_is_required(self):
        for mode in ("jog", "hand"):
            frame = {**self.raw_jog(), "mode": mode, "hand_mm": self.control["hand_mm"]}
            frame["left"]["btn_y"] = True
            del frame["seq"]
            for fields in ({}, {"seq": 0}, {"seq": "unknown"}):
                with self.subTest(mode=mode, fields=fields):
                    result = self.snapshot({**frame, **fields}, physical=True)
                    self.assertEqual(result["status"], "ready")
                    self.assertIs(result["quest_y"], True)
                    self.assertEqual(result["control"]["seq"], 0 if fields.get("seq") == 0 else None)
            self.assertEqual(self.snapshot({**frame, "timestamp_ms": None}, physical=True)["status"], "invalid")
            self.assertEqual(self.snapshot({**frame, "timestamp_ms": self.now - 900}, physical=True)["status"], "stale")

    def test_headset_y_requires_boolean_in_fresh_tracked_raw_frame(self):
        frame = self.raw_jog()
        for value in (True, False):
            frame["left"]["btn_y"] = value
            self.assertIs(self.snapshot(frame, physical=True)["quest_y"], value)
        frame["left"]["btn_y"] = 1
        self.assertNotIn("quest_y", self.snapshot(frame, physical=True))
        del frame["left"]["btn_y"]
        self.assertNotIn("quest_y", self.snapshot(frame, physical=True))
        frame["left"].update(btn_y=True, tracked=False)
        self.assertNotIn("quest_y", self.snapshot(frame, physical=True))
        frame["left"]["tracked"] = True
        frame["timestamp_ms"] -= 1500
        self.assertNotIn("quest_y", self.snapshot(frame, physical=True))

    def test_raw_hand_uses_left_trigger_even_when_grip_and_root_clutch_disagree(self):
        frame = {**self.raw_jog(), "mode": "hand", "hand_mm": self.control["hand_mm"]}
        for trigger, expected in ((0, False), (.49, False), (.5, True), (1., True)):
            frame["clutch"] = not expected
            frame["left"].update(trigger=trigger, grip=int(not expected))
            for physical in (False, True):
                with self.subTest(trigger=trigger, physical=physical):
                    result = self.snapshot(frame, physical=physical)
                    self.assertEqual(result["status"], "ready")
                    self.assertIs(result["control"]["clutch"], expected)

    def test_raw_hand_optional_trigger_is_released_when_absent_and_validated_when_present(self):
        frame = {**self.raw_jog(), "mode": "hand", "clutch": True, "hand_mm": self.control["hand_mm"]}
        frame["left"]["grip"] = 1.0
        del frame["left"]["trigger"]
        sample = self.snapshot(frame, physical=True)
        self.assertEqual(sample["status"], "ready")
        self.assertFalse(sample["control"]["clutch"])
        self.assertEqual(sample["control"]["hand_mm"]["x"], frame["hand_mm"]["x"])
        for value in (None, True, False, "1", -.01, 1.01, float("nan"), float("inf")):
            with self.subTest(trigger=value):
                result = self.snapshot({**frame, "left": {**frame["left"], "trigger": value}}, physical=True)
                self.assertEqual(result["status"], "invalid")
                self.assertIsNone(result["control"])

    def test_raw_hand_reads_millimetres_and_keeps_stick_r_and_buttons(self):
        hand = {"x": 124.5, "y": -32.0, "z": 48.2, "r": 12.0, "calibrated": True}
        frame = {**self.raw_jog(), "mode": "hand", "hand_mm": hand}
        frame["right"]["pos"] = {"x": .257, "y": -.684, "z": .572}
        frame["right"]["rot"] = {"x": 5, "y": 12, "z": 300}
        frame["left"].update(btn_y=True, pos={"x": 1, "y": 2, "z": 3})
        for mode in ("jog", "hand"):
            frame["left"]["trigger"] = int(mode == "jog")
            frame["mode"] = mode
            for physical in (False, True):
                with self.subTest(mode=mode, physical=physical):
                    sample = self.snapshot(frame, physical=physical)
                    self.assertEqual(sample["status"], "ready")
                    self.assertEqual(sample["input_format"], "quest_sticks")
                    self.assertIs(sample["quest_y"], True)
                    cmd = sample["control"]
                    if mode == "hand":
                        self.assertEqual({axis: cmd["hand_mm"][axis] for axis in "xyz"},
                                         {axis: hand[axis] for axis in "xyz"})
                        self.assertIs(cmd["hand_mm"]["calibrated"], True)
                        self.assertEqual(cmd["hand_mm"]["r"], 0)
                    self.assertEqual(cmd["mode"], mode)
                    self.assertTrue(cmd["suction"])
                    self.assertEqual(cmd["jog"], {"x": -.3, "y": .8, "z": .4, "r": -.7} if mode == "jog"
                                     else {"x": 0, "y": 0, "z": 0, "r": -.7})
        del frame["left"]["stick"]
        del frame["right"]["stick"]["y"]
        frame["right"]["trigger"] = .49
        cmd = self.snapshot(frame)["control"]
        self.assertEqual(cmd["jog"]["r"], -.7)
        self.assertFalse(cmd["suction"])

    def test_raw_mode_is_required_even_when_left_trigger_is_present(self):
        frame = self.raw_jog()
        del frame["mode"]
        for trigger in (1., 0.):
            frame["left"]["trigger"] = trigger
            self.assertEqual(self.snapshot(frame)["status"], "invalid")
        frame["mode"] = "other"
        self.assertEqual(self.snapshot(frame)["status"], "invalid")

    def test_calibrated_hand_works_with_no_right_pos_in_raw_or_normalized_packet(self):
        for raw in (True, False):
            with self.subTest(raw=raw):
                hand = dict(self.control["hand_mm"])
                if raw:
                    hand.pop("r")
                sample = {**(self.raw_jog() if raw else self.control), "mode": "hand", "hand_mm": hand}
                control = self.snapshot(sample, physical=True)["control"]
                self.assertEqual([control["hand_mm"][a] for a in "xyz"], [124.5, -32, 48.2])
                self.assertIs(control["hand_mm"]["calibrated"], True)

    def test_raw_hand_never_recovers_missing_or_invalid_hand_mm_from_tracked_right_pos(self):
        frame = {**self.raw_jog(), "mode": "hand"}
        frame["right"]["pos"] = {"x": .5, "y": .6, "z": .7}
        base = self.control["hand_mm"]
        for hand in (None, {**base, "x": True}, {**base, "y": "1"}, {**base, "z": float("nan")},
                     {**base, "calibrated": False}):
            with self.subTest(hand=hand):
                if hand is not None:
                    frame["hand_mm"] = hand
                sample = self.snapshot(frame, physical=True)
                if hand is not None and hand["calibrated"] is False:
                    self.assertEqual(sample["status"], "ready")
                    self.assertIs(sample["control"]["hand_mm"]["calibrated"], False)
                else:
                    self.assertEqual(sample["status"], "invalid")
                    self.assertIsNone(sample["control"])

    def test_raw_hand_without_pose_or_left_trigger_still_reports_tracking_loss_and_estop(self):
        frame = {**self.raw_jog(), "mode": "hand"}
        del frame["left"]["trigger"]
        frame["right"]["tracked"] = False
        self.assertEqual(self.snapshot(frame, physical=True)["status"], "untracked")
        frame["right"]["btn_b"] = True
        sample = self.snapshot(frame, physical=True)
        self.assertEqual(sample["status"], "ready")
        self.assertTrue(sample["control"]["estop"])
        self.assertFalse(sample["control"]["hand_mm"]["calibrated"])

    def test_raw_home_and_stop_button_mapping(self):
        frame = self.raw_jog()
        del frame["estop"]
        frame["left"]["btn_x"] = True
        self.assertTrue(self.snapshot(frame)["control"]["home"])
        frame["left"].update(btn_x=False, grip=0)
        frame["right"]["btn_b"] = True
        self.assertTrue(self.snapshot(frame)["control"]["estop"])
        frame["right"]["btn_b"] = False
        frame["estop"] = True
        self.assertTrue(self.snapshot(frame)["control"]["estop"])

    def test_both_controllers_must_be_tracked_for_raw_jog(self):
        for side in ("left", "right"):
            frame = self.raw_jog()
            frame[side]["tracked"] = False
            for physical in (False, True):
                with self.subTest(side=side, physical=physical):
                    result = self.snapshot(frame, physical=physical)
                    self.assertEqual(result["status"], "untracked")
                    self.assertIsNone(result["control"])

    def test_stale_raw_jog_identifies_format_and_preserves_sender_timestamp(self):
        frame = self.raw_jog()
        frame["timestamp_ms"] -= 2200
        result = self.snapshot(frame)
        self.assertEqual((result["status"], result["input_format"], result["age_ms"]),
                         ("stale", "quest_sticks", 2200))
        self.assertEqual(result["control"]["timestamp_ms"], self.now - 2200)

    def test_clock_profile_reads_site_file_or_env_and_rejects_invalid_configuration(self):
        with patch.dict(backend.os.environ, clear=True), patch.object(Path, "read_text") as read:
            read.side_effect = FileNotFoundError
            self.assertEqual(backend.quest_clock_lead_ms(), 0)
            read.side_effect = None
            read.return_value = " 475\n"
            self.assertEqual(backend.quest_clock_lead_ms(), 475)
            read.return_value = "unmeasured"
            with self.assertRaises(ValueError):
                backend.quest_clock_lead_ms()
            read.reset_mock()
            for value in ("0", "800", "1000", "2000"):
                with patch.dict(backend.os.environ, QUEST_CLOCK_LEAD_MS=value):
                    self.assertEqual(backend.quest_clock_lead_ms(), int(value))
            for bad in ("", "-1", "2001", "500.0", "unknown"):
                with self.subTest(bad=bad), patch.dict(backend.os.environ, QUEST_CLOCK_LEAD_MS=bad):
                    with self.assertRaises(ValueError):
                        backend.quest_clock_lead_ms()
            read.assert_not_called()

    @patch.object(backend, "QUEST_CLOCK_LEAD_MS", 800)
    def test_clock_profile_accepts_only_raw_within_configured_lead_and_never_waits(self):
        frame = self.raw_jog()
        frame["left"]["btn_y"] = True
        for physical in (False, True):
            for lead_ms in (500, 800, 801, 1000):
                with self.subTest(physical=physical, lead=lead_ms), patch.object(backend, "sleep") as wait:
                    frame["timestamp_ms"] = self.now + lead_ms
                    result = self.snapshot(frame, physical=physical)
                    self.assertEqual(result["clock_allowance_ms"], 800)
                    self.assertEqual(result["sender_timestamp_ms"], frame["timestamp_ms"])
                    self.assertEqual(result["sender_lead_ms"], lead_ms)
                    if lead_ms <= 800:
                        self.assertEqual(result["status"], "ready")
                        self.assertEqual(result["control"]["timestamp_ms"], frame["timestamp_ms"] - 800)
                        self.assertEqual(result["control"]["seq"], frame["seq"])
                        self.assertEqual(result["age_ms"], 800 - lead_ms)
                        self.assertTrue(result["quest_y"])
                    else:
                        self.assertEqual(result["status"], "clock_ahead")
                        self.assertEqual(result["clock_lead_ms"], lead_ms)
                        self.assertIsNone(result["control"])
                        self.assertNotIn("quest_y", result)
                    wait.assert_not_called()
        legacy = {**self.control, "timestamp_ms": self.now + 500}
        self.assertEqual(self.snapshot(legacy, physical=True)["status"], "invalid")
        self.assertEqual(self.snapshot(self.control, physical=True)["control"], self.control)

    @patch.object(backend, "QUEST_CLOCK_LEAD_MS", 1000)
    def test_site_profile_handles_835_ms_lead_without_moving_the_deadline(self):
        frame = self.raw_jog()
        frame["left"]["btn_y"] = True
        frame["timestamp_ms"] = self.now + 835
        # The same Firebase value crosses the old 800-ms threshold between reads.
        for elapsed, status in ((0, "ready"), (36, "ready"), (734, "ready"), (735, "stale")):
            with self.subTest(elapsed=elapsed):
                backend.time_ns.return_value = (self.now + elapsed) * 1_000_000
                result = self.snapshot(frame, physical=True)
                self.assertEqual(result["status"], status)
                self.assertEqual(result["clock_allowance_ms"], 1000)
                self.assertEqual(result["sender_lead_ms"], 835 - elapsed)
                self.assertEqual(result["sender_timestamp_ms"], self.now + 835)
                self.assertEqual(result["control"]["seq"], frame["seq"])
                self.assertEqual(result["control"]["timestamp_ms"], self.now - 165)
                self.assertEqual(result["age_ms"], 165 + elapsed)
                self.assertEqual("quest_y" in result, status == "ready")

        backend.time_ns.return_value = self.now * 1_000_000
        for lead, expected in ((1000, "ready"), (1001, "clock_ahead")):
            with self.subTest(lead=lead):
                frame["timestamp_ms"] = self.now + lead
                result = self.snapshot(frame, physical=True)
                self.assertEqual(result["status"], expected)
                if expected == "ready":
                    self.assertEqual(result["control"]["timestamp_ms"], self.now)
                    self.assertEqual(result["age_ms"], 0)
                else:
                    self.assertEqual(result["clock_lead_ms"], lead)
                    self.assertIsNone(result["control"])
                    self.assertNotIn("quest_y", result)

    @patch.object(backend, "QUEST_CLOCK_LEAD_MS", 800)
    def test_repeated_frame_expires_from_corrected_capture_time(self):
        frame = {**self.raw_jog(), "timestamp_ms": self.now + 500}
        frame["left"]["btn_y"] = True
        for elapsed, expected_status in ((0, "ready"), (599, "ready"), (600, "stale"), (3000, "stale")):
            with self.subTest(elapsed=elapsed):
                backend.time_ns.return_value = (self.now + elapsed) * 1_000_000
                result = self.snapshot(frame, physical=True)
                self.assertEqual(result["status"], expected_status)
                self.assertEqual(result["control"]["timestamp_ms"], self.now - 300)
                self.assertEqual(result["age_ms"], 300 + elapsed)
                self.assertEqual(result["sender_lead_ms"], 500 - elapsed)
                self.assertEqual("quest_y" in result, expected_status == "ready")

    @patch.object(backend, "QUEST_CLOCK_LEAD_MS", 800)
    def test_safety_observations_use_corrected_time_and_expire_at_same_boundary(self):
        frame = {**self.raw_jog(), "timestamp_ms": self.now + 500}
        frame["right"]["tracked"] = False
        untracked = self.snapshot(frame, physical=True)
        self.assertEqual(untracked["status"], "untracked")
        self.assertEqual(backend.quest_stop_observation(untracked)[0], self.now - 300)
        frame["right"]["btn_b"] = True
        stop = self.snapshot(frame, physical=True)
        self.assertEqual(backend.quest_stop_observation(stop)[0], self.now - 300)
        backend.time_ns.return_value = (self.now + 600) * 1_000_000
        self.assertIsNone(backend.quest_stop_observation(self.snapshot(frame, physical=True)))

    def test_raw_frame_slightly_ahead_waits_until_it_meets_original_clock_limit(self):
        frame = {**self.raw_jog(), "timestamp_ms": self.now + 261}
        for physical in (False, True):
            with self.subTest(physical=physical):
                def advance_clock(seconds):
                    self.assertGreaterEqual(seconds, 0.011)
                    self.assertLess(seconds, 0.25)
                    backend.time_ns.return_value += round(seconds * 1_000_000_000)

                backend.time_ns.return_value = self.now * 1_000_000
                with patch.object(backend, "sleep", side_effect=advance_clock) as hold:
                    result = self.snapshot(frame, physical=physical)
                hold.assert_called_once()
                self.assertEqual(result["status"], "ready")
                self.assertEqual(result["age_ms"], 0)
                self.assertEqual(result["control"]["seq"], frame["seq"])
                self.assertEqual(result["control"]["timestamp_ms"], frame["timestamp_ms"])

    def test_future_raw_frame_yields_no_command_when_clock_still_outside_limit(self):
        for physical in (False, True):
            for lead_ms in (261, 500):
                with self.subTest(physical=physical, lead_ms=lead_ms):
                    frame = {**self.raw_jog(), "timestamp_ms": self.now + lead_ms}
                    with patch.object(backend, "sleep") as hold:
                        result = self.snapshot(frame, physical=physical)
                    self.assertEqual(hold.call_count, 1 if lead_ms == 261 else 0)
                    self.assertEqual(result["status"], "clock_ahead")
                    self.assertEqual(result["clock_lead_ms"], lead_ms)
                    self.assertEqual(result["seq"], frame["seq"])
                    self.assertEqual(result["input_format"], "quest_sticks")
                    self.assertIsNone(result["control"])

    def test_raw_hold_rechecks_capture_age_and_tracking_before_returning(self):
        frame = {**self.raw_jog(), "timestamp_ms": self.now + 261}
        for physical, elapsed_after_capture, tracked, expected in (
            (False, 1200, True, "ready"), (True, 1200, True, "stale"),
            (False, 1, False, "untracked"), (True, 1, False, "untracked"),
        ):
            with self.subTest(physical=physical, elapsed=elapsed_after_capture, tracked=tracked):
                frame["left"]["tracked"] = tracked
                backend.time_ns.side_effect = [self.now * 1_000_000,
                                               (frame["timestamp_ms"] + elapsed_after_capture) * 1_000_000]
                with patch.object(backend, "sleep"):
                    result = self.snapshot(frame, physical=physical)
                self.assertEqual(result["status"], expected)
                self.assertEqual(result["age_ms"], elapsed_after_capture)
                if not tracked:
                    self.assertIsNone(result["control"])

    def test_broken_raw_frame_never_falls_back_to_valid_legacy_jog(self):
        head_only = self.snapshot({**self.control, "head": {"pos": {"x": 0, "y": 1, "z": 0}}})
        self.assertEqual(head_only["status"], "invalid")
        self.assertIsNone(head_only["control"])
        for side in ("left", "right"):
            with self.subTest(missing=side):
                frame = {**self.control, **self.raw_jog()}
                del frame[side]
                result = self.snapshot(frame)
                self.assertEqual(result["status"], "invalid")
                self.assertIsNone(result["control"])
        for side, field, bad in (
            ("left", "stick", {"x": 0}), ("right", "stick", {"x": False, "y": 0}),
            ("left", "stick", {"x": 1.01, "y": 0}),
            ("left", "grip", -.1), ("right", "trigger", 2), ("left", "btn_x", "false"),
            ("right", "btn_b", 0), ("right", "tracked", 1),
        ):
            with self.subTest(side=side, field=field, bad=bad):
                frame = {**self.control, **self.raw_jog()}
                frame[side][field] = bad
                result = self.snapshot(frame)
                self.assertEqual(result["status"], "invalid")
                self.assertIsNone(result["control"])

    def test_read_only_route_uses_control_endpoint_and_never_calls_station(self):
        station = Mock()
        app = backend.create_app(station, 8014)
        route, = [r for r in app.routes if r.path == "/api/maintenance/control"]
        self.assertEqual(route.methods, {"GET"})
        with patch.object(backend, "urlopen", return_value=io.BytesIO(json.dumps(self.control).encode())) as get:
            self.assertEqual(route.endpoint(), {"status": "ready", "age_ms": 0, "max_age_ms": 1500, "control": self.control})
        (request,), options = get.call_args
        self.assertEqual((request.full_url, request.get_method(), request.data), (self.url, "GET", None))
        self.assertFalse(request.has_header("Authorization"))
        self.assertGreater(options["timeout"], 0)
        self.assertLessEqual(options["timeout"], 2)
        self.assertEqual(station.mock_calls, [])

    def test_clock_skew_and_expired_samples(self):
        for age, status in ((-251, "invalid"), (-250, "ready"), (1499, "ready"), (1500, "stale"), (2500, "stale")):
            with self.subTest(age=age):
                command = {**self.control, "mode": "hand", "timestamp_ms": self.now - age}
                result = self.snapshot(command)
                self.assertEqual(result["status"], status)
                self.assertEqual(result["age_ms"], None if status == "invalid" else max(age, 0))
                self.assertEqual(result["control"], None if status == "invalid" else command)

    def test_physical_feed_uses_the_motion_lease_while_preview_keeps_its_window(self):
        lease_ms = round(1000 * backend.LEASE)
        for age in (lease_ms - 1, lease_ms, 1100):
            with self.subTest(age=age):
                frame = {**self.control, "timestamp_ms": self.now - age}
                live = self.snapshot(frame, physical=True)
                self.assertEqual(live["max_age_ms"], lease_ms)
                self.assertEqual(live["status"], "ready" if age < lease_ms else "stale")
                self.assertEqual(self.snapshot(frame)["status"], "ready")

    def test_failed_get_closes_error_response(self):
        body = io.BytesIO(b"service unavailable")
        failure = HTTPError(self.url, 503, "Service Unavailable", {}, body)
        with patch.object(backend, "urlopen", side_effect=failure):
            self.assertEqual(backend.maintenance_snapshot()["status"], "unavailable")
        self.assertTrue(body.closed)

    def test_speed_presets_and_existing_quest_senders(self):
        for speed in (10, 20, 33, 40, 50, 60, 79, 80):
            with self.subTest(speed=speed):
                control = {**self.control, "speed_pct": speed}
                result = self.snapshot(control)
                self.assertEqual((result["status"], result["control"]), ("ready", control))

    def test_malformed_commands_have_no_control(self):
        for key, value in (("seq", True), ("seq", -1), ("seq", 2**53), ("timestamp_ms", "123"),
                           ("mode", "absolute"), ("speed_pct", 100), ("clutch", 1),
                           ("suction", None), ("estop", "false"), ("home", []),
                           ("jog", {"x": 0}), ("jog", {**self.control["jog"], "z": 1.01}),
                           ("jog", {**self.control["jog"], "x": False}),
                           ("hand_mm", {**self.control["hand_mm"], "r": float("nan")}),
                           ("hand_mm", {**self.control["hand_mm"], "x": 10**350}),
                           ("hand_mm", {**self.control["hand_mm"], "calibrated": 1})):
            with self.subTest(key=key, value=value):
                self.assertEqual(self.snapshot({**self.control, key: value}),
                                 {"status": "invalid", "age_ms": None, "control": None})

    def test_response_only_contains_documented_fields(self):
        command = {**self.control, "extra": "ignored", "jog": {**self.control["jog"], "extra": 7}}
        self.assertEqual(self.snapshot(command)["control"], self.control)

    def test_missing_data_configuration_and_failures(self):
        self.assertEqual(self.snapshot(None), {"status": "empty", "age_ms": None, "control": None})
        with patch.object(backend, "MAINTENANCE_URL", ""), patch.object(backend, "urlopen") as get:
            self.assertEqual(backend.maintenance_snapshot(), {"status": "unconfigured", "age_ms": None, "control": None})
            get.assert_not_called()
        with patch.object(backend, "urlopen", side_effect=URLError("offline")):
            self.assertEqual(backend.maintenance_snapshot(), {"status": "unavailable", "age_ms": None, "control": None})
        for raw in (b"{", b" " * (backend.CONTROL_MAX_BYTES + 1)):
            with patch.object(backend, "urlopen", return_value=io.BytesIO(raw)):
                self.assertEqual(backend.maintenance_snapshot(), {"status": "invalid", "age_ms": None, "control": None})
