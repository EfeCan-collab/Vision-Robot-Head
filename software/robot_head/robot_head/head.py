"""High level control of the face: eyes, eyelids, eyebrows, mouth and jaw.

Everything here speaks in normalized units so the AI never deals with raw
servo angles:
  gaze x: -1 (robot's left) .. +1 (robot's right)
  gaze y: -1 (down) .. +1 (up)
  lids / jaw openness: 0 (closed) .. 1 (open)
  brows (inner, outer): -1 (lowered) .. +1 (raised)
  smile: -1 (corners down) .. +1 (corners up)
  lip (upper lip): -1 (down) .. +1 (raised, sneer)
"""

from __future__ import annotations

import json
import logging
import random
import threading
import time
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

from .link import ServoLink

log = logging.getLogger(__name__)

EXPRESSIONS: dict[str, dict] = {
    # lids = (upper, lower) openness, gaze = (x, y), brows = (inner, outer)
    "neutral":    {"lids": (1.0, 1.0),   "gaze": (0.0, 0.0),   "jaw": 0.0,  "brows": (0.0, 0.0),   "smile": 0.0,  "lip": 0.0},
    "happy":      {"lids": (0.85, 0.55), "gaze": (0.0, 0.1),   "jaw": 0.3,  "brows": (0.2, 0.3),   "smile": 0.9,  "lip": 0.2},
    "excited":    {"lids": (1.0, 0.8),   "gaze": (0.0, 0.3),   "jaw": 0.6,  "brows": (0.7, 0.7),   "smile": 1.0,  "lip": 0.3},
    "surprised":  {"lids": (1.0, 1.0),   "gaze": (0.0, 0.2),   "jaw": 0.8,  "brows": (1.0, 0.9),   "smile": 0.0,  "lip": 0.3},
    "curious":    {"lids": (1.0, 0.85),  "gaze": (0.3, 0.2),   "jaw": 0.1,  "brows": (0.5, 0.2),   "smile": 0.2,  "lip": 0.0},
    "thinking":   {"lids": (0.8, 0.9),   "gaze": (-0.6, 0.6),  "jaw": 0.0,  "brows": (0.4, -0.2),  "smile": -0.1, "lip": 0.0},
    "confused":   {"lids": (0.7, 0.9),   "gaze": (0.4, 0.3),   "jaw": 0.15, "brows": (0.6, -0.3),  "smile": -0.2, "lip": 0.1},
    "sleepy":     {"lids": (0.35, 0.8),  "gaze": (0.0, -0.4),  "jaw": 0.0,  "brows": (-0.2, -0.3), "smile": 0.0,  "lip": 0.0},
    "bored":      {"lids": (0.55, 0.9),  "gaze": (-0.4, -0.2), "jaw": 0.0,  "brows": (-0.1, -0.2), "smile": -0.3, "lip": 0.0},
    "suspicious": {"lids": (0.45, 0.45), "gaze": (0.5, 0.0),   "jaw": 0.0,  "brows": (-0.6, 0.2),  "smile": -0.2, "lip": 0.3},
    "angry":      {"lids": (0.5, 0.7),   "gaze": (0.0, -0.1),  "jaw": 0.0,  "brows": (-1.0, 0.3),  "smile": -0.6, "lip": 0.7},
    "sad":        {"lids": (0.6, 1.0),   "gaze": (0.0, -0.6),  "jaw": 0.0,  "brows": (0.8, -0.5),  "smile": -0.8, "lip": -0.2},
    "shy":        {"lids": (0.7, 0.8),   "gaze": (-0.5, -0.5), "jaw": 0.0,  "brows": (0.3, 0.0),   "smile": 0.4,  "lip": 0.0},
    "scared":     {"lids": (1.0, 1.0),   "gaze": (-0.3, 0.0),  "jaw": 0.4,  "brows": (1.0, 0.4),   "smile": -0.5, "lip": 0.2},
}

GESTURES = ["wink_left", "wink_right", "eye_roll", "look_around", "shake_no", "laugh", "double_blink", "nod_eyes",
            "raise_eyebrow", "frown", "smirk"]


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def load_calibration(path: str | Path | None) -> dict:
    if path and Path(path).exists():
        return json.loads(Path(path).read_text(encoding="utf-8"))
    log.warning("no calibration file at %s, using defaults (run the calibrate tool)", path)
    text = resources.files("robot_head").joinpath("calibration.default.json").read_text(encoding="utf-8")
    return json.loads(text)


@dataclass
class HeadState:
    gaze: tuple[float, float] = (0.0, 0.0)
    lids: tuple[float, float] = (1.0, 1.0)
    jaw: float = 0.0
    brows: tuple[float, float] = (0.0, 0.0)
    smile: float = 0.0
    lip: float = 0.0
    expression: str = "neutral"


class Head:
    def __init__(self, link: ServoLink, calibration: dict):
        self.link = link
        self.cal = calibration
        self.state = HeadState()
        self._lock = threading.RLock()
        self._idle_thread: threading.Thread | None = None
        self._idle_stop = threading.Event()
        self._busy_until = 0.0  # idle motion pauses while the AI is moving things

    # ------------------------------------------------------------ mapping --
    def _axis(self, name: str, v: float) -> tuple[int, float]:
        c = self.cal[name]
        v = _clamp(v, -1.0, 1.0)
        if c.get("invert"):
            v = -v
        deg = c["center"] + v * ((c["max"] - c["center"]) if v >= 0 else (c["center"] - c["min"]))
        return c["id"], deg

    def _open(self, name: str, openness: float) -> tuple[int, float]:
        c = self.cal[name]
        o = _clamp(openness, 0.0, 1.0)
        return c["id"], c["closed"] + (c["open"] - c["closed"]) * o

    # ------------------------------------------------------------ actions --
    def look(self, x: float, y: float, ms: int = 250) -> None:
        with self._lock:
            t = dict(
                [
                    self._axis("left_eye_x", x),
                    self._axis("right_eye_x", x),
                    self._axis("eyes_y", y),
                ]
            )
            self.link.move(t, ms)
            self.state.gaze = (_clamp(x, -1, 1), _clamp(y, -1, 1))

    def set_lids(self, upper: float, lower: float | None = None, ms: int = 150) -> None:
        lower = upper if lower is None else lower
        with self._lock:
            t = dict(
                [
                    self._open("left_lid_up", upper),
                    self._open("right_lid_up", upper),
                    self._open("left_lid_low", lower),
                    self._open("right_lid_low", lower),
                ]
            )
            self.link.move(t, ms)
            self.state.lids = (_clamp(upper, 0, 1), _clamp(lower, 0, 1))

    def blink(self, times: int = 1) -> None:
        upper, lower = self.state.lids
        for _ in range(max(1, min(times, 5))):
            # 150 ms close: faster runs the MG90S lid servo near its no-load speed (simulation)
            self.set_lids(0.0, 0.0, ms=150)
            time.sleep(0.16)
            self.set_lids(upper, lower, ms=90)
            time.sleep(0.15)

    def set_jaw(self, openness: float, ms: int = 80) -> None:
        with self._lock:
            sid, deg = self._open("jaw", openness)
            self.link.move({sid: deg}, ms)
            self.state.jaw = _clamp(openness, 0, 1)

    def set_brows(self, inner: float, outer: float | None = None, side: str = "both", ms: int = 200) -> None:
        """inner/outer: -1 lowered .. +1 raised. side: both, left or right."""
        outer = inner if outer is None else outer
        sides = ("left", "right") if side == "both" else (side,)
        with self._lock:
            t = {}
            for sd in sides:
                t.update([self._axis(f"{sd}_brow_in", inner), self._axis(f"{sd}_brow_out", outer)])
            self.link.move(t, ms)
            if side == "both":
                self.state.brows = (_clamp(inner, -1, 1), _clamp(outer, -1, 1))

    def set_mouth(self, smile: float, lip: float | None = None, ms: int = 200, smile_left: float | None = None) -> None:
        """smile: -1 corners down .. +1 corners up. lip: upper lip -1 .. +1 (raised). smile_left overrides the left corner."""
        with self._lock:
            t = dict([self._axis("right_mouth", smile),
                      self._axis("left_mouth", smile if smile_left is None else smile_left)])
            if lip is not None:
                t.update([self._axis("upper_lip", lip)])
                self.state.lip = _clamp(lip, -1, 1)
            self.link.move(t, ms)
            self.state.smile = _clamp(smile, -1, 1)

    def expression(self, name: str, intensity: float = 1.0, ms: int = 300) -> None:
        """Blend from neutral toward an expression. intensity 0 = neutral, 1 = full."""
        if name not in EXPRESSIONS:
            raise ValueError(f"unknown expression {name!r}; choose from {', '.join(EXPRESSIONS)}")
        k = _clamp(intensity, 0.0, 1.0)
        e, n = EXPRESSIONS[name], EXPRESSIONS["neutral"]

        def mix(a, b):
            return a + (b - a) * k

        self.pause_idle(3.0)
        self.look(mix(n["gaze"][0], e["gaze"][0]), mix(n["gaze"][1], e["gaze"][1]), ms=ms)
        self.set_lids(mix(n["lids"][0], e["lids"][0]), mix(n["lids"][1], e["lids"][1]), ms=ms)
        self.set_jaw(mix(n["jaw"], e["jaw"]), ms=ms)
        self.set_brows(mix(n["brows"][0], e["brows"][0]), mix(n["brows"][1], e["brows"][1]), ms=ms)
        self.set_mouth(mix(n["smile"], e["smile"]), mix(n["lip"], e["lip"]), ms=ms)
        self.state.expression = name

    def _wink(self, side: str) -> None:
        c_up, c_low = f"{side}_lid_up", f"{side}_lid_low"
        u, lo = self.state.lids
        self.link.move(dict([self._open(c_up, 0.0), self._open(c_low, 0.0)]), 150)
        time.sleep(0.35)
        self.link.move(dict([self._open(c_up, u), self._open(c_low, lo)]), 120)

    def gesture(self, name: str) -> None:
        """Short animations built from the eyes, lids, brows, mouth and jaw."""
        self.pause_idle(4.0)
        gx, gy = self.state.gaze
        if name == "wink_left":
            self._wink("left")
        elif name == "wink_right":
            self._wink("right")
        elif name == "double_blink":
            self.blink(2)
        elif name == "eye_roll":
            for x, y in ((-0.7, 0.3), (0.0, 0.9), (0.7, 0.3), (0.0, -0.2)):
                self.look(x, y, ms=160)
                time.sleep(0.17)
            self.look(gx, gy, ms=200)
        elif name == "look_around":
            for x, y in ((-0.8, 0.0), (0.8, 0.1), (0.0, 0.0)):
                self.look(x, y, ms=350)
                time.sleep(0.6)
        elif name == "shake_no":
            for x in (-0.5, 0.5, -0.5, 0.5, 0.0):
                self.look(x, gy, ms=120)
                time.sleep(0.14)
        elif name == "nod_eyes":
            for y in (-0.5, 0.3, -0.5, 0.0):
                self.look(gx, y, ms=140)
                time.sleep(0.16)
        elif name == "laugh":
            self.set_lids(0.6, 0.4, ms=120)
            self.set_mouth(1.0, 0.4, ms=120)
            for _ in range(4):
                self.set_jaw(0.9, ms=80)
                time.sleep(0.12)
                self.set_jaw(0.3, ms=80)
                time.sleep(0.12)
            self.set_jaw(0.0, ms=150)
            self.set_lids(1.0, 1.0, ms=200)
            self.set_mouth(0.3, 0.0, ms=250)
        elif name == "raise_eyebrow":
            bi, bo = self.state.brows
            self.set_brows(1.0, 0.8, side="right", ms=150)
            time.sleep(0.8)
            self.set_brows(bi, bo, side="right", ms=250)
        elif name == "frown":
            bi, bo = self.state.brows
            sm, lp = self.state.smile, self.state.lip
            self.set_brows(-0.9, 0.2, ms=150)
            self.set_mouth(-0.6, 0.3, ms=150)
            time.sleep(0.9)
            self.set_brows(bi, bo, ms=250)
            self.set_mouth(sm, lp, ms=250)
        elif name == "smirk":
            sm = self.state.smile
            self.set_mouth(sm, ms=150, smile_left=0.9)
            time.sleep(0.9)
            self.set_mouth(sm, ms=250)
        else:
            raise ValueError(f"unknown gesture {name!r}; choose from {', '.join(GESTURES)}")

    def home(self) -> None:
        with self._lock:
            self.link.home(500)
            self.state = HeadState()

    def relax(self) -> None:
        self.stop_idle()
        self.link.relax()

    def status(self) -> dict:
        s = self.state
        return {
            "gaze": {"x": round(s.gaze[0], 2), "y": round(s.gaze[1], 2)},
            "lids": {"upper": round(s.lids[0], 2), "lower": round(s.lids[1], 2)},
            "jaw": round(s.jaw, 2),
            "brows": {"inner": round(s.brows[0], 2), "outer": round(s.brows[1], 2)},
            "mouth": {"smile": round(s.smile, 2), "lip": round(s.lip, 2)},
            "expression": s.expression,
            "idle_motion": self.idle_running,
            "controller": self.link.ping(),
        }

    # ---------------------------------------------------- idle behaviour --
    @property
    def idle_running(self) -> bool:
        return self._idle_thread is not None and self._idle_thread.is_alive()

    def pause_idle(self, seconds: float) -> None:
        self._busy_until = max(self._busy_until, time.monotonic() + seconds)

    def start_idle(self) -> None:
        if self.idle_running:
            return
        self._idle_stop.clear()
        self._idle_thread = threading.Thread(target=self._idle_loop, name="idle", daemon=True)
        self._idle_thread.start()

    def stop_idle(self) -> None:
        self._idle_stop.set()
        if self._idle_thread:
            self._idle_thread.join(timeout=2)
        self._idle_thread = None

    def _idle_loop(self) -> None:
        """Random blinks and small eye movements so the head looks alive."""
        next_blink = time.monotonic() + random.uniform(2, 5)
        next_glance = time.monotonic() + random.uniform(1, 4)
        while not self._idle_stop.wait(0.05):
            now = time.monotonic()
            if now < self._busy_until:
                continue
            try:
                if now >= next_blink:
                    self.blink()
                    next_blink = now + random.uniform(2.5, 6)
                if now >= next_glance:
                    gx, gy = self.state.gaze
                    self.look(_clamp(gx * 0.5 + random.uniform(-0.3, 0.3), -1, 1),
                              _clamp(gy * 0.5 + random.uniform(-0.2, 0.2), -1, 1), ms=180)
                    next_glance = now + random.uniform(1.5, 5)
            except Exception:  # keep idling even if one command fails
                log.exception("idle motion failed")
                time.sleep(1)
