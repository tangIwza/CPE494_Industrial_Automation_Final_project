"""Loopback E2E: Quest-format REST writes → station API/poller → MG400 TCP commands."""

import json
import math
import socket
import socketserver
import sys
import threading
import time
import unittest
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request, urlopen

import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import backend
import dobot_api


HOST = "127.0.0.1"
CONTROL = "/maintenance/control.json"


def http_json(url, method="GET", data=None):
    body = None if data is None else json.dumps(data).encode()
    request = Request(url, data=body, method=method, headers={"Content-Type": "application/json"})
    with urlopen(request, timeout=2) as response:
        return json.load(response)


class LatestControl(BaseHTTPRequestHandler):
    """Implement just the RTDB REST path used by this station (latest value wins)."""

    def do_PUT(self):
        if self.path != CONTROL:
            return self.send_error(404)
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        with self.server.lock:
            self.server.frame = data
        self.reply(data)

    def do_GET(self):
        if self.path != CONTROL:
            return self.send_error(404)
        if self.server.offline.is_set():
            return self.send_error(503)
        with self.server.lock:
            frame = self.server.frame
        self.reply(frame)

    def reply(self, value):
        data = json.dumps(value).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_args):
        pass


class Controller:
    """A queued X-axis drive. GetPose reports motion over time, independently of each ACK."""

    def __init__(self):
        self.lock = threading.Lock()
        self.commands = []
        self.pending = deque()
        self.x = 220.
        self.updated = time.monotonic()

    def reply(self, channel, command):
        with self.lock:
            self.commands.append((channel, command))
            now = time.monotonic()
            dt, self.updated = now - self.updated, now
            while self.pending:
                target, speed = self.pending[0]
                delta = target - self.x
                if abs(delta) > dt * speed:
                    self.x += math.copysign(dt * speed, delta)
                    break
                self.x = target
                dt -= abs(delta) / speed
                self.pending.popleft()

            result = ""
            if command.startswith("MovL(") and channel == "motion":
                x, y, z, r, speed, cp = command[5:-1].split(",")
                if (float(y), float(z), float(r)) != (72., 0., -119.) or cp != "CP=50":
                    return f"-1,{{}},{command};"
                self.pending.append((float(x), int(speed.removeprefix("SpeedL="))))
            elif channel != "dashboard":
                return f"-1,{{}},{command};"
            elif command == "GetPose()":
                result = f"{self.x:.6f},72,0,-119"
            elif command == "RobotMode()":
                result = "7" if self.pending else "5"
            elif command == "ResetRobot()":
                self.pending.clear()
            elif command not in ("EnableRobot()", "SpeedFactor(100)", "User(0)", "Tool(0)",
                                  "DisableRobot()", "DOExecute(9,0)", "DOExecute(10,0)"):
                return f"-1,{{}},{command};"
            return f"0,{{{result}}},{command};"

    def log(self, channel):
        with self.lock:
            return [command for port, command in self.commands if port == channel]


class ControllerConnection(socketserver.BaseRequestHandler):
    def handle(self):
        buffer = b""
        while chunk := self.request.recv(2048):
            buffer += chunk
            while b")" in buffer:
                command, buffer = buffer.split(b")", 1)
                result = self.server.controller.reply(self.server.channel, command.decode() + ")")
                self.request.sendall(result.encode())


class QuestTransportE2E(unittest.TestCase):
    def override(self, module, name, value):
        replacement = patch.object(module, name, value)
        replacement.start()
        self.addCleanup(replacement.stop)

    def start_server(self, server):
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)

    def setUp(self):
        self.feed = ThreadingHTTPServer((HOST, 0), LatestControl)
        self.feed.lock = threading.Lock()
        self.feed.offline = threading.Event()
        self.feed.frame = None
        self.start_server(self.feed)
        self.feed_url = f"http://{HOST}:{self.feed.server_port}{CONTROL}"
        self.override(backend, "MAINTENANCE_URL", self.feed_url)
        self.override(backend, "LATEST_URL", "")
        self.controller = Controller()
        for channel, setting in (("dashboard", "DASHBOARD_PORT"), ("motion", "MOTION_PORT")):
            server = socketserver.ThreadingTCPServer((HOST, 0), ControllerConnection)
            server.daemon_threads = True
            server.channel, server.controller = channel, self.controller
            self.start_server(server)
            self.override(dobot_api, setting, server.server_address[1])

        station = backend.Station(":memory:", hardware=True, robot_ip=HOST)
        self.addCleanup(station.close)
        listen = socket.socket()
        self.addCleanup(listen.close)
        listen.bind((HOST, 0))
        port = listen.getsockname()[1]
        self.api = f"http://{HOST}:{port}/api/maintenance"
        config = uvicorn.Config(backend.create_app(station, port), host=HOST, port=port,
                                log_level="error", access_log=False)
        web = uvicorn.Server(config)
        thread = threading.Thread(target=web.run, kwargs={"sockets": [listen]}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(setattr, web, "should_exit", True)
        deadline = time.monotonic() + 4
        while not web.started:
            self.assertTrue(thread.is_alive() and time.monotonic() < deadline, "backend failed to start")
            time.sleep(.01)
        self.seq = self.permit_seq = 0

    def write(self, x=0, grip=False, *, seq=None, age_ms=0, estop=False):
        self.seq += 1
        axes = {"x": x, "y": 0, "z": 0, "r": 0}
        frame = {"seq": self.seq if seq is None else seq, "timestamp_ms": time.time_ns() // 1_000_000 - age_ms,
                 "mode": "jog", "jog": axes, "hand_mm": {**dict.fromkeys("xyzr", 0), "calibrated": True},
                 "speed_pct": 20, "clutch": grip, "suction": False, "home": False, "estop": estop}
        self.assertEqual(http_json(self.feed_url, "PUT", frame), frame)

    def permit(self, held):
        self.permit_seq += 1
        http_json(self.api + "/permit", "POST", {"held": held, "seq": self.permit_seq, "session_id": self.token})

    def until(self, predicate, tick=None, timeout=3):
        deadline = time.monotonic() + timeout
        while True:
            state = http_json(self.api + "/state")
            if predicate(state):
                return state
            self.assertLess(time.monotonic(), deadline, state)
            if tick:
                tick()
            time.sleep(.055)

    def frame(self, x=0, grip=False, **kwargs):
        self.permit(True)
        self.write(x, grip, **kwargs)

    def arm(self):
        self.write(1, True)  # A held stick from before arm must not be replayed.
        self.token = http_json(self.api + "/arm", "POST", {"source": "firebase"})["session_id"]
        self.permit(False)
        self.until(lambda s: s["phase"] == "ready")
        self.frame(1, True)
        held = self.until(lambda s: s["accepted_clutch"] is True, lambda: self.frame(1, True))
        self.assertFalse(held["neutral_seen"])
        self.assertEqual(self.controller.log("motion"), [])
        return self.until(lambda s: s["neutral_seen"], self.frame)

    def test_analog_jog_release_then_quest_repeats_seq(self):
        initial = self.arm()
        for x, expected_speed in ((.1, 20), (.55, 50), (1, 80)):
            self.frame(x, True)
            state = self.until(lambda s: s["jog_speed_pct"] == expected_speed and s["pose"][0] > initial["pose"][0],
                               lambda: self.frame(x, True))
            self.assertEqual(state["phase"], "moving")
            self.assertTrue(any(cmd.endswith(f",SpeedL={expected_speed},CP=50)")
                                for cmd in self.controller.log("motion")))
            initial = state

        self.frame()
        released = self.until(lambda s: s["phase"] == "ready" and s["neutral_seen"]
                              and s["accepted_clutch"] is False, self.frame)
        self.assertEqual(released["jog_speed_pct"], 0)
        count = len(self.controller.log("motion"))
        for _ in range(3):
            self.frame()
            time.sleep(.08)
        self.assertEqual(len(self.controller.log("motion")), count)
        self.assertEqual(http_json(self.api + "/state")["pose"], released["pose"])
        self.assertIn("RobotMode()", self.controller.log("dashboard"))

        self.frame(.55, True)
        self.until(lambda s: s["jog_speed_pct"] == 50, lambda: self.permit(True))
        accepted_seq = self.seq
        # Extend the independent browser lease beyond this Quest frame's expiry.
        # Fresh write times with a repeated Quest seq must not renew the command lease.
        renew_through = time.monotonic() + .4
        def repeat():
            if time.monotonic() < renew_through:
                self.permit(True)
            self.write(1, True, seq=accepted_seq)
        fault = self.until(lambda s: s["phase"] == "fault" and not s["active"], repeat)
        self.assertIn("คำสั่งจอย", fault["error"])
        self.assertEqual(fault["jog_speed_pct"], 0)
        self.assertFalse(any(",SpeedL=80," in cmd for cmd in self.controller.log("motion")[count:]))
        self.assertEqual(self.controller.log("dashboard")[-1], "DisableRobot()")

    def test_feed_becomes_unavailable_while_gripped(self):
        self.arm()
        self.until(lambda s: s["phase"] == "moving", lambda: self.frame(.55, True))
        self.feed.offline.set()
        # The independent browser permit already has a fresh lease.
        fault = self.until(lambda s: s["phase"] == "fault" and not s["active"])
        self.assertIn("Firebase", fault["error"])
        self.assertEqual(self.controller.log("dashboard")[-4:],
                         ["ResetRobot()", "DOExecute(9,0)", "DOExecute(10,0)", "DisableRobot()"])

    def test_stale_snapshot_and_remote_estop(self):
        self.write(1, True, age_ms=2000)
        self.assertEqual(http_json(self.api + "/control")["status"], "stale")
        self.arm()
        self.until(lambda s: s["phase"] == "moving", lambda: self.frame(.55, True))
        self.frame(estop=True)
        fault = self.until(lambda s: s["phase"] == "fault" and not s["active"])
        self.assertIn("E-stop", fault["error"])
        self.assertEqual(self.controller.log("dashboard")[-1], "DisableRobot()")
