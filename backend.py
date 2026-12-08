"""Gem station. Run python backend.py for the MG400, or add --simulate for offline work.
Station.start() selects the driver, _worker() opens it and _cycle() runs each order.
"""

import argparse
import asyncio
from collections import deque
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import closing, contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from http.client import HTTPException as HTTPReadError
import json
import math
import os
from pathlib import Path
import socket
import sqlite3
from threading import Condition, Event, Lock, Thread
from time import monotonic, sleep, time_ns
from urllib.error import HTTPError
from urllib.request import Request as URLRequest, urlopen
from uuid import uuid4

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
import uvicorn

if __package__:
    from .dobot_api import DASHBOARD_PORT, MOTION_PORT, CoordinateFrameError, HardwareRobot, RobotError, read_feedback
    from .twin_motion import JogCommand, forward, inverse, within_joint_limits
    from .twin_payload import TwinPayload
    from .maintenance_robot import HAND_XYZ_LIMITS, LEASE, QUEST_FUTURE_MS, QUEST_HAND_SPEED_PCT, PhysicalMaintenance
    from .quest_headset import quest_stop_observation, run_quest_supervisor
else:
    from dobot_api import DASHBOARD_PORT, MOTION_PORT, CoordinateFrameError, HardwareRobot, RobotError, read_feedback
    from twin_motion import JogCommand, forward, inverse, within_joint_limits
    from twin_payload import TwinPayload
    from maintenance_robot import HAND_XYZ_LIMITS, LEASE, QUEST_FUTURE_MS, QUEST_HAND_SPEED_PCT, PhysicalMaintenance
    from quest_headset import quest_stop_observation, run_quest_supervisor

# MG400 controller on the robot LAN. The web dashboard listens on localhost.
ROBOT_IP = "192.168.1.6"
ROOT = Path(__file__).resolve().parent
DIST = ROOT / "dist"
MAX_BODY = 1024 * 1024


def firebase_base_url():
    base = os.getenv("FIREBASE_RTDB_URL")
    if base is None:
        try:
            base = (ROOT / "data" / "firebase_url.txt").read_text(encoding="utf-8-sig")
        except FileNotFoundError:
            return ""
    return base.strip().rstrip("/")


MAX_QUEST_CLOCK_LEAD_MS = 2000


def quest_clock_lead_ms():
    value = os.getenv("QUEST_CLOCK_LEAD_MS")
    if value is None:
        try:
            value = (ROOT / "data" / "quest_clock_lead_ms.txt").read_text(encoding="utf-8-sig")
        except FileNotFoundError:
            return 0
    value = value.strip()
    if not value.isascii() or not value.isdecimal() or int(value) > MAX_QUEST_CLOCK_LEAD_MS:
        raise ValueError(f"QUEST_CLOCK_LEAD_MS must be an integer between 0 and {MAX_QUEST_CLOCK_LEAD_MS}")
    return int(value)


FIREBASE_BASE = firebase_base_url()
QUEST_CLOCK_LEAD_MS = quest_clock_lead_ms()
LATEST_URL = FIREBASE_BASE + "/robot_queue/latest.json" if FIREBASE_BASE else ""
MAINTENANCE_URL = FIREBASE_BASE + "/maintenance/control.json" if FIREBASE_BASE else ""
MAX_RESPONSE_BYTES = 1024 * 1024
CONTROL_MAX_BYTES = 16 * 1024
CONTROL_MAX_AGE_MS = 1500
CONTROL_CLOCK_WAIT_MS = 80  # At most one Quest polling interval.
CONVEYOR_SECONDS = 10

MAINTENANCE_STOP_REASONS = {
    "operator": "ผู้ใช้กดหยุดการควบคุมหุ่นจริง",
    "focus": "หยุด Maintenance เมื่อหน้าควบคุมเสียโฟกัสหรือถูกซ่อน",
    "navigation": "หยุด Maintenance เมื่อออกจากหน้าควบคุมหรือเปลี่ยนจอย",
    "telemetry": "หยุด Maintenance เพราะหน้าเว็บอ่านสถานะหุ่นไม่ได้ระหว่างควบคุม",
    "input": "หยุด Maintenance เพราะหน้าเว็บยืนยันการส่งคำสั่งจอยไม่ได้",
    "remote": "หยุด Maintenance เพราะสัญญาณจอย Quest ไม่พร้อม",
}

SLOT_POINTS = {int(slot): tuple(points) for slot, points in
               json.loads((ROOT / "slot_points.json").read_text(encoding="utf-8")).items()}
TAUGHT_POINTS = tuple(f"P{i}" for i in range(1, 17))
POINTS = (*TAUGHT_POINTS, "P17")
# The teaching screen skips P4. Its P5–P10 are pickup points P4–P9 here.
PICKUP_POSES = {
    "P1": (241.27, 252.20, -62, -33),
    "P2": (201.27, 252.20, -62, -33),
    "P3": (161.27, 252.20, -62, -33),
    "P4": (201.27, 292.20, -62, -33),
    "P5": (241.27, 292.20, -62, -33),
    "P6": (241.27, 332.20, -62, -119),
    "P7": (201.27, 332.20, -62, -119),
    "P8": (161.27, 332.20, -62, -119),
    "P9": (241.27, 372.20, -62, -119),
}
# P13 uses the original P14 transfer pose. P14 is the waypoint for dropping gems.
TRANSFER_POSES = {
    "P10": (352.58, 69.997, 112.94, 64),
    "P11": (220, 72, -6, -119),
    "P12": (297, 72, -6, -119),
    "P13": (250.20, 140.88, 182.32, 64),
    "P14": (344.64, 184.38, 112.94, -36),
}
BOW_POSES = {
    "P15": (164, 371, -80, -202),
    "P16": (351, 72, 74, -283),
}


class StateConflict(ValueError):
    pass


class Interrupted(Exception):
    pass


class SimulationRobot:
    def __init__(self, position):
        self.cancel = Event()
        self.position = position

    def open(self):
        pass

    def move(self, kind, pose, speed_percent=None, *, cancelled=None):
        duration = 0.20 if speed_percent is None else 0.20 * 100 / speed_percent
        origin = self.position.copy()
        joint_move = kind == "JointMovJ"
        if joint_move:
            origin = inverse(origin)
            if origin is None:
                raise ValueError("ตำแหน่งจำลองอยู่นอกระยะแขน")
        start = monotonic()
        while True:
            if cancelled is not None and cancelled.is_set():
                return
            elapsed = monotonic() - start
            fraction = min(1., elapsed / duration)
            current = pose if fraction == 1 else [a + (b - a) * fraction for a, b in zip(origin, pose)]
            self.position[:] = forward(current) if joint_move else current
            if fraction == 1:
                return
            if self.cancel.wait(min(0.025, duration - elapsed)):
                raise Interrupted("Stopped during simulated travel")

    def output(self, channel, on):
        if on and self.cancel.is_set():
            raise Interrupted("Stopped before output ON")

    def halt(self):
        self.cancel.set()

    def cancel_step(self):
        # The per-step event wakes the simulated move independently of the order session.
        pass

    def close(self):
        self.halt()


class Run:
    def __init__(self, robot, config, manual_point=None, *, jog_only=False):
        self.robot = robot
        self.config = config
        self.manual_point = manual_point
        self.jog_only = jog_only
        self.connected = False
        self.order_read = Lock()
        self.stop = Event()
        self.worker = None

    def wait(self, seconds=0):
        if self.stop.wait(seconds):
            raise Interrupted("Operator stopped the cycle")


class Station:
    def __init__(self, db_path, hardware=False, robot_ip=ROBOT_IP, *, watch_quest=False,
                 simulation_data_dir=None, automatic_orders=False):
        self.store = Store(db_path)
        if not hardware and simulation_data_dir is not None:
            self.store.import_simulation_reference(simulation_data_dir)
        self.mode = "hardware" if hardware else "simulation"
        self.automatic_orders = bool(hardware and automatic_orders)
        self.order_hold = self.store.order_hold() if self.automatic_orders else None
        self.robot_ip = robot_ip
        self.simulated_position = [0., 0., 0., 0.]
        self.simulation_has_pose = False
        self.feedback_lock = Lock()
        self.feedback_time = -math.inf
        self.feedback = None
        self.feedback_timer = None
        self.feedback_changed = -math.inf
        self.feedback_stamp = None
        self.cv = Condition()
        self.run = None
        self.jog_command = None
        self.jog_cancel = Event()
        self.jog_moving = False
        self.jog_braking = False
        self.jog_brake_error = None
        self.jog_last = None
        self.twin_payload = TwinPayload()
        self.maintenance = None
        self.maintenance_id = None
        self.maintenance_worker = None
        self.maintenance_result = None
        self.maintenance_owner = None
        # Old browser stop requests must not match a new session after a restart.
        self.quest_generation = uuid4().int >> 84
        self.quest_message = None
        self.quest_admitted_ms = None
        self.quest_transition = False
        self.stop_epoch = 0
        self.quest_was_running = False
        self.resume_after_quest = None
        self.quest_shutdown = Event()
        self.quest_worker = None
        self.closing = False
        self.phase = "stopped"
        self.error = None
        self.active = None
        self.manual_result = None
        self.events = deque(maxlen=200)
        self.config = self.store.config()
        self.outputs = self._output_state(None if hardware else False)
        self.firebase = {"url": LATEST_URL, "status": "พักการอ่าน", "last_seen": None}
        self.finish_worker = None
        if self.automatic_orders and self.order_hold is None:
            try:
                self._start_run()
            except (ValueError, RuntimeError, OSError) as exc:
                # Keep the dashboard available to correct missing poses or retry a failed start.
                with self.cv:
                    self.phase, self.error = "fault", str(exc)
                    self._hold_after_stop()
        if hardware and FIREBASE_BASE:
            self.finish_worker = Thread(target=self._publish_finishes, name="firebase-finishes", daemon=True)
            self.finish_worker.start()
        if hardware and watch_quest and MAINTENANCE_URL:
            self.quest_worker = Thread(target=run_quest_supervisor, args=(self, self.quest_shutdown),
                                       name="quest-mode", daemon=True)
            self.quest_worker.start()

    def _output_state(self, value):
        return dict.fromkeys((9, 10, self.config["conveyor_do"]), value)

    def _publish_finishes(self):
        retry_seconds = 1
        while True:
            with self.cv:
                pending = self.cv.wait_for(lambda: self.closing or self.store.pending_firebase_finish())
                if self.closing:
                    return
                seq, order = pending
            try:
                finish_firebase_order(order)
            except (OSError, ValueError, RecursionError) as exc:
                with self.cv:
                    if retry_seconds == 1:
                        self._log(f"{order['order_id']} · รอส่งผลจบงานไป Firebase · {exc}")
                    self.cv.wait_for(lambda: self.closing, timeout=retry_seconds)
                retry_seconds = min(30, retry_seconds * 2)
            else:
                with self.cv:
                    self.store.ack_firebase_finish(seq)
                    self._log(f"{order['order_id']} · ซิงก์ผลจบงานกับ Firebase แล้ว")
                retry_seconds = 1

    def live_pose(self):
        if self.mode == "simulation":
            return {"mode": self.mode, "status": "live", "pose": self.simulated_position.copy()}
        sample = self._sample()
        return {key: sample[key] for key in ("mode", "status", "pose", "reason") if key in sample}

    def _sample(self, *, fresh=False):
        if self.mode == "simulation":
            pose = self.simulated_position.copy()
            # Until the order simulator first moves, its legacy Setup pose is a zero sentinel.
            if not self.simulation_has_pose and not any(pose):
                pose = forward((0., 0., 0., 0.))
            return {"mode": self.mode, "status": "live", "pose": pose, "joints": inverse(pose),
                    "sampled_at_ms": time_ns() // 1_000_000}
        # Concurrent Setup tabs share the same recent result. Keep feedback I/O
        # independent of the station lock and the motion/stop command sockets.
        with self.feedback_lock:
            if fresh or monotonic() - self.feedback_time >= 0.10:
                try:
                    frame = read_feedback(self.robot_ip)
                    now = monotonic()
                    if frame["timer"] != self.feedback_timer:
                        self.feedback_timer = frame["timer"]
                        self.feedback_changed = now
                        self.feedback_stamp = time_ns() // 1_000_000
                    if now - self.feedback_changed > 0.65:
                        raise TimeoutError("MG400 feedback timer stopped")
                    self.feedback = {"mode": self.mode, "status": "live", "pose": frame["pose"],
                                     "joints": frame["joints"], "sampled_at_ms": self.feedback_stamp,
                                     "robot_mode": frame["robot_mode"],
                                     "digital_outputs": frame["digital_outputs"]}
                except (OSError, RobotError) as exc:
                    reason = "connection"
                    if isinstance(exc, CoordinateFrameError):
                        reason = "coordinate_frame"
                    elif isinstance(exc, RobotError):
                        reason = "invalid_feedback"
                    self.feedback = {"mode": self.mode, "status": "unavailable", "pose": None,
                                     "joints": None, "sampled_at_ms": None, "reason": reason}
                self.feedback_time = monotonic()
            return self.feedback

    def _jog_blocker(self):
        # Called under cv. Reservations participate in the same lock as order claims and Quest.
        if self.order_hold:
            return "สถานีพักการควบคุม กลับไปรับออเดอร์ที่หน้าตั้งค่าก่อน Jog"
        if self.jog_command:
            return "กำลังขยับหนึ่งก้าว"
        if self.maintenance or self.quest_transition:
            return "Maintenance หรือ Quest กำลังใช้แขน"
        if self.closing or self.phase not in ("stopped", "idle") or self.error:
            return "สถานีกำลังทำงาน กำลังหยุด หรือมีข้อผิดพลาด"
        if self.active or self.store.has_queued():
            return "มีออเดอร์กำลังทำหรือรอในคิว"
        return None

    def telemetry(self):
        sample = dict(self._sample())
        bits = sample.pop("digital_outputs", None)
        with self.cv:
            reason = self._jog_blocker()
            reason = reason or self._step_feedback_error(sample)
            outputs = self.outputs.copy()
            if self.mode == "hardware":
                outputs = {ch: None if bits is None else bool(bits & (1 << (ch - 1))) for ch in outputs}
            return {**sample, "outputs": outputs, "payload": self.twin_payload.snapshot(),
                    "jog": {"available": reason is None, "reason": reason, "last": self.jog_last,
                            "active_id": self.jog_command.id if self.jog_command else None}}

    @staticmethod
    def _step_feedback_error(sample):
        if sample["status"] != "live":
            return "ไม่มี feedback สดจากแขนกล"
        if sample["mode"] == "hardware" and sample["robot_mode"] not in (4, 5):
            return f"คอนโทรลเลอร์ไม่ว่างสำหรับ Jog (RobotMode {sample['robot_mode']})"
        return None

    def jog_step(self, data):
        command = JogCommand.parse(data)
        with self.cv:
            if self.store.jog_was_accepted(command):
                return {"id": command.id}
            reason = self._jog_blocker()
            if reason:
                raise StateConflict(reason)
            self.store.record_jog(command)
            self.jog_command = command
            self.jog_cancel = Event()
            self.jog_brake_error = None
            try:
                if self.run is None:
                    self._start_run(jog_only=True)
                else:
                    self.phase = "manual"
                    self.cv.notify_all()
            except Exception:
                self.jog_command = None
                raise
            return {"id": command.id}

    def stop_jog(self, data):
        if set(data) != {"id"} or not isinstance(data["id"], str):
            raise ValueError("ระบุรหัสก้าวที่ต้องการหยุด")
        with self.cv:
            if not self.jog_command or self.jog_command.id != data["id"]:
                return  # A delayed Stop must never brake a newer step or order.
            self.jog_cancel.set()
            if not self.jog_moving or self.jog_braking:
                return
            self.jog_braking = True
            robot = self.run.robot
        try:
            robot.cancel_step()
        except Exception as exc:
            with self.cv:
                self.jog_brake_error = str(exc)
            raise
        finally:
            with self.cv:
                self.jog_braking = False
                self.cv.notify_all()

    def _complete_jog(self, status, error=None):
        # cv is held throughout. This releases both the motion and brake reservation.
        self.jog_last = {"id": self.jog_command.id, "status": status, "error": error}
        self.jog_command = None
        self.jog_moving = False
        self.cv.notify_all()

    def _execute_jog(self, run):
        with self.cv:
            command = self.jog_command
            cancelled = self.jog_cancel
        sample = self._sample(fresh=True)
        try:
            reason = self._step_feedback_error(sample)
            if reason:
                raise ValueError(reason)
            kind, target = command.motion(sample)
            if self.mode == "simulation" and kind == "MovL":
                joints = inverse(target)
                if joints is None or not within_joint_limits(joints):
                    raise ValueError("เป้าหมายอยู่นอกขอบเขตแขนจำลอง")
        except ValueError as exc:
            with self.cv:
                self._complete_jog("failed", str(exc))
            return
        with self.cv:
            run.wait()
            if cancelled.is_set():
                self._complete_jog("stopped")
                return
            self.jog_moving = True
            if self.mode == "simulation":
                self.simulated_position[:] = sample["pose"]
                self.simulation_has_pose = True
        try:
            run.robot.move(kind, target, speed_percent=command.speed_pct, cancelled=cancelled)
        finally:
            with self.cv:
                self.jog_moving = False
                self.cv.wait_for(lambda: not self.jog_braking)
        with self.cv:
            run.wait()
            if self.jog_brake_error:
                raise RobotError(self.jog_brake_error)
            self._complete_jog("stopped" if cancelled.is_set() else "completed")

    def _log(self, message):
        self.events.appendleft({"time": datetime.now(timezone.utc).isoformat(), "message": message})

    def state(self):
        with self.cv:
            return {"mode": self.mode, "phase": self.phase, "running": self.phase in ("idle", "working"),
                    "automatic_orders": self.automatic_orders, "config_pause": self._config_pause_state(),
                    "maintenance_owner": self.maintenance_owner,
                    "robot": {"ip": self.robot_ip, "dashboard_port": DASHBOARD_PORT,
                             "motion_port": MOTION_PORT,
                             "connected": self.mode == "hardware" and bool(
                                 (self.run and self.run.connected) or
                                 (self.maintenance and self.maintenance.status()["phase"] in ("ready", "moving", "releasing")))},
                    "manual_point": self.run.manual_point if self.run else None,
                    "manual_result": self.manual_result.copy() if self.manual_result else None,
                    "error": self.error, "active": self.active.copy() if self.active else None,
                    "queue": self.store.orders(True), "history": self.store.orders(False),
                    "next_points": self.store.next_points(), "config": deepcopy(self.config),
                    "outputs": self.outputs.copy(), "firebase": self.firebase.copy(), "events": list(self.events)}

    def _config_pause_state(self):
        if self.order_hold != "config":
            return "none"
        if self.maintenance or self.quest_transition or (self.run and not self.run.manual_point):
            return "pending"
        return "paused"

    def _set_order_hold(self, hold):
        if self.automatic_orders and hold != self.order_hold:
            self.store.set_order_hold(hold)
            self.order_hold = hold

    def _hold_after_stop(self):
        if self.order_hold is None:
            self._set_order_hold("operator")

    def pause_for_config(self):
        with self.cv:
            if not self.automatic_orders or self.closing:
                raise StateConflict("โหมดพักเพื่อตั้งค่าใช้กับสถานีจริงที่รับออเดอร์อัตโนมัติ")
            if self.order_hold != "config":
                self._set_order_hold("config")
                self.stop_epoch += 1
                self.resume_after_quest = False
                self.firebase["status"] = "พักการอ่าน"
                self._log("พักการรับออเดอร์เพื่อตั้งค่าสถานี")
                if self.maintenance:
                    self.maintenance.stop("หยุด Maintenance เพื่อตั้งค่าสถานี")
                self.cv.notify_all()
            return self.state()

    def resume_orders(self):
        with self.cv:
            if not self.automatic_orders or self.closing or self.maintenance or self.quest_transition:
                raise StateConflict("สถานียังไม่พร้อมกลับไปรับออเดอร์")
            if self.run:
                if (not self.order_hold and not self.run.stop.is_set() and not self.run.manual_point
                        and not self.run.jog_only and self.phase in ("starting", "idle", "working")):
                    return self.state()
                raise StateConflict("รอให้แขนกลหยุดก่อนกลับไปรับออเดอร์")
            previous = self.order_hold
            self._set_order_hold(None)
            try:
                self._start_run()
            except (ValueError, RuntimeError, OSError):
                self._set_order_hold(previous or "operator")
                raise
            return self.state()

    def configure(self, data):
        with self.cv:
            if (self.run or self.maintenance or self.quest_transition
                    or (self.automatic_orders and self.order_hold != "config")):
                raise StateConflict("หยุดระบบก่อนแก้ไขการตั้งค่า")
            config = validate_config(data, self.config["points"])
            self.store.save_config(config)
            self.config = config
            self.outputs = self._output_state(None if self.mode == "hardware" else False)
            self._log("บันทึกพิกัดและการตั้งค่าแล้ว")

    def manual_order(self, data):
        order = validate_order({"order_id": data.get("order_id", f"TEST-{uuid4().hex[:12]}"),
                                "status": "paid", "slots": data.get("slots")})
        with self.cv:
            if self.order_hold == "config":
                raise StateConflict("สถานีพักการรับออเดอร์เพื่อตั้งค่า")
            if not self._enqueue(order, "dashboard"):
                raise StateConflict(f"รับ order_id {order['order_id']} ไปแล้ว")
        return order["order_id"]

    def _enqueue(self, order, source):
        if not self.store.enqueue(order, source):
            return False
        self._log(f"{order['order_id']} · เข้าคิวจาก {source}")
        self.cv.notify_all()
        return True

    def start(self):
        with self.cv:
            if self.order_hold == "config":
                raise StateConflict("เสร็จสิ้นการตั้งค่าก่อนกลับไปรับออเดอร์")
            if self.automatic_orders:
                self.resume_orders()
            else:
                self._start_run()

    def move_to_point(self, point):
        if not isinstance(point, str) or point not in POINTS:
            raise ValueError("เลือกจุด P1 ถึง P17")
        self._start_run(point)

    def _start_run(self, manual_point=None, *, jog_only=False):
        with self.cv:
            if self.closing or self.run or self.maintenance or self.quest_transition:
                raise StateConflict("ระบบกำลังทำงานหรือกำลังหยุด")
            if self.automatic_orders and manual_point and self.order_hold != "config":
                raise StateConflict("พักสถานีเพื่อตั้งค่าก่อนเคลื่อนไปจุดที่บันทึก")
            if self.order_hold and not manual_point:
                raise StateConflict("สถานีพักการควบคุมอยู่")
            if manual_point and self.config["points"].get(manual_point) is None:
                raise StateConflict(f"{manual_point} ยังไม่มีพิกัดที่บันทึก")
            if self.mode == "hardware":
                if not manual_point and not jog_only:
                    missing = [name for name in TAUGHT_POINTS if self.config["points"].get(name) is None]
                    if missing:
                        raise StateConflict("กรอกพิกัดก่อนเริ่มใช้แขนกลจริง: " + ", ".join(missing))
                robot = HardwareRobot(self.robot_ip, self.config["conveyor_do"], motion_only=bool(manual_point or jog_only))
            else:
                robot = SimulationRobot(self.simulated_position)
            run = Run(robot, self.config, manual_point, jog_only=jog_only)
            self.run = run
            self.phase = "manual" if manual_point or jog_only else "starting"
            self.error = None
            if manual_point:
                self.manual_result = None
                self._log(f"เคลื่อนไปจุดที่บันทึก · {manual_point}")
            elif not jog_only:
                self._log("เริ่มระบบ · " + self.mode)
            run.worker = Thread(target=self._worker, args=(run,), name="station-worker")
            try:
                run.worker.start()
            except RuntimeError as exc:
                self.run = None
                self.phase = "fault"
                self.error = str(exc)
                raise

    def maintenance_state(self):
        with self.cv:
            status = self.maintenance.status() if self.maintenance else self.maintenance_result or {}
            home = status.get("home") if self.maintenance else self.config["points"].get("P13")
            return {"active": self.maintenance is not None, "phase": status.get("phase", "stopped"),
                    "owner": self.maintenance_owner, "quest_message": self.quest_message,
                    "clock_allowance_ms": QUEST_CLOCK_LEAD_MS,
                    "quest_hand_speed_pct": QUEST_HAND_SPEED_PCT,
                    "hand_workspace": dict(zip(("x", "y", "z"), HAND_XYZ_LIMITS)),
                    "quest_generation": self.quest_generation if self.maintenance_owner == "quest" else None,
                    "source": status.get("source"), "pose": status.get("pose"), "home_pose": home,
                    "hand_offset": status.get("hand_offset") if self.maintenance else None,
                    "hand_robot_origin": status.get("hand_robot_origin") if self.maintenance else None,
                    "suction": status.get("suction"), "message": status.get("message") or None,
                    "neutral_seen": status.get("neutral_seen", False), "accepted_mode": status.get("accepted_mode"),
                    "accepted_clutch": status.get("accepted_clutch"),
                    "centering_jog": status.get("centering_jog", False),
                    "jog_speed_pct": status.get("jog_speed_pct", 0),
                    "moves_sent": status.get("moves_sent", 0), "last_target": status.get("last_target"),
                    "error": status.get("message") if status.get("phase") == "fault" else None}

    def quest_sample(self):
        return maintenance_snapshot(physical=True)

    def quest_order_status(self):
        if LATEST_URL:
            order = read_firebase_json(LATEST_URL, timeout=0.65, limit=MAX_RESPONSE_BYTES)
            if isinstance(order, dict) and order.get("status") in ("paid", "finish"):
                return order["status"]
        return None

    def quest_stop_epoch(self):
        with self.cv:
            return self.stop_epoch

    def set_quest_message(self, text):
        with self.cv:
            self.quest_message = text

    def quest_session_id(self):
        with self.cv:
            return self.maintenance_id if self.maintenance_owner == "quest" else None

    def _check_maintenance_entry(self, run, epoch, valid_until, source):
        # Called with cv held before and after every wait outside the station lock.
        if (self.closing or self.order_hold or self.mode != "hardware" or epoch != self.stop_epoch
                or self.run is not run or self.maintenance or self.error
                or self.phase not in ("idle", "stopped")
                or self.jog_command or (run and (run.manual_point or run.stop.is_set()))):
            raise StateConflict("สถานียังไม่พร้อมสลับไป Maintenance")
        if valid_until is not None and monotonic() >= valid_until:
            raise StateConflict("คำสั่งเปลี่ยนโหมดจาก Quest หมดอายุ")
        if self.active or self.store.orders(True):
            raise StateConflict("กำลังทำออเดอร์หรือมีออเดอร์รอในคิว")
        if (source == "firebase" and not MAINTENANCE_URL) or self.config["points"].get("P13") is None:
            raise StateConflict("ตรวจ URL ของ Quest และจุด Home P13 ก่อนเข้า Maintenance")

    def _require_finished_order(self):
        if self.quest_order_status() != "finish":
            raise StateConflict("เข้า Maintenance ได้เมื่อออเดอร์ล่าสุดใน Firebase เป็น finish")

    def arm_quest(self, valid_until=None, *, expected_epoch=None, requested_capture_ms=None):
        return self._handoff_maintenance("firebase", headset_owned=True, valid_until=valid_until,
                                         expected_epoch=expected_epoch, requested_capture_ms=requested_capture_ms)

    def _handoff_maintenance(self, source, *, headset_owned, valid_until=None, expected_epoch=None,
                             requested_capture_ms=None):
        with self.cv:
            run = self.run
            epoch = self.stop_epoch if expected_epoch is None else expected_epoch
            if self.quest_transition:
                raise StateConflict("กำลังเปลี่ยนโหมดสถานี")
            self._check_maintenance_entry(run, epoch, valid_until, source)
            check_order = headset_owned or (self.config["firebase_enabled"] and bool(LATEST_URL))
            self.quest_transition = True
        paused = granted = False
        admitted_ms = None
        try:
            if run:
                # Finish any poll already reading an order before checking the latest
                # status. Its queue insertion and our decision must be ordered.
                if not run.order_read.acquire(timeout=0.65):
                    raise StateConflict("สถานีกำลังอ่านออเดอร์จาก Firebase")
                try:
                    if check_order:
                        self._require_finished_order()
                    with self.cv:
                        self._check_maintenance_entry(run, epoch, valid_until, source)
                        run.stop.set()
                        self.phase = "stopping"
                        paused = True
                        self.cv.notify_all()
                finally:
                    run.order_read.release()
                with self.cv:
                    closed = self.cv.wait_for(lambda: self.run is not run or self.stop_epoch != epoch, 4)
                    if not closed:
                        raise StateConflict("ยังไม่ได้รับการยืนยันว่าปิดการควบคุมออเดอร์แล้ว")
                    self._check_maintenance_entry(None, epoch, valid_until, source)
            if check_order:
                self._require_finished_order()
            if valid_until is not None:
                sample = self.quest_sample()
                observation = quest_stop_observation(sample)
                if paused and observation is not None:
                    stamp, reason = observation
                    if self._fresh_quest_stop(stamp):
                        with self.cv:
                            if epoch == self.stop_epoch and not self.closing:
                                self.phase, self.error = "fault", reason
                                self._hold_after_stop()
                                self._log(reason)
                        raise StateConflict(reason)
                control = sample.get("control")
                if (sample.get("status") != "ready" or sample.get("input_format") != "quest_sticks"
                        or sample.get("quest_y") is not True or not isinstance(control, dict)
                        or control.get("estop") is not False):
                    raise StateConflict("รอสัญญาณสดจาก Quest ที่เปิด Y ก่อนเข้า Maintenance")
                admitted_ms = control.get("timestamp_ms")
                if requested_capture_ms is not None and (type(admitted_ms) is not int or admitted_ms < requested_capture_ms):
                    raise StateConflict("รอเฟรม Quest จากคำขอ Y ล่าสุดก่อนเข้า Maintenance")
            with self.cv:
                self._check_maintenance_entry(None, epoch, valid_until, source)
                token = self._arm_maintenance(source, headset_owned=headset_owned)
                self.quest_admitted_ms = admitted_ms
                self.quest_was_running = paused or self.automatic_orders
                self.resume_after_quest = None
                self.quest_transition = False
                granted = True
                return token
        finally:
            with self.cv:
                if not granted:
                    self.quest_transition = False
                # A changed order during shutdown cancels admission. Preserve the
                # previous order mode unless an operator stopped it or closing failed.
                if (paused and not granted and self.stop_epoch == epoch and not self.closing and not self.order_hold
                        and self.phase == "stopped" and not self.error and self.run is None and not self.maintenance):
                    self._start_run()
                self.cv.notify_all()

    def release_quest(self, token, *, resume_orders=False):
        with self.cv:
            if self.maintenance_owner != "quest" or self.maintenance_id != token:
                raise StateConflict("เซสชัน Quest นี้สิ้นสุดแล้ว")
            session = self.maintenance
            if session.ending.is_set():
                if not resume_orders:
                    self.resume_after_quest = False
                return
            self.resume_after_quest = resume_orders
            session.stop("จบการควบคุมด้วย Quest")

    @staticmethod
    def _fresh_quest_stop(timestamp_ms):
        return (type(timestamp_ms) is int
                and -QUEST_FUTURE_MS <= time_ns() // 1_000_000 - timestamp_ms < LEASE * 1000)

    def fault_quest(self, token, timestamp_ms, reason):
        # The mode watcher and motion driver can see different Firebase frames.
        # A safety stop seen by either reader applies only to its own session.
        with self.cv:
            if self.maintenance_owner != "quest" or self.maintenance_id != token:
                return
            session = self.maintenance
            if not self._fresh_quest_stop(timestamp_ms):
                return
            # A newer capture from the same headset supersedes the healthy frame
            # that granted ownership, regardless of its bounded clock offset.
            if self.quest_admitted_ms is not None:
                if timestamp_ms <= self.quest_admitted_ms:
                    return
            elif timestamp_ms < session.start_ms + QUEST_FUTURE_MS:
                return
            self.resume_after_quest = False
            self.error = reason
            self._hold_after_stop()
            session.stop(reason)

    def stop_quest_from_web(self, generation):
        with self.cv:
            if self.maintenance_owner != "quest" or self.quest_generation != generation:
                raise StateConflict("เซสชัน Quest นี้สิ้นสุดแล้ว")
            self.stop_epoch += 1
            self._hold_after_stop()
            self.cv.notify_all()
            self.release_quest(self.maintenance_id)

    def arm_maintenance(self, source):
        if source not in ("local", "firebase"):
            raise ValueError("เลือกจอยบนเว็บหรือ Firebase")
        if self.automatic_orders:
            return self._handoff_maintenance(source, headset_owned=False)
        with self.cv:
            if self.quest_transition:
                raise StateConflict("กำลังเปลี่ยนโหมดสถานี")
            return self._arm_maintenance(source, headset_owned=False)

    def _arm_maintenance(self, source, *, headset_owned):
        if source not in ("local", "firebase"):
            raise ValueError("เลือกจอยบนเว็บหรือ Firebase")
        with self.cv:
            if self.mode != "hardware":
                raise StateConflict("เปิดโหมด MG400 จริงที่สถานีแขนกลจริง")
            if self.closing or self.order_hold or self.run or self.maintenance:
                raise StateConflict("หยุดงานที่กำลังควบคุมแขนก่อนเปิด Maintenance")
            if source == "firebase" and not MAINTENANCE_URL:
                raise StateConflict("ตั้งค่า Firebase URL ก่อนเปิดจอย Quest")
            home_pose = self.config["points"].get("P13")
            if home_pose is None:
                raise StateConflict("บันทึกพิกัด Home ที่ P13 ก่อนเปิด Maintenance")
            robot = HardwareRobot(self.robot_ip, self.config["conveyor_do"], maintenance=True)
            session = PhysicalMaintenance(robot, self.quest_sample, source=source, home_pose=tuple(home_pose),
                                          headset_owned=headset_owned,
                                          capture_lower_bound=headset_owned and QUEST_CLOCK_LEAD_MS > 0)
            token = uuid4().hex
            worker = Thread(target=self._run_maintenance, args=(session,), name="physical-maintenance")
            self.maintenance = session
            self.maintenance_id = token
            self.maintenance_worker = worker
            try:
                worker.start()
            except RuntimeError:
                self.maintenance = self.maintenance_id = self.maintenance_worker = None
                raise
            self.maintenance_owner = "quest" if headset_owned else "web"
            if headset_owned:
                self.quest_generation += 1
                self.quest_message = None
            self.phase = "maintenance"
            self.error = None
            self._log(f"เปิด Maintenance · {source}")
            return token

    def _run_maintenance(self, session):
        try:
            session.run()
            result = session.status()
        except Exception as exc:
            result = {**session.status(), "phase": "fault", "message": str(exc) or type(exc).__name__}
        with self.cv:
            if self.error and result["phase"] != "fault":
                # A supervisor fault can arrive as the driver confirms a clean close.
                result = {**result, "phase": "fault", "message": self.error}
            self.maintenance_result = result
            self.error = result.get("message") if result["phase"] == "fault" else None
            self.phase = "fault" if self.error else "stopped"
            self._log(result.get("message") or "ปิด Maintenance แล้ว")
            if self.maintenance_owner == "quest":
                self.quest_message = result.get("message")
            # The driver's own poll may observe Y OFF before the supervisor.
            # An explicit Stop takes precedence over that clean release.
            requested = self.resume_after_quest
            if requested is None:
                requested = result.get("quest_requested_exit", False)
            if self.error:
                self._hold_after_stop()
            resume = (self.quest_was_running and requested and result["phase"] == "stopped"
                      and not self.closing and not self.order_hold)
            self.maintenance = self.maintenance_id = self.maintenance_worker = None
            self.maintenance_owner = None
            self.quest_admitted_ms = None
            self.quest_was_running = False
            self.resume_after_quest = None
            if resume:
                self._start_run()
            self.cv.notify_all()

    def maintenance_session(self, token, source=None):
        with self.cv:
            if not self.maintenance or self.maintenance_id != token:
                raise StateConflict("เซสชันนี้ไม่ได้ควบคุมแขน")
            if source and self.maintenance.source != source:
                raise StateConflict("แหล่งคำสั่งไม่ตรงกับเซสชัน")
            return self.maintenance

    def disarm_maintenance(self, token, cause):
        with self.cv:
            session = self.maintenance_session(token)
            if self.automatic_orders and self.maintenance_owner == "web" and not session.ending.is_set():
                self.resume_after_quest = cause in ("operator", "navigation")
                if not self.resume_after_quest:
                    self._hold_after_stop()
            reason = MAINTENANCE_STOP_REASONS.get(cause) if isinstance(cause, str) else None
            session.stop(reason or "หยุด Maintenance แล้ว")

    def stop(self):
        with self.cv:
            if not self.closing or self.active:
                self._hold_after_stop()
            self.stop_epoch += 1
            self.resume_after_quest = False
            self.cv.notify_all()
            run = self.run
            session = self.maintenance
            if not run and not session:
                return
            if run:
                run.stop.set()
            self.phase = "stopping"
            self.cv.notify_all()
        # Motion Sync waits on another socket. Halt must be available throughout travel.
        if session:
            session.stop()
        else:
            run.robot.halt()

    def _poll(self, run):
        while not run.stop.is_set():
            try:
                with run.order_read:
                    with self.cv:
                        if run.stop.is_set() or self.order_hold == "config":
                            return
                    order = fetch_latest()
                    with self.cv:
                        if run.stop.is_set() or self.order_hold == "config":
                            return
                        if order:
                            self._enqueue(order, "firebase")
                            self.firebase["last_seen"] = order["order_id"]
                        self.firebase["status"] = "เชื่อมต่อแล้ว" if order else "รอออเดอร์ paid"
            except (OSError, ValueError, RecursionError) as exc:
                with self.cv:
                    if run.stop.is_set() or self.order_hold == "config":
                        return
                    self.firebase["status"] = f"อ่านออเดอร์ไม่ได้ · {exc}"
            run.stop.wait(1)

    def _worker(self, run):
        fault = None
        terminal = "interrupted"
        try:
            run.wait()
            if run.jog_only:
                reason = self._step_feedback_error(self._sample(fresh=True))
                if reason:
                    with self.cv:
                        self._complete_jog("failed", reason)
                    return
                if self.jog_cancel.is_set():
                    return
            run.robot.open()
            with self.cv:
                run.wait()
                run.connected = True
                if self.mode == "hardware":
                    self._log(f"MG400 connected · {self.robot_ip} · TCP {DASHBOARD_PORT} / {MOTION_PORT}")
            if run.manual_point:
                point = run.manual_point
                # A direct manual move may approach P12 from any previously visited point.
                speed = 30 if point == "P12" else None
                run.robot.move("MovJ", run.config["points"][point], speed_percent=speed)
                run.wait()
                terminal = "completed"
            elif run.jog_only:
                self._execute_jog(run)
            else:
                self._run_orders(run)
        except Interrupted:
            pass
        except Exception as exc:
            if not run.stop.is_set():
                terminal, fault = "failed", str(exc) or type(exc).__name__
        finally:
            with self.cv:
                self.phase = "stopping"
                run.stop.set()
            try:
                run.robot.close()
            except Exception as exc:
                fault = f"{fault + ' · ' if fault else ''}Shutdown: {exc}"
            with self.cv:
                if fault:
                    self._hold_after_stop()
                if self.jog_command:
                    self._complete_jog("failed" if fault else "stopped", fault)
                if run.manual_point:
                    status = "stopped" if terminal == "interrupted" else terminal
                    if fault:
                        status = "failed"
                    self.manual_result = {"point": run.manual_point, "status": status}
                    message = {"completed": "ถึงจุดที่บันทึก", "stopped": "หยุดการเคลื่อนที่", "failed": fault}
                    self._log(f"{run.manual_point} · {message[status]}")
                elif not run.jog_only:
                    self.outputs = self._output_state(None if fault and self.mode == "hardware" else False)
                    self._finish(terminal, fault or "หยุดกลางออเดอร์ ตรวจสอบชิ้นงานและจุดหยิบถัดไป")
                    self._log(fault or "หยุดระบบแล้ว")
                self.error = fault
                self.phase = "fault" if fault else "stopped"
                self.firebase["status"] = "พักการอ่าน"
                self.run = None
                self.cv.notify_all()

    def _run_orders(self, run):
        with self.cv:
            run.wait()
            if self.order_hold == "config":
                return
            self.phase = "idle"
            self.cv.notify_all()
            self.outputs = self._output_state(False)
            if not run.config["firebase_enabled"]:
                self.firebase["status"] = "ปิดการรับ"
            elif LATEST_URL:
                self.firebase["status"] = "กำลังเชื่อมต่อ"
                Thread(target=self._poll, args=(run,), name="firebase-poll", daemon=True).start()
            else:
                self.firebase["status"] = "ยังไม่ได้ตั้งค่า FIREBASE_RTDB_URL หรือ data/firebase_url.txt"
        while True:
            with self.cv:
                run.wait()
                if self.order_hold == "config" and not self.jog_command:
                    return
                jog = self.jog_command is not None
                if not jog:
                    self.active = self.store.claim()
                    if self.active is None:
                        self.cv.wait()
                        continue
                    self.phase = "working"
                    self.twin_payload.begin(self.active["seq"])
            if jog:
                self._execute_jog(run)
                with self.cv:
                    run.wait()
                    self.phase = "idle"
                    self.cv.notify_all()
                continue
            self._cycle(run, self.active)
            with self.cv:
                run.wait()
                self._finish("completed")
                self.phase = "idle"
                self.cv.notify_all()

    def _finish(self, status, error=None):
        if self.active:
            if status != "completed":
                self.twin_payload.interrupt()
            oid = self.active["order_id"]
            publish = self.mode == "hardware" and self.active["source"] == "firebase"
            self.store.finish(self.active["seq"], status, error, publish=publish)
            if publish and status == "completed":
                self.cv.notify_all()
            self._log(f"{oid} · {status}")
            self.active = None

    def _step(self, run, index, label, point):
        with self.cv:
            run.wait()
            oid = self.active["order_id"]
            self.store.progress(self.active["seq"], index, label, point)
            self.active.update(item_index=index, step=label, point=point)
            self._log(f"{oid} · {label}")

    def _move(self, run, index, point, kind="MovJ", dz=0, speed_percent=None):
        pose = run.config["points"][point]
        # Untaught simulation points are symbolic and never enter the hardware driver.
        if pose is not None:
            x, y, z, r = pose
            pose = (x, y, z + dz, r)
        suffix = f" Z{dz:+} mm" if dz else ""
        if speed_percent is not None:
            suffix += f" · {speed_percent}%"
        self._step(run, index, f"{kind} {point}{suffix}", point)
        run.robot.move(kind, pose, speed_percent=speed_percent)

    @contextmanager
    def _output_on(self, run, index, point, channel, seconds):
        self._step(run, index, f"DO{channel} ON · {seconds:g} s", point)
        try:
            try:
                run.robot.output(channel, True)
            except Exception:
                if channel in (9, 10):
                    with self.cv:
                        self.twin_payload.uncertain(point, channel)
                raise
            with self.cv:
                self.outputs[channel] = True
                if channel in (9, 10):
                    self.twin_payload.pulse(point, channel, index)
                else:
                    self.twin_payload.belt(True)
            yield
        finally:
            run.robot.output(channel, False)
            with self.cv:
                self.outputs[channel] = False
                if channel == run.config["conveyor_do"]:
                    self.twin_payload.belt(False)
                self._log(f"{self.active['order_id']} · DO{channel} OFF")

    def _pulse(self, run, index, point, channel, seconds):
        with self._output_on(run, index, point, channel, seconds):
            run.wait(seconds)

    def _return_bow(self, run, index):
        self._move(run, index, "P15", dz=10)
        self._move(run, index, "P15", "MovL")
        self._pulse(run, index, "P15", 10, 0.5)
        self._move(run, index, "P15", "MovL", dz=10)
        self._move(run, index, "P13")

    def _convey_and_return_bow(self, run, index):
        # Start the return only after the controller acknowledges conveyor ON at P13.
        # Its OFF deadline is independent of the blocking motion commands.
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="bow-return") as executor:
            with self._output_on(run, index, "P13", run.config["conveyor_do"], CONVEYOR_SECONDS):
                deadline = monotonic() + CONVEYOR_SECONDS
                returned = executor.submit(self._return_bow, run, index)
                done, _ = wait([returned], timeout=max(0, deadline - monotonic()))
                if done:
                    returned.result()
                    self._step(run, index, "จอดที่ P13 · รอสายพานหยุด", "P13")
                    run.wait(max(0, deadline - monotonic()))
            returned.result()

    def _cycle(self, run, order):
        for index, slot in enumerate(order["slots"], 1):
            with self.cv:
                point = self.store.next_points()[slot]
            self._move(run, index, point)
            self._move(run, index, point, "MovL", dz=-10)
            self._pulse(run, index, point, 9, 0.5)
            with self.cv:
                self.store.picked(slot)
            self._move(run, index, point, "MovL")
            self._move(run, index, "P14")
            self._move(run, index, "P10")
            self._pulse(run, index, "P10", 10, 0.5)
            self._move(run, index, "P14")
        last = len(order["slots"])
        self._move(run, last, "P13")
        self._move(run, last, "P15", dz=30)
        self._move(run, last, "P15", "MovL")
        self._pulse(run, last, "P15", 9, 0.5)
        self._move(run, last, "P13")
        self._move(run, last, "P17")
        self._move(run, last, "P16")
        # A completed P16 move is the station's indication that the bow was applied.
        with self.cv:
            if run.config["points"]["P16"] is not None and not run.stop.is_set():
                self.twin_payload.attach_bow()
        self._move(run, last, "P17", speed_percent=30)
        self._move(run, last, "P11")
        self._move(run, last, "P12", speed_percent=30)
        self._step(run, last, "Wait 1 s · P12", "P12")
        run.wait(1)
        self._move(run, last, "P11")
        self._move(run, last, "P13")
        self._convey_and_return_bow(run, last)

    def close(self):
        with self.cv:
            self.closing = True
            self.quest_shutdown.set()
            self.cv.notify_all()
            run = self.run
            maintenance_worker = self.maintenance_worker
        try:
            self.stop()
        finally:
            if run:
                run.worker.join()
            if maintenance_worker:
                maintenance_worker.join()
            if self.finish_worker:
                self.finish_worker.join()
            if self.quest_worker:
                self.quest_worker.join()
            with self.cv:
                self.store.db.close()


def validate_order(payload):
    """Return a paid order with an ordered list of integer slot numbers."""
    if not isinstance(payload, dict):
        raise ValueError("Order must be a JSON object")
    order_id = payload.get("order_id")
    if not isinstance(order_id, str) or not order_id.strip():
        raise ValueError("order_id must be a non-empty string")
    if payload.get("status") != "paid":
        raise ValueError("status must be paid")

    slots = payload.get("slots")
    if not isinstance(slots, list) or not slots:
        raise ValueError("slots must be a non-empty array")
    # bool is a subclass of int in Python. Reject JSON true/false as slot numbers.
    for index, slot in enumerate(slots, 1):
        if type(slot) is not int or not 1 <= slot <= 6:
            raise ValueError(f"{order_id} item {index}: slot {str(slot)[:40]!r} is invalid (use integers 1 through 6)")

    order = {"order_id": order_id.strip(), "status": "paid", "slots": list(slots)}
    for field in ("timestamp", "items"):
        if field in payload:
            order[field] = payload[field]
    return order


def read_firebase_json(url, timeout, limit):
    request = URLRequest(url, headers={"Accept": "application/json"}, method="GET")
    try:
        with urlopen(request, timeout=timeout) as response:
            raw = response.read(limit + 1)
    except HTTPError as error:
        error.close()
        raise
    except HTTPReadError as error:
        raise OSError(f"Incomplete Firebase response: {error}") from error
    if len(raw) > limit:
        raise ValueError(f"Firebase response exceeds the {limit}-byte limit")
    return json.loads(raw)


def fetch_latest(timeout=5.0):
    """Get the current paid order, or None if the queue is empty or unpaid.

    Transport failures raise OSError and malformed data raises ValueError.
    The caller owns retry timing and order_id deduplication.
    """
    payload = read_firebase_json(LATEST_URL, timeout, MAX_RESPONSE_BYTES)
    if payload is None:
        return None
    if isinstance(payload, dict) and isinstance(payload.get("status"), str):
        if payload["status"] != "paid":
            return None
    return validate_order(payload)


def _finish_firebase_copy(url, order, timeout):
    # Compare and write at the parent node so replacement of the order and edits
    # to its other fields both invalidate the conditional status change.
    get = URLRequest(url, headers={"Accept": "application/json", "X-Firebase-ETag": "true"})
    try:
        with urlopen(get, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            etag = response.headers.get("ETag")
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ValueError("Firebase order exceeds the response size limit")
        current = json.loads(raw)
        if not isinstance(current, dict) or current.get("status") != "paid":
            return
        remote_id = current.get("order_id")
        slots = current.get("slots")
        if (not isinstance(remote_id, str) or remote_id.strip() != order["order_id"]
                or current.get("timestamp") != order.get("timestamp") or slots != order["slots"]
                or any(type(slot) is not int for slot in slots)):
            return
        if not etag or etag.strip() == "*":
            raise OSError("Firebase did not return a usable ETag")
        current["status"] = "finish"
        put = URLRequest(url, method="PUT", data=json.dumps(current).encode(),
                         headers={"Content-Type": "application/json", "If-Match": etag})
        with urlopen(put, timeout=timeout):
            pass
    except HTTPError as error:
        error.close()
        raise
    except HTTPReadError as error:
        raise OSError(f"Incomplete Firebase response: {error}") from error


def finish_firebase_order(order, timeout=5.0):
    """Mark matching paid copies finished. The caller retries transport errors and ETag conflicts."""
    from urllib.parse import quote

    if not FIREBASE_BASE:
        raise ValueError("Firebase URL is not configured")
    order = validate_order(order)
    key = order["order_id"]
    valid_key = len(key.encode("utf-8")) <= 768 and not any(
        c in ".$#[]/" or ord(c) < 32 or ord(c) == 127 for c in key)
    if valid_key:
        _finish_firebase_copy(f"{FIREBASE_BASE}/orders/{quote(key, safe='')}.json", order, timeout)
    _finish_firebase_copy(f"{FIREBASE_BASE}/robot_queue/latest.json", order, timeout)


def validate_maintenance_control(payload, *, optional_seq=False):
    if not isinstance(payload, dict) or payload.get("mode") not in ("jog", "hand"):
        raise ValueError("Invalid maintenance mode")
    control = {"mode": payload["mode"]}
    for key in ("seq", "timestamp_ms"):
        value = payload.get(key)
        if type(value) is not int or not 0 <= value <= 2**53 - 1:
            if key == "seq" and optional_seq:
                control[key] = None
                continue
            raise ValueError(f"Expected a non-negative safe integer for {key}")
        control[key] = value
    for key in ("clutch", "estop", "home", "suction"):
        if type(payload.get(key)) is not bool:
            raise ValueError(f"Expected boolean {key}")
        control[key] = payload[key]
    speed = payload.get("speed_pct")
    # The stick sets free Jog speed. This field also travels with Home and Hand requests.
    if type(speed) is not int or not (speed == 10 or 20 <= speed <= 80):
        raise ValueError("Unsupported maintenance speed")
    control["speed_pct"] = speed
    for key in ("jog", "hand_mm"):
        source = payload.get(key)
        if not isinstance(source, dict):
            raise ValueError(f"Expected axes in {key}")
        axes = {}
        for axis in ("x", "y", "z", "r"):
            value = source.get(axis)
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError(f"Expected finite {key}.{axis}")
            if key == "jog" and not -1 <= value <= 1:
                raise ValueError(f"Jog {axis} is out of range")
            axes[axis] = value
        if key == "hand_mm":
            if type(source.get("calibrated")) is not bool:
                raise ValueError("Expected boolean calibrated")
            axes["calibrated"] = source["calibrated"]
        control[key] = axes
    return control


def decode_quest_controllers(payload):
    """Map raw Touch inputs into robot axes while retaining the sender's capture time."""
    left, right = payload.get("left"), payload.get("right")
    for hand in (left, right):
        if not isinstance(hand, dict) or type(hand.get("tracked")) is not bool:
            raise ValueError("Expected controller tracking state")
    mode = payload.get("mode")
    if mode not in ("hand", "jog"):
        raise ValueError("Unsupported raw Quest mode")
    if not isinstance(right.get("stick"), dict) or (mode == "jog" and not isinstance(left.get("stick"), dict)):
        raise ValueError("Expected Quest stick input")
    trigger = right.get("trigger")
    if type(trigger) not in (int, float) or not 0 <= trigger <= 1:
        raise ValueError("Right trigger must be in [0, 1]")
    home, stop, sender_stop = left.get("btn_x"), right.get("btn_b"), payload.get("estop", False)
    if any(type(value) is not bool for value in (home, stop, sender_stop)):
        raise ValueError("Expected boolean Quest buttons")

    tracked = left["tracked"] and right["tracked"]
    estop = stop or sender_stop
    # Raw Hand follows the mode field. The left trigger is optional telemetry
    # for the Home chord; senders need only hand_mm to describe translation.
    button = "trigger" if mode == "hand" else "grip"
    button_value = left.get(button, 0 if mode == "hand" else None)
    clutch = False
    if tracked and not estop:
        if type(button_value) not in (int, float) or not 0 <= button_value <= 1:
            raise ValueError(f"Left {button} must be in [0, 1]")
        clutch = button_value >= 0.5
    hand_mm = {"x": 0, "y": 0, "z": 0, "r": 0, "calibrated": False}
    if mode == "hand" and tracked and not estop:
        source = payload.get("hand_mm")
        if not isinstance(source, dict):
            raise ValueError("Expected hand_mm for Quest Hand mode")
        # XYZ is transmitted in millimetres. The right stick controls wrist rotation.
        hand_mm = {axis: source.get(axis) for axis in ("x", "y", "z", "calibrated")}
        hand_mm["r"] = 0

    jog = {"x": 0, "y": 0, "z": 0, "r": right["stick"].get("x")}
    if mode == "jog":
        jog.update(x=left["stick"].get("x"), y=left["stick"].get("y"), z=right["stick"].get("y"))
    command = validate_maintenance_control({
        "mode": mode, "seq": payload.get("seq"), "timestamp_ms": payload.get("timestamp_ms"),
        "clutch": clutch, "home": home, "estop": estop,
        "suction": trigger >= 0.5, "speed_pct": payload.get("speed_pct", 20),
        "jog": jog, "hand_mm": hand_mm,
    }, optional_seq=True)
    return command, tracked


def maintenance_snapshot(physical: bool = False):
    """Read a controller sample using the freshness window of the selected target."""
    snapshot = {"status": "unconfigured", "control": None, "age_ms": None}
    if not MAINTENANCE_URL:
        return snapshot
    try:
        payload = read_firebase_json(MAINTENANCE_URL, timeout=1.5, limit=CONTROL_MAX_BYTES)
        if payload is None:
            return {**snapshot, "status": "empty"}
        tracked = True
        if isinstance(payload, dict) and any(key in payload for key in ("left", "right", "head")):
            snapshot["input_format"] = "quest_sticks"
            control, tracked = decode_quest_controllers(payload)
        else:
            control = validate_maintenance_control(payload)
    except OSError:
        return {**snapshot, "status": "unavailable"}
    except (ValueError, OverflowError, RecursionError):
        return {**snapshot, "status": "invalid"}
    age_ms = time_ns() // 1_000_000 - control["timestamp_ms"]
    if QUEST_CLOCK_LEAD_MS and snapshot.get("input_format") == "quest_sticks":
        # Translate a known fast sender's clock into station time once. A repeated
        # capture keeps the same timestamp, even as its age grows on every poll.
        snapshot.update(clock_allowance_ms=QUEST_CLOCK_LEAD_MS,
                        sender_timestamp_ms=control["timestamp_ms"], sender_lead_ms=-age_ms)
        if -age_ms > QUEST_CLOCK_LEAD_MS:
            return {**snapshot, "status": "clock_ahead", "seq": control["seq"], "clock_lead_ms": -age_ms}
        control["timestamp_ms"] -= QUEST_CLOCK_LEAD_MS
        age_ms += QUEST_CLOCK_LEAD_MS
    elif age_ms < -QUEST_FUTURE_MS:
        if snapshot.get("input_format") != "quest_sticks":
            return {**snapshot, "status": "invalid"}
        # A fast HTTP read can finish just before a raw frame becomes eligible.
        # Keep the original capture time and recheck both age limits after waiting.
        wait_ms = -age_ms - QUEST_FUTURE_MS
        if wait_ms <= CONTROL_CLOCK_WAIT_MS:
            sleep(wait_ms / 1000)
            age_ms = time_ns() // 1_000_000 - control["timestamp_ms"]
        if age_ms < -QUEST_FUTURE_MS:
            return {**snapshot, "status": "clock_ahead", "seq": control["seq"],
                    "clock_lead_ms": -age_ms}
    max_age_ms = round(1000 * LEASE) if physical else CONTROL_MAX_AGE_MS
    if age_ms < max_age_ms and not tracked and not control["estop"]:
        return {**snapshot, "status": "untracked", "timestamp_ms": control["timestamp_ms"],
                "age_ms": max(age_ms, 0), "max_age_ms": max_age_ms}
    if age_ms < max_age_ms and snapshot.get("input_format") == "quest_sticks":
        y = payload["left"].get("btn_y")
        if type(y) is bool:
            snapshot["quest_y"] = y
    return {**snapshot, "status": "stale" if age_ms >= max_age_ms else "ready",
            "control": control, "age_ms": max(0, age_ms), "max_age_ms": max_age_ms}


def bow_transfer_pose(points):
    p11, p16 = points["P11"], points["P16"]
    if p11 is None or p16 is None:
        return None
    return [*p11[:3], p16[3]]


def initial_config():
    points = {name: list(pose) for name, pose in (PICKUP_POSES | TRANSFER_POSES | BOW_POSES).items()}
    points["P17"] = bow_transfer_pose(points)
    return {"points": points, "conveyor_do": 2, "firebase_enabled": bool(LATEST_URL)}


def validate_config(data, saved_points):
    points = data.get("points")
    # A dashboard tab opened before the bow stations were added still submits P1–P14.
    if isinstance(points, dict) and points.keys() == set(POINTS[:14]):
        points = {**saved_points, **points}
    if not isinstance(points, dict) or points.keys() not in (set(TAUGHT_POINTS), set(POINTS)):
        raise ValueError("Provide P1 through P16 (or null for an untaught point)")
    points = {name: points[name] for name in TAUGHT_POINTS}
    for name, pose in points.items():
        if pose is None:
            continue
        if (not isinstance(pose, list) or len(pose) != 4 or
                any(type(n) not in (float, int) or not math.isfinite(n) for n in pose)):
            raise ValueError(f"{name} needs four finite numbers: X, Y, Z, R")
    points["P17"] = bow_transfer_pose(points)
    channel = data.get("conveyor_do")
    if type(channel) is not int or not 1 <= channel <= 24 or channel in (9, 10):
        raise ValueError("Conveyor DO must be 1–24 and distinct from DO9 and DO10")
    if type(data.get("firebase_enabled")) is not bool:
        raise ValueError("firebase_enabled must be true or false")
    return {"points": deepcopy(points), "conveyor_do": channel, "firebase_enabled": data["firebase_enabled"]}


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute("CREATE TABLE IF NOT EXISTS settings (id INTEGER PRIMARY KEY, config TEXT NOT NULL)")
            self.db.execute("""CREATE TABLE IF NOT EXISTS station_control (
                id INTEGER PRIMARY KEY CHECK (id=1), hold TEXT NOT NULL CHECK (hold IN ('config','operator')))""")
            self.db.execute("CREATE TABLE IF NOT EXISTS cursors (slot INTEGER PRIMARY KEY, position INTEGER NOT NULL)")
            self.db.execute("""CREATE TABLE IF NOT EXISTS twin_jog_receipts (
                id TEXT PRIMARY KEY, space TEXT NOT NULL, axis TEXT NOT NULL, step INTEGER NOT NULL,
                speed_pct INTEGER NOT NULL)""")
            defaults = initial_config()
            self.db.execute("INSERT OR IGNORE INTO settings VALUES(1, ?)", (json.dumps(defaults),))
            config = self.config()
            old_version = self.db.execute("PRAGMA user_version").fetchone()[0]
            if old_version < 2:
                new_points = POINTS[:14] if old_version == 0 else TRANSFER_POSES
                for name in new_points:
                    if config["points"].get(name) is None:
                        config["points"][name] = defaults["points"][name]
            if old_version < 3:
                # Upgrade factory poses only. Keep points the operator taught or cleared.
                previous_poses = {"P11": [238.95, 72.691, 38.935, -216.2],
                                  "P12": [380.11, 63.045, 17.760, -243.4]}
                for name, previous in previous_poses.items():
                    if config["points"].get(name) == previous:
                        config["points"][name] = defaults["points"][name]
            if old_version < 4:
                previous_r = dict.fromkeys(PICKUP_POSES, -219.3)
                previous_r.update(P10=-221.0, P11=-216.2, P12=-243.4, P14=-205.1)
                for name, rotation in previous_r.items():
                    pose = config["points"].get(name)
                    if pose is not None and pose[3] == rotation:
                        # Version 4 used +64 at P14, before it became the new P13.
                        pose[3] = 64 if name == "P14" else defaults["points"][name][3]
            if old_version < 5:
                points = config["points"]
                original_p14 = [250.20, 140.88, 182.32, 64]
                if points.get("P13") is None:
                    points["P13"] = list(original_p14)
                if points.get("P14") == original_p14:
                    points["P14"] = defaults["points"]["P14"]
            if old_version < 6:
                for name in BOW_POSES:
                    if config["points"].get(name) is None:
                        config["points"][name] = defaults["points"][name]
            if old_version < 8:
                config["points"] = {name: config["points"].get(name) for name in TAUGHT_POINTS}
            if old_version < 9:
                config["points"]["P17"] = bow_transfer_pose(config["points"])
                self.db.execute("UPDATE settings SET config=? WHERE id=1", (json.dumps(config),))
            if old_version < 10:
                self._migrate_order_timestamps()
            if old_version < 11:
                # Slots 2–4 received new tray positions. Start their new rotations at the first point.
                self.db.execute("UPDATE cursors SET position=0 WHERE slot IN (2, 3, 4)")
                self.db.execute("PRAGMA user_version=11")
            self.db.execute("""CREATE TABLE IF NOT EXISTS firebase_finishes (
                seq INTEGER PRIMARY KEY REFERENCES orders(seq)
            )""")
            self.db.execute("CREATE INDEX IF NOT EXISTS orders_queued ON orders(seq) WHERE status='queued'")
            self.db.executemany("INSERT OR IGNORE INTO cursors VALUES(?, 0)", ((s,) for s in SLOT_POINTS))
            interrupted = self.db.execute("""UPDATE orders SET status='interrupted',
                error='Process ended during cycle. Check the last step and physical stock.'
                WHERE status='working'""").rowcount
            if interrupted:
                self.db.execute("INSERT OR IGNORE INTO station_control VALUES(1, 'operator')")

    @staticmethod
    def _firebase_timestamp(order, source):
        timestamp = order.get("timestamp")
        return timestamp.strip() if source == "firebase" and isinstance(timestamp, str) else ""

    def _migrate_order_timestamps(self):
        columns = {row["name"] for row in self.db.execute("PRAGMA table_info(orders)")}
        legacy = bool(columns) and "firebase_timestamp" not in columns
        if legacy:
            self.db.execute("ALTER TABLE orders RENAME TO orders_v9")
        self.db.execute("""CREATE TABLE IF NOT EXISTS orders (
            seq INTEGER PRIMARY KEY, order_id TEXT NOT NULL, source TEXT NOT NULL,
            payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
            item_index INTEGER NOT NULL DEFAULT 0, step TEXT NOT NULL DEFAULT '',
            point TEXT, error TEXT, firebase_timestamp TEXT NOT NULL DEFAULT '',
            UNIQUE(order_id, firebase_timestamp)
        )""")
        if legacy:
            fields = "seq, order_id, source, payload, status, item_index, step, point, error"
            rows = self.db.execute(f"SELECT {fields} FROM orders_v9")
            self.db.executemany(
                f"INSERT INTO orders({fields}, firebase_timestamp) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (tuple(row) + (self._firebase_timestamp(json.loads(row["payload"]), row["source"]),) for row in rows))
            self.db.execute("DROP TABLE orders_v9")
        self.db.execute("CREATE INDEX IF NOT EXISTS queue_status ON orders(status, seq)")

    def config(self):
        return json.loads(self.db.execute("SELECT config FROM settings WHERE id=1").fetchone()[0])

    def order_hold(self):
        row = self.db.execute("SELECT hold FROM station_control WHERE id=1").fetchone()
        return row[0] if row else None

    def set_order_hold(self, hold):
        with self.db:
            if hold is None:
                self.db.execute("DELETE FROM station_control WHERE id=1")
            else:
                self.db.execute("INSERT OR REPLACE INTO station_control VALUES(1, ?)", (hold,))

    def save_config(self, config):
        with self.db:
            self.db.execute("UPDATE settings SET config=? WHERE id=1", (json.dumps(config),))

    def import_simulation_reference(self, data_dir):
        # Update points that still follow the previous import. A local simulator
        # calibration (including a deliberately cleared point) takes precedence.
        with self.db:
            self.db.execute("CREATE TABLE IF NOT EXISTS simulation_reference (id INTEGER PRIMARY KEY, points TEXT NOT NULL)")
            row = self.db.execute("SELECT points FROM simulation_reference WHERE id=1").fetchone()
            previous = json.loads(row[0]) if row else initial_config()["points"]
            reference = read_simulation_reference(data_dir, previous if row else None)
            packaged = None if row else bundled_simulation_points()
            config = self.config()
            points = config["points"]
            for name in TAUGHT_POINTS:
                if points[name] == previous[name] or (packaged is not None and points[name] == packaged[name]):
                    points[name] = reference[name]
            points["P17"] = bow_transfer_pose(points)
            self.db.execute("UPDATE settings SET config=? WHERE id=1", (json.dumps(config),))
            self.db.execute("INSERT OR REPLACE INTO simulation_reference VALUES(1, ?)", (json.dumps(reference),))

    def enqueue(self, order, source):
        timestamp = self._firebase_timestamp(order, source)
        with self.db:
            # Dashboard and undated orders reserve the whole ID. A dated Firebase
            # order can reuse it only when every existing occurrence is also dated.
            result = self.db.execute("""
                INSERT INTO orders(order_id, source, payload, firebase_timestamp)
                SELECT :id, :source, :payload, :timestamp
                WHERE NOT EXISTS (SELECT 1 FROM orders WHERE order_id=:id
                                  AND (:timestamp='' OR firebase_timestamp=''))
                ON CONFLICT(order_id, firebase_timestamp) DO NOTHING
            """, {"id": order["order_id"], "source": source, "payload": json.dumps(order), "timestamp": timestamp})
        return result.rowcount == 1

    @staticmethod
    def summary(row):
        info = dict(row)
        info["slots"] = json.loads(info.pop("payload"))["slots"]
        timestamp = info.pop("firebase_timestamp")
        if timestamp:
            info["timestamp"] = timestamp
        return info

    def orders(self, pending):
        query = ("WHERE status='queued' ORDER BY seq" if pending else
                 "WHERE status IN ('completed','interrupted','failed') ORDER BY seq DESC LIMIT 40")
        return [self.summary(row) for row in self.db.execute("SELECT * FROM orders " + query)]

    def has_queued(self):
        return self.db.execute("SELECT 1 FROM orders WHERE status='queued' LIMIT 1").fetchone() is not None

    def claim(self):
        with self.db:
            row = self.db.execute("SELECT * FROM orders WHERE status='queued' ORDER BY seq LIMIT 1").fetchone()
            if row is None:
                return None
            self.db.execute("UPDATE orders SET status='working' WHERE seq=?", (row["seq"],))
        return dict(self.summary(row), status="working")

    def progress(self, seq, index, step, point):
        with self.db:
            self.db.execute("UPDATE orders SET item_index=?, step=?, point=? WHERE seq=?",
                            (index, step, point, seq))

    def finish(self, seq, status, error=None, *, publish=False):
        with self.db:
            changed = self.db.execute("UPDATE orders SET status=?, error=? WHERE seq=? AND status='working'",
                                      (status, error, seq))
            if publish and status == "completed" and changed.rowcount:
                self.db.execute("""INSERT INTO firebase_finishes(seq)
                    SELECT seq FROM orders WHERE seq=? AND source='firebase'""", (seq,))

    def pending_firebase_finish(self):
        row = self.db.execute("""SELECT seq, payload FROM firebase_finishes JOIN orders USING(seq)
                                 ORDER BY seq LIMIT 1""").fetchone()
        return (row["seq"], json.loads(row["payload"])) if row is not None else None

    def jog_was_accepted(self, command):
        row = self.db.execute("SELECT space,axis,step,speed_pct FROM twin_jog_receipts WHERE id=?",
                              (command.id,)).fetchone()
        if row is not None and tuple(row) != (command.space, command.axis, command.step, command.speed_pct):
            raise StateConflict("ใช้รหัสคำสั่งซ้ำกับก้าวที่ต่างกัน")
        return row is not None

    def record_jog(self, command):
        # Commit admission before any possible motion. A restarted process never replays an accepted step.
        with self.db:
            self.db.execute("INSERT INTO twin_jog_receipts VALUES (?,?,?,?,?)",
                            (command.id, command.space, command.axis, command.step, command.speed_pct))

    def ack_firebase_finish(self, seq):
        with self.db:
            self.db.execute("DELETE FROM firebase_finishes WHERE seq=?", (seq,))

    def next_points(self):
        return {slot: SLOT_POINTS[slot][index] for slot, index in
                self.db.execute("SELECT slot, position FROM cursors")}

    def picked(self, slot):
        with self.db:
            self.db.execute("UPDATE cursors SET position=(position+1) % ? WHERE slot=?",
                            (len(SLOT_POINTS[slot]), slot))


class StationInUse(RuntimeError):
    pass


@contextmanager
def single_instance(lock_path):
    """An OS-owned lock is released even if power loss terminates the process."""
    with lock_path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise StationInUse("Another station process already uses this database") from exc
        else:
            import fcntl
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise StationInUse("Another station process already uses this database") from exc
        yield


async def json_object(request: Request):
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        raise HTTPException(400, "Send an application/json object")
    length = int(request.headers.get("content-length", "0"))
    if not 0 < length <= MAX_BODY:
        raise HTTPException(400, "Request body must be 1 byte to 1 MiB")
    try:
        body = await asyncio.wait_for(request.body(), timeout=8)
    except asyncio.TimeoutError:
        raise HTTPException(408, "Request body timed out")
    if len(body) != length:
        raise HTTPException(400, "Invalid request length")
    data = json.loads(body)
    if not isinstance(data, dict):
        raise HTTPException(400, "Expected a JSON object")
    return data


def create_app(station, port, dist=DIST):
    app = FastAPI(title="Gem Station", docs_url=None, redoc_url=None, openapi_url=None)
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    if port == 80:
        hosts.update(("localhost", "127.0.0.1"))

    @app.middleware("http")
    async def local_dashboard(request: Request, call_next):
        host = request.headers.get("host", "").lower()
        origin = request.headers.get("origin")
        if host not in hosts or (origin is not None and origin != f"http://{host}"):
            return JSONResponse({"detail": "Use the dashboard on localhost"}, status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = "default-src 'self'; frame-ancestors 'none'; base-uri 'none'"
        return response

    async def station_error(_request, exc):
        if isinstance(exc, StateConflict):
            status = 409
        elif isinstance(exc, (ValueError, OverflowError, RecursionError)):
            status = 400
        else:
            status = 503
        return JSONResponse({"detail": str(exc)}, status_code=status)

    for exc_type in (ValueError, OverflowError, RuntimeError, OSError):
        app.add_exception_handler(exc_type, station_error)

    @app.get("/api/state")
    def get_state():
        return station.state()

    app.get("/api/robot/pose")(station.live_pose)
    app.get("/api/robot/telemetry")(station.telemetry)

    @app.post("/api/robot/jog-step", status_code=202)
    def jog_step(data: dict = Depends(json_object)):
        return station.jog_step(data)

    @app.post("/api/robot/jog-stop")
    def stop_jog_step(data: dict = Depends(json_object)):
        station.stop_jog(data)
        return {"ok": True}

    app.get("/api/maintenance/control")(maintenance_snapshot)

    @app.get("/api/maintenance/state")
    def physical_maintenance_state():
        return station.maintenance_state()

    @app.post("/api/maintenance/arm", status_code=202)
    def arm_maintenance(data: dict = Depends(json_object)):
        if set(data) != {"source"}:
            raise ValueError("ส่งชื่อแหล่งคำสั่งจากหน้า Maintenance")
        return {"session_id": station.arm_maintenance(data["source"])}

    @app.post("/api/maintenance/input")
    def maintenance_input(data: dict = Depends(json_object)):
        session = station.maintenance_session(data.get("session_id"), "local")
        control = validate_maintenance_control(data.get("control"))
        session.submit(control)
        return {"ok": True}

    @app.post("/api/maintenance/permit")
    def maintenance_permit(data: dict = Depends(json_object)):
        session = station.maintenance_session(data.get("session_id"), "firebase")
        seq = data.get("seq")
        if type(data.get("held")) is not bool or type(seq) is not int or not 0 <= seq <= 2**53 - 1:
            raise ValueError("ส่งสถานะปุ่มอนุญาตพร้อมลำดับคำสั่ง")
        session.permit(data["held"], seq)
        return {"ok": True}

    @app.post("/api/maintenance/disarm")
    def disarm_maintenance(data: dict = Depends(json_object)):
        station.disarm_maintenance(data.get("session_id"), data.get("cause"))
        return {"ok": True}

    @app.post("/api/maintenance/stop-quest")
    def stop_headset_session(data: dict = Depends(json_object)):
        if set(data) != {"quest_generation"} or type(data["quest_generation"]) is not int:
            raise ValueError("ส่งหมายเลขเซสชัน Quest ที่กำลังควบคุม")
        station.stop_quest_from_web(data["quest_generation"])
        return {"ok": True}

    @app.post("/api/orders", status_code=201)
    def add_order(data: dict = Depends(json_object)):
        return {"order_id": station.manual_order(data)}

    @app.post("/api/start", dependencies=[Depends(json_object)])
    def start():
        station.start()
        return {"ok": True}

    @app.post("/api/move", status_code=202)
    def move(data: dict = Depends(json_object)):
        if set(data) != {"point"}:
            raise ValueError("ส่งชื่อจุดที่บันทึกไว้ในช่อง point")
        station.move_to_point(data["point"])
        return {"point": data["point"]}

    @app.post("/api/stop", dependencies=[Depends(json_object)])
    def stop():
        station.stop()
        return {"ok": True}

    @app.put("/api/config")
    def configure(data: dict = Depends(json_object)):
        station.configure(data)
        return {"ok": True}

    @app.post("/api/config/pause", dependencies=[Depends(json_object)])
    def pause_for_config():
        return station.pause_for_config()

    @app.post("/api/config/resume", dependencies=[Depends(json_object)])
    def resume_orders():
        return station.resume_orders()

    if (dist / "index.html").is_file():
        app.mount("/", StaticFiles(directory=dist, html=True), name="dashboard")
    else:
        @app.get("/")
        def missing_build():
            raise HTTPException(503, "Build the React dashboard with npm run build in the project folder, or run npm run dev")

    return app


def main():
    parser = argparse.ArgumentParser(description="Serve the Dobot MG400 gemstone station")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--simulate", action="store_true", help="Use the simulator instead of the MG400")
    modes.add_argument("--hardware", action="store_true", help="Use the MG400 (default)")
    parser.add_argument("--robot-ip", default=ROBOT_IP)
    parser.add_argument("--port", type=int, help="Web port (hardware 8014, simulator 8013)")
    args = parser.parse_args()
    hardware = not args.simulate
    port = args.port if args.port is not None else (8014 if hardware else 8013)
    mode = "hardware" if hardware else "simulation"
    try:
        serve_station(mode, port, args.robot_ip)
    except StationInUse:
        url = f"http://127.0.0.1:{port}"
        try:
            with urlopen(url + "/api/state", timeout=2) as response:
                if json.load(response).get("mode") == mode:
                    print(f"Gem Station [{mode}] is already running at {url}")
                    return
        except (OSError, ValueError, HTTPReadError):
            pass
        raise SystemExit(f"The {mode} station is already running on another port.")


def bundled_simulation_points():
    points = json.loads((ROOT / "simulator_points.json").read_text(encoding="utf-8"))
    return validate_config({**initial_config(), "points": points}, {})["points"]


def read_simulation_reference(data_dir, last_import=None):
    """Read taught geometry only, before starting the simulator's workers."""
    hardware_file = data_dir / "hardware.sqlite3"
    if hardware_file.is_file():
        try:
            uri = hardware_file.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
                row = db.execute("SELECT config FROM settings WHERE id=1").fetchone()
            if row is None:
                raise ValueError("hardware settings missing")
            points = json.loads(row[0])["points"]
            return validate_config({**initial_config(), "points": points}, initial_config()["points"])["points"]
        except (sqlite3.Error, ValueError, TypeError, KeyError) as exc:
            print(f"Simulator using cached teaching: {exc}", flush=True)
    if last_import is not None:
        return last_import
    return bundled_simulation_points()


def serve_station(mode, port, robot_ip):
    data_dir = ROOT / "data"
    data_dir.mkdir(exist_ok=True)
    with single_instance(data_dir / f"{mode}.lock"), socket.socket() as listener:
        # Reserve the interface before opening a database and recovering unfinished orders.
        if os.name == "nt":
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", port))
        port = listener.getsockname()[1]
        station = Station(data_dir / f"{mode}.sqlite3", mode == "hardware", robot_ip,
                          automatic_orders=mode == "hardware", watch_quest=True,
                          simulation_data_dir=data_dir if mode == "simulation" else None)
        try:
            config = uvicorn.Config(create_app(station, port), host="127.0.0.1", port=port,
                                    proxy_headers=False, access_log=False)
            print(f"Gem Station [{mode}]  http://127.0.0.1:{port}  (Ctrl+C to exit)", flush=True)
            if mode == "hardware":
                print(f"MG400 {robot_ip} | dashboard/DO TCP {DASHBOARD_PORT} | motion TCP {MOTION_PORT}. "
                      "Automatic orders. Pause or resume the station in Setup.", flush=True)
            server = uvicorn.Server(config)
            server.run(sockets=[listener])
        except KeyboardInterrupt:
            pass
        finally:
            station.close()


if __name__ == "__main__":
    main()
