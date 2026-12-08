"""Exercise the public FastAPI surface without a socket or physical controller."""

import asyncio
import json
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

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

    async def test_live_simulation_pose_follows_move_and_remains_at_rest(self):
        _, data = await self.request("GET", "/api/robot/pose")
        self.assertEqual(json.loads(data), {"mode": "simulation", "status": "live", "pose": [0, 0, 0, 0]})
        self.assertEqual((await self.request("POST", "/api/move", {"point": "P11"}))[0], 202)
        deadline = time.monotonic() + 3
        while self.station.state()["phase"] != "stopped":
            self.assertLess(time.monotonic(), deadline)
            await asyncio.sleep(.03)
        _, data = await self.request("GET", "/api/robot/pose")
        self.assertEqual(json.loads(data)["pose"], self.station.state()["config"]["points"]["P11"])

    async def test_live_hardware_pose_while_disarmed_clears_on_lost_feedback(self):
        self.use_mock_hardware()
        frame = {"pose": (115, 62, -3, 74), "joints": (1, 2, 3, 4), "timer": 100, "robot_mode": 5,
                 "digital_outputs": 0}
        with patch("backend.read_feedback", side_effect=[frame, TimeoutError()]) as read:
            with patch("backend.monotonic", return_value=10):
                _, data = await self.request("GET", "/api/robot/pose")
                self.assertEqual(json.loads(data), {"mode": "hardware", "status": "live", "pose": [115, 62, -3, 74]})
                self.assertEqual((await self.request("GET", "/api/robot/pose"))[1], data)
                read.assert_called_once()
            with patch("backend.monotonic", return_value=11):
                _, data = await self.request("GET", "/api/robot/pose")
                self.assertEqual(json.loads(data), {"mode": "hardware", "status": "unavailable", "pose": None, "reason": "connection"})
        self.assertEqual(self.station.state()["phase"], "stopped")
        self.device_factory.assert_not_called()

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
        self.assertEqual(json.loads(data)["config"]["points"], {**config["points"], "P17": [218, 73, 0, -286]})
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

    def use_mock_hardware(self, *, automatic_orders=False):
        """Keep HTTP, SQLite, session ownership and worker threads real; replace the two devices."""
        hardware = patch("backend.HardwareRobot", autospec=True)
        feed = patch("backend.read_firebase_json")
        endpoint = patch("backend.MAINTENANCE_URL", "https://example.invalid/maintenance/control.json")
        self.device_factory = hardware.start()
        self.feed = feed.start()
        endpoint.start()
        self.addCleanup(hardware.stop)
        self.addCleanup(feed.stop)
        self.addCleanup(endpoint.stop)
        self.device = self.device_factory.return_value
        self.device.pose.return_value = (249, 141, 180, 64)
        self.station = Station(":memory:", hardware=True, automatic_orders=automatic_orders)
        self.addCleanup(self.station.close)
        self.app = create_app(self.station, 8013)

    async def test_hardware_settings_pause_and_resume_from_dashboard(self):
        with patch("backend.LATEST_URL", ""):
            self.use_mock_hardware(automatic_orders=True)
        with self.station.cv:
            self.assertTrue(self.station.cv.wait_for(lambda: self.station.phase == "idle", 3))
        config = self.station.state()["config"]
        self.assertEqual((await self.request("PUT", "/api/config", config))[0], 409)
        self.assertEqual((await self.request("POST", "/api/config/pause", {}))[0], 200)
        with self.station.cv:
            self.assertTrue(self.station.cv.wait_for(lambda: self.station.run is None, 3))
        status, body = await self.request("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["config_pause"], "paused")
        self.assertEqual((await self.request("PUT", "/api/config", {**config, "conveyor_do": 7}))[0], 200)
        self.assertEqual((await self.request("POST", "/api/config/resume", {}))[0], 200)
        with self.station.cv:
            self.assertTrue(self.station.cv.wait_for(lambda: self.station.phase == "idle", 3))
        self.assertEqual(self.station.run.config["conveyor_do"], 7)

    def quest_packet(self, seq, **overrides):
        axes = dict.fromkeys("xyzr", 0)
        return {"mode": "jog", "seq": seq, "timestamp_ms": time.time_ns() // 1_000_000,
                "clutch": False, "estop": False, "home": False, "suction": False, "speed_pct": 20,
                "jog": axes, "hand_mm": {**axes, "calibrated": True}, **overrides}

    async def arm(self, source):
        status, data = await self.request("POST", "/api/maintenance/arm", {"source": source})
        self.assertEqual(status, 202, data)
        return json.loads(data)["session_id"]

    async def test_maintenance_only_arms_on_hardware_with_saved_home_and_exclusive_control(self):
        with patch("backend.HardwareRobot") as driver:
            self.assertEqual((await self.request("POST", "/api/maintenance/arm", {"source": "local"}))[0], 409)
            driver.assert_not_called()
        self.use_mock_hardware()
        arm = "/api/maintenance/arm"
        self.assertEqual((await self.request("POST", arm, {"source": "invalid"}))[0], 400)
        self.assertEqual((await self.request("POST", arm, {"source": "local", "pose": [1, 2, 3, 4]}))[0], 400)
        self.assertEqual((await self.request("POST", arm, {"source": "local"}, {"origin": "https://elsewhere.invalid"}))[0], 403)
        config = self.station.state()["config"]
        config["firebase_enabled"] = False
        config["points"]["P13"] = None
        self.station.configure(config)
        self.assertEqual((await self.request("POST", arm, {"source": "local"}))[0], 409)
        self.device_factory.assert_not_called()
        config["points"]["P13"] = [253, 141, 180, 61]
        self.station.configure(config)
        self.assertEqual((await self.request("POST", "/api/start", {}))[0], 200)
        self.assertEqual((await self.request("POST", arm, {"source": "local"}))[0], 409)
        self.assertEqual((await self.request("POST", "/api/stop", {}))[0], 200)
        with self.station.cv:
            self.assertTrue(self.station.cv.wait_for(lambda: self.station.run is None, 2))
        token = await self.arm("local")
        self.device_factory.assert_called_with(self.station.robot_ip, config["conveyor_do"], maintenance=True)
        self.assertEqual((await self.request("POST", arm, {"source": "firebase"}))[0], 409)
        for method, path, body in (("POST", "/api/start", {}), ("PUT", "/api/config", config),
                                   ("POST", "/api/move", {"point": "P11"})):
            self.assertEqual((await self.request(method, path, body))[0], 409)
        waiting_order = {"order_id": "WAIT-FOR-MAINTENANCE", "slots": [1]}
        self.assertEqual((await self.request("POST", "/api/orders", waiting_order))[0], 201)
        for path in ("/api/state", "/api/maintenance/state"):
            status, data = await self.request("GET", path)
            self.assertEqual(status, 200)
            self.assertNotIn(token.encode(), data)
            self.assertNotIn(b'"session_id"', data)
        maintenance_state = json.loads(data)
        self.assertEqual(maintenance_state["home_pose"], config["points"]["P13"])
        self.assertEqual(maintenance_state["quest_hand_speed_pct"], 80)
        self.assertEqual(maintenance_state["hand_workspace"], {"x": [-100, 370], "y": [-350, 350], "z": [-70, 200]})
        self.device.move.assert_not_called()
        self.assertEqual((await self.request("POST", "/api/stop", {}))[0], 200)
        with self.station.cv:
            self.assertTrue(self.station.cv.wait_for(lambda: self.station.maintenance is None, 2))
        self.assertFalse(self.station.maintenance_state()["active"])
        self.assertEqual([o["order_id"] for o in self.station.state()["queue"]], [waiting_order["order_id"]])
        self.device.halt.assert_called()
        self.device.close.assert_called()

    async def test_local_maintenance_requires_current_session_and_rejects_remote_permit(self):
        self.use_mock_hardware()
        token = await self.arm("local")
        input_path, disarm = "/api/maintenance/input", "/api/maintenance/disarm"
        wrong = {"session_id": "another-window"}
        self.assertEqual((await self.request("POST", input_path, {**wrong, "control": self.quest_packet(1)}))[0], 409)
        self.assertEqual((await self.request("POST", disarm, wrong))[0], 409)
        owner = {"session_id": token}
        self.assertEqual((await self.request("POST", "/api/maintenance/permit", {**owner, "held": True, "seq": 1}))[0], 409)
        self.assertEqual((await self.request("POST", input_path, {**owner, "control": {}}))[0], 400)
        for seq, speed in enumerate((40, 60, 80), start=6):
            packet = self.quest_packet(seq, speed_pct=speed)
            self.assertEqual((await self.request("POST", input_path, {**owner, "control": packet}))[0], 200)
        self.assertEqual((await self.request("POST", disarm, {**owner, "cause": "focus"}))[0], 200)
        with self.station.cv:
            self.assertTrue(self.station.cv.wait_for(lambda: self.station.maintenance is None, 2))
        self.assertIn("เสียโฟกัส", self.station.maintenance_state()["message"])
        self.assertEqual(self.station.state()["events"][0]["message"], self.station.maintenance_state()["message"])
        new_token = await self.arm("local")
        self.assertNotEqual(token, new_token)
        self.assertEqual((await self.request("POST", input_path, {**owner, "control": self.quest_packet(9)}))[0], 409)
        self.assertEqual((await self.request("POST", disarm, owner))[0], 409)
        self.station.close()
        self.assertIsNone(self.station.maintenance_worker)
        self.assertEqual(self.device.close.call_count, 2)
        self.device.move.assert_not_called()
        self.feed.assert_not_called()

    async def test_firebase_maintenance_permit_has_an_independent_monotonic_sequence(self):
        self.use_mock_hardware()
        self.feed.side_effect = lambda *_args, **_kwargs: self.quest_packet(900)
        owner = {"session_id": await self.arm("firebase")}
        session = self.station.maintenance
        with session.cv:
            self.assertTrue(session.cv.wait_for(lambda: session.seq == 900, 2))
        self.assertEqual((await self.request("POST", "/api/maintenance/input", {**owner, "control": self.quest_packet(901)}))[0], 409)
        permit = "/api/maintenance/permit"
        for bad in ({"seq": True, "held": True}, {"seq": -1, "held": True}, {"seq": 1, "held": 1}):
            self.assertEqual((await self.request("POST", permit, {**owner, **bad}))[0], 400)
        for seq, held, expected in ((0, False, False), (1, True, True), (2, False, False),
                                    (1, True, False), (2, True, False)):
            self.assertEqual((await self.request("POST", permit, {**owner, "seq": seq, "held": held}))[0], 200)
            with session.cv:
                self.assertEqual(session.permitted, expected)
                self.assertEqual(session.seq, 900)
        self.device.move.assert_not_called()
        self.device.output.assert_not_called()

    async def test_stop_quest_only_stops_the_requested_headset_owner(self):
        self.use_mock_hardware()
        arm = "/api/maintenance/arm"
        stop = "/api/maintenance/stop-quest"
        self.assertEqual((await self.request("POST", stop, {"quest_generation": True}))[0], 400)
        self.assertEqual((await self.request("POST", stop, {"quest_generation": 1}))[0], 409)
        # Browser clients cannot select internal headset ownership via the legacy API.
        self.assertEqual((await self.request("POST", arm, {"source": "firebase", "headset_owned": True}))[0], 400)
        sample = {"status": "ready", "input_format": "quest_sticks", "quest_y": True,
                  "control": self.quest_packet(1)}
        with patch("backend.QUEST_CLOCK_LEAD_MS", 0), \
                patch.object(self.station, "quest_order_status", return_value="finish"), \
                patch.object(self.station, "quest_sample", return_value=sample):
            token = self.station.arm_quest()
            state = self.station.maintenance_state()
            self.assertEqual(state["owner"], "quest")
            self.assertNotIn(token, json.dumps(state))
            self.assertEqual((await self.request("POST", stop, {"quest_generation": state["quest_generation"] - 1}))[0], 409)
            self.assertEqual((await self.request("POST", stop, {"quest_generation": state["quest_generation"]}))[0], 200)
