"""Real HTTP routes, station ownership, simulated kinematics and feedback wire format."""
import asyncio
import json
from pathlib import Path
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend import Station, StateConflict, create_app
from dobot_api import DobotMotion, read_feedback
from test_driver import ControllerSocket
from test_http import DashboardHTTPTests as _HttpHarness
from twin_motion import JogCommand, forward, inverse


def jog(identifier="sample", space="cartesian", axis="x", step=1, speed=100):
    return {"id": identifier, "space": space, "axis": axis, "step": step, "speed_pct": speed}


class TwinKinematicsTests(unittest.TestCase):
    def test_home_and_offset_poses_round_trip(self):
        self.assertEqual(forward((0, 0, 0, 0)), (284.5, 0, 122, 0))
        for joints in [(0, 0, 0, 0), (40, 20, 37, -90), (-12, -10, 42, 190), (20, 10, 10, 100)]:
            for actual, expected in zip(inverse(forward(joints)), joints):
                self.assertAlmostEqual(actual, expected, places=7)
        self.assertIsNone(inverse([800, 100, 300, 0]))

    def test_wire_fields_same_complete_frame_and_joint_command(self):
        frame = bytearray(1440)
        struct.pack_into("<H", frame, 0, 1440)
        struct.pack_into("<Q", frame, 48, 0x0123456789abcdef)
        struct.pack_into("<4d", frame, 432, 1, 20, -3, 4)
        struct.pack_into("<4d", frame, 624, 141, 21, 60, 5)
        struct.pack_into("<Q", frame, 16, 256)
        struct.pack_into("<Q", frame, 24, 5)
        struct.pack_into("<Q", frame, 32, 12345)
        stream = MagicMock()
        stream.__enter__.return_value = stream
        stream.recv.side_effect = [frame[:1000], frame[1000:]]
        with patch("dobot_api.socket.create_connection", return_value=stream) as connect:
            self.assertEqual(read_feedback("fake"), {"joints": (1,20,-3,4), "pose": (141,21,60,5),
                                                    "timer": 12345, "robot_mode":5, "digital_outputs": 256})
            connect.assert_called_once_with(("fake", 30004), timeout=.65)
            stream.sendall.assert_not_called()
        driver = object.__new__(DobotMotion)
        with patch.object(driver, "command") as send:
            driver.queue_move("JointMovJ", (1, 2, 3, 4), 20)
            send.assert_called_once_with("JointMovJ(1.000000,2.000000,3.000000,4.000000,SpeedJ=20)", timeout=2)

    def test_invalid_inputs(self):
        for patch_data in ({"space":"invalid"}, {"axis":"j3"}, {"step":True}, {"step":2},
                           {"speed_pct":0}, {"speed_pct":101}, {"id":"one,two"}, {"axis":[]}, {"extra":0}):
            with self.subTest(data=patch_data), self.assertRaises(ValueError):
                JogCommand.parse({**jog(), **patch_data})
        command = JogCommand.parse(jog("bound", "joint", "j1"))
        with self.assertRaises(ValueError):
            command.motion({"joints": [160, 0, 0, 0]})


class TwinStationTests(unittest.IsolatedAsyncioTestCase):
    request = _HttpHarness.request

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Path(self.directory.name) / "test.sqlite3"
        self.station = Station(self.db)
        self.addCleanup(self.station.close)
        self.app = create_app(self.station, 8013, Path(self.directory.name))

    async def wait_for(self, predicate):
        deadline = time.monotonic() + 4
        while not predicate():
            self.assertLess(time.monotonic(), deadline)
            await asyncio.sleep(.01)

    async def test_cartesian_joint_steps_use_actual_pose_and_restart_dedup(self):
        self.assertEqual(self.station.live_pose()["pose"], [0,0,0,0])
        status, body = await self.request("GET", "/api/robot/telemetry")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["pose"], [284.5,0,122,0])
        for n, (space, axis, amount) in enumerate([("cartesian","x",1),("joint","j1",5)]):
            before = self.station.telemetry()
            command = jog(str(n), space, axis, amount)
            self.assertEqual((await self.request("POST", "/api/robot/jog-step", command))[0], 202)
            await self.wait_for(lambda: self.station.phase == "stopped")
            after = self.station.telemetry()
            key = "pose" if space == "cartesian" else "joints"
            for i in range(4):
                self.assertAlmostEqual(after[key][i], before[key][i] + (amount if i == 0 else 0))
            self.assertEqual(after["jog"]["last"], {"id":str(n), "status":"completed","error":None})
            self.assertEqual((await self.request("POST", "/api/robot/jog-step", command))[0], 202)
            self.assertEqual(after["pose"], self.station.telemetry()["pose"])
        other = Station(self.db)
        try:
            other.jog_step(command)
            self.assertIsNone(other.run)
            with self.assertRaises(StateConflict):
                other.jog_step({**command, "step":10})
        finally:
            other.close()

    async def test_idle_step_reserves_order_worker_and_scoped_stop(self):
        config = self.station.state()["config"]
        self.station.configure({**config, "firebase_enabled": False})
        order_started = threading.Event()
        with patch.object(self.station, "_cycle", side_effect=lambda *_: order_started.set()):
            self.station.start()
            await self.wait_for(lambda: self.station.phase == "idle")
            step = jog("slow", speed=1)
            self.station.jog_step(step)
            await self.wait_for(lambda: self.station.jog_moving)
            with self.assertRaises(StateConflict):
                self.station.jog_step(jog("overflow"))
            self.station.manual_order({"slots":[1,1,5], "order_id":"during-step"})
            self.station.stop_jog({"id":"unrelated"})
            self.assertFalse(order_started.is_set())
            self.assertEqual(self.station.state()["queue"][0]["order_id"], "during-step")
            self.station.stop_jog({"id":"slow"})
            await self.wait_for(lambda: order_started.is_set() and self.station.phase=="idle")
            self.assertEqual(self.station.jog_last["status"], "stopped")
            self.station.stop_jog({"id":"slow"})
            self.assertEqual(self.station.phase, "idle")

    async def test_hardware_read_only_cache_outputs_failure_and_ownership(self):
        self.station.mode = "hardware"
        frame = {"pose": (100, 150, 90, -30), "joints": (1, 2, 3, 4), "timer": 11,
                 "robot_mode":5, "digital_outputs": 1<<8}
        with patch("backend.read_feedback", return_value=frame) as read, patch("backend.HardwareRobot") as robot:
            with patch("backend.monotonic", return_value=15):
                self.assertEqual(self.station.live_pose()["pose"], frame["pose"])
                sample = self.station.telemetry()
                self.assertTrue(sample["outputs"][9])
                self.assertFalse(sample["outputs"][10])
                self.assertEqual(sample["joints"], frame["joints"])
                read.assert_called_once()
            with patch("backend.monotonic", return_value=17):
                self.assertEqual(self.station.telemetry()["status"], "unavailable")
            self.station.quest_transition = True
            self.assertEqual((await self.request("POST","/api/robot/jog-step",jog()))[0], 409)
            self.station.quest_transition = False
            robot.assert_not_called()
        with patch("backend.read_feedback", side_effect=TimeoutError()), patch("backend.HardwareRobot") as driver:
            self.station.jog_step(jog("lost"))
            await self.wait_for(lambda: self.station.phase == "stopped")
            driver.return_value.open.assert_not_called()
            self.assertEqual(self.station.jog_last["status"], "failed")

    async def test_hardware_step_uses_post_reservation_frame_and_never_sets_outputs(self):
        self.station.mode = "hardware"
        first = {"pose": (200, 125, 120, 5), "joints": (10, 20, 30, 40),
                 "timer": 1, "robot_mode":4, "digital_outputs": 0}
        second = {**first, "timer": 2, "joints": (11, 21, 31, 41)}
        with patch("backend.read_feedback", side_effect=[first, second]), patch("backend.HardwareRobot") as driver:
            self.station.jog_step(jog("j2actual", "joint", "j2", -5, 20))
            await self.wait_for(lambda: self.station.phase == "stopped")
            driver.assert_called_once_with(self.station.robot_ip, self.station.config["conveyor_do"], motion_only=True)
            args, kwargs = driver.return_value.move.call_args
            self.assertEqual(args, ("JointMovJ", [11, 16, 31, 41]))
            self.assertEqual(kwargs["speed_percent"], 20)
            driver.return_value.output.assert_not_called()
            self.assertEqual(self.station.jog_last["status"], "completed")

    async def test_http_to_hardware_wire_and_feedback_follow_through(self):
        self.station.mode = "hardware"
        joints = [5., 17., -5., 30.]
        target_joints = joints.copy()
        self.commands = []
        clock = 0

        def reply(cmd):
            if cmd.startswith("JointMovJ("):
                args = cmd.partition("(")[2].split(",")
                target_joints[:] = map(float, args[:4])
            return f"0,{{}},{cmd};"

        def connect(address, timeout):
            nonlocal clock
            if address[1] != 30004:
                return ControllerSocket(self, address[1])
            frame = bytearray(1440)
            clock += 1
            struct.pack_into("<H", frame, 0, 1440)
            struct.pack_into("<Q", frame, 24, 5)
            struct.pack_into("<Q", frame, 32, clock)
            struct.pack_into("<Q", frame, 48, 0x0123456789abcdef)
            struct.pack_into("<4d", frame, 192, *target_joints)
            struct.pack_into("<4d", frame, 432, *joints)
            struct.pack_into("<4d", frame, 624, *forward(joints))
            struct.pack_into("<4d", frame, 768, *forward(target_joints))
            stream = MagicMock()
            stream.__enter__.return_value = stream
            stream.recv.side_effect = [frame[:336], frame[336:]]
            return stream

        self.reply = reply
        with patch("dobot_api.socket.create_connection", side_effect=connect):
            status, body = await self.request("GET", "/api/robot/telemetry")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["joints"], joints)
            self.assertEqual(self.commands, [])
            status, _ = await self.request("POST", "/api/robot/jog-step", jog("wire", "joint", "j4", -5, 20))
            self.assertEqual(status, 202)
            await self.wait_for(lambda: self.station.phase == "stopped")
            await asyncio.sleep(.11)
            _, body = await self.request("GET", "/api/robot/telemetry")
            waiting = json.loads(body)
            self.assertEqual(target_joints, [5, 17, -5, 25])
            self.assertEqual(waiting["jog"]["last"]["status"], "completed")
            self.assertEqual(waiting["joints"], joints)
            self.assertEqual(waiting["pose"], list(forward(joints)))

            # Only an updated measurement may advance the displayed pose after the command ACK.
            joints[:] = target_joints
            await asyncio.sleep(.11)
            _, body = await self.request("GET", "/api/robot/telemetry")
        data = json.loads(body)
        self.assertEqual(data["joints"], [5,17,-5,25])
        self.assertEqual(data["pose"][3], 30)
        self.assertEqual(data["jog"]["last"]["status"], "completed")
        self.assertIn((30003, "JointMovJ(5.000000,17.000000,-5.000000,25.000000,SpeedJ=20)"), self.commands)
        self.assertFalse(any("DOExecute" in cmd for _, cmd in self.commands))


del _HttpHarness  # unittest discovery should only run the new suite in this module.
