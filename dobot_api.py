"""Small MG400 TCP/IP client for the commands used by the gem workstation."""

import math
import re
import socket
import threading
import time


DASHBOARD_PORT = 29999  # Enable, robot state and digital outputs
MOTION_PORT = 30003     # MovJ, MovL and Sync


class RobotError(RuntimeError):
    """A controller command failed or its outcome could not be confirmed."""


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
    def queue_move(self, kind, pose, speed_percent=None):
        if kind not in ("MovJ", "MovL"):
            raise ValueError("Motion must be MovJ or MovL")
        if len(pose) != 4 or any(type(v) not in (int, float) or not math.isfinite(v) for v in pose):
            raise ValueError("A pose must contain four finite numbers (X, Y, Z, R)")
        arguments = [f"{v:.6f}" for v in pose]
        if speed_percent is not None:
            if type(speed_percent) is not int or not 1 <= speed_percent <= 100:
                raise ValueError("Move speed must be 1–100")
            parameter = "SpeedJ" if kind == "MovJ" else "SpeedL"
            arguments.append(f"{parameter}={speed_percent}")
        self.command(f"{kind}({','.join(arguments)})")

    def sync(self):
        self.command("Sync()", timeout=60)


class HardwareRobot:
    """A single explicitly armed session. Create another instance after a stop."""

    def __init__(self, ip, conveyor_do, speed_percent=100, *, motion_only=False):
        if type(conveyor_do) is not int or not 1 <= conveyor_do <= 24 or conveyor_do in (9, 10):
            raise ValueError("Conveyor DO must be 1–24 and distinct from DO9 and DO10")
        if type(speed_percent) is not int or not 1 <= speed_percent <= 100:
            raise ValueError("Speed factor must be 1–100")
        self.ip = ip
        # A manual waypoint move owns only the axes, including during Stop/close.
        self.outputs = () if motion_only else (conveyor_do, 9, 10)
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

    def move(self, kind, pose, speed_percent=None):
        try:
            with self._move_lock:
                with self._gate:
                    self._check_ready()
                    motion = self._motion
                    motion.queue_move(kind, pose, speed_percent)
                # Sync can block for the whole move. The Stop path uses 29999
                # independently and can interrupt this socket's pending receive.
                motion.sync()
                self._check_stop()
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
