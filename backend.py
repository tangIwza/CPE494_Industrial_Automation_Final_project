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
from urllib.request import Request as URLRequest, urlopen
from uuid import uuid4

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
import uvicorn

if __package__:
    from .dobot_api import DASHBOARD_PORT, MOTION_PORT, HardwareRobot
else:
    from dobot_api import DASHBOARD_PORT, MOTION_PORT, HardwareRobot

# MG400 controller on the robot LAN. The web dashboard listens on localhost.
ROBOT_IP = "192.168.1.6"
ROOT = Path(__file__).resolve().parent
DIST = ROOT / "dist"
MAX_BODY = 1024 * 1024


def firebase_latest_url():
    base = os.getenv("FIREBASE_RTDB_URL")
    if base is None:
        try:
            base = (ROOT / "data" / "firebase_url.txt").read_text(encoding="utf-8-sig")
        except FileNotFoundError:
            return ""
    base = base.strip().rstrip("/")
    return base + "/robot_queue/latest.json" if base else ""


LATEST_URL = firebase_latest_url()
MAX_RESPONSE_BYTES = 1024 * 1024


SLOT_POINTS = {1: ("P1", "P2"), 2: ("P3", "P4"), 3: ("P5", "P6"),
               4: ("P7",), 5: ("P8",), 6: ("P9",)}
POINTS = tuple(f"P{i}" for i in range(1, 15))
USED_POINTS = tuple(p for p in POINTS if p != "P13")
# The teaching screen skips P4. Its P5–P10 are pickup points P4–P9 here.
PICKUP_XY = {
    "P1": (241.27, 252.20), "P2": (201.27, 252.20), "P3": (161.27, 252.20),
    "P4": (201.27, 292.20), "P5": (241.27, 292.20), "P6": (241.27, 332.20),
    "P7": (201.27, 332.20), "P8": (161.27, 332.20), "P9": (241.27, 372.20),
}
# Teaching rows P11, P12, P13 and P14 map to these program waypoints.
TRANSFER_POSES = {
    "P10": (352.58, 69.997, 112.94, -221.0),
    "P11": (238.95, 72.691, 38.935, -216.2),
    "P12": (380.11, 63.045, 17.760, -243.4),
    "P14": (250.20, 140.88, 182.32, -205.1),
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

    def move(self, kind, pose):
        if self.cancel.wait(0.20):
            raise Interrupted("Stopped during simulated travel")

    def output(self, channel, on):
        if on and self.cancel.is_set():
            raise Interrupted("Stopped before output ON")

    def halt(self):
        self.cancel.set()

    def close(self):
        self.halt()


class Run:
    def __init__(self, robot, config):
        self.robot = robot
        self.config = config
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
        self.phase = "stopped"
        self.error = None
        self.active = None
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
                             "connected": self.mode == "hardware" and self.phase in ("idle", "working")},
                    "error": self.error, "active": self.active.copy() if self.active else None,
                    "queue": self.store.orders(True), "history": self.store.orders(False),
                    "next_points": self.store.next_points(), "config": deepcopy(self.config),
                    "outputs": self.outputs.copy(), "firebase": self.firebase.copy(), "events": list(self.events)}

    def configure(self, data):
        config = validate_config(data)
        with self.cv:
            if self.run:
                raise StateConflict("หยุดระบบก่อนแก้ไขการตั้งค่า")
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
        with self.cv:
            if self.run:
                raise StateConflict("ระบบกำลังทำงานหรือกำลังหยุด")
            if self.mode == "hardware":
                missing = [name for name in USED_POINTS if self.config["points"][name] is None]
                if missing:
                    raise StateConflict("กรอกพิกัดก่อนเริ่มใช้แขนกลจริง: " + ", ".join(missing))
                robot = HardwareRobot(self.robot_ip, self.config["conveyor_do"])
            else:
                robot = SimulationRobot()
            run = Run(robot, self.config)
            self.run = run
            self.phase = "starting"
            self.error = None
            self._log("เริ่มระบบ · " + self.mode)
            run.worker = Thread(target=self._worker, args=(run,), name="order-worker")
            run.worker.start()

    def stop(self):
        with self.cv:
            run = self.run
            if not run:
                return
            run.stop.set()
            self.phase = "stopping"
            self.cv.notify_all()
        # Motion Sync waits on another socket. Halt must be available throughout travel.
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
                if self.mode == "hardware":
                    self._log(f"MG400 connected · {self.robot_ip} · TCP {DASHBOARD_PORT} / {MOTION_PORT}")
                self.phase = "idle"
                self.outputs = self._output_state(False)
                if run.config["firebase_enabled"]:
                    if LATEST_URL:
                        self.firebase["status"] = "กำลังเชื่อมต่อ"
                        Thread(target=self._poll, args=(run,), name="firebase-poll", daemon=True).start()
                    else:
                        self.firebase["status"] = "ยังไม่ได้ตั้งค่า FIREBASE_RTDB_URL หรือ data/firebase_url.txt"
                else:
                    self.firebase["status"] = "ปิดการรับ"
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
                self.outputs = self._output_state(None if fault and self.mode == "hardware" else False)
                self._finish(terminal, fault or "หยุดกลางออเดอร์ ตรวจสอบชิ้นงานและจุดหยิบถัดไป")
                self.error = fault
                self.phase = "fault" if fault else "stopped"
                self.firebase["status"] = "พักการอ่าน"
                self.run = None
                self._log(fault or "หยุดระบบแล้ว")
                self.cv.notify_all()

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

    def _move(self, run, index, point, kind="MovJ", dz=0):
        pose = run.config["points"][point]
        # Untaught simulation points are symbolic and never enter the hardware driver.
        if pose is not None:
            x, y, z, r = pose
            pose = (x, y, z + dz, r)
        suffix = f" Z{dz:+} mm" if dz else ""
        self._step(run, index, f"{kind} {point}{suffix}", point)
        run.robot.move(kind, pose)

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
        self._move(run, last, "P11")
        self._move(run, last, "P12")
        self._step(run, last, "Wait 1 s · P12", "P12")
        run.wait(1)
        self._move(run, last, "P11")
        self._pulse(run, last, "P11", run.config["conveyor_do"], 10)

    def close(self):
        with self.cv:
            run = self.run
        try:
            self.stop()
        finally:
            if run:
                run.worker.join()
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


def fetch_latest(timeout=5.0):
    """Get the current paid order, or None if the queue is empty or unpaid.

    Transport failures raise OSError and malformed data raises ValueError.
    The caller owns retry timing and order_id deduplication.
    """
    request = URLRequest(LATEST_URL, headers={"Accept": "application/json"}, method="GET")
    try:
        with urlopen(request, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPReadError as error:
        raise OSError(f"Incomplete Firebase response: {error}") from error

    if len(raw) > MAX_RESPONSE_BYTES:
        raise ValueError("Firebase order exceeds the 1 MiB response limit")
    payload = json.loads(raw)
    if payload is None:
        return None
    if isinstance(payload, dict) and isinstance(payload.get("status"), str):
        if payload["status"] != "paid":
            return None
    return validate_order(payload)


def initial_config():
    points = dict.fromkeys(POINTS)
    for name, (x, y) in PICKUP_XY.items():
        points[name] = [x, y, -62.0, -219.3]
    points.update({name: list(pose) for name, pose in TRANSFER_POSES.items()})
    return {"points": points, "conveyor_do": 2, "firebase_enabled": bool(LATEST_URL)}


def validate_config(data):
    points = data.get("points")
    if not isinstance(points, dict) or not set(USED_POINTS) <= points.keys() <= set(POINTS):
        raise ValueError("Provide P1 through P12 and P14 (or null for an untaught point)")
    points = {name: points.get(name) for name in POINTS}
    for name, pose in points.items():
        if pose is None:
            continue
        if (not isinstance(pose, list) or len(pose) != 4 or
                any(type(n) not in (float, int) or not math.isfinite(n) for n in pose)):
            raise ValueError(f"{name} needs four finite numbers: X, Y, Z, R")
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
                new_points = USED_POINTS if old_version == 0 else TRANSFER_POSES
                for name in new_points:
                    if config["points"].get(name) is None:
                        config["points"][name] = defaults["points"][name]
                self.db.execute("UPDATE settings SET config=? WHERE id=1", (json.dumps(config),))
                self.db.execute("PRAGMA user_version=2")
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

    @app.post("/api/orders", status_code=201)
    def add_order(data: dict = Depends(json_object)):
        return {"order_id": station.manual_order(data)}

    @app.post("/api/start", dependencies=[Depends(json_object)])
    def start():
        station.start()
        return {"ok": True}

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
