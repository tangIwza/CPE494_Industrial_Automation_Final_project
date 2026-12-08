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
TRAVEL_LIMIT = 30.0      # Local web Hand travel and normalized Hand wrist rotation
HAND_XYZ_LIMITS = ((-100.0, 370.0), (-350.0, 350.0), (-70.0, 200.0))
QUEST_HAND_SPEED_PCT = 80
HAND_WRIST_RATE = 90.0   # nominal degrees/second at 100% right-stick speed
HAND_SETTLE = 0.15       # measured mm or degrees at the target
HAND_RETARGET = 0.75     # mm of departure from the current straight-line path
HAND_FEEDBACK_PERIOD = 0.04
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


def hand_gap(measured, target):
    # The MG400 may report the same wrist angle on either side of ±180°.
    rotation = (target[3] - measured[3] + 180) % 360 - 180
    return max(dist(measured[:3], target[:3]), abs(rotation))


def hand_path_changed(measured, target, desired):
    # Continue to this target only if it is still on the way to the latest one.
    direction = tuple(d - m for m, d in zip(measured[:3], desired[:3]))
    length_squared = sum(v * v for v in direction)
    if not length_squared:
        return dist(measured[:3], target[:3]) > HAND_RETARGET
    fraction = sum((t - m) * v for t, m, v in zip(target[:3], measured, direction)) / length_squared
    fraction = min(1.0, max(0.0, fraction))
    nearest = tuple(m + fraction * v for m, v in zip(measured, direction))
    return dist(target[:3], nearest) > HAND_RETARGET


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


def checked_hand_xyz(values):
    if not isinstance(values, dict) or not all(
            type(values.get(axis)) in (float, int) and isfinite(values[axis]) for axis in AXES[:3]):
        raise ValueError("อ่านตำแหน่งมือขวา Quest ไม่สำเร็จ")
    return {axis: values[axis] for axis in AXES[:3]}


def quest_hand_position(control):
    hand = control.get("hand_mm")
    if isinstance(hand, dict) and hand.get("calibrated") is True:
        return checked_hand_xyz(hand)
    return None


class PhysicalMaintenance:
    def __init__(self, robot, read_remote, *, source, home_pose=None, headset_owned=False,
                 capture_lower_bound=False):
        if source not in ("local", "firebase"):
            raise ValueError("เลือกแหล่งจอยก่อนเปิด Maintenance")
        if headset_owned and source != "firebase":
            raise ValueError("สิทธิ์ของ Quest ใช้กับจอย Firebase เท่านั้น")
        self.robot = robot
        self.read_remote = read_remote
        self.source = source
        self.headset_owned = headset_owned
        self.capture_lower_bound = capture_lower_bound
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
        self.pulsing_suction = None
        self.last_suction_request = None
        self.command = None
        self.raw_sticks = False
        self.raw_hand_active = False
        self.hand_wrist_ready = self.hand_trigger_ready = False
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
        self.direct_hand_move = False
        self.cancel_worker = None
        self.reset_confirmed = False
        self.neutral_after_ms = -1
        self.permitted = False
        self.permit_ms = None
        self.neutral_seen = False
        self._reset_hand_reference()
        self.remote_home = False

    def _reset_hand_reference(self):
        self.hand_origin = None
        self.hand_robot_origin = None
        self.hand_offset = None
        self.anchor = None

    def _observe_hand_position(self, position):
        if self.hand_origin is None:
            self.hand_origin = position
        offset = {axis: value - self.hand_origin[axis] for axis, value in position.items()}
        self.hand_offset = checked_hand_xyz(offset)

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
                    if self.raw_hand_active:
                        message = "รอเฟรม Hand ใหม่หลังแขนหยุด เพื่อตั้งจุดเริ่มต้น XYZ"
                    elif self.headset_owned:
                        message = "เปิด Y บน Quest แล้วคืนก้านทั้งสองตรงกลาง ปล่อยไกทั้งสองข้างและ Grip ซ้าย"
                    else:
                        message = ("รอจอยบนเว็บส่งค่ากลางโดยปิด Grip" if self.source == "local"
                                   else "คืนก้าน Quest ตรงกลาง ปล่อยไกทั้งสองข้างและ Grip ซ้าย")
                elif self.source == "firebase" and self.command and self.command["mode"] == "hand" and not self.command["hand_mm"]["calibrated"]:
                    message = "รอ hand_mm.calibrated จาก Quest เพื่อเริ่มตามมือ XYZ"
                elif (self.source == "firebase" and self.command and self.command["mode"] == "hand"
                      and self.pose and not self._inside_hand_limits(self.pose)):
                    message = "ตำแหน่งแขนอยู่นอกช่วง Hand · ใช้ Jog กลับเข้าเขตแล้วเข้า Hand ใหม่"
                elif self.raw_sticks and self.command and self.command["mode"] == "hand":
                    message = "โหมด Hand ตามตำแหน่ง XYZ ของมือขวา · เอียงก้านขวาซ้าย/ขวาเพื่อหมุน R"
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
                    "pose": self.pose, "home": self.home, "hand_origin": self.hand_origin,
                    "hand_robot_origin": self.hand_robot_origin, "hand_offset": self.hand_offset,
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
            if self.move_cancelled is not None:
                self.move_cancelled.set()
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
            if self.direct_hand_move:
                self._cancel_step()
            else:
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
        if self.headset_owned and (monotonic() >= self.operator_deadline
                                   or (not self.permitted and not self.capture_lower_bound)):
            self._finish(f"สิ้นสุดการควบคุมจากแว่น · {FEED_WAIT_MESSAGES[status]}")
            return
        # Stop every motion on the first bad read. The existing operator lease
        # keeps the session open and only an accepted frame can renew it.
        if not self.permitted and not (self.headset_owned and self.capture_lower_bound):
            return
        already_waiting = self.feed_wait_reason is not None
        self.feed_wait_reason = FEED_WAIT_MESSAGES[status]
        if already_waiting:
            return
        self.command_deadline = None
        self.command = None
        self.raw_hand_active = False
        self._reset_hand_reference()
        self._require_fresh_neutral()
        self.jog_speed_pct = 0
        self._release()
        if self.move_cancelled is not None and self.move_deadline is not None and not self.move_cancelled.is_set():
            self._cancel_step()

    def _require_fresh_neutral(self):
        self.neutral_seen = False
        # A corrected raw timestamp already represents the earliest possible capture.
        margin = QUEST_FUTURE_MS if self.feed_wait_reason and not self.capture_lower_bound else 0
        cutoff = time_ns() // 1_000_000 + margin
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
                self.raw_hand_active = False
                self._reset_hand_reference()
                self.command_deadline = monotonic() + LEASE if held else None
                self._release()
            self.permitted = held
            self.cv.notify_all()

    def submit(self, control):
        if self.source != "local":
            raise ValueError("เซสชันนี้รับค่าจอยจาก Firebase")
        self._accept(control)

    def _accept(self, control, *, raw_sticks=False, quest_y=None, capture_lower_bound=False):
        with self.cv:
            if self.ending.is_set():
                return
            if control["estop"]:
                self._finish("ได้รับ E-stop จากจอย ต้องเปิด Maintenance ใหม่", fault=True)
                return
            if self.headset_owned and (not raw_sticks or type(quest_y) is not bool):
                self._finish("สิ้นสุดการควบคุมจากแว่น · ต้องใช้เฟรมจอย Quest ที่มีสถานะ Y", fault=True)
                return
            if self.headset_owned and self.capture_lower_bound and not capture_lower_bound:
                self._finish("รูปแบบเวลาของจอย Quest เปลี่ยนระหว่างควบคุม", fault=True)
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
            raw_hand = self.source == "firebase" and raw_sticks and control["mode"] == "hand"
            # Raw Quest frames are identified by capture time. The display counter
            # can repeat, restart with the headset, or be absent.
            if (stamp < self.start_ms or stamp < self.packet_ms
                    or (raw_sticks and stamp == self.packet_ms)):
                return
            margin_ms = 0 if capture_lower_bound else QUEST_FUTURE_MS
            if not -margin_ms / 1000 <= age < LEASE:
                return
            if capture_lower_bound and self.permit_ms is not None and stamp <= self.permit_ms:
                return  # Millisecond timestamps equal to the grant cannot prove a later capture.
            if self.headset_owned:
                if self.permit_ms is None or stamp < self.permit_ms + margin_ms:
                    return
                # A fresh Y-off must end control even during braking, when no
                # recovery neutral or held motion command can yet be accepted.
                if not quest_y:
                    self.quest_requested_exit = True
                    self._finish("ปิด Maintenance จาก Quest")
                    return
            neutral_cutoff = self.neutral_after_ms
            if self.feed_wait_reason and self.capture_lower_bound and not capture_lower_bound:
                # A web-owned session can receive an uncorrected sender after losing a raw feed.
                neutral_cutoff += QUEST_FUTURE_MS
            if stamp <= neutral_cutoff:
                return
            seq = control.get("seq")
            if raw_sticks and seq is None:
                seq = self.seq
            waiting_for_first_frame = self.headset_owned and capture_lower_bound and not self.permitted
            if self.feed_wait_reason or waiting_for_first_frame:
                # Record advancing captures while braking. Jog resumes on neutral,
                # and Hand takes a new reference only after the stop.
                if stamp <= self.packet_ms or (not raw_sticks and seq == self.seq):
                    return
                self.seq, self.packet_ms = seq, stamp
                if self.jog_stream or self.move_cancelled is not None:
                    return
                if not raw_hand and (control["clutch"] or control["home"] or jog_velocity(control["jog"])[1]
                                     or (raw_sticks and control["suction"])):
                    self.feed_wait_reason = "รับสัญญาณ Quest แล้ว · คืนก้านจอยเข้ากลาง ปล่อยไกทั้งสองข้างและ Grip ซ้าย"
                    return
                self.feed_wait_reason = None
            elif not raw_sticks and seq <= self.seq:
                return
            self.seq, self.packet_ms = seq, stamp
            deadline = now + LEASE - max(0, age)
            self.capture_lower_bound = capture_lower_bound
            if self.headset_owned:
                self.permitted = True
            if self.source == "local" or self.headset_owned:
                self.operator_deadline = deadline
            if self.entry is None or (self.source == "firebase" and not self.permitted):
                return
            if self.permit_ms is not None:
                # A pre-permit frame from a fast headset clock cannot arm direct Jog.
                permit_margin = margin_ms if raw_sticks and not self.neutral_seen else 0
                if stamp < self.permit_ms + permit_margin:
                    return
            self.command_deadline = deadline
            if raw_hand:
                self._accept_raw_hand(control)
                return
            if self.raw_hand_active:
                self.raw_hand_active = False
                self._reset_hand_reference()
                self._stop_for_input_change(raw_sticks)
                return
            format_changed = self.command is not None and raw_sticks != self.raw_sticks
            if self.source == "firebase":
                if format_changed:
                    self._reset_hand_reference()
                position = (quest_hand_position(control)
                            if control["mode"] == "hand" and not (control["home"] or self.remote_home) else None)
                if position is not None:
                    self._observe_hand_position(position)
                else:
                    if (self.hand_origin is not None and control["mode"] == "hand" and not control["hand_mm"]["calibrated"]
                            and self.move_cancelled is not None and not self.move_cancelled.is_set()):
                        self._cancel_step()
                    self._reset_hand_reference()
            if self.command and (format_changed
                                 or (raw_sticks and control["mode"] != self.command["mode"])):
                self._stop_for_input_change(raw_sticks)
                return
            self.raw_sticks = raw_sticks
            if raw_sticks:
                home_press = control["clutch"] and control["home"] and not self.raw_home_down
                self.raw_home_down = control["home"]
            else:
                home_press = control["home"] and (not self.command or not self.command["home"])
            direction, jog_speed = jog_velocity(control["jog"])
            if raw_sticks and not control["clutch"]:
                if self.remote_home or self.move_cancelled is not None:
                    self._release()
            home_action = home_press if raw_sticks else control["home"]
            release = not raw_sticks and not control["clutch"]
            if release or control["mode"] != "jog" or home_action:
                self.center_stop = False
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
                       and (centered or (control["mode"] == "hand" and (not raw_sticks or not jog_speed)))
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

    def _stop_for_input_change(self, raw_sticks):
        self._release()
        self._require_fresh_neutral()
        if self.move_cancelled is not None and not self.move_cancelled.is_set():
            self._cancel_step()
        self.command = None
        self.raw_home_down = False
        self.raw_sticks = raw_sticks

    def _accept_raw_hand(self, control):
        # Enter on the sender's Hand mode. A moving previous mode must stop before
        # a fresh sample can become the hand/robot origin.
        if not self.raw_hand_active:
            self._release()
            if self.move_cancelled is not None and not self.move_cancelled.is_set():
                self._cancel_step()
            self.command = None
            self._reset_hand_reference()
            self.raw_sticks = self.raw_hand_active = True
            self.raw_home_down = True
            self.hand_wrist_ready = False
            self.hand_trigger_ready = (self.last_suction_request is True
                                       and (self.suction is True or self.pulsing_suction is True))
            if not self.hand_trigger_ready:
                self.last_suction_request = False
        if self.jog_stream or (self.move_cancelled is not None and self.move_cancelled.is_set()):
            return

        if not self.hand_wrist_ready:
            self.hand_wrist_ready = jog_velocity(control["jog"])[1] == 0
            control = {**control, "jog": {**control["jog"], "r": 0}}
        if not self.hand_trigger_ready:
            self.hand_trigger_ready = not control["suction"]
            control = {**control, "suction": False}
        if control["clutch"] and control["home"] and not self.raw_home_down:
            self.remote_home = True
        self.raw_home_down = control["home"]
        if self.remote_home and not control["clutch"]:
            self._release()
            if self.move_cancelled is not None and not self.move_cancelled.is_set():
                self._cancel_step()
                return
        position = quest_hand_position(control)
        if self.remote_home or position is None:
            if (position is None and self.hand_origin is not None and self.move_cancelled is not None
                    and not self.move_cancelled.is_set()):
                self._cancel_step()
            self._reset_hand_reference()
        elif self.hand_robot_origin is not None or self.pulsing_suction is None:
            self._observe_hand_position(position)
        if self.move_cancelled is not None and self.move_cancelled.is_set():
            return
        self.neutral_seen = True
        self.command = control
        self.cv.notify_all()

    def _poll(self):
        while not self.ending.is_set():
            try:
                sample = self.read_remote()
                if sample["status"] == "ready":
                    self._accept(sample["control"], raw_sticks=sample.get("input_format") == "quest_sticks",
                                 quest_y=sample.get("quest_y"), capture_lower_bound=sample.get("clock_allowance_ms", 0) > 0)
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
        if self.direct_hand_move:
            # A brake has its own bounded confirmation period.
            self.move_deadline = monotonic() + MOVE_TIMEOUT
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
                    message = ("ตำแหน่ง MG400 ไม่เข้าใกล้เป้าหมาย Hand หรือยังไม่ยืนยันการจบ MovL"
                               if self.direct_hand_move else "MG400 ไม่ยืนยันคำสั่งเคลื่อนที่ในเวลาที่กำหนด")
                    self._finish(message, fault=True)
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
                and (self.command["clutch"] or (self.raw_hand_active and self.hand_origin is not None)
                     or self._vacuum_change(self.command)
                     or (self.raw_sticks and jog_velocity(self.command["jog"])[1]))
                and (self.source == "local" or self.permitted)
                and monotonic() < min(self.command_deadline, self.operator_deadline))

    @staticmethod
    def _inside_hand_limits(pose):
        return all(low <= value <= high for value, (low, high) in zip(pose, HAND_XYZ_LIMITS))

    def _firebase_hand_target(self, cmd):
        if not self._inside_hand_limits(self.pose):
            return None
        target = self.pose
        if (self.raw_hand_active or cmd["clutch"]) and self.hand_robot_origin is not None and self.hand_offset is not None:
            if not self._inside_hand_limits(self.hand_robot_origin):
                return None
            xyz = tuple(max(low, min(high, initial + self.hand_offset[axis]))
                        for axis, initial, (low, high) in zip(AXES, self.hand_robot_origin, HAND_XYZ_LIMITS))
            target = (*xyz, self.pose[3])
            if not self.raw_sticks:
                hand_r = cmd["hand_mm"]["r"]
                if self.anchor is None:
                    self.anchor = (hand_r, self.pose[3])
                first_r, start_r = self.anchor
                limit_r = self.free_origin[3]
                target = (*xyz, max(limit_r - TRAVEL_LIMIT, min(limit_r + TRAVEL_LIMIT, start_r + hand_r - first_r)))
        return target

    def _target(self, cmd, home_requested):
        max_step = cmd["speed_pct"] / 40.0
        wrist_step = None
        if home_requested:
            self.anchor = None
            # Approach the taught orientation using its nearest equivalent angle.
            rotation = (self.home[3] - self.pose[3] + 180) % 360 - 180
            target = (*self.home[:3], self.pose[3] + rotation)
        elif cmd["mode"] == "hand" and self.source == "firebase":
            target = self._firebase_hand_target(cmd)
            if target is None:
                return None
            if self.raw_sticks:
                direction, speed = jog_velocity(cmd["jog"])
                wrist_step = direction[3] * HAND_WRIST_RATE * STEP_PERIOD * speed / 100
                if self.raw_hand_active:
                    xyz = target[:3] if dist(target[:3], self.pose[:3]) > HAND_SETTLE else self.pose[:3]
                    if xyz == self.pose[:3] and abs(wrist_step) <= HAND_SETTLE:
                        return None
                    return (*xyz, self.pose[3] + wrist_step)
        elif cmd["mode"] == "hand":
            if not cmd["hand_mm"]["calibrated"]:
                self.anchor = None
                self.message = "รอการปรับเทียบจอย Hand"
                return None
            hand = tuple(cmd["hand_mm"][axis] for axis in AXES)
            if cmd["clutch"]:
                if self.anchor is None:
                    self.anchor = (hand, self.pose)
                first, origin = self.anchor
                desired = tuple(p + (h - f) for p, h, f in zip(origin, hand, first))
                target = tuple(max(e - TRAVEL_LIMIT, min(e + TRAVEL_LIMIT, v)) for v, e in zip(desired, self.free_origin))
            else:
                target = self.pose
        else:
            return None

        delta = tuple(t - p for t, p in zip(target, self.pose))
        ratio = max(1.0, dist((0, 0, 0), delta[:3]) / max_step, abs(delta[3]) / max_step)
        increment = tuple(d / ratio for d in delta)
        if wrist_step is not None:
            increment = (*increment[:3], wrist_step)
        if all(abs(d) < 0.001 for d in increment):
            return None
        return tuple(p + d for p, d in zip(self.pose, increment))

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
            self.pulsing_suction = suction
        channel = 9 if suction else 10
        self.robot.output(channel, True)
        try:
            interrupted = self.ending.wait(0.5)
        finally:
            self.robot.output(channel, False)
        with self.cv:
            self.pulsing_suction = None
            self.suction = None if interrupted else suction
            if not interrupted:
                self.message = "ส่งพัลส์ดูดแล้ว" if suction else "ส่งพัลส์ปล่อยแล้ว"

    def _follow_hand(self, target, speed, cmd):
        # Drive one absolute target. Sync uses the motion socket; GetPose and
        # ResetRobot remain available on the independent dashboard socket.
        cancelled = self.move_cancelled
        complete = Event()
        errors = []

        def move():
            try:
                self.robot.move("MovL", target, speed_percent=speed, cancelled=cancelled)
            except Exception as exc:
                errors.append(exc)
            finally:
                complete.set()
                with self.cv:
                    self.cv.notify_all()

        best_gap = hand_gap(self.pose, target)
        wrist = jog_velocity(cmd["jog"])[0][3]
        worker = Thread(target=move, name="maintenance-hand-move")
        worker.start()
        try:
            while not self.ending.is_set():
                if cancelled.is_set():
                    break
                measured = checked_pose(self.robot.pose())
                with self.cv:
                    self.pose = measured
                    if errors:
                        raise errors[0]
                    if cancelled.is_set() or self.ending.is_set():
                        break
                    gap = hand_gap(measured, target)
                    if gap <= HAND_SETTLE and complete.is_set():
                        break
                    now = monotonic()
                    if now >= self.move_deadline:
                        raise RuntimeError("ตำแหน่ง MG400 ไม่เข้าใกล้เป้าหมาย Hand หรือยังไม่ยืนยันการจบ MovL")
                    if best_gap - gap >= 0.05:
                        best_gap = gap
                        self.move_deadline = now + MOVE_TIMEOUT
                    current = self.command
                    desired = self._firebase_hand_target(current) if current and self.raw_hand_active else None
                    next_wrist = jog_velocity(current["jog"])[0][3] if current else 0
                    wrist_changed = wrist * next_wrist < 0 or bool(wrist) != bool(next_wrist)
                    if (desired is None or self.remote_home or self._vacuum_change(current) or wrist_changed
                            or hand_path_changed(measured, target, desired)):
                        self._cancel_step()
                        break
                    self.cv.wait(HAND_FEEDBACK_PERIOD)
        except Exception as exc:
            self._finish(str(exc), fault=True)
            raise
        finally:
            # A release clears the controller queue. A watchdog stop also
            # interrupts the motion socket if Sync fails to return.
            worker.join()
        if errors and not self.ending.is_set():
            raise errors[0]

    def _complete_move(self, home_requested):
        while not self.ending.is_set():
            with self.cv:
                self.release_deadline = None
                cancelled = self.move_cancelled.is_set()
                if cancelled:
                    self.cv.wait_for(lambda: self.reset_confirmed or self.ending.is_set())
                if self.ending.is_set():
                    return
            measured = checked_pose(self.robot.pose())
            with self.cv:
                if self.ending.is_set():
                    return
                if not cancelled and self.move_cancelled.is_set():
                    # A stop began during GetPose. Read again after the brake.
                    continue
                if monotonic() >= self.move_deadline:
                    raise RuntimeError("MG400 ไม่ยืนยันคำสั่งเคลื่อนที่ในเวลาที่กำหนด")
                self.move_deadline = None
                self.move_cancelled = None
                self.pose = measured
                if cancelled:
                    self._require_fresh_neutral()
                    self.anchor = None
                    if not self.direct_hand_move:
                        self.remote_home = False
                else:
                    self.center_stop = False
                self.direct_hand_move = False
                if home_requested:
                    self.free_origin = measured
                self.phase = "ready"
                self.message = "พร้อมรับคำสั่ง"
                return

    def _operate(self):
        while not self.ending.is_set():
            with self.cv:
                stream = self.jog_stream
                flush = stream is not None and stream.cancelled.is_set()
                pending_hand = self.hand_origin if self.hand_robot_origin is None else None
                if not flush and pending_hand is None and not self._action_allowed():
                    self.cv.wait(STEP_PERIOD)
                    continue
            if flush:
                self._flush_jog(stream)
                continue
            # Refresh the measured pose before planning. Grip or permission may expire during this read.
            measured = checked_pose(self.robot.pose())
            with self.cv:
                self.pose = measured
                # Only the motion worker reads GetPose. Pair the first Hand sample
                # with measured feedback once any previous synchronized move is over.
                if pending_hand is not None and pending_hand is self.hand_origin and not self.jog_stream:
                    self.hand_robot_origin = measured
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
                    speed = cmd["speed_pct"]
                    self.direct_hand_move = self.raw_hand_active and not home_requested
                    if self.direct_hand_move:
                        speed = (QUEST_HAND_SPEED_PCT if target[:3] != measured[:3]
                                 else jog_velocity(cmd["jog"])[1])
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
                if self.direct_hand_move:
                    self._follow_hand(target, speed, cmd)
                else:
                    self.robot.move("MovL", target, speed_percent=speed, cancelled=self.move_cancelled)
                self._complete_move(home_requested)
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
                    # The slow bound may predate the arm request even on a live feed.
                    # A fresh eligible Jog or Hand frame replaces the startup deadline.
                    grace = STARTUP_GRACE if self.capture_lower_bound else LEASE
                    self.operator_deadline = monotonic() + grace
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
