"""Discrete MG400 jog requests and nominal User 0 / Tool 0 simulator kinematics."""
import math
import re
from dataclasses import dataclass


JOINT_LIMITS = ((-160, 160), (-25, 85), (-25, 105), (-360, 360))
# MG400 User Guide, fig. 5.5. J3 is the absolute forearm inclination.
LINK = 175.0
RADIAL_OFFSET = 43.5 + 66.0
VERTICAL_OFFSET = -53.0


def forward(joints):
    yaw, shoulder, elbow = map(math.radians, joints[:3])
    radius = RADIAL_OFFSET + LINK * (math.sin(shoulder) + math.cos(elbow))
    return (radius * math.cos(yaw), radius * math.sin(yaw),
            VERTICAL_OFFSET + LINK * (math.cos(shoulder) - math.sin(elbow)), joints[0] + joints[3])


def inverse(pose):
    x, y, z, rotation = pose
    horizontal = math.hypot(x, y) - RADIAL_OFFSET
    vertical = z - VERTICAL_OFFSET
    distance = math.hypot(horizontal, vertical)
    if distance <= 1e-8 or distance > 2 * LINK + 1e-8:
        return None
    yaw = math.degrees(math.atan2(y, x))
    direction = math.degrees(math.atan2(vertical, horizontal))
    half = math.degrees(math.acos(min(1., distance / (2 * LINK))))
    return (yaw, 90. - direction - half, half - direction, rotation - yaw)


def within_joint_limits(joints):
    return all(lo - 1e-7 <= value <= hi + 1e-7 for value, (lo, hi) in zip(joints, JOINT_LIMITS))


@dataclass(frozen=True)
class JogCommand:
    id: str
    space: str
    axis: str
    step: int
    speed_pct: int

    @classmethod
    def parse(cls, data):
        if set(data) != {"id", "space", "axis", "step", "speed_pct"}:
            raise ValueError("ข้อมูลคำสั่ง Jog ไม่ครบ")
        command = cls(**data)
        if not isinstance(command.id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", command.id):
            raise ValueError("รหัสคำสั่ง Jog ไม่ถูกต้อง")
        axes = ("x", "y", "z", "r") if command.space == "cartesian" else ("j1", "j2", "j3", "j4")
        if command.space not in ("cartesian", "joint") or command.axis not in axes:
            raise ValueError("เลือกแกน Jog ที่ถูกต้อง")
        if type(command.step) is not int or abs(command.step) not in (1, 5, 10):
            raise ValueError("เลือกก้าว Jog 1, 5 หรือ 10")
        if type(command.speed_pct) is not int or not 1 <= command.speed_pct <= 100:
            raise ValueError("เลือกความเร็ว Jog 1–100%")
        return command

    def motion(self, sample):
        cartesian = self.space == "cartesian"
        values = sample["pose" if cartesian else "joints"]
        if values is None:
            raise ValueError("ไม่มีตำแหน่งเริ่มต้นสำหรับก้าวนี้")
        target = list(values)
        axis = ("x", "y", "z", "r").index(self.axis) if cartesian else int(self.axis[1]) - 1
        target[axis] += self.step
        if not cartesian and not within_joint_limits(target):
            raise ValueError("มุมเป้าหมายเกินขอบเขตข้อต่อ MG400")
        return ("MovL" if cartesian else "JointMovJ"), target
