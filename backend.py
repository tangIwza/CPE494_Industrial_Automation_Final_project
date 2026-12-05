"""Gem station. Run python backend.py for the MG400, or add --simulate for offline work.
Station.start() selects the driver, _worker() opens it and _cycle() runs each order.
"""

import argparse
import asyncio
from collections import deque
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from http.client import HTTPException as HTTPReadError
import json
import math
import os
from pathlib import Path
import socket
import sqlite3
from threading import Condition, Event, Thread
from time import time_ns
from urllib.error import HTTPError
from urllib.request import Request as URLRequest, urlopen
from uuid import uuid4

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
import uvicorn

if __package__:
    from .dobot_api import DASHBOARD_PORT, MOTION_PORT, HardwareRobot
    from .maintenance_robot import LEASE, PhysicalMaintenance
else:
    from dobot_api import DASHBOARD_PORT, MOTION_PORT, HardwareRobot
    from maintenance_robot import LEASE, PhysicalMaintenance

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


FIREBASE_BASE = firebase_base_url()
LATEST_URL = FIREBASE_BASE + "/robot_queue/latest.json" if FIREBASE_BASE else ""
MAINTENANCE_URL = FIREBASE_BASE + "/maintenance/control.json" if FIREBASE_BASE else ""
MAX_RESPONSE_BYTES = 1024 * 1024
CONTROL_MAX_BYTES = 16 * 1024
CONTROL_MAX_AGE_MS = 1500
CONTROL_FUTURE_TOLERANCE_MS = 250

MAINTENANCE_STOP_REASONS = {
    "operator": "ผู้ใช้กดหยุดการควบคุมหุ่นจริง",
    "focus": "หยุด Maintenance เมื่อหน้าควบคุมเสียโฟกัสหรือถูกซ่อน",
    "navigation": "หยุด Maintenance เมื่อออกจากหน้าควบคุมหรือเปลี่ยนจอย",
    "telemetry": "หยุด Maintenance เพราะหน้าเว็บอ่านสถานะหุ่นไม่ได้ระหว่างควบคุม",
    "input": "หยุด Maintenance เพราะหน้าเว็บยืนยันการส่งคำสั่งจอยไม่ได้",
    "remote": "หยุด Maintenance เพราะสัญญาณจอย Quest ไม่พร้อม",
}

SLOT_POINTS = {1: ("P1", "P2"), 2: ("P3", "P4"), 3: ("P5", "P6"),
               4: ("P7",), 5: ("P8",), 6: ("P9",)}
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
    def __init__(self):
        self.cancel = Event()

    def open(self):
        pass

    def move(self, kind, pose, speed_percent=None):
        duration = 0.20 if speed_percent is None else 0.20 * 100 / speed_percent
        if self.cancel.wait(duration):
            raise Interrupted("Stopped during simulated travel")

    def output(self, channel, on):
        if on and self.cancel.is_set():
            raise Interrupted("Stopped before output ON")

    def halt(self):
        self.cancel.set()

    def close(self):
        self.halt()


class Run:
    def __init__(self, robot, config, manual_point=None):
        self.robot = robot
        self.config = config
        self.manual_point = manual_point
        self.connected = False
        self.stop = Event()
        self.worker = None

    def wait(self, seconds=0):
        if self.stop.wait(seconds):
            raise Interrupted("Operator stopped the cycle")


class Station:
    def __init__(self, db_path, hardware=False, robot_ip=ROBOT_IP):
        self.store = Store(db_path)
        self.mode = "hardware" if hardware else "simulation"
        self.robot_ip = robot_ip
        self.cv = Condition()
        self.run = None
        self.maintenance = None
        self.maintenance_id = None
        self.maintenance_worker = None
        self.maintenance_result = None
        self.closing = False
        self.phase = "stopped"
        self.error = None
        self.active = None
        self.manual_result = None
        self.events = deque(maxlen=200)
        self.config = self.store.config()
        self.outputs = self._output_state(None if hardware else False)
        self.firebase = {"url": LATEST_URL, "status": "พักการอ่าน", "last_seen": None}

    def _output_state(self, value):
        return dict.fromkeys((9, 10, self.config["conveyor_do"]), value)

    def _log(self, message):
        self.events.appendleft({"time": datetime.now(timezone.utc).isoformat(), "message": message})

    def state(self):
        with self.cv:
            return {"mode": self.mode, "phase": self.phase, "running": self.phase in ("idle", "working"),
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

    def configure(self, data):
        with self.cv:
            if self.run or self.maintenance:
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
        self._start_run()

    def move_to_point(self, point):
        if not isinstance(point, str) or point not in POINTS:
            raise ValueError("เลือกจุด P1 ถึง P17")
        self._start_run(point)

    def _start_run(self, manual_point=None):
        with self.cv:
            if self.closing or self.run or self.maintenance:
                raise StateConflict("ระบบกำลังทำงานหรือกำลังหยุด")
            if manual_point and self.config["points"].get(manual_point) is None:
                raise StateConflict(f"{manual_point} ยังไม่มีพิกัดที่บันทึก")
            if self.mode == "hardware":
                if not manual_point:
                    missing = [name for name in POINTS if self.config["points"].get(name) is None]
                    if missing:
                        raise StateConflict("กรอกพิกัดก่อนเริ่มใช้แขนกลจริง: " + ", ".join(missing))
                robot = HardwareRobot(self.robot_ip, self.config["conveyor_do"], motion_only=bool(manual_point))
            else:
                robot = SimulationRobot()
            run = Run(robot, self.config, manual_point)
            self.run = run
            self.phase = "manual" if manual_point else "starting"
            self.error = None
            if manual_point:
                self.manual_result = None
                self._log(f"เคลื่อนไปจุดที่บันทึก · {manual_point}")
            else:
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
                    "source": status.get("source"), "pose": status.get("pose"), "home_pose": home,
                    "suction": status.get("suction"), "message": status.get("message") or None,
                    "neutral_seen": status.get("neutral_seen", False), "accepted_mode": status.get("accepted_mode"),
                    "accepted_clutch": status.get("accepted_clutch"),
                    "centering_jog": status.get("centering_jog", False),
                    "jog_speed_pct": status.get("jog_speed_pct", 0),
                    "moves_sent": status.get("moves_sent", 0), "last_target": status.get("last_target"),
                    "error": status.get("message") if status.get("phase") == "fault" else None}

    def arm_maintenance(self, source):
        if source not in ("local", "firebase"):
            raise ValueError("เลือกจอยบนเว็บหรือ Firebase")
        with self.cv:
            if self.mode != "hardware":
                raise StateConflict("เปิดโหมด MG400 จริงที่สถานีแขนกลจริง")
            if self.closing or self.run or self.maintenance:
                raise StateConflict("หยุดงานที่กำลังควบคุมแขนก่อนเปิด Maintenance")
            if source == "firebase" and not MAINTENANCE_URL:
                raise StateConflict("ตั้งค่า Firebase URL ก่อนเปิดจอย Quest")
            home_pose = self.config["points"].get("P13")
            if home_pose is None:
                raise StateConflict("บันทึกพิกัด Home ที่ P13 ก่อนเปิด Maintenance")
            robot = HardwareRobot(self.robot_ip, self.config["conveyor_do"], maintenance=True)
            session = PhysicalMaintenance(robot, maintenance_snapshot, source=source, home_pose=tuple(home_pose))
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
            self.maintenance_result = result
            self.error = result.get("message") if result["phase"] == "fault" else None
            self.phase = "fault" if self.error else "stopped"
            self._log(result.get("message") or "ปิด Maintenance แล้ว")
            self.maintenance = self.maintenance_id = self.maintenance_worker = None
            self.cv.notify_all()

    def maintenance_session(self, token, source=None):
        with self.cv:
            if not self.maintenance or self.maintenance_id != token:
                raise StateConflict("เซสชันนี้ไม่ได้ควบคุมแขน")
            if source and self.maintenance.source != source:
                raise StateConflict("แหล่งคำสั่งไม่ตรงกับเซสชัน")
            return self.maintenance

    def stop(self):
        with self.cv:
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
                order = fetch_latest()
                with self.cv:
                    if run.stop.is_set():
                        return
                    if order:
                        self._enqueue(order, "firebase")
                        self.firebase["last_seen"] = order["order_id"]
                    self.firebase["status"] = "เชื่อมต่อแล้ว" if order else "รอออเดอร์ paid"
            except (OSError, ValueError, RecursionError) as exc:
                with self.cv:
                    if run.stop.is_set():
                        return
                    self.firebase["status"] = f"อ่านออเดอร์ไม่ได้ · {exc}"
            run.stop.wait(1)

    def _worker(self, run):
        fault = None
        terminal = "interrupted"
        try:
            run.wait()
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
                if run.manual_point:
                    status = "stopped" if terminal == "interrupted" else terminal
                    if fault:
                        status = "failed"
                    self.manual_result = {"point": run.manual_point, "status": status}
                    message = {"completed": "ถึงจุดที่บันทึก", "stopped": "หยุดการเคลื่อนที่", "failed": fault}
                    self._log(f"{run.manual_point} · {message[status]}")
                else:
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
            self.phase = "idle"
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
                self.active = self.store.claim()
                if self.active is None:
                    self.cv.wait()
                    continue
                self.phase = "working"
            self._cycle(run, self.active)
            with self.cv:
                run.wait()
                self._finish("completed")
                self.phase = "idle"

    def _finish(self, status, error=None):
        if self.active:
            oid = self.active["order_id"]
            self.store.finish(oid, status, error)
            self._log(f"{oid} · {status}")
            self.active = None

    def _step(self, run, index, label, point):
        with self.cv:
            run.wait()
            oid = self.active["order_id"]
            self.store.progress(oid, index, label, point)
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

    def _pulse(self, run, index, point, channel, seconds):
        self._step(run, index, f"DO{channel} ON · {seconds:g} s", point)
        try:
            run.robot.output(channel, True)
            with self.cv:
                self.outputs[channel] = True
            run.wait(seconds)
        finally:
            run.robot.output(channel, False)
            with self.cv:
                self.outputs[channel] = False
                self._log(f"{self.active['order_id']} · DO{channel} OFF")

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
        self._move(run, last, "P15", dz=10)
        self._move(run, last, "P15", "MovL")
        self._pulse(run, last, "P15", 9, 0.5)
        self._move(run, last, "P13")
        self._move(run, last, "P17")
        self._move(run, last, "P16")
        self._pulse(run, last, "P16", 10, 0.5)
        self._move(run, last, "P13", speed_percent=30)
        self._move(run, last, "P11")
        self._move(run, last, "P12", speed_percent=30)
        self._step(run, last, "Wait 1 s · P12", "P12")
        run.wait(1)
        self._move(run, last, "P11")
        self._pulse(run, last, "P11", run.config["conveyor_do"], 10)

    def close(self):
        with self.cv:
            self.closing = True
            run = self.run
            maintenance_worker = self.maintenance_worker
        try:
            self.stop()
        finally:
            if run:
                run.worker.join()
            if maintenance_worker:
                maintenance_worker.join()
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


def validate_maintenance_control(payload):
    if not isinstance(payload, dict) or payload.get("mode") not in ("jog", "hand"):
        raise ValueError("Invalid maintenance mode")
    control = {"mode": payload["mode"]}
    for key in ("seq", "timestamp_ms"):
        value = payload.get(key)
        if type(value) is not int or not 0 <= value <= 2**53 - 1:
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


def maintenance_snapshot(physical: bool = False):
    """Read a controller sample using the freshness window of the selected target."""
    snapshot = {"status": "unconfigured", "control": None, "age_ms": None}
    if not MAINTENANCE_URL:
        return snapshot
    try:
        payload = read_firebase_json(MAINTENANCE_URL, timeout=1.5, limit=CONTROL_MAX_BYTES)
        if payload is None:
            return {**snapshot, "status": "empty"}
        control = validate_maintenance_control(payload)
    except OSError:
        return {**snapshot, "status": "unavailable"}
    except (ValueError, OverflowError, RecursionError):
        return {**snapshot, "status": "invalid"}
    age_ms = time_ns() // 1_000_000 - control["timestamp_ms"]
    if age_ms < -CONTROL_FUTURE_TOLERANCE_MS:
        return {**snapshot, "status": "invalid"}
    max_age_ms = round(1000 * LEASE) if physical else CONTROL_MAX_AGE_MS
    return {"status": "stale" if age_ms >= max_age_ms else "ready",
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
    return {"points": points, "conveyor_do": channel, "firebase_enabled": data["firebase_enabled"]}


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        with self.db:
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS settings (id INTEGER PRIMARY KEY, config TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS cursors (slot INTEGER PRIMARY KEY, position INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS orders (
                    seq INTEGER PRIMARY KEY, order_id TEXT UNIQUE NOT NULL, source TEXT NOT NULL,
                    payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
                    item_index INTEGER NOT NULL DEFAULT 0, step TEXT NOT NULL DEFAULT '',
                    point TEXT, error TEXT
                );
                CREATE INDEX IF NOT EXISTS queue_status ON orders(status, seq);
            """)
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
            if old_version < 7:
                config["points"]["P17"] = bow_transfer_pose(config["points"])
                self.db.execute("UPDATE settings SET config=? WHERE id=1", (json.dumps(config),))
                self.db.execute("PRAGMA user_version=7")
            self.db.executemany("INSERT OR IGNORE INTO cursors VALUES(?, 0)", ((s,) for s in SLOT_POINTS))
            self.db.execute("""UPDATE orders SET status='interrupted',
                error='Process ended during cycle. Check the last step and physical stock.'
                WHERE status='working'""")

    def config(self):
        return json.loads(self.db.execute("SELECT config FROM settings WHERE id=1").fetchone()[0])

    def save_config(self, config):
        with self.db:
            self.db.execute("UPDATE settings SET config=? WHERE id=1", (json.dumps(config),))

    def enqueue(self, order, source):
        with self.db:
            result = self.db.execute("""INSERT INTO orders(order_id, source, payload) VALUES(?, ?, ?)
                ON CONFLICT(order_id) DO NOTHING""", (order["order_id"], source, json.dumps(order)))
        return result.rowcount == 1

    @staticmethod
    def summary(row):
        info = dict(row)
        info["slots"] = json.loads(info.pop("payload"))["slots"]
        info.pop("seq")
        return info

    def orders(self, pending):
        query = ("WHERE status='queued' ORDER BY seq" if pending else
                 "WHERE status IN ('completed','interrupted','failed') ORDER BY seq DESC LIMIT 40")
        return [self.summary(row) for row in self.db.execute("SELECT * FROM orders " + query)]

    def claim(self):
        with self.db:
            row = self.db.execute("SELECT * FROM orders WHERE status='queued' ORDER BY seq LIMIT 1").fetchone()
            if row is None:
                return None
            self.db.execute("UPDATE orders SET status='working' WHERE seq=?", (row["seq"],))
        return dict(self.summary(row), status="working")

    def progress(self, order_id, index, step, point):
        with self.db:
            self.db.execute("UPDATE orders SET item_index=?, step=?, point=? WHERE order_id=?",
                            (index, step, point, order_id))

    def finish(self, order_id, status, error=None):
        with self.db:
            self.db.execute("UPDATE orders SET status=?, error=? WHERE order_id=?", (status, error, order_id))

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
        cause = data.get("cause")
        reason = MAINTENANCE_STOP_REASONS.get(cause) if isinstance(cause, str) else None
        station.maintenance_session(data.get("session_id")).stop(reason or "หยุด Maintenance แล้ว")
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
        station = Station(data_dir / f"{mode}.sqlite3", mode == "hardware", robot_ip)
        try:
            config = uvicorn.Config(create_app(station, port), host="127.0.0.1", port=port,
                                    proxy_headers=False, access_log=False)
            print(f"Gem Station [{mode}]  http://127.0.0.1:{port}  (Ctrl+C to exit)", flush=True)
            if mode == "hardware":
                print(f"MG400 {robot_ip} | dashboard/DO TCP {DASHBOARD_PORT} | motion TCP {MOTION_PORT}. Press Start in the dashboard to connect.", flush=True)
            server = uvicorn.Server(config)
            server.run(sockets=[listener])
        except KeyboardInterrupt:
            pass
        finally:
            station.close()


if __name__ == "__main__":
    main()
