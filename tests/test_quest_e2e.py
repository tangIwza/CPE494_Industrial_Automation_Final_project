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
from quest_headset import run_quest_supervisor


HOST = "127.0.0.1"
CONTROL = "/maintenance/control.json"
LATEST = "/robot_queue/latest.json"


def http_json(url, method="GET", data=None):
    body = None if data is None else json.dumps(data).encode()
    request = Request(url, data=body, method=method, headers={"Content-Type": "application/json"})
    with urlopen(request, timeout=2) as response:
        return json.load(response)


class LatestControl(BaseHTTPRequestHandler):
    """Serve the current controller frame and latest order over RTDB-style REST."""

    def do_PUT(self):
        if self.path not in (CONTROL, LATEST):
            return self.send_error(404)
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        with self.server.lock:
            self.server.values[self.path] = data
        self.reply(data)

    def do_GET(self):
        if self.path not in (CONTROL, LATEST):
            return self.send_error(404)
        if self.server.offline.is_set():
            return self.send_error(503)
        with self.server.lock:
            frame = self.server.values.get(self.path)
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
    """A queued drive. GetPose reports motion over time, independently of each ACK."""

    def __init__(self):
        self.lock = threading.Lock()
        self.commands = []
        self.output_events = []
        self.pending = deque()
        self.pose = (220., 72., 0., -119.)
        self.updated = time.monotonic()

    def reply(self, channel, command):
        with self.lock:
            self.commands.append((channel, command))
            now = time.monotonic()
            if channel == "dashboard" and command.startswith("DOExecute("):
                self.output_events.append((command, now))
            dt, self.updated = now - self.updated, now
            while self.pending:
                target, speed = self.pending[0]
                delta = tuple(b - a for a, b in zip(self.pose, target))
                distance = max(math.hypot(*delta[:3]), abs(delta[3]))
                if distance > dt * speed:
                    fraction = dt * speed / distance
                    self.pose = tuple(a + fraction * d for a, d in zip(self.pose, delta))
                    break
                self.pose = target
                dt -= distance / speed
                self.pending.popleft()

            result = ""
            if command.startswith("MovL(") and channel == "motion":
                x, y, z, r, speed, cp = command[5:-1].split(",")
                if cp != "CP=50":
                    return f"-1,{{}},{command};"
                self.pending.append((tuple(map(float, (x, y, z, r))), int(speed.removeprefix("SpeedL="))))
            elif channel != "dashboard":
                return f"-1,{{}},{command};"
            elif command == "GetPose()":
                result = ",".join(f"{axis:.6f}" for axis in self.pose)
            elif command == "RobotMode()":
                result = "7" if self.pending else "5"
            elif command == "ResetRobot()":
                self.pending.clear()
            elif command not in ("EnableRobot()", "SpeedFactor(100)", "User(0)", "Tool(0)",
                                  "DisableRobot()", "DOExecute(9,0)", "DOExecute(10,0)",
                                  "DOExecute(9,1)", "DOExecute(10,1)"):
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
        self.feed.values = {}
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
        self.station = station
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

    def write(self, x=0, grip=False, *, seq=None, age_ms=0, estop=False, raw=False, trigger=0,
              tracked=True, home=False, left_y=0, right_stick=(0, 0), y_button=False):
        self.seq += 1
        frame = {"seq": self.seq if seq is None else seq, "timestamp_ms": time.time_ns() // 1_000_000 - age_ms,
                 "mode": "jog", "speed_pct": 20, "clutch": False, "home": False, "suction": False,
                 "estop": estop, "jog": dict.fromkeys("xyzr", 0)}
        if raw:
            frame["left"] = {"tracked": True, "stick": {"x": x, "y": left_y}, "grip": int(grip),
                             "btn_x": home, "btn_y": y_button}
            frame["right"] = {"tracked": tracked, "stick": {"x": right_stick[0], "y": right_stick[1]},
                              "trigger": trigger, "btn_b": False}
        else:
            frame["jog"]["x"] = x
            frame["clutch"] = grip
            frame["hand_mm"] = {**dict.fromkeys("xyzr", 0), "calibrated": True}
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

    def arm(self, *, raw=False, trigger=0):
        grip = not raw  # Legacy Jog uses Grip; raw Jog uses the stick itself.
        self.write(1, grip, raw=raw, trigger=trigger)  # Pre-arm inputs must not be replayed.
        self.token = http_json(self.api + "/arm", "POST", {"source": "firebase"})["session_id"]
        self.permit(False)
        self.until(lambda s: s["phase"] == "ready")
        self.frame(1, grip, raw=raw, trigger=trigger)
        held = self.until(lambda s: s["accepted_clutch"] is grip, lambda: self.frame(1, grip, raw=raw, trigger=trigger))
        self.assertFalse(held["neutral_seen"])
        self.assertEqual(self.controller.log("motion"), [])
        return self.until(lambda s: s["neutral_seen"], lambda: self.frame(raw=raw))

    def test_raw_trigger_and_jog_work_without_grip_while_home_stays_grip_gated(self):
        initial = self.arm(raw=True)
        self.until(lambda s: s["jog_speed_pct"] == 50 and s["pose"][0] > initial["pose"][0],
                   lambda: self.frame(.55, raw=True))
        self.assertTrue(any(c.endswith(",SpeedL=50,CP=50)") for c in self.controller.log("motion")))
        self.until(lambda s: s["suction"] is True and s["accepted_clutch"] is False,
                   lambda: self.frame(.55, raw=True, trigger=1, home=True))
        # The same held X must not start Home on a later Grip press. Holding the
        # trigger through that change must not pulse the valve a second time.
        self.until(lambda s: s["accepted_clutch"] is True and s["jog_speed_pct"] == 50,
                   lambda: self.frame(.55, True, raw=True, trigger=1, home=True))
        self.assertTrue(all("CP=50" in cmd for cmd in self.controller.log("motion")))

        # Releasing Grip with the stick deflected still jogs. Only centering stops it.
        self.until(lambda s: s["accepted_clutch"] is False and s["jog_speed_pct"] == 50,
                   lambda: self.frame(.55, raw=True, trigger=1))
        self.until(lambda s: s["phase"] == "ready" and s["accepted_clutch"] is False and s["jog_speed_pct"] == 0,
                   lambda: self.frame(raw=True, trigger=1))
        stopped_moves = len(self.controller.log("motion"))
        self.until(lambda s: s["suction"] is False, lambda: self.frame(raw=True, trigger=0))
        self.assertEqual(len(self.controller.log("motion")), stopped_moves)
        outputs = self.controller.log("dashboard")
        self.assertEqual((outputs.count("DOExecute(9,1)"), outputs.count("DOExecute(10,1)")), (1, 1))

    def test_headset_y_toggle_controls_real_protocol_without_browser_arming(self):
        order_url = f"http://{HOST}:{self.feed.server_port}{LATEST}"
        self.override(backend, "LATEST_URL", order_url)
        self.assertEqual(http_json(order_url, "PUT", {"status": "paid"}), {"status": "paid"})
        self.write(raw=True, y_button=True)
        self.station.quest_worker = threading.Thread(target=run_quest_supervisor,
                                                    args=(self.station, self.station.quest_shutdown), daemon=True)
        self.station.quest_worker.start()

        def enabled_neutral():
            self.write(raw=True, y_button=True)

        denied = self.until(lambda s: "finish" in (s["quest_message"] or ""), enabled_neutral)
        self.assertFalse(denied["active"])
        self.assertNotIn("EnableRobot()", self.controller.log("dashboard"))
        self.assertEqual(self.controller.log("motion"), [])

        self.assertEqual(http_json(order_url, "PUT", {"status": "finish"}), {"status": "finish"})
        armed = self.until(lambda s: s["active"] and s["accepted_mode"] == "jog",
                           lambda: self.write(.55, raw=True, y_button=True))
        self.assertFalse(armed["neutral_seen"])
        self.assertEqual(self.controller.log("motion"), [])
        ready = self.until(lambda s: s["neutral_seen"], enabled_neutral)
        self.assertEqual(ready["owner"], "quest")
        self.until(lambda s: s["pose"][0] > ready["pose"][0], lambda: self.write(.55, raw=True, y_button=True))
        self.assertTrue(any("SpeedL=50" in command for command in self.controller.log("motion")))
        ended = self.until(lambda s: not s["active"], lambda: self.write(.55, raw=True, trigger=1, y_button=False))
        self.assertEqual(ended["phase"], "stopped", ended)
        self.assertIn("DisableRobot()", self.controller.log("dashboard"))
        self.assertNotIn("DOExecute(9,1)", self.controller.log("dashboard"))

    def test_both_raw_sticks_move_all_four_axes_without_grip(self):
        origin = self.arm(raw=True)["pose"]
        def all_axes():
            self.frame(.2, raw=True, left_y=-.3, right_stick=(.4, .5))
        moved = self.until(lambda s: s["pose"][0] > origin[0] and s["pose"][1] < origin[1]
                           and s["pose"][2] > origin[2] and s["pose"][3] > origin[3], all_axes)
        self.assertFalse(moved["accepted_clutch"])
        self.assertGreater(moved["jog_speed_pct"], 0)
        self.until(lambda s: s["phase"] == "ready" and not s["jog_speed_pct"], lambda: self.frame(raw=True))

    def test_raw_tracking_loss_stops_an_active_session(self):
        self.arm(raw=True)
        self.until(lambda s: s["phase"] == "moving", lambda: self.frame(.55, True, raw=True))
        self.frame(.55, True, raw=True, tracked=False)
        self.until(lambda s: s["phase"] == "fault" and not s["active"])
        self.assertEqual(self.controller.log("dashboard")[-1], "DisableRobot()")

    def test_centered_raw_trigger_alone_sends_two_half_second_tcp_pulses(self):
        self.arm(raw=True, trigger=1)
        with self.controller.lock:
            baseline = len(self.controller.output_events)
            self.assertFalse(any(cmd.endswith(",1)") for cmd, _ in self.controller.output_events))
        # Release while the suction coil is still energized. The falling edge
        # must reach DO10 once the DO9 pulse completes, even with no Jog or Grip.
        self.until(lambda _: "DOExecute(9,1)" in self.controller.log("dashboard"),
                   lambda: self.frame(raw=True, trigger=1))
        released = self.until(lambda s: s["suction"] is False, lambda: self.frame(raw=True, trigger=0))
        self.assertFalse(released["accepted_clutch"])
        self.assertEqual(self.controller.log("motion"), [])
        with self.controller.lock:
            pulses = self.controller.output_events[baseline:]
        self.assertEqual([cmd for cmd, _ in pulses], [
            "DOExecute(9,1)", "DOExecute(9,0)", "DOExecute(10,1)", "DOExecute(10,0)"])
        for start, end in ((0, 1), (2, 3)):
            self.assertGreaterEqual(pulses[end][1] - pulses[start][1], .49)

    def test_recovery_neutral_and_disarm_do_not_release_a_held_item(self):
        self.arm(raw=True)
        self.until(lambda s: s["suction"] is True, lambda: self.frame(raw=True, trigger=1))
        self.feed.offline.set()
        self.until(lambda s: s["phase"] == "waiting_feed", lambda: self.permit(True))
        self.feed.offline.clear()
        for _ in range(6):
            self.frame(raw=True, trigger=1)
            time.sleep(.075)
        self.assertFalse(http_json(self.api + "/state")["neutral_seen"])
        recovered = self.until(lambda s: s["neutral_seen"], lambda: self.frame(raw=True))
        self.assertTrue(recovered["suction"])
        http_json(self.api + "/disarm", "POST", {"session_id": self.token, "cause": "operator"})
        self.until(lambda s: not s["active"])
        outputs = self.controller.log("dashboard")
        self.assertEqual(outputs.count("DOExecute(9,1)"), 1)
        self.assertNotIn("DOExecute(10,1)", outputs)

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
        # Fresh timestamps with a repeated seq cannot renew the command lease.
        def repeat():
            self.permit(True)
            self.write(1, True, seq=accepted_seq)
        waiting = self.until(lambda s: s["phase"] == "waiting_feed", repeat)
        self.assertTrue(waiting["active"])
        self.assertFalse(waiting["neutral_seen"])
        self.assertEqual(waiting["jog_speed_pct"], 0)
        self.assertFalse(any(",SpeedL=80," in cmd for cmd in self.controller.log("motion")[count:]))
        # The independent browser operator lease stays mandatory while waiting.
        fault = self.until(lambda s: not s["active"] and s["phase"] == "fault")
        self.assertIn("ผู้ควบคุม", fault["error"])
        self.assertEqual(self.controller.log("dashboard")[-1], "DisableRobot()")

    def test_feed_loss_flushes_queue_and_requires_fresh_neutral_then_deflection(self):
        self.arm(raw=True)
        self.until(lambda s: s["jog_speed_pct"] == 50, lambda: self.frame(.55, raw=True))
        resets = self.controller.log("dashboard").count("ResetRobot()")
        self.feed.offline.set()
        self.until(lambda s: s["phase"] == "waiting_feed" and not s["neutral_seen"]
                   and self.controller.log("dashboard").count("ResetRobot()") > resets, lambda: self.permit(True))
        count = len(self.controller.log("motion"))
        self.feed.offline.clear()
        # A deflected stick and held tool buttons across reconnect cannot replay.
        for _ in range(6):
            self.frame(1, raw=True, home=True, trigger=1)
            time.sleep(.075)
        waiting = http_json(self.api + "/state")
        self.assertTrue(waiting["active"])
        self.assertFalse(waiting["neutral_seen"])
        self.assertEqual(waiting["jog_speed_pct"], 0)
        self.assertEqual(len(self.controller.log("motion")), count)
        outputs = self.controller.log("dashboard")
        self.assertEqual(outputs.count("ResetRobot()"), resets + 1)
        self.assertNotIn("DOExecute(9,1)", outputs)
        self.assertNotIn("DOExecute(10,1)", outputs)
        self.assertNotIn("DisableRobot()", outputs)
        self.until(lambda s: s["phase"] == "ready" and s["neutral_seen"], lambda: self.frame(raw=True))
        self.assertEqual(len(self.controller.log("motion")), count)
        self.until(lambda s: s["jog_speed_pct"] == 50 and s["moves_sent"] > waiting["moves_sent"],
                   lambda: self.frame(.55, raw=True))

    def test_raw_sender_261_ms_ahead_can_jog_in_an_armed_session(self):
        self.arm(raw=True)
        moving = self.until(lambda s: s["jog_speed_pct"] == 50,
                            lambda: self.frame(.55, raw=True, age_ms=-261))
        self.assertTrue(moving["active"])
        self.assertTrue(any(",SpeedL=50," in command for command in self.controller.log("motion")))

    def test_stale_snapshot_and_remote_estop(self):
        self.write(1, True, age_ms=2000)
        self.assertEqual(http_json(self.api + "/control")["status"], "stale")
        self.arm()
        self.until(lambda s: s["phase"] == "moving", lambda: self.frame(.55, True))
        self.frame(estop=True)
        fault = self.until(lambda s: s["phase"] == "fault" and not s["active"])
        self.assertIn("E-stop", fault["error"])
        self.assertEqual(self.controller.log("dashboard")[-1], "DisableRobot()")
