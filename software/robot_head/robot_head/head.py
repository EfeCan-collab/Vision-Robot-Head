"""High level control of the eyes, eyelids and jaw.

Everything here speaks in normalized units so the AI never deals with raw
servo angles:
  gaze x: -1 (robot's left) .. +1 (robot's right)
  gaze y: -1 (down) .. +1 (up)
  lids / jaw openness: 0 (closed) .. 1 (open)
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
    # lids are (upper, lower) openness, gaze is (x, y)
    "neutral": {"lids": (1.0, 1.0), "gaze": (0.0, 0.0), "jaw": 0.0},
    "happy": {"lids": (0.85, 0.55), "gaze": (0.0, 0.1), "jaw": 0.3},
    "surprised": {"lids": (1.0, 1.0), "gaze": (0.0, 0.2), "jaw": 0.8},
    "sleepy": {"lids": (0.35, 0.8), "gaze": (0.0, -0.4), "jaw": 0.0},
    "suspicious": {"lids": (0.45, 0.45), "gaze": (0.5, 0.0), "jaw": 0.0},
    "sad": {"lids": (0.6, 1.0), "gaze": (0.0, -0.6), "jaw": 0.0},
    "thinking": {"lids": (0.8, 0.9), "gaze": (-0.6, 0.6), "jaw": 0.0},
}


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
                    self._axis("left_eye_y", y),
                    self._axis("right_eye_y", y),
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
            self.set_lids(0.0, 0.0, ms=70)
            time.sleep(0.1)
            self.set_lids(upper, lower, ms=90)
            time.sleep(0.15)

    def set_jaw(self, openness: float, ms: int = 80) -> None:
        with self._lock:
            sid, deg = self._open("jaw", openness)
            self.link.move({sid: deg}, ms)
            self.state.jaw = _clamp(openness, 0, 1)

    def expression(self, name: str, ms: int = 300) -> None:
        if name not in EXPRESSIONS:
            raise ValueError(f"unknown expression {name!r}; choose from {', '.join(EXPRESSIONS)}")
        e = EXPRESSIONS[name]
        self.pause_idle(2.0)
        self.look(*e["gaze"], ms=ms)
        self.set_lids(*e["lids"], ms=ms)
        self.set_jaw(e["jaw"], ms=ms)
        self.state.expression = name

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
