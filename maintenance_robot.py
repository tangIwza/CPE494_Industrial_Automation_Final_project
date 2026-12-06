"""One operator-owned MG400 maintenance session. The caller supplies a vacuum-only driver."""

from math import dist, hypot, isfinite
from threading import Condition, Event, Thread
from time import monotonic, time_ns


AXES = ("x", "y", "z", "r")
LEASE = 0.9              # seconds between new command / operator heartbeat packets
STARTUP_GRACE = 4.0
STEP_PERIOD = 0.10
RELEASE_GRACE = 0.15     # finish at most one synchronized increment, else halt the driver
MOVE_TIMEOUT = 1.0
TRAVEL_LIMIT = 30.0      # Hand travel around its measured workspace origin, mm or degrees
JOG_PERIOD = 0.015
JOG_SEGMENT = 4.0  # mm of translation or degrees of rotation
JOG_LOOKAHEAD = 2
QUEST_FUTURE_MS = 250
FEED_WAIT_MESSAGES = {
    "stale": "รอสัญญาณ Quest · เฟรมจอยหมดอายุ",
    "unavailable": "รอสัญญาณ Quest · อ่าน Firebase ไม่สำเร็จ",
    "empty": "รอสัญญาณ Quest · ยังไม่มีเฟรมจอย",
    "clock_ahead": "รอสัญญาณ Quest · ตรวจเวลาในแว่นและคอมสถานี",
}


def jog_velocity(axes):
    vector = tuple(axes[axis] for axis in AXES)
    magnitude = max(hypot(*vector[:3]), abs(vector[3]))
    if magnitude < 0.1 - 1e-12:
        return (0.0, 0.0, 0.0, 0.0), 0
    speed = int(20 + (min(1.0, magnitude) - 0.1) * 60 / 0.9 + 0.5 + 1e-12)
    return tuple(value / magnitude for value in vector), speed


def pose_gap(a, b):
    return max(dist(a[:3], b[:3]), abs(a[3] - b[3]))


class JogStream:
    """Two short controller-blended segments. Refill is gated by measured progress."""

    def __init__(self, origin):
        self.head_start = self.last_progress = origin
        self.points = []
        self.direction = None
        self.cancelled = Event()
        self.reason = None

    def reverses(self, direction):
        return self.direction is not None and sum(a * b for a, b in zip(self.direction, direction)) < -1e-12

    def advance(self, measured):
        if not self.points:
            return False
        target = self.points[0]
        delta = tuple(b - a for a, b in zip(self.head_start, target))
        actual = tuple(b - a for a, b in zip(self.head_start, measured))
        # A jump/wrap in measured R must never be credited as Cartesian progress.
        if pose_gap(measured, self.last_progress) > JOG_SEGMENT * (JOG_LOOKAHEAD + 1):
            raise RuntimeError("พิกัด MG400 เปลี่ยนเกินระยะ Jog ที่ส่งไป")
        linear = hypot(*delta[:3])
        tolerance = 0.12 * JOG_SEGMENT
        travel = sum(a * d for a, d in zip(actual[:3], delta[:3]))
        if linear > tolerance and travel < linear * (linear - tolerance):
            return False
        if abs(delta[3]) > tolerance and actual[3] * delta[3] < abs(delta[3]) * (abs(delta[3]) - tolerance):
            return False
        if pose_gap(measured, self.last_progress) < JOG_SEGMENT * 0.5:
            return False
        # Lateral drift alone must not free a queue slot. With blending the arm
        # may already be partway along the outgoing segment when GetPose returns.
        if len(self.points) == 2:
            tail = self.points[1]
            outgoing = tuple(t - h for t, h in zip(tail, target))
            along = sum((m - h) * v for m, h, v in zip(measured, target, outgoing))
            fraction = max(0.0, min(1.0, along / sum(v * v for v in outgoing)))
            on_path = tuple(h + fraction * v for h, v in zip(target, outgoing))
        else:
            on_path = target
        if pose_gap(measured, on_path) > tolerance:
            return False
        self.last_progress = measured
        self.head_start = self.points.pop(0)
        if self.points and pose_gap(measured, self.points[0]) <= tolerance:
            self.head_start = self.points.pop(0)
        return True

    def next_point(self, direction, measured):
        if len(self.points) >= JOG_LOOKAHEAD:
            return None
        previous = self.points[-1] if self.points else self.head_start
        target = tuple(p + v * JOG_SEGMENT for p, v in zip(previous, direction))
        # The controller can round a corner. Do not extend beyond the feedback horizon.
        if pose_gap(target, measured) > JOG_SEGMENT * JOG_LOOKAHEAD + 1e-6:
            return None
        return target


def checked_pose(values):
    if len(values) != 4 or not all(isfinite(v) for v in values):
        raise ValueError("อ่านตำแหน่ง MG400 ไม่สำเร็จ")
    return tuple(values)


class PhysicalMaintenance:
    def __init__(self, robot, read_remote, *, source, home_pose=None, headset_owned=False):
        if source not in ("local", "firebase"):
            raise ValueError("เลือกแหล่งจอยก่อนเปิด Maintenance")
        if headset_owned and source != "firebase":
            raise ValueError("สิทธิ์ของ Quest ใช้กับจอย Firebase เท่านั้น")
        self.robot = robot
        self.read_remote = read_remote
        self.source = source
        self.headset_owned = headset_owned
        self.quest_requested_exit = False
        self.home = None if home_pose is None else checked_pose(home_pose)
        self.cv = Condition()
        self.ending = Event()
        self.phase = "starting"
        self.message = "กำลังอ่านพิกัดจาก MG400"
        self.error = ""
        self.pose = self.entry = self.free_origin = None
        self.moves_sent = 0
        self.last_target = None
        self.jog_stream = None
        self.jog_speed_pct = 0  # Last acknowledged controller setpoint, not a velocity measurement.
        self.suction = None  # a latching valve has no vacuum feedback on these outputs
        self.last_suction_request = None
        self.command = None
        self.raw_sticks = False
        self.raw_home_down = False
        self.seq = self.permit_seq = -1
        self.packet_ms = -1
        self.start_ms = time_ns() // 1_000_000
        self.operator_deadline = monotonic() + STARTUP_GRACE
        self.command_deadline = None
        self.feed_wait_reason = None
        self.move_deadline = None
        self.release_deadline = None
        self.center_stop = False
        self.move_cancelled = None
        self.cancel_worker = None
        self.reset_confirmed = False
        self.neutral_after_ms = -1
        self.permitted = False
        self.permit_ms = None
        self.neutral_seen = False
        self.anchor = None
        self.remote_home = False

    def status(self):
        with self.cv:
            message = self.error or self.message
            phase = self.phase
            if self.feed_wait_reason and phase == "ready" and not self.error:
                phase, message = "waiting_feed", self.feed_wait_reason
            elif phase == "ready" and not self.error:
                if self.source == "firebase" and not self.permitted:
                    message = "รอเฟรมใหม่จาก Quest" if self.headset_owned else "รอเปิดสิทธิ์จอย Quest บนเว็บ"
                elif not self.neutral_seen:
                    if self.headset_owned:
                        message = "เปิด Y บน Quest แล้วคืนก้านทั้งสองตรงกลาง ปล่อย Grip ซ้ายและไกขวา"
                    else:
                        message = ("รอจอยบนเว็บส่งค่ากลางโดยปิด Grip" if self.source == "local"
                                   else "คืนก้าน Quest ตรงกลาง ปล่อย Grip ซ้ายและไกขวา")
                elif self.raw_sticks:
                    message = "จอยพร้อมแล้ว · เอียงก้านเพื่อ Jog คืนก้านเข้ากลางเพื่อหยุด"
                elif self.command and not self.command["clutch"]:
                    if self.source == "firebase":
                        message = "จอยพร้อมแล้ว · กำ Grip ที่จอย Quest ค้างไว้เพื่อเคลื่อนที่"
                    elif self.command["mode"] == "hand":
                        message = ("กดเปิด Grip แล้วเลื่อนแกนมือ · กดปิด Grip เพื่อหยุด"
                                   if self.command["hand_mm"]["calibrated"] else "ปรับเทียบมือก่อนเปิด Grip บนเว็บ")
                    else:
                        message = "จอยพร้อมแล้ว · กดเลือกทิศเพื่อขยับ กดอีกครั้งเพื่อหยุด"
                elif (self.command and self.command["mode"] == "jog" and not jog_velocity(self.command["jog"])[1]
                      and not self.command["home"] and not self.remote_home):
                    message = "รับ Grip แล้ว · รอทิศทาง Jog"
            return {"phase": phase, "source": self.source, "headset_owned": self.headset_owned,
                    "quest_requested_exit": self.quest_requested_exit and not self.error,
                    "pose": self.pose, "home": self.home,
                    "suction": self.suction, "message": message, "neutral_seen": self.neutral_seen,
                    "accepted_mode": self.command["mode"] if self.command else None,
                    "accepted_clutch": self.command["clutch"] if self.command else None,
                    "centering_jog": self.center_stop and not self.neutral_seen,
                    "moves_sent": self.moves_sent, "last_target": self.last_target, "jog_speed_pct": self.jog_speed_pct}

    def _finish(self, reason="", *, fault=False):
        with self.cv:
            if self.phase in ("stopped", "fault"):
                return
            if fault and not self.error:
                self.error = reason
            elif not self.ending.is_set():
                self.message = reason
            self.phase = "stopping"
            if self.jog_stream:
                self.jog_stream.cancelled.set()
            self.ending.set()
            self.cv.notify_all()

    def stop(self, reason="หยุด Maintenance แล้ว"):
        self._finish(reason)

    def _release(self, *, centered=False):
        self.anchor = None
        self.remote_home = False
        if not centered:
            self.center_stop = False
        if self.jog_stream:
            self._brake_jog("center" if centered else "release")
        elif self.move_deadline is not None and self.release_deadline is None and not self.move_cancelled.is_set():
            self.release_deadline = monotonic() + RELEASE_GRACE
            self.center_stop = centered
        self.cv.notify_all()

    def _brake_jog(self, reason):
        stream = self.jog_stream
        if stream.reason != "release" and (stream.reason != "center" or reason == "release"):
            stream.reason = reason
        stream.cancelled.set()
        if stream.reason in ("center", "release"):
            self.neutral_seen = False
            self.center_stop = stream.reason == "center"
            self.phase = "releasing"
        self.message = "รอ MG400 ยืนยันการหยุด Jog"
        self.cv.notify_all()

    def _wait_for_feed(self, status):
        if self.ending.is_set():
            return
        if self.headset_owned:
            self._finish(f"สิ้นสุดการควบคุมจากแว่น · {FEED_WAIT_MESSAGES[status]}")
            return
        # The operator still owns the session. Revoke only the remote motion
        # command, and clear Home, Hand and queued Jog destinations on entry.
        if not self.permitted:
            return
        already_waiting = self.feed_wait_reason is not None
        self.feed_wait_reason = FEED_WAIT_MESSAGES[status]
        if already_waiting:
            return
        self.command_deadline = None
        self.command = None
        self._require_fresh_neutral()
        self.jog_speed_pct = 0
        self._release()
        if self.move_cancelled is not None and self.move_deadline is not None and not self.move_cancelled.is_set():
            self._cancel_step()

    def _require_fresh_neutral(self):
        self.neutral_seen = False
        # On recovery, reject even a pre-stop capture from a fast headset clock.
        cutoff = time_ns() // 1_000_000 + (QUEST_FUTURE_MS if self.feed_wait_reason else 0)
        self.neutral_after_ms = max(self.neutral_after_ms, cutoff)

    def _expire_command(self):
        if self.source == "firebase":
            self._wait_for_feed("stale")
        else:
            self._finish("คำสั่งจอยหมดอายุ", fault=True)

    def permit(self, held, seq):
        if self.headset_owned:
            raise ValueError("เซสชันนี้รับสิทธิ์ควบคุมจากแว่น Quest")
        if self.source != "firebase" or type(held) is not bool or type(seq) is not int or seq < 0:
            raise ValueError("สิทธิ์ Grip ไม่ตรงกับแหล่งจอย")
        with self.cv:
            if self.ending.is_set() or seq <= self.permit_seq:
                return
            if monotonic() >= self.operator_deadline:
                self._finish("ขาดสัญญาณจากผู้ควบคุม", fault=True)
                return
            first = self.permit_seq == -1
            self.permit_seq = seq
            self.operator_deadline = monotonic() + LEASE
            if first and held:
                self._finish("ปิดสิทธิ์จอย Quest บนเว็บก่อนเปิดเซสชันใหม่", fault=True)
                return
            if held != self.permitted:
                self.permit_ms = time_ns() // 1_000_000 if held else None
                self.feed_wait_reason = None
                self.neutral_seen = False
                self.command = None
                self.command_deadline = monotonic() + LEASE if held else None
                self._release()
            self.permitted = held
            self.cv.notify_all()

    def submit(self, control):
        if self.source != "local":
            raise ValueError("เซสชันนี้รับค่าจอยจาก Firebase")
        self._accept(control)

    def _accept(self, control, *, raw_sticks=False, quest_y=None):
        with self.cv:
            if self.ending.is_set():
                return
            if control["estop"]:
                self._finish("ได้รับ E-stop จากจอย ต้องเปิด Maintenance ใหม่", fault=True)
                return
            if self.headset_owned and (not raw_sticks or control["mode"] != "jog" or type(quest_y) is not bool):
                self._finish("สิ้นสุดการควบคุมจากแว่น · ต้องใช้เฟรมก้านจอย Quest ในโหมด Jog", fault=True)
                return
            now = monotonic()
            stamp = control["timestamp_ms"]
            age = (time_ns() // 1_000_000 - stamp) / 1000
            if now >= self.operator_deadline:
                self._finish("สิทธิ์ควบคุมหรือคำสั่งจอยหมดอายุ", fault=not self.headset_owned)
                return
            if self.command_deadline is not None and now >= self.command_deadline:
                self._expire_command()
                return
            if (stamp < self.start_ms or stamp <= self.neutral_after_ms or stamp < self.packet_ms
                    or (self.headset_owned and stamp == self.packet_ms)):
                return
            if not -QUEST_FUTURE_MS / 1000 <= age < LEASE:
                return
            if self.feed_wait_reason:
                # Record fresh observations even while braking or held. An older
                # neutral followed by a replay of an already-seen grip cannot rearm.
                if stamp <= self.packet_ms or control["seq"] == self.seq:
                    return
                self.seq, self.packet_ms = control["seq"], stamp
                if self.jog_stream or self.move_cancelled is not None:
                    return  # Wait for the actual controller stop before accepting a neutral.
                if (control["clutch"] or control["home"] or jog_velocity(control["jog"])[1]
                        or (raw_sticks and control["suction"])):
                    self.feed_wait_reason = "รับสัญญาณ Quest แล้ว · คืนก้านจอยเข้ากลาง ปล่อย Grip และไก"
                    return
                self.feed_wait_reason = None
            elif control["seq"] <= self.seq:
                return
            self.seq, self.packet_ms = control["seq"], stamp
            deadline = now + LEASE - max(0, age)
            if self.headset_owned:
                # The same fresh, tracked stick frame supplies both the command
                # and its operator lease; a browser cannot prolong either.
                if self.permit_ms is None or stamp < self.permit_ms + QUEST_FUTURE_MS:
                    return
                if not quest_y:
                    self.quest_requested_exit = True
                    self._finish("ปิด Maintenance จาก Quest")
                    return
                self.permitted = True
            if self.source == "local" or self.headset_owned:
                self.operator_deadline = deadline
            if self.entry is None or (self.source == "firebase" and not self.permitted):
                return
            if self.permit_ms is not None:
                # A pre-permit frame from a fast headset clock cannot arm direct Jog.
                margin_ms = QUEST_FUTURE_MS if raw_sticks and not self.neutral_seen else 0
                if stamp < self.permit_ms + margin_ms:
                    return
            self.command_deadline = deadline
            if self.command and raw_sticks != self.raw_sticks:
                # Changing sender format changes the meaning of a released Grip.
                self._release()
                self._require_fresh_neutral()
                self.command = None
                self.raw_home_down = False
                self.raw_sticks = raw_sticks
                return
            self.raw_sticks = raw_sticks
            if raw_sticks:
                home_press = control["clutch"] and control["home"] and not self.raw_home_down
                self.raw_home_down = control["home"]
            else:
                home_press = control["home"] and (not self.command or not self.command["home"])
            if raw_sticks and not control["clutch"] and (self.remote_home or self.move_cancelled is not None):
                self._release()
            home_action = home_press if raw_sticks else control["home"]
            release = not raw_sticks and not control["clutch"]
            if release or control["mode"] != "jog" or home_action:
                self.center_stop = False
            direction, jog_speed = jog_velocity(control["jog"])
            centered = control["mode"] == "jog" and not home_action and not jog_speed
            stream = self.jog_stream
            if stream:
                if release or control["mode"] != "jog":
                    self._release()
                elif home_action or self._vacuum_change(control):
                    self._brake_jog("transition")
                elif centered and not self.remote_home:
                    self._release(centered=True)
                elif stream.reverses(direction):
                    self._brake_jog("transition")
                if stream.reason in ("release", "center"):
                    return
            if self.move_cancelled is not None and self.move_cancelled.is_set():
                # Heartbeats still renew the lease while the released step is stopping.
                return
            neutral = (not control["home"] and (not control["clutch"] or self.center_stop)
                       and (control["mode"] == "hand" or centered)
                       and (not raw_sticks or self.center_stop or not control["suction"]))
            if neutral and not self.neutral_seen:
                self.last_suction_request = control["suction"]
                self.neutral_seen = True
                self.center_stop = False
            if release:
                self._release()
            elif (not stream and centered and not self.remote_home and self.command
                  and self.command["mode"] == "jog" and not self.command["home"]):
                self._release(centered=True)
            elif self.center_stop and self.release_deadline is not None:
                # The same grip steered through center before the short increment ended.
                self.release_deadline = None
                self.center_stop = False
            if self.command and self.command["mode"] != control["mode"]:
                # Changing coordinate interpretation while gripping requires a fresh grip.
                self.neutral_seen = neutral
                self._release()
            if self.source == "firebase" and self.neutral_seen and control["clutch"] and home_press:
                # Quest can transmit Home for one frame. Grip and freshness still gate every increment.
                self.remote_home = True
            self.command = control
            self.cv.notify_all()

    def _poll(self):
        while not self.ending.is_set():
            try:
                sample = self.read_remote()
                if sample["status"] == "ready":
                    self._accept(sample["control"], raw_sticks=sample.get("input_format") == "quest_sticks",
                                 quest_y=sample.get("quest_y"))
                else:
                    with self.cv:
                        if not self.ending.is_set() and (self.permitted or self.headset_owned):
                            if sample["status"] in FEED_WAIT_MESSAGES:
                                self._wait_for_feed(sample["status"])
                            else:
                                message = ("Quest ติดตามจอยไม่ครบทั้งสองข้าง" if sample["status"] == "untracked"
                                           else "รูปแบบข้อมูลจอย Firebase ไม่ถูกต้อง")
                                self._finish(message, fault=True)
            except OSError:
                with self.cv:
                    self._wait_for_feed("unavailable")
            except Exception:
                with self.cv:
                    if not self.ending.is_set():
                        self._finish("อ่านข้อมูลจอย Firebase ไม่สำเร็จ", fault=True)
            self.ending.wait(0.08)

    def _cancel_released_move(self):
        try:
            self.robot.cancel_jog()
        except Exception as exc:
            with self.cv:
                if not self.ending.is_set():
                    self._finish(f"MG400 ไม่ยืนยันการหยุดตามคำสั่งจอย · {exc}", fault=True)
            return
        with self.cv:
            self.reset_confirmed = True
            self.cv.notify_all()

    def _cancel_step(self):
        self.release_deadline = None
        self.move_cancelled.set()
        self.neutral_seen = False
        self.command = None
        self.phase = "releasing"
        self.message = "รอ MG400 ยืนยันการหยุดตามคำสั่งจอย"
        # Keep the watchdog independent of both the dashboard and Sync.
        worker = Thread(target=self._cancel_released_move, name="maintenance-release")
        try:
            worker.start()
            self.cancel_worker = worker
        except RuntimeError as exc:
            self._finish(f"ส่งคำสั่งหยุดจากจอยไปยัง MG400 ไม่สำเร็จ · {exc}", fault=True)

    def _watch(self):
        while not self.ending.is_set():
            with self.cv:
                now = monotonic()
                if now >= self.operator_deadline:
                    self._finish("ขาดสัญญาณจากผู้ควบคุม", fault=not self.headset_owned)
                elif self.command_deadline is not None and now >= self.command_deadline:
                    self._expire_command()
                elif self.move_deadline is not None and now >= self.move_deadline:
                    self._finish("MG400 ไม่ยืนยันคำสั่งเคลื่อนที่ในเวลาที่กำหนด", fault=True)
                elif self.release_deadline is not None and now >= self.release_deadline:
                    self._cancel_step()
                if not self.ending.is_set():
                    self.cv.wait(0.02)
        try:
            self.robot.halt()  # independent of the motion socket blocked in Sync()
        except Exception as exc:
            with self.cv:
                self.error = f"{self.error} · ยืนยันการหยุดไม่ได้: {exc}".strip(" ·")

    def _vacuum_change(self, command):
        # A Quest trigger drives the valve directly. Other sources use the clutch.
        return (self.raw_sticks or command["clutch"]) and command["suction"] != self.last_suction_request

    def _action_allowed(self):
        return (not self.ending.is_set() and self.neutral_seen and self.command
                and (self.command["clutch"] or self._vacuum_change(self.command)
                     or (self.raw_sticks and jog_velocity(self.command["jog"])[1]))
                and (self.source == "local" or self.permitted)
                and monotonic() < min(self.command_deadline, self.operator_deadline))

    def _target(self, cmd, home_requested):
        max_step = cmd["speed_pct"] / 40.0
        if home_requested:
            self.anchor = None
            # Approach the taught orientation using its nearest equivalent angle.
            rotation = (self.home[3] - self.pose[3] + 180) % 360 - 180
            target = (*self.home[:3], self.pose[3] + rotation)
        elif cmd["mode"] == "hand":
            if not cmd["hand_mm"]["calibrated"]:
                self.anchor = None
                self.message = "รอการปรับเทียบจอย Hand"
                return None
            hand = tuple(cmd["hand_mm"][a] for a in AXES)
            if self.anchor is None:
                self.anchor = (hand, self.pose)
            first, origin = self.anchor
            desired = tuple(p + (h - f) for p, h, f in zip(origin, hand, first))
            target = tuple(max(e - TRAVEL_LIMIT, min(e + TRAVEL_LIMIT, v)) for v, e in zip(desired, self.free_origin))
        else:
            return None

        delta = tuple(t - p for t, p in zip(target, self.pose))
        ratio = max(1.0, dist((0, 0, 0), delta[:3]) / max_step, abs(delta[3]) / max_step)
        if all(abs(d) < 0.001 for d in delta):
            return None
        return tuple(p + d / ratio for p, d in zip(self.pose, delta))

    def _flush_jog(self, stream):
        # ResetRobot clears queued segments; RobotMode must confirm enabled idle.
        self.robot.cancel_jog()
        measured = checked_pose(self.robot.pose())
        with self.cv:
            if self.ending.is_set():
                return
            if monotonic() >= self.move_deadline:
                raise RuntimeError("MG400 ไม่ยืนยันการหยุด Jog ในเวลาที่กำหนด")
            self.pose = self.free_origin = measured
            self.move_deadline = None
            self.jog_stream = None
            self.jog_speed_pct = 0
            self.anchor = None
            if stream.reason in ("release", "center"):
                self.command = None
                self._require_fresh_neutral()
                if self.raw_sticks and stream.reason == "center" and self.permitted and not self.feed_wait_reason:
                    # The centered frame already stopped Jog. After controller
                    # confirmation, a fresh deflection can start it again.
                    self.neutral_seen = True
                    self.center_stop = False
            self.phase = "ready"
            self.message = "พร้อมรับคำสั่ง"
            self.cv.notify_all()

    def _feed_jog(self, stream, measured):
        # Prime the controller's lookahead on the first sample; never wait for Sync.
        with self.cv:
            if monotonic() >= self.move_deadline:
                raise RuntimeError("MG400 ไม่ยืนยันความคืบหน้าของ Jog")
            if stream.advance(measured):
                self.move_deadline = monotonic() + MOVE_TIMEOUT
        for _ in range(JOG_LOOKAHEAD):
            with self.cv:
                if not self._action_allowed() or stream.cancelled.is_set():
                    return
                direction, speed = jog_velocity(self.command["jog"])
                if not speed:
                    return
                target = stream.next_point(direction, measured)
                if target is None:
                    break
                stream.direction = direction
            if not self.robot.queue_jog(target, speed, cancelled=stream.cancelled):
                return
            with self.cv:
                stream.points.append(target)
                self.moves_sent += 1
                self.last_target = target
                if not stream.cancelled.is_set():
                    self.jog_speed_pct = speed
        with self.cv:
            self.cv.wait_for(lambda: stream.cancelled.is_set() or self.ending.is_set(), JOG_PERIOD)

    def _pulse(self, suction):
        with self.cv:
            if (not self._action_allowed() or self.command["suction"] != suction
                    or not self._vacuum_change(self.command)):
                return
            self.last_suction_request = suction
            self.suction = None
        channel = 9 if suction else 10
        self.robot.output(channel, True)
        try:
            interrupted = self.ending.wait(0.5)
        finally:
            self.robot.output(channel, False)
        with self.cv:
            self.suction = None if interrupted else suction
            if not interrupted:
                self.message = "ส่งพัลส์ดูดแล้ว" if suction else "ส่งพัลส์ปล่อยแล้ว"

    def _operate(self):
        while not self.ending.is_set():
            with self.cv:
                stream = self.jog_stream
                flush = stream is not None and stream.cancelled.is_set()
                if not flush and not self._action_allowed():
                    self.cv.wait(STEP_PERIOD)
                    continue
            if flush:
                self._flush_jog(stream)
                continue
            # Refresh the measured pose before planning. Grip or permission may expire during this read.
            measured = checked_pose(self.robot.pose())
            with self.cv:
                self.pose = measured
                if not self._action_allowed() or (stream and stream.cancelled.is_set()):
                    continue
                cmd = self.command
                home_requested = cmd["home"] if self.source == "local" else self.remote_home
                suction = cmd["suction"]
                pulse = self._vacuum_change(cmd)
                free_jog = cmd["mode"] == "jog" and not home_requested and not pulse and jog_velocity(cmd["jog"])[1] != 0
                if stream and not free_jog:
                    self._brake_jog("transition")
                    continue
                if free_jog:
                    self.anchor = None
                    self.free_origin = measured
                    if not stream:
                        stream = self.jog_stream = JogStream(measured)
                        self.move_deadline = monotonic() + MOVE_TIMEOUT
                    self.phase = "moving"
                    self.message = "MG400 กำลัง Jog"
                    target = None
                elif pulse:
                    self.message = "กำลังส่งพัลส์หัวสุญญากาศ"
                    target = None
                else:
                    target = self._target(cmd, home_requested)
                    if home_requested and target is None:
                        self.remote_home = False
                if target is not None:
                    self.moves_sent += 1
                    self.last_target = target
                    self.move_cancelled = Event()
                    self.reset_confirmed = False
                    self.move_deadline = monotonic() + MOVE_TIMEOUT
                    self.phase = "moving"
                    self.message = "MG400 กำลังเคลื่อนที่"
            if free_jog:
                self._feed_jog(stream, measured)
                continue
            if pulse:
                self._pulse(suction)
            if target is not None:
                self.robot.move("MovL", target, speed_percent=cmd["speed_pct"], cancelled=self.move_cancelled)
                with self.cv:
                    self.release_deadline = None
                    cancelled = self.move_cancelled.is_set()
                    if monotonic() >= self.move_deadline:
                        self._finish("MG400 ไม่ยืนยันคำสั่งเคลื่อนที่ในเวลาที่กำหนด", fault=True)
                    if cancelled:
                        self.cv.wait_for(lambda: self.reset_confirmed or self.ending.is_set())
                    else:
                        self.move_deadline = None
                    if self.ending.is_set():
                        return
                measured = checked_pose(self.robot.pose())
                with self.cv:
                    if cancelled and monotonic() >= self.move_deadline:
                        self._finish("MG400 ไม่ยืนยันคำสั่งเคลื่อนที่ในเวลาที่กำหนด", fault=True)
                    if self.ending.is_set():
                        return
                    self.move_deadline = None
                    self.move_cancelled = None
                    self.pose = measured
                    if cancelled:
                        # Discard every grip/neutral sampled before the verified stop.
                        self._require_fresh_neutral()
                        self.anchor = None
                        self.remote_home = False
                    else:
                        self.center_stop = False
                    if home_requested:
                        self.free_origin = measured
                    if not self.ending.is_set():
                        self.phase = "ready"
                        self.message = "พร้อมรับคำสั่ง"
            self.ending.wait(STEP_PERIOD)

    def run(self):
        watch = Thread(target=self._watch, name="maintenance-watch")
        watch.start()
        try:
            if self.ending.is_set():
                return
            self.robot.open()
            measured = checked_pose(self.robot.pose())
            with self.cv:
                if self.ending.is_set():
                    return
                self.pose = self.entry = self.free_origin = measured
                self.home = self.home or measured
                if self.headset_owned:
                    self.permit_ms = time_ns() // 1_000_000
                    self.operator_deadline = monotonic() + LEASE
                self.phase = "ready"
                self.message = "พร้อมรับคำสั่ง"
            if self.source == "firebase":
                poll = Thread(target=self._poll, name="maintenance-firebase", daemon=True)
                poll.start()
            self._operate()
        except Exception as exc:
            if not self.ending.is_set():
                self._finish(str(exc) or type(exc).__name__, fault=True)
        finally:
            self._finish("หยุด Maintenance แล้ว")
            watch.join()
            if self.cancel_worker:
                self.cancel_worker.join()
            try:
                self.robot.close()
            except Exception as exc:
                with self.cv:
                    self.error = f"{self.error} · ปิดการเชื่อมต่อไม่ได้: {exc}".strip(" ·")
            with self.cv:
                self.jog_speed_pct = 0
                self.phase = "fault" if self.error else "stopped"
                self.cv.notify_all()
