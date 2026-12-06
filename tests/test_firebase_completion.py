import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import backend


class FirebaseCompletionTests(unittest.TestCase):
    base = "https://example.invalid"
    latest = base + "/robot_queue/latest.json"
    archive = base + "/orders/ORD-001.json"
    order = {"order_id": "ORD-001", "timestamp": "2026-12-06T08:34:04Z",
             "slots": [6, 1, 2, 1], "status": "paid"}

    def setUp(self):
        setting = patch.object(backend, "FIREBASE_BASE", self.base)
        setting.start()
        self.addCleanup(setting.stop)
        self.nodes = {self.archive: {**self.order, "note": "archived"},
                      self.latest: {**self.order, "items": [{"slot": 6}]}}
        self.writes = []
        self.gets = []
        self.before_put = None
        self.send_etag = True
        mock = patch.object(backend, "urlopen", side_effect=self.open)
        mock.start()
        self.addCleanup(mock.stop)

    def open(self, request, timeout):
        self.assertGreater(timeout, 0)
        url = request.full_url
        headers = {name.lower(): value for name, value in request.header_items()}
        if request.get_method() == "GET":
            self.gets.append(url)
            self.assertEqual(headers["x-firebase-etag"], "true")
        else:
            self.assertEqual(request.get_method(), "PUT")
            if self.before_put:
                self.before_put(url)
            # Derive the mocked ETag from the current data, as the server does.
            if headers["if-match"] != json.dumps(self.nodes.get(url), sort_keys=True):
                raise HTTPError(url, 412, "Precondition Failed", {}, None)
            self.nodes[url] = json.loads(request.data)
            self.writes.append(url)
        value = self.nodes.get(url)
        response = io.BytesIO(json.dumps(value).encode())
        response.headers = {"ETag": json.dumps(value, sort_keys=True)} if self.send_etag else {}
        return response

    def test_both_matching_paid_copies_keep_metadata_and_finish_once(self):
        expected = {url: {**value, "status": "finish"} for url, value in self.nodes.items()}
        backend.finish_firebase_order(self.order)
        backend.finish_firebase_order(self.order)
        self.assertEqual(self.nodes, expected)
        self.assertCountEqual(self.writes, [self.archive, self.latest])

    def test_reused_id_changed_slots_unpaid_or_missing_copy_is_untouched(self):
        for copy in (None, {**self.order, "status": "cancelled"}, {**self.order, "order_id": "OTHER"},
                     {**self.order, "timestamp": "later"}, {**self.order, "slots": [1, 2]},
                     {**self.order, "slots": [6, True, 2, 1]}):
            with self.subTest(copy=copy):
                self.nodes = {self.latest: copy}
                backend.finish_firebase_order(self.order)
                self.assertEqual(self.writes, [])

    def test_etag_race_cannot_overwrite_next_order_on_retry(self):
        replacement = {**self.order, "timestamp": "2026-12-07T08:34:04Z"}

        def replace_latest(url):
            if url == self.latest:
                self.nodes[url] = replacement

        self.before_put = replace_latest
        with self.assertRaises(HTTPError) as error:
            backend.finish_firebase_order(self.order)
        self.assertEqual(error.exception.code, 412)
        self.before_put = None
        backend.finish_firebase_order(self.order)
        self.assertEqual(self.writes, [self.archive])
        self.assertEqual(self.nodes[self.latest], replacement)

    def test_legacy_order_only_matches_another_untimestamped_copy(self):
        original = {k: v for k, v in self.order.items() if k != "timestamp"}
        self.nodes[self.archive] = dict(original)
        backend.finish_firebase_order(original)
        self.assertEqual(self.writes, [self.archive])
        self.assertEqual(self.nodes[self.latest]["status"], "paid")

    def test_invalid_archive_key_is_never_interpreted_as_a_path(self):
        original = {**self.order, "order_id": "unrelated/child"}
        self.nodes[self.latest] = original
        backend.finish_firebase_order(original)
        self.assertEqual(self.gets, [self.latest])
        self.assertEqual(self.writes, [self.latest])

    def test_missing_etag_and_transport_failure_are_retryable(self):
        self.send_etag = False
        with self.assertRaises(OSError):
            backend.finish_firebase_order(self.order)
        with patch.object(backend, "urlopen", side_effect=URLError("offline")), self.assertRaises(OSError):
            backend.finish_firebase_order(self.order)
        self.assertEqual(self.writes, [])


if __name__ == "__main__":
    unittest.main()
