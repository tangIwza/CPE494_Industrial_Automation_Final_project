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
                       patch.object(backend, "time_ns", return_value=self.now * 1_000_000)):
            mocked.start()
            self.addCleanup(mocked.stop)

    def snapshot(self, payload, *, physical=False):
        with patch.object(backend, "urlopen", return_value=io.BytesIO(json.dumps(payload).encode())):
            return backend.maintenance_snapshot(physical=physical)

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
