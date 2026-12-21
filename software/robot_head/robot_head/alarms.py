"""Alarms, timers and reminders that the robot announces out loud.

Kept on the robot (not the PC) so they still go off when the PC is asleep.
Stored in alarms.json so they survive a reboot.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

log = logging.getLogger(__name__)

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


@dataclass
class Alarm:
    id: str
    label: str
    due: float  # unix time of the next ring
    kind: str = "alarm"  # alarm | timer | reminder
    repeat: list[str] = field(default_factory=list)  # e.g. ["mon", "tue"]; empty = once
    time_of_day: str | None = None  # "HH:MM" for repeating alarms

    def describe(self) -> dict:
        d = asdict(self)
        d["due"] = datetime.fromtimestamp(self.due).strftime("%a %Y-%m-%d %H:%M:%S")
        return d


def parse_when(when: str, now: datetime | None = None) -> datetime:
    """Accepts "07:30", "7:30", "2026-12-24 18:00", "2026-12-24T18:00"."""
    now = now or datetime.now()
    when = when.strip()
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(when, fmt)
        except ValueError:
            pass
    try:
        t = datetime.strptime(when, "%H:%M")
    except ValueError:
        raise ValueError(f"can't read time {when!r}; use HH:MM or YYYY-MM-DD HH:MM") from None
    candidate = now.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
    if candidate <= now:
        candidate += timedelta(days=1)
    return candidate


def next_repeat(time_of_day: str, repeat: list[str], after: datetime) -> datetime:
    t = datetime.strptime(time_of_day, "%H:%M")
    for add in range(0, 8):
        day = after + timedelta(days=add)
        cand = day.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
        if cand > after and DAYS[cand.weekday()] in repeat:
            return cand
    raise ValueError("repeat needs at least one day of mon,tue,wed,thu,fri,sat,sun")


class AlarmClock:
    def __init__(self, path: str | Path, on_ring: Callable[[Alarm], None]):
        self.path = Path(path)
        self.on_ring = on_ring
        self.alarms: dict[str, Alarm] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._load()

    # ---------------------------------------------------------- storage --
    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            for raw in json.loads(self.path.read_text(encoding="utf-8")):
                a = Alarm(**raw)
                self.alarms[a.id] = a
        except Exception:
            log.exception("could not read %s, starting with no alarms", self.path)

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps([asdict(a) for a in self.alarms.values()], indent=2), encoding="utf-8")
        tmp.replace(self.path)

    # --------------------------------------------------------------- api --
    def add_alarm(self, when: str, label: str = "Alarm", repeat: list[str] | None = None) -> Alarm:
        repeat = [d.lower()[:3] for d in (repeat or [])]
        bad = [d for d in repeat if d not in DAYS]
        if bad:
            raise ValueError(f"unknown days {bad}; use {', '.join(DAYS)}")
        now = datetime.now()
        if repeat:
            tod = datetime.strptime(when.strip(), "%H:%M").strftime("%H:%M")
            due = next_repeat(tod, repeat, now)
        else:
            tod, due = None, parse_when(when, now)
        return self._add(Alarm(uuid.uuid4().hex[:6], label, due.timestamp(), "alarm", repeat, tod))

    def add_timer(self, seconds: float, label: str = "Timer") -> Alarm:
        if seconds <= 0:
            raise ValueError("seconds must be positive")
        return self._add(Alarm(uuid.uuid4().hex[:6], label, time.time() + seconds, "timer"))

    def add_reminder(self, when: str, text: str) -> Alarm:
        return self._add(Alarm(uuid.uuid4().hex[:6], text, parse_when(when).timestamp(), "reminder"))

    def _add(self, a: Alarm) -> Alarm:
        with self._lock:
            self.alarms[a.id] = a
            self._save()
        return a

    def cancel(self, alarm_id: str) -> bool:
        with self._lock:
            found = self.alarms.pop(alarm_id, None) is not None
            if found:
                self._save()
        return found

    def list(self) -> list[dict]:
        with self._lock:
            return [a.describe() for a in sorted(self.alarms.values(), key=lambda a: a.due)]

    # --------------------------------------------------------- scheduler --
    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="alarms", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def check(self, now: float | None = None) -> list[Alarm]:
        """Rings everything that is due. Returns what rang (used by tests)."""
        now = now or time.time()
        rang = []
        with self._lock:
            due = [a for a in self.alarms.values() if a.due <= now]
            late = {a.id: now - a.due for a in due}
            for a in due:
                if a.repeat and a.time_of_day:
                    a.due = next_repeat(a.time_of_day, a.repeat, datetime.fromtimestamp(now)).timestamp()
                else:
                    del self.alarms[a.id]
            if due:
                self._save()
        for a in due:
            # an alarm missed by more than an hour (robot was off) is dropped silently
            if late[a.id] < 3600:
                rang.append(a)
                try:
                    self.on_ring(a)
                except Exception:
                    log.exception("ringing %s failed", a.id)
        return rang

    def _loop(self) -> None:
        while not self._stop.wait(1.0):
            self.check()
