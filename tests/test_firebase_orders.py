import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from http.client import IncompleteRead
from unittest.mock import patch
from urllib.error import URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import backend


class FirebaseOrderTests(unittest.TestCase):
    def setUp(self):
        self.url = "https://example.invalid/robot_queue/latest.json"
        endpoint = patch.object(backend, "LATEST_URL", self.url)
        endpoint.start()
        self.addCleanup(endpoint.stop)
        self.order = {
            "order_id": "ORD-001",
            "status": "paid",
            "timestamp": "2026-12-03T13:05:00Z",
            "slots": [1, 1, 5],
            "items": [
                {"slot": 1, "gem_name": "Ruby"},
                {"slot": 1, "gem_name": "Rose"},
                {"slot": 5, "gem_name": "Amethyst"},
            ],
        }

    def test_anonymous_get_preserves_duplicates_and_metadata(self):
        response = io.BytesIO(json.dumps(self.order).encode())
        with patch.object(backend, "urlopen", return_value=response) as opener:
            self.assertEqual(backend.fetch_latest(), self.order)
        (request,), options = opener.call_args
        self.assertEqual(request.full_url, self.url)
        self.assertEqual(request.get_method(), "GET")
        self.assertIsNone(request.data)
        self.assertFalse(request.has_header("Authorization"))
        self.assertGreater(options["timeout"], 0)

    def test_empty_or_unpaid_snapshots_are_idle(self):
        for payload in (None, {"order_id": "ORD-001", "status": "pending"}):
            with self.subTest(payload=payload):
                with patch.object(backend, "urlopen", return_value=io.BytesIO(json.dumps(payload).encode())):
                    self.assertIsNone(backend.fetch_latest())

    def test_hardware_completion_retries_without_restarting_order_processing(self):
        published = Event()
        calls = []

        def send(order):
            calls.append(order)
            if len(calls) == 1:
                raise OSError("temporary network failure")
            published.set()

        with TemporaryDirectory() as directory, patch.object(backend, "FIREBASE_BASE", "https://example.invalid"), \
                patch.object(backend, "finish_firebase_order", side_effect=send):
            path = Path(directory) / "station.sqlite3"
            station = backend.Station(path, hardware=True)
            try:
                with station.cv:
                    station.store.enqueue(self.order, "firebase")
                    station.active = station.store.claim()
                    station._finish("completed")
                self.assertTrue(published.wait(5))
            finally:
                station.close()
            store = backend.Store(path)
            try:
                self.assertIsNone(store.pending_firebase_finish())
                self.assertEqual([row["status"] for row in store.orders(False)], ["completed"])
                self.assertFalse(store.orders(True))
                self.assertEqual(calls, [self.order, self.order])
            finally:
                store.db.close()

    def test_manual_order_needs_no_item_details(self):
        minimal = {"order_id": "M-1", "status": "paid", "slots": [6, 2, 3, 2]}
        self.assertEqual(backend.validate_order(minimal), minimal)

    def test_response_limit(self):
        response = io.BytesIO(b" " * (backend.MAX_RESPONSE_BYTES + 1))
        with patch.object(backend, "urlopen", return_value=response):
            with self.assertRaisesRegex(ValueError, "limit"):
                backend.fetch_latest()

    def test_invalid_paid_order_never_becomes_a_partial_pick(self):
        for slots in (None, [], [1, 0], [7], [True], [1.0], ["2"], {"0": 2}):
            with self.subTest(slots=slots), self.assertRaises(ValueError):
                backend.validate_order({**self.order, "slots": slots})
        for order_id in (" ", None, 123):
            with self.subTest(order_id=order_id), self.assertRaises(ValueError):
                backend.validate_order({**self.order, "order_id": order_id})

    def test_failure_does_not_look_like_an_empty_queue(self):
        with patch.object(backend, "urlopen", side_effect=URLError("offline")):
            with self.assertRaises(OSError):
                backend.fetch_latest()
        with patch.object(backend, "urlopen", side_effect=IncompleteRead(b"{")):
            with self.assertRaises(OSError):
                backend.fetch_latest()
        with patch.object(backend, "urlopen", return_value=io.BytesIO(b"{")):
            with self.assertRaises(ValueError):
                backend.fetch_latest()


if __name__ == "__main__":
    unittest.main()
