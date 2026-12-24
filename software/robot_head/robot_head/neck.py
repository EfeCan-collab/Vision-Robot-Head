"""Stewart neck (6 x MG996R rotary legs) and the head yaw servo S7.

Inverse kinematics ported from stewart_ik_sw.py (geometry "v2", taken from the
SolidWorks assembly 03_Stewart_Boyun_Montaji_v2). Pure Python so the Pi needs
no numpy.

Coordinates as in SolidWorks: mm, Y up, top of the base plate at Y = 0.
  roll  = about X, pitch = about Z, yaw = about Y (vertical), degrees.
  x, y, z = platform centre offset from neutral, mm.
Crank angle theta: right hand rule about the servo shaft (pointing outwards),
crank horizontal = 0.

The neck only ever moves in poses that pass `check()`, and a move is split into
small pose steps (`Neck.move`), so the rods never see an in-between pose that
the IK did not approve.
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass

from .link import ServoLink

log = logging.getLogger(__name__)

ROD = 140.0    # rod-end ball centre to ball centre, mm
CRANK = 35.0   # servo shaft axis to crank ball centre, mm

# Leg order by servo angle (33, 87, 153, 207, 273, 327 deg).
PLAT_C0 = (0.0, 170.9486, 0.0)
S = [(68.2741, 40.0, 44.5073), (4.4074, 40.0, 81.3808), (-72.6815, 40.0, 36.8734),
     (-72.6815, 40.0, -36.8734), (4.4074, 40.0, -81.3808), (68.2741, 40.0, -44.5073)]
AXIS = [(0.837719, 0, 0.546102), (0.054079, 0, 0.998537), (-0.891798, 0, 0.452435),
        (-0.891798, 0, -0.452435), (0.054079, 0, -0.998537), (0.837719, 0, -0.546102)]
_U0 = [(0.5461, 0.0, -0.8377), (-0.9985, 0.0017, 0.0541), (0.4524, 0.0028, 0.8918),
       (0.4524, 0.0028, -0.8918), (-0.9985, 0.0017, -0.0541), (0.5461, 0.0, 0.8377)]
P0 = [(43.2259, 170.9486, 37.5970), (11.0719, 170.9486, 56.1434), (-54.1420, 170.9486, 18.3759),
      (-54.1420, 170.9486, -18.3759), (11.0719, 170.9486, -56.1434), (43.2259, 170.9486, -37.5970)]
STUD_P = [(-0.438371, 0, -0.898794), (-0.608761, 0, -0.793353), (0.984808, 0, 0.173648),
          (0.984808, 0, -0.173648), (-0.608761, 0, 0.793353), (-0.438371, 0, 0.898794)]

SERVO_LIMIT = 60.0   # crank tip reaches the base at +-80 deg; +-60 leaves 3.7 mm
ROTIL_LIMIT = 18.0   # aluminium M3 rod ends + conical bushes bind at ~20.5 deg
US_PER_DEG = 1000.0 / 90.0  # the firmware maps 500..2500 us to 0..180 deg


# ------------------------------------------------------------ vector math --
def _add(a, b): return (a[0] + b[0], a[1] + b[1], a[2] + b[2])
def _sub(a, b): return (a[0] - b[0], a[1] - b[1], a[2] - b[2])
def _mul(a, k): return (a[0] * k, a[1] * k, a[2] * k)
def _dot(a, b): return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]
def _cross(a, b): return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])
def _norm(a): return math.sqrt(_dot(a, a))
def _unit(a): return _mul(a, 1.0 / _norm(a))


U0 = [_unit(u) for u in _U0]


def _rot(axis, ang):
    x, y, z = _unit(axis)
    c, s, t = math.cos(ang), math.sin(ang), 1 - math.cos(ang)
    return ((c + x * x * t, x * y * t - z * s, x * z * t + y * s),
            (y * x * t + z * s, c + y * y * t, y * z * t - x * s),
            (z * x * t - y * s, z * y * t + x * s, c + z * z * t))


def _mm(a, b):
    return tuple(tuple(sum(a[i][k] * b[k][j] for k in range(3)) for j in range(3)) for i in range(3))


def _mv(m, v):
    return (_dot(m[0], v), _dot(m[1], v), _dot(m[2], v))


def pose_matrix(roll=0.0, pitch=0.0, yaw=0.0):
    return _mm(_mm(_rot((0, 1, 0), math.radians(yaw)), _rot((0, 0, 1), math.radians(pitch))),
               _rot((1, 0, 0), math.radians(roll)))


def ik(x=0.0, y=0.0, z=0.0, roll=0.0, pitch=0.0, yaw=0.0, horn_offset=0.0) -> dict | None:
    """Pose -> {"theta": [6 deg], "rotil_krank": [6 deg], "rotil_plat": [6 deg]}, or None if unreachable."""
    R = pose_matrix(roll, pitch, yaw)
    th, mis_c, mis_p = [], [], []
    for i in range(6):
        P = _add(_add(_mv(R, _sub(P0[i], PLAT_C0)), PLAT_C0), (x, y, z))
        Sb = _add(S[i], _mul(AXIS[i], horn_offset))
        v = _cross(AXIS[i], U0[i])
        w = _sub(P, Sb)
        M, N = _dot(w, U0[i]), _dot(w, v)
        K = (_dot(w, w) + CRANK ** 2 - ROD ** 2) / (2 * CRANK)
        r = math.hypot(M, N)
        if abs(K) > r:
            return None
        b, d = math.atan2(N, M), math.acos(K / r)
        cands = [(a + math.pi) % (2 * math.pi) - math.pi for a in (b + d, b - d)]
        t = min(cands, key=abs)
        A = _add(Sb, _mul(_add(_mul(U0[i], math.cos(t)), _mul(v, math.sin(t))), CRANK))
        rod = _unit(_sub(P, A))
        th.append(math.degrees(t))
        mis_c.append(math.degrees(math.asin(min(1.0, abs(_dot(rod, AXIS[i]))))))
        mis_p.append(math.degrees(math.asin(min(1.0, abs(_dot(rod, _mv(R, STUD_P[i])))))))
    return {"theta": th, "rotil_krank": mis_c, "rotil_plat": mis_p}


def check(sol: dict | None) -> list[str]:
    """Problems with a solution; empty list = safe."""
    if sol is None:
        return ["unreachable"]
    w = []
    for i in range(6):
        if abs(sol["theta"][i]) > SERVO_LIMIT:
            w.append(f"S{i + 1} angle {sol['theta'][i]:.1f} > +-{SERVO_LIMIT:.0f}")
        if sol["rotil_plat"][i] > ROTIL_LIMIT:
            w.append(f"R{i + 1} platform rod end {sol['rotil_plat'][i]:.1f} deg")
        if sol["rotil_krank"][i] > ROTIL_LIMIT:
            w.append(f"R{i + 1} crank rod end {sol['rotil_krank'][i]:.1f} deg")
    return w


# ------------------------------------------------------------ the neck --
@dataclass
class NeckPose:
    pitch: float = 0.0  # deg, + = nod down (after `pitch_sign` calibration)
    roll: float = 0.0   # deg, + = tilt toward the robot's right (after `roll_sign`)
    yaw: float = 0.0    # deg, + = turn to the robot's right (S7)
    lift: float = 0.0   # mm, + = up

    def as_tuple(self):
        return (self.pitch, self.roll, self.yaw, self.lift)


DEFAULT_NECK_CAL = {
    "enabled": False,       # set true only after the trims below are measured
    "ids": [15, 16, 17, 18, 19, 20],  # protocol ids of legs S1..S6 (PCA 0x41 ch 0..5)
    "servo_sign": 1,        # +1 if a bigger pulse raises theta, -1 otherwise (same for all six)
    "trim_us": [0, 0, 0, 0, 0, 0],    # per leg, pulse correction so the crank is level at theta 0
    "horn_offset": 0.0,     # mm, measured horn height h - 3.0
    "pitch_sign": 1,        # flip if "nod down" tips the head up
    "roll_sign": 1,         # flip if "tilt right" tips it left
    "yaw": {"id": 21, "center": 90, "sign": 1, "limit": 75},
    "max_pitch": 12.0, "max_roll": 12.0, "max_lift": 5.0,  # every corner of this box passes check()
}


class Neck:
    STEP_S = 0.04  # pose step while moving (25 Hz)

    def __init__(self, link: ServoLink, cal: dict | None):
        self.link = link
        self.cal = {**DEFAULT_NECK_CAL, **(cal or {})}
        self.cal["yaw"] = {**DEFAULT_NECK_CAL["yaw"], **self.cal.get("yaw", {})}
        self.pose = NeckPose()
        self.enabled = False

    def enable(self) -> bool:
        """Asks the firmware to drive the neck if the calibration allows it. Returns whether the neck is on."""
        if not self.cal.get("enabled"):
            log.info("neck disabled in calibration (neck.enabled = false)")
            return False
        reply = self.link.command("NECK 1")
        self.enabled = reply.strip().endswith("1")
        if self.enabled:
            self.move(NeckPose(), ms=800)
        return self.enabled

    def disable(self) -> None:
        self.link.command("NECK 0")
        self.enabled = False

    def _clamp(self, p: NeckPose) -> NeckPose:
        c = self.cal
        lim = lambda v, m: max(-m, min(m, v))  # noqa: E731
        return NeckPose(lim(p.pitch, c["max_pitch"]), lim(p.roll, c["max_roll"]),
                        lim(p.yaw, c["yaw"]["limit"]), lim(p.lift, c["max_lift"]))

    def targets(self, p: NeckPose) -> dict[int, float]:
        """Servo angles (firmware degrees) for a pose; raises ValueError if the pose is not safe."""
        c = self.cal
        # SolidWorks frame: pitch is about Z, roll about X, lift along Y
        sol = ik(y=p.lift, roll=c["roll_sign"] * p.roll, pitch=c["pitch_sign"] * p.pitch,
                 horn_offset=c["horn_offset"])
        problems = check(sol)
        if problems:
            raise ValueError("neck pose not reachable safely: " + "; ".join(problems))
        t = {}
        for i, sid in enumerate(c["ids"]):
            t[sid] = 90.0 + c["servo_sign"] * sol["theta"][i] + c["trim_us"][i] / US_PER_DEG
        y = c["yaw"]
        t[y["id"]] = y["center"] + y["sign"] * p.yaw
        return t

    def move(self, target: NeckPose, ms: int = 400) -> NeckPose:
        """Moves in small pose steps; every step is checked by the IK before it is sent."""
        if not self.enabled:
            raise RuntimeError("the neck is off (set neck.enabled in calibration.json after trimming it)")
        target = self._clamp(target)
        self.targets(target)  # refuse before moving at all
        start = self.pose.as_tuple()
        end = target.as_tuple()
        steps = max(1, round(ms / 1000 / self.STEP_S))
        t0 = time.monotonic()
        for k in range(1, steps + 1):
            f = k / steps
            f = f * f * (3 - 2 * f)  # smoothstep
            p = NeckPose(*(a + (b - a) * f for a, b in zip(start, end)))
            self.link.move(self.targets(p), int(self.STEP_S * 1000))
            self.pose = p
            delay = t0 + k * self.STEP_S - time.monotonic()
            if delay > 0:
                time.sleep(delay)
        self.pose = target
        return target
