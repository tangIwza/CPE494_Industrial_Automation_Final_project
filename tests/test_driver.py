from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dobot_api import HardwareRobot, RobotError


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

    def test_halt_before_open_never_connects(self):
        self.robot.halt()
        with self.assertRaisesRegex(RobotError, "stopped"):
            self.robot.open()
        self.assertFalse(self.commands)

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
