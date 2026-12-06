from pathlib import Path
import struct
import sys
import threading
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dobot_api import CoordinateFrameError, HardwareRobot, RobotError, read_feedback_pose


class FeedbackTests(unittest.TestCase):
    def read_frame(self, frame):
        stream = MagicMock()
        stream.__enter__.return_value = stream
        stream.recv.side_effect = [frame[:100], frame[100:], b""]
        with patch("dobot_api.socket.create_connection", return_value=stream) as connect:
            try:
                return read_feedback_pose("controller.invalid")
            finally:
                connect.assert_called_once_with(("controller.invalid", 30004), timeout=0.65)
                stream.sendall.assert_not_called()
                stream.__exit__.assert_called_once()

    def test_reads_measured_pose_in_zero_frames(self):
        frame = bytearray(1440)
        struct.pack_into("<H", frame, 0, 1440)
        struct.pack_into("<Q", frame, 48, 0x0123456789ABCDEF)
        struct.pack_into("<4d", frame, 624, 301.125, 75., -70.625, -203.5)
        self.assertEqual(self.read_frame(frame), (301.125, 75., -70.625, -203.5))
        for offset in (1012, 1013):
            with self.subTest(frame_index=offset):
                frame[offset] = 1
                with self.assertRaises(CoordinateFrameError):
                    self.read_frame(frame)
                frame[offset] = 0
        struct.pack_into("<d", frame, 624, float("nan"))
        with self.assertRaises(RobotError):
            self.read_frame(frame)
        with self.assertRaises(RobotError):
            self.read_frame(bytes(1440))
        with self.assertRaises(ConnectionError):
            self.read_frame(frame[:530])


class ControllerSocket:
    """Deterministic socket double with fragmented replies and interruptible reads."""

    def __init__(self, test, port):
        self.test = test
        self.port = port
        self.closed = threading.Event()
        self.remaining = b""
        self.timeout = 2

    def settimeout(self, timeout):
        self.timeout = timeout

    def sendall(self, data):
        if self.closed.is_set():
            raise OSError("socket closed")
        cmd = data.decode("ascii")
        self.test.commands.append((self.port, cmd))
        response = self.test.reply(cmd)
        self.remaining = response.encode("ascii") if response is not None else None

    def recv(self, _size):
        if self.remaining is None and not self.closed.wait(self.timeout):
            raise TimeoutError("controller did not reply")
        if self.closed.is_set():
            return b""
        chunk, self.remaining = self.remaining[:7], self.remaining[7:]
        return chunk

    def shutdown(self, _how):
        self.closed.set()

    def close(self):
        self.closed.set()


class DriverTests(unittest.TestCase):
    """Exercise the wire format using an in-memory controller."""

    def setUp(self):
        self.commands = []
        self.reply = lambda cmd: f"0,{{}},{cmd};"
        self.robot = HardwareRobot("controller.invalid", 2)
        patcher = patch("dobot_api.socket.create_connection", self.connect)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.robot.close)

    def connect(self, address, timeout):
        self.assertEqual(address[0], "controller.invalid")
        return ControllerSocket(self, address[1])

    def test_commands_barriers_and_output_ports(self):
        self.robot.open()
        self.assertIn((29999, "SpeedFactor(100)"), self.commands)
        self.robot.move("MovJ", [1, 2, 3, 4])
        self.robot.move("MovL", [1, 2, -7, 4])
        self.robot.output(9, True)
        self.robot.output(9, False)
        self.assertEqual(self.commands[-6:], [
            (30003, "MovJ(1.000000,2.000000,3.000000,4.000000)"),
            (30003, "Sync()"),
            (30003, "MovL(1.000000,2.000000,-7.000000,4.000000)"),
            (30003, "Sync()"),
            (29999, "DOExecute(9,1)"),
            (29999, "DOExecute(9,0)"),
        ])
        self.robot.close()
        self.assertEqual(self.commands[-5:], [
            (29999, "ResetRobot()"), (29999, "DOExecute(2,0)"),
            (29999, "DOExecute(9,0)"), (29999, "DOExecute(10,0)"),
            (29999, "DisableRobot()"),
        ])

    def test_halt_interrupts_blocked_sync_and_prevents_followup(self):
        entered = threading.Event()
        failures = []

        def reply(cmd):
            if cmd == "Sync()":
                entered.set()
                return None
            return f"0,{{}},{cmd};"

        def worker():
            try:
                self.robot.move("MovJ", [1, 2, 3, 4])
                self.robot.output(9, True)
            except RobotError as exc:
                failures.append(str(exc))

        self.reply = reply
        self.robot.open()
        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        self.assertTrue(entered.wait(2))
        self.robot.halt()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertTrue(failures)
        with self.assertRaises(RobotError):
            self.robot.output(2, True)
        self.assertNotIn((29999, "DOExecute(9,1)"), self.commands)
        self.assertNotIn((29999, "DOExecute(2,1)"), self.commands)

    def test_joint_speed_applies_only_to_the_requested_move(self):
        self.robot.open()
        self.commands.clear()
        self.robot.move("MovJ", [297, 72, -6, -119], speed_percent=30)
        self.robot.move("MovJ", [220, 72, -6, -119])
        self.assertEqual(self.commands, [
            (30003, "MovJ(297.000000,72.000000,-6.000000,-119.000000,SpeedJ=30)"),
            (30003, "Sync()"),
            (30003, "MovJ(220.000000,72.000000,-6.000000,-119.000000)"),
            (30003, "Sync()"),
        ])

    def test_motion_only_session_moves_to_pose_without_touching_outputs(self):
        manual = HardwareRobot("controller.invalid", 2, motion_only=True)
        try:
            manual.open()
            manual.move("MovJ", [297, 72, -6, -119], speed_percent=30)
        finally:
            manual.close()
        self.assertIn((30003, "MovJ(297.000000,72.000000,-6.000000,-119.000000,SpeedJ=30)"), self.commands)
        self.assertIn((30003, "Sync()"), self.commands)
        self.assertIn((29999, "DisableRobot()"), self.commands)
        self.assertFalse(any(command.startswith("DO") for _, command in self.commands))

    def test_maintenance_reads_measured_pose_in_selected_frames_and_owns_only_vacuum(self):
        maintenance = HardwareRobot("controller.invalid", 2, maintenance=True)
        try:
            maintenance.open()
            self.assertIn((29999, "User(0)"), self.commands)
            self.assertIn((29999, "Tool(0)"), self.commands)
            for payload in ("220,72,-6,-119", "220,72,-6,-119,", "220,72,-6,-119,0,0"):
                with self.subTest(payload=payload):
                    self.reply = lambda cmd: f"0,{{{payload}}},{cmd};" if cmd == "GetPose()" else f"0,{{}},{cmd};"
                    self.assertEqual(maintenance.pose(), (220.0, 72.0, -6.0, -119.0))
                    self.assertEqual(self.commands[-1], (29999, "GetPose()"))
            with self.assertRaises(ValueError):
                maintenance.output(2, True)
            maintenance.output(9, True)
            maintenance.output(9, False)
            maintenance.output(10, True)
        finally:
            maintenance.close()
        self.assertEqual(self.commands[-4:], [(29999, "ResetRobot()"), (29999, "DOExecute(9,0)"),
                                               (29999, "DOExecute(10,0)"), (29999, "DisableRobot()")])
        self.assertFalse(any(cmd.startswith("DOExecute(2,") for _, cmd in self.commands))

    def test_missing_nonfinite_and_ambiguous_pose_stop_the_session(self):
        for payload in ("1,2,3", "1,2,3,", "1,2,3,NaN", "inf,2,3,4", "1,2,3,4,0,5", "1,2,,4"):
            with self.subTest(payload=payload):
                maintenance = HardwareRobot("controller.invalid", 2, maintenance=True)
                self.reply = lambda cmd: f"0,{{{payload}}},{cmd};" if cmd == "GetPose()" else f"0,{{}},{cmd};"
                try:
                    maintenance.open()
                    with self.assertRaisesRegex(RobotError, "GetPose"):
                        maintenance.pose()
                    with self.assertRaisesRegex(RobotError, "stopped"):
                        maintenance.move("MovL", (1, 2, 3, 4))
                finally:
                    maintenance.close()
        self.assertFalse(any(cmd.startswith("MovL(") for _, cmd in self.commands))

    def test_halt_before_open_never_connects(self):
        self.robot.halt()
        with self.assertRaisesRegex(RobotError, "stopped"):
            self.robot.open()
        self.assertFalse(self.commands)

    def test_cancel_jog_resets_on_original_connection_and_requires_idle(self):
        robot = HardwareRobot("controller.invalid", 2, maintenance=True)
        self.addCleanup(robot.close)
        entered_sync, idle = threading.Event(), threading.Event()
        modes = iter((7, 5))
        failures = []

        def reply(cmd):
            if cmd == "Sync()" and not idle.is_set():
                entered_sync.set()
                if not idle.wait(1):
                    raise AssertionError("cancellation never checked the controller mode")
            if cmd == "RobotMode()":
                mode = next(modes)
                if mode == 5:
                    idle.set()
                return f"0,{{{mode}}},{cmd};"
            return f"0,{{}},{cmd};"

        def move():
            try:
                robot.move("MovL", [1, 2, 3, 4], speed_percent=10, cancelled=cancelled)
            except Exception as exc:
                failures.append(exc)

        self.reply = reply
        robot.open()
        cancelled = threading.Event()
        worker = threading.Thread(target=move, daemon=True)
        worker.start()
        self.assertTrue(entered_sync.wait(1))
        cancelled.set()
        with patch("dobot_api.socket.create_connection", side_effect=AssertionError("unexpected reconnect")):
            robot.cancel_jog()
            worker.join(1)
            self.assertFalse(worker.is_alive())
            self.assertFalse(failures)
            before = list(self.commands)
            robot.move("MovL", [1, 2, 3, 5], speed_percent=10, cancelled=cancelled)
            self.assertEqual(self.commands, before)
            robot.move("MovL", [1, 2, 3, 6], speed_percent=10, cancelled=threading.Event())
        self.assertEqual(self.commands.count((29999, "EnableRobot()")), 1)
        self.assertEqual(self.commands.count((29999, "ResetRobot()")), 1)
        self.assertEqual(self.commands.count((29999, "RobotMode()")), 2)
        self.assertEqual(self.commands[-1], (30003, "Sync()"))
        self.assertFalse(any(cmd == "DisableRobot()" for _, cmd in self.commands))

    def test_cancel_jog_rejects_controller_fault_and_never_reenables(self):
        robot = HardwareRobot("controller.invalid", 2, maintenance=True)
        self.addCleanup(robot.close)
        robot.open()
        self.reply = lambda cmd: f"0,{{9}},{cmd};" if cmd == "RobotMode()" else f"0,{{}},{cmd};"
        with self.assertRaises(RobotError):
            robot.cancel_jog()
        self.assertEqual(self.commands.count((29999, "EnableRobot()")), 1)
        self.assertIn((29999, "ResetRobot()"), self.commands)
        self.assertIn((29999, "RobotMode()"), self.commands)
        self.assertFalse(any(cmd.startswith("Mov") for _, cmd in self.commands))

    def test_continuous_jog_queues_blended_points_and_flushes_before_regular_motion(self):
        robot = HardwareRobot("controller.invalid", 2, maintenance=True)
        self.addCleanup(robot.close)
        robot.open()
        self.assertIn((29999, "User(0)"), self.commands)
        self.assertIn((29999, "Tool(0)"), self.commands)
        self.commands.clear()
        token = threading.Event()
        self.assertTrue(robot.queue_jog((220, 72, -1, -119), 20, cancelled=token))
        self.assertTrue(robot.queue_jog((220, 73, -1, -118), 80, cancelled=token))
        token.set()
        self.reply = lambda cmd: f"0,{{5}},{cmd};" if cmd == "RobotMode()" else f"0,{{}},{cmd};"
        robot.cancel_jog()
        self.assertFalse(robot.queue_jog((220, 74, -1, -118), 50, cancelled=token))
        robot.move("MovL", (220, 75, -1, -118), speed_percent=40)
        self.assertEqual(self.commands, [
            (30003, "MovL(220.000000,72.000000,-1.000000,-119.000000,SpeedL=20,CP=50)"),
            (30003, "MovL(220.000000,73.000000,-1.000000,-118.000000,SpeedL=80,CP=50)"),
            (29999, "ResetRobot()"), (29999, "RobotMode()"),
            (30003, "MovL(220.000000,75.000000,-1.000000,-118.000000,SpeedL=40)"), (30003, "Sync()"),
        ])

    def test_continuous_jog_rejects_wrong_owner_invalid_speed_and_unconfirmed_insertion(self):
        token = threading.Event()
        point = (220, 72, -1, -119)
        with self.assertRaises(RobotError):
            self.robot.queue_jog(point, 40, cancelled=token)
        robot = HardwareRobot("controller.invalid", 2, maintenance=True)
        self.addCleanup(robot.close)
        robot.open()
        self.commands.clear()
        for speed in (19, 81, 20.5, None):
            with self.subTest(speed=speed), self.assertRaises(ValueError):
                robot.queue_jog(point, speed, cancelled=token)
        self.assertEqual(self.commands, [])
        self.reply = lambda cmd: None if cmd.startswith("MovL") else f"0,{{}},{cmd};"
        with self.assertRaisesRegex(RobotError, "not confirmed"):
            robot.queue_jog(point, 40, cancelled=token)
        with self.assertRaisesRegex(RobotError, "stopped"):
            robot.queue_jog(point, 40, cancelled=token)
        self.assertEqual(sum(cmd.startswith("MovL") for _, cmd in self.commands), 1)
        self.assertIn((29999, "ResetRobot()"), self.commands)

    def test_controller_fault_is_reported_and_command_is_not_retried(self):
        self.robot.open()
        self.reply = lambda cmd: f"-1,{{}},{cmd};" if cmd.startswith("MovJ") else f"0,{{}},{cmd};"
        with self.assertRaisesRegex(RobotError, "ErrorID -1"):
            self.robot.move("MovJ", [0, 1, 2, 3])
        self.assertEqual(sum(cmd.startswith("MovJ") for _, cmd in self.commands), 1)
        self.assertIn((29999, "ResetRobot()"), self.commands)

    def test_wrong_reply_is_rejected_and_all_outputs_are_deenergized(self):
        self.robot.open()
        self.reply = lambda cmd: "0,{},Different();" if cmd == "DOExecute(9,1)" else f"0,{{}},{cmd};"
        with self.assertRaisesRegex(RobotError, "unexpected controller reply"):
            self.robot.output(9, 1)
        self.assertEqual(self.commands[-4:], [
            (29999, "ResetRobot()"), (29999, "DOExecute(2,0)"),
            (29999, "DOExecute(9,0)"), (29999, "DOExecute(10,0)"),
        ])

    def test_stop_attempts_other_outputs_when_one_is_rejected(self):
        self.robot.open()
        self.reply = lambda cmd: f"-2,{{}},{cmd};" if cmd == "DOExecute(2,0)" else f"0,{{}},{cmd};"
        try:
            with self.assertRaisesRegex(RobotError, "OFF unconfirmed"):
                self.robot.halt()
            self.assertEqual(self.commands[-1], (29999, "DOExecute(10,0)"))
        finally:
            self.reply = lambda cmd: f"0,{{}},{cmd};"
