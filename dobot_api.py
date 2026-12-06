"""Small MG400 TCP/IP client for the commands used by the gem workstation."""

import math
import re
import socket
import struct
import threading
import time


DASHBOARD_PORT = 29999  # Enable, robot state and digital outputs
MOTION_PORT = 30003     # MovJ, MovL and Sync
FEEDBACK_PORT = 30004   # Receive-only MG400 real-time state
MAINTENANCE_ACK_TIMEOUT = 0.2  # Keep the shared command gate available for braking.


class RobotError(RuntimeError):
    """A controller command failed or its outcome could not be confirmed."""


class CoordinateFrameError(RobotError):
    """The reported position uses a different frame from the station's waypoints."""


def read_feedback(ip):
    """Read one new MG400 feedback frame without opening a command channel."""
    deadline = time.monotonic() + 0.65
    frame = bytearray()
    with socket.create_connection((ip, FEEDBACK_PORT), timeout=0.65) as stream:
        while len(frame) < 1440:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("MG400 feedback timed out")
            stream.settimeout(remaining)
            chunk = stream.recv(1440 - len(frame))
            if not chunk:
                raise ConnectionError("MG400 disconnected before the complete feedback frame")
            frame.extend(chunk)
    # Dobot 4-axis TCP/IP guide, Real-Time Feedback: length, TestValue, User/Tool,
    # then measured X/Y/Z/R from ToolVectorActual (not ToolVectorTarget).
    if struct.unpack_from("<H", frame)[0] != 1440 or struct.unpack_from("<Q", frame, 48)[0] != 0x0123456789ABCDEF:
        raise RobotError("Invalid MG400 feedback frame")
    if frame[1012] or frame[1013]:
        raise CoordinateFrameError("Select User 0 / Tool 0 to capture a station waypoint")
    joints = struct.unpack_from("<4d", frame, 432)
    pose = struct.unpack_from("<4d", frame, 624)
    if not all(math.isfinite(value) for value in (*pose, *joints)):
        raise RobotError("Invalid measured MG400 coordinates")
    return {"pose": pose, "joints": joints, "timer": struct.unpack_from("<Q", frame, 32)[0],
            "robot_mode": struct.unpack_from("<Q", frame, 24)[0],
            "digital_outputs": struct.unpack_from("<Q", frame, 16)[0]}


def read_feedback_pose(ip):
    return read_feedback(ip)["pose"]


class DobotConnection:
    """One request at a time, with a semicolon-terminated Dobot reply."""

    def __init__(self, ip, port):
        self.socket = socket.create_connection((ip, port), timeout=2)
        self.closed = False

    def command(self, command, timeout=2):
        deadline = time.monotonic() + timeout
        reply = bytearray()
        try:
            self.socket.settimeout(timeout)
            self.socket.sendall(command.encode("ascii"))
            while b";" not in reply:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("reply deadline expired")
                self.socket.settimeout(remaining)
                chunk = self.socket.recv(1024)
                if not chunk:
                    raise ConnectionError("controller disconnected")
                reply.extend(chunk)
                if len(reply) > 4096:
                    raise ValueError("oversized reply")
            decoded = reply.decode("ascii").strip()
            match = re.fullmatch(r"([+-]?\d+)\s*,\s*\{([^{}]*)\}\s*,\s*(\w+)\s*\([^;]*\)\s*;", decoded)
            if not match or match[3].lower() != command.partition("(")[0].lower():
                raise ValueError(f"unexpected controller reply {decoded!r}")
        except (OSError, ValueError) as exc:
            self.close()  # A late reply must never be consumed by the next command.
            raise RobotError(f"{command} was not confirmed: {exc}") from exc
        if int(match[1]) != 0:
            raise RobotError(f"Controller rejected {command} with ErrorID {match[1]}")
        return match[2]

    def close(self):
        if not self.closed:
            self.closed = True
            try:
                self.socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self.socket.close()


class DobotMotion(DobotConnection):
    def queue_move(self, kind, pose, speed_percent=None, *, blend_percent=None, timeout=2):
        if kind not in ("MovJ", "MovL", "JointMovJ"):
            raise ValueError("Unsupported motion command")
        if len(pose) != 4 or any(type(v) not in (int, float) or not math.isfinite(v) for v in pose):
            raise ValueError("A pose must contain four finite numbers (X, Y, Z, R)")
        arguments = [f"{v:.6f}" for v in pose]
        if speed_percent is not None:
            if type(speed_percent) is not int or not 1 <= speed_percent <= 100:
                raise ValueError("Move speed must be 1–100")
            parameter = "SpeedL" if kind == "MovL" else "SpeedJ"
            arguments.append(f"{parameter}={speed_percent}")
        if blend_percent is not None:
            if type(blend_percent) is not int or not 0 <= blend_percent <= 100:
                raise ValueError("Continuous path ratio must be 0–100")
            arguments.append(f"CP={blend_percent}")
        self.command(f"{kind}({','.join(arguments)})", timeout=timeout)

    def sync(self):
        self.command("Sync()", timeout=60)


class HardwareRobot:
    """A single explicitly armed session. Create another instance after a stop."""

    def __init__(self, ip, conveyor_do, speed_percent=100, *, motion_only=False, maintenance=False):
        if type(conveyor_do) is not int or not 1 <= conveyor_do <= 24 or conveyor_do in (9, 10):
            raise ValueError("Conveyor DO must be 1–24 and distinct from DO9 and DO10")
        if type(speed_percent) is not int or not 1 <= speed_percent <= 100:
            raise ValueError("Speed factor must be 1–100")
        if motion_only and maintenance:
            raise ValueError("A motion-only session cannot own maintenance outputs")
        self.ip = ip
        self._maintenance = maintenance
        self.outputs = (conveyor_do, 9, 10)
        if motion_only:
            self.outputs = ()
        elif maintenance:
            self.outputs = (9, 10)
        self.speed_percent = speed_percent
        self._gate = threading.Lock()
        self._move_lock = threading.Lock()
        self._stopped = threading.Event()
        self._dashboard = None
        self._motion = None
        self._owns_robot = False
        self._stop_confirmed = False
        self._ready = False

    def _check_stop(self):
        if self._stopped.is_set():
            raise RobotError("Robot session has been stopped")

    def _check_ready(self):
        self._check_stop()
        if not self._ready:
            raise RobotError("Robot session has not been opened")

    def open(self):
        """Connect both TCP sockets, enable the MG400, then set the speed and coordinate frames."""
        try:
            with self._gate:
                self._check_stop()
                if self._ready:
                    return
                self._dashboard = DobotConnection(self.ip, DASHBOARD_PORT)
                self._motion = DobotMotion(self.ip, MOTION_PORT)
                self._check_stop()
                # Even a lost EnableRobot reply can mean the controller enabled.
                self._owns_robot = True
                for cmd in ("EnableRobot()", f"SpeedFactor({self.speed_percent})", "User(0)", "Tool(0)"):
                    self._check_stop()
                    self._dashboard.command(cmd)
                for channel in self.outputs:
                    self._check_stop()
                    self._dashboard.command(f"DOExecute({channel},0)")
                self._check_stop()
                self._ready = True
        except (OSError, RobotError) as exc:
            try:
                self.close()
            except RobotError as cleanup:
                raise RobotError(f"{exc}. Shutdown: {cleanup}") from exc
            raise RobotError(str(exc)) from exc

    def pose(self):
        """Read measured Cartesian X/Y/Z in millimetres and R in degrees in User 0 / Tool 0."""
        try:
            with self._gate:
                self._check_ready()
                payload = self._dashboard.command("GetPose()", timeout=0.5)
                try:
                    values = tuple(float(value) for value in payload.strip().removesuffix(",").split(","))
                except ValueError as exc:
                    raise RobotError("GetPose() returned invalid coordinates") from exc
                # Four-axis coordinate displays may pad X,Y,Z,R with two unused zero axes.
                if len(values) == 6 and values[4:] == (0, 0):
                    values = values[:4]
                if len(values) != 4 or not all(math.isfinite(value) for value in values):
                    raise RobotError("GetPose() requires four finite MG400 coordinates X,Y,Z,R")
                self._check_stop()
                return values
        except RobotError as exc:
            self._halt_after_failure(exc)
            raise

    def move(self, kind, pose, speed_percent=None, *, cancelled=None):
        try:
            with self._move_lock:
                with self._gate:
                    self._check_ready()
                    # Release may win the gate before this increment was submitted.
                    if cancelled is not None and cancelled.is_set():
                        return
                    motion = self._motion
                    motion.queue_move(kind, pose, speed_percent, timeout=MAINTENANCE_ACK_TIMEOUT if self._maintenance else 2)
                # Sync can block for the whole move. The Stop path uses 29999
                # independently and can interrupt this socket's pending receive.
                motion.sync()
                self._check_stop()
        except RobotError as exc:
            self._halt_after_failure(exc)
            raise

    def queue_jog(self, pose, speed_percent, *, cancelled):
        """Submit one planner-bounded lookahead target. An ACK confirms queue insertion."""
        if not self._maintenance:
            raise RobotError("Continuous jog requires a maintenance session")
        if type(speed_percent) is not int or not 20 <= speed_percent <= 80:
            raise ValueError("Jog speed must be 20–80")
        try:
            with self._move_lock, self._gate:
                self._check_ready()
                if cancelled.is_set():
                    return False
                # CP applies between this point and the following queued point only.
                self._motion.queue_move("MovL", pose, speed_percent, blend_percent=50, timeout=MAINTENANCE_ACK_TIMEOUT)
                self._check_stop()
                return True
        except RobotError as exc:
            self._halt_after_failure(exc)
            raise

    def cancel_jog(self):
        """Clear planned maintenance motion and confirm the arm is enabled and idle."""
        if not self._maintenance:
            raise RobotError("Only maintenance increments can be cancelled")
        self.cancel_step()

    def cancel_step(self):
        """Interrupt the active motion, leaving enabled-idle confirmed before reuse."""
        try:
            with self._gate:
                self._check_ready()
                self._dashboard.command("ResetRobot()", timeout=0.2)
            # Reset acknowledgement alone does not confirm that braking has ended.
            deadline = time.monotonic() + 0.45
            while True:
                with self._gate:
                    self._check_ready()
                    mode = self._dashboard.command("RobotMode()", timeout=0.15).strip().rstrip(",").strip()
                    self._check_stop()
                if mode == "5":  # enabled, idle
                    return
                if mode != "7" or time.monotonic() >= deadline:
                    raise RobotError(f"MG400 did not confirm enabled idle after Grip release (RobotMode={mode})")
                self._stopped.wait(0.025)
        except RobotError as exc:
            self._halt_after_failure(exc)
            raise

    def output(self, channel, on):
        if type(channel) is not int or channel not in self.outputs:
            raise ValueError("Output must be a configured vacuum, release or conveyor channel")
        if type(on) not in (int, bool) or on not in (0, 1):
            raise ValueError("Output must be ON (1) or OFF (0)")
        try:
            with self._gate:
                if not on and self._stop_confirmed:
                    return
                self._check_ready()
                self._dashboard.command(f"DOExecute({channel},{int(on)})")
        except RobotError as exc:
            self._halt_after_failure(exc)
            raise

    def _halt_after_failure(self, cause):
        try:
            self.halt()
        except RobotError as cleanup:
            raise RobotError(f"{cause}. Stop: {cleanup}") from cause

    def _cleanup_command(self, command):
        # Only idempotent Stop, OFF and Disable commands may use a fresh
        # connection after the outcome of an earlier transmission was lost.
        if self._dashboard is None or self._dashboard.closed:
            self._dashboard = DobotConnection(self.ip, DASHBOARD_PORT)
        try:
            self._dashboard.command(command)
        except RobotError:
            if not self._dashboard.closed:
                raise
            self._dashboard = DobotConnection(self.ip, DASHBOARD_PORT)
            self._dashboard.command(command)

    def _stop_locked(self):
        self._ready = False
        if self._motion is not None:
            self._motion.close()
        if not self._owns_robot or self._stop_confirmed:
            return []
        errors = []
        for cmd in ["ResetRobot()"] + [f"DOExecute({channel},0)" for channel in self.outputs]:
            try:
                self._cleanup_command(cmd)
            except (OSError, RobotError) as exc:
                errors.append(f"{cmd}: {exc}")
        self._stop_confirmed = not errors
        return errors

    def halt(self):
        """Latch Stop, clear queued motion, and switch this session's outputs off."""
        self._stopped.set()
        with self._gate:
            errors = self._stop_locked()
        if errors:
            raise RobotError("Stop or output OFF unconfirmed: " + " / ".join(errors))

    def close(self):
        self._stopped.set()
        with self._gate:
            errors = self._stop_locked()
            if self._owns_robot:
                try:
                    self._cleanup_command("DisableRobot()")
                except (OSError, RobotError) as exc:
                    errors.append(f"DisableRobot(): {exc}")
                self._owns_robot = False
            if self._dashboard is not None:
                self._dashboard.close()
        if errors:
            raise RobotError("Hardware shutdown unconfirmed: " + " / ".join(errors))
