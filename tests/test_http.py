"""Exercise the public FastAPI surface without a socket or physical controller."""

import asyncio
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend import Station, create_app


class DashboardHTTPTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.station = Station(":memory:")
        self.addCleanup(self.station.close)
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        dist = Path(directory.name)
        (dist / "index.html").write_bytes(b"<div id='root'></div>")
        (dist / "assets").mkdir()
        (dist / "assets" / "index-compiled.js").write_bytes(b"export default 1")
        self.app = create_app(self.station, 8013, dist)

    async def request(self, method, path, data=None, headers=None):
        body = b"" if data is None else json.dumps(data).encode()
        request_headers = {"host": "127.0.0.1:8013", "content-type": "application/json",
                           "content-length": str(len(body)), **(headers or {})}
        scope = {
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1", "method": method, "scheme": "http", "path": path,
            "query_string": b"", "root_path": "", "server": ("127.0.0.1", 8013),
            "client": ("127.0.0.1", 1234),
            "headers": [(k.encode(), v.encode()) for k, v in request_headers.items()],
        }
        messages = []
        sent_body = False

        async def receive():
            nonlocal sent_body
            if sent_body:
                await asyncio.Event().wait()
            sent_body = True
            return {"type": "http.request", "body": body}

        async def send(message):
            messages.append(message)

        await asyncio.wait_for(self.app(scope, receive, send), 4)
        return messages[0]["status"], b"".join(message.get("body", b"") for message in messages[1:])

    async def test_static_bundle_and_api_share_an_origin(self):
        self.assertEqual(await self.request("GET", "/"), (200, b"<div id='root'></div>"))
        self.assertEqual(await self.request("GET", "/assets/index-compiled.js"), (200, b"export default 1"))
        status, data = await self.request("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["mode"], "simulation")
        self.assertEqual((await self.request("GET", "/api/unknown"))[0], 404)

    async def test_actions_preserve_queue_and_status_contracts(self):
        config = self.station.state()["config"]
        config["firebase_enabled"] = False
        self.assertEqual((await self.request("PUT", "/api/config", config))[0], 200)
        self.assertEqual((await self.request("POST", "/api/start", {}))[0], 200)
        self.assertEqual((await self.request("PUT", "/api/config", config))[0], 409)
        self.assertEqual((await self.request("POST", "/api/stop", {}))[0], 200)
        order = {"order_id": "TEST-HTTP", "slots": [1, 1, 5]}
        status, data = await self.request("POST", "/api/orders", order)
        self.assertEqual((status, json.loads(data)), (201, {"order_id": "TEST-HTTP"}))
        self.assertEqual((await self.request("POST", "/api/orders", order))[0], 409)
        self.assertEqual(self.station.state()["queue"][0]["slots"], [1, 1, 5])

    async def test_invalid_or_foreign_requests_do_not_enqueue(self):
        order = {"slots": [1]}
        for headers, status in [({"origin": "https://untrusted.example"}, 403),
                                ({"host": "untrusted.example:8013"}, 403),
                                ({"content-type": "text/plain"}, 400),
                                ({"content-length": str(1024 * 1024 + 1)}, 400)]:
            with self.subTest(headers=headers):
                self.assertEqual((await self.request("POST", "/api/orders", order, headers))[0], status)
        self.assertEqual((await self.request("POST", "/api/orders", {"slots": [7]}))[0], 400)
        self.assertEqual(self.station.state()["queue"], [])

    async def test_legacy_settings_save_preserves_bow_points(self):
        config = self.station.state()["config"]
        config["points"]["P15"] = [167, 373, -78, -204]
        config["points"]["P16"] = None
        self.assertEqual((await self.request("PUT", "/api/config", config))[0], 200)
        legacy = {**config, "points": {f"P{i}": config["points"][f"P{i}"] for i in range(1, 15)}}
        legacy["points"]["P3"] = [162, 253, -60, -34]
        self.assertEqual((await self.request("PUT", "/api/config", legacy))[0], 200)
        status, body = await self.request("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["config"]["points"],
                         {**config["points"], "P3": legacy["points"]["P3"], "P17": None})
        del legacy["points"]["P14"]
        self.assertEqual((await self.request("PUT", "/api/config", legacy))[0], 400)

    async def test_sixteen_point_client_updates_derived_point_when_saving_sources(self):
        config = self.station.state()["config"]
        del config["points"]["P17"]
        config["points"]["P11"] = [218, 73, 0, -114]
        config["points"]["P16"] = [351, 70, 80, -286]
        self.assertEqual((await self.request("PUT", "/api/config", config))[0], 200)
        status, data = await self.request("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["config"]["points"]["P17"], [218, 73, 0, -286])
        self.assertEqual((await self.request("POST", "/api/move", {"point": "P17"}))[0], 202)

    async def test_move_accepts_only_a_saved_point_name(self):
        config = self.station.state()["config"]
        config["points"]["P2"] = None
        config["points"]["P13"] = None
        self.station.configure(config)
        for payload, expected in (({}, 400), ({"point": []}, 400), ({"point": "P99"}, 400),
                                  ({"point": "P13"}, 409), ({"point": "P2"}, 409),
                                  ({"point": "P1", "pose": [1, 2, 3, 4]}, 400)):
            with self.subTest(payload=payload):
                self.assertEqual((await self.request("POST", "/api/move", payload))[0], expected)
        self.assertEqual((await self.request("POST", "/api/move", {"point": "P1"},
                                             {"origin": "https://untrusted.example"}))[0], 403)
        self.assertEqual(self.station.state()["phase"], "stopped")
        self.assertEqual((await self.request("POST", "/api/move", {"point": "P12"}))[0], 202)
