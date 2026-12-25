"""What the robot remembers for its owner: who it should be (profile), facts about
the owner, notes and the calendar. One JSON file on the robot, next to config.json;
nothing here leaves the house except what goes to Claude in a conversation.
"""

from __future__ import annotations

import calendar as cal
import json
import logging
import secrets
from datetime import datetime, timedelta
from pathlib import Path

log = logging.getLogger(__name__)

REPEATS = ("none", "daily", "weekly", "monthly", "yearly")
FMT = "%Y-%m-%d %H:%M"
ALL_DAY_HOUR = 9  # all-day events are announced at 9 in the morning
MAX_MEMORIES = 200

PERSONALITIES = {
    "friendly": "Warm, curious and upbeat, like a close friend who is happy to see them.",
    "calm": "Calm, gentle and patient. Speak softly, take your time and never rush them.",
    "funny": "Playful and witty. Tease them kindly and joke often, but be serious when it matters.",
    "professional": "Polite, precise and efficient, like an excellent personal assistant. Few jokes.",
    "motivator": "Energetic coach. Celebrate progress and push them, kindly, to do what they planned.",
}

DEFAULT_PROFILE = {
    "name": "Vision",
    "wake_words": ["vizyon"],  # how Turkish speech recognition writes "Vision"
    "owner_name": "",
    "language": "",  # "" = whatever the owner speaks; otherwise e.g. "tr" or "en"
    "personality": "friendly",  # a key of PERSONALITIES
    "personality_text": "",  # the owner's own words, on top of the preset
    "voice": {},  # name, speed, pitch, volume; see robot_head/settings.py
    "camera_comments_minutes": 0,  # 0 = never looks around by itself
}


def parse_time(text: str) -> datetime:
    text = str(text).strip().replace("T", " ")
    for fmt in (FMT, "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            pass
    raise ValueError(f"can't read time {text!r}; use YYYY-MM-DD HH:MM (or YYYY-MM-DD for all day)")


def _nth(start: datetime, repeat: str, n: int) -> datetime:
    """The n-th occurrence. The 31st falls on the last day in shorter months."""
    if repeat == "daily":
        return start + timedelta(days=n)
    if repeat == "weekly":
        return start + timedelta(weeks=n)
    months = start.month - 1 + n * (12 if repeat == "yearly" else 1)
    year, month = start.year + months // 12, months % 12 + 1
    return start.replace(year=year, month=month, day=min(start.day, cal.monthrange(year, month)[1]))


def occurrences(event: dict, after: datetime, before: datetime) -> list[datetime]:
    """Start times of an event with after <= start < before."""
    start, repeat = parse_time(event["start"]), event.get("repeat", "none")
    if repeat == "none":
        return [start] if after <= start < before else []
    days = max(0, (after - start).days)
    n = max(0, {"daily": days, "weekly": days // 7, "monthly": days // 31, "yearly": days // 366}[repeat] - 1)
    out = []
    while (t := _nth(start, repeat, n)) < before:
        if t >= after:
            out.append(t)
        n += 1
    return out


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.data: dict = {"profile": {}, "memories": [], "notes": [], "events": []}
        if self.path.exists():
            try:
                self.data.update(json.loads(self.path.read_text(encoding="utf-8")))
            except ValueError:
                # keep the damaged file for rescue instead of overwriting someone's notes
                kept = self.path.with_suffix(".damaged")
                self.path.replace(kept)
                log.exception("%s is damaged; moved to %s and starting empty", self.path, kept)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1, ensure_ascii=False), encoding="utf-8")
        tmp.chmod(0o600)
        tmp.replace(self.path)

    # --------------------------------------------------------- profile --
    @property
    def profile(self) -> dict:
        return {**DEFAULT_PROFILE, **self.data["profile"]}

    def check_profile(self, new: dict) -> dict:
        """Returns the cleaned changes, or raises ValueError."""
        out = {}
        for key, value in new.items():
            if key not in DEFAULT_PROFILE:
                raise ValueError(f"unknown profile setting {key!r}")
            if key == "wake_words":
                out[key] = [str(w).strip()[:40] for w in value if str(w).strip()][:9]
            elif key == "voice":
                out[key] = {**self.profile["voice"], **dict(value)}
            elif key == "camera_comments_minutes":
                out[key] = 0 if int(value) <= 0 else max(5, int(value))
            else:
                out[key] = str(value).strip()[:1000 if key == "personality_text" else 60]
        if "name" in out and not out["name"]:
            raise ValueError("the robot needs a name")
        if "name" in out and out["name"] != self.profile["name"] and "wake_words" not in out:
            out["wake_words"] = []  # the old name's spellings don't belong to the new name
        if out.get("personality", "friendly") not in PERSONALITIES:
            raise ValueError(f"personality must be one of {', '.join(PERSONALITIES)}; "
                             "put anything else in personality_text")
        return out

    def update_profile(self, new: dict) -> dict:
        self.data["profile"].update(self.check_profile(new))
        self.save()
        return self.profile

    # ---------------------------------------------- memories and notes --
    def _add(self, kind: str, item: dict) -> dict:
        item = {"id": secrets.token_hex(3), **item}
        self.data[kind].append(item)
        self.save()
        return item

    def delete(self, kind: str, item_id: str) -> dict | None:
        found = next((i for i in self.data[kind] if i["id"] == item_id), None)
        if found:
            self.data[kind].remove(found)
            self.save()
        return found

    def add_memory(self, fact: str) -> dict:
        fact = fact.strip()[:300]
        if not fact:
            raise ValueError("nothing to remember")
        if len(self.data["memories"]) >= MAX_MEMORIES:
            raise ValueError("memory is full; forget something that no longer matters first")
        return self._add("memories", {"fact": fact})

    def add_note(self, text: str, title: str = "") -> dict:
        if not text.strip():
            raise ValueError("the note is empty")
        return self._add("notes", {"title": title.strip()[:100], "text": text.strip()[:10000],
                                   "created": datetime.now().strftime(FMT)})

    def find_notes(self, search: str = "") -> list[dict]:
        words = search.casefold().split()
        return [n for n in reversed(self.data["notes"])
                if all(w in f"{n['title']} {n['text']}".casefold() for w in words)]

    # -------------------------------------------------------- calendar --
    @staticmethod
    def make_event(title: str, start: str, end: str = "", repeat: str = "none",
                   remind_minutes: int = 30, details: str = "") -> dict:
        if not title.strip():
            raise ValueError("the event needs a title")
        if repeat not in REPEATS:
            raise ValueError(f"repeat must be one of {', '.join(REPEATS)}")
        begins = parse_time(start)
        all_day = len(str(start).strip()) <= 10
        if end and parse_time(end) < begins:
            raise ValueError("the event ends before it starts")
        return {
            "title": title.strip()[:200],
            "start": begins.strftime("%Y-%m-%d" if all_day else FMT),
            "end": parse_time(end).strftime(FMT) if end else "",
            "repeat": repeat,
            "remind_minutes": max(-1, int(remind_minutes)),  # -1 = no reminder
            "details": details.strip()[:2000],
        }

    def add_event(self, event: dict) -> dict:
        return self._add("events", event)

    def agenda(self, after: datetime, before: datetime) -> list[dict]:
        """Every occurrence in the period, in order, with its actual start time."""
        out = []
        for e in self.data["events"]:
            fmt = "%Y-%m-%d" if len(e["start"]) <= 10 else FMT
            begin = after.replace(hour=0, minute=0, second=0, microsecond=0) if len(e["start"]) <= 10 else after
            for t in occurrences(e, begin, before):
                item = {k: v for k, v in e.items() if k != "reminded"}
                item["start"] = t.strftime(fmt)
                if e.get("end"):
                    item["end"] = (t + (parse_time(e["end"]) - parse_time(e["start"]))).strftime(FMT)
                out.append(item)
        return sorted(out, key=lambda i: i["start"])

    def due_reminders(self, now: datetime) -> list[tuple[dict, datetime]]:
        """Events to announce now. Each occurrence comes up once; if the robot was off,
        it is still announced until the event starts (or an hour after the reminder time)."""
        due = []
        for e in self.data["events"]:
            minutes = e.get("remind_minutes", 30)
            if minutes < 0:
                continue
            all_day = len(e["start"]) <= 10
            lead = timedelta(hours=-ALL_DAY_HOUR) if all_day else timedelta(minutes=minutes)
            for t in occurrences(e, now - timedelta(days=1), now + max(lead, timedelta()) + timedelta(seconds=1)):
                remind_at = t - lead
                last_call = max(remind_at + timedelta(hours=1), t)
                if remind_at <= now < last_call and e.get("reminded", "") < t.strftime(FMT):
                    e["reminded"] = t.strftime(FMT)
                    due.append((e, t))
        if due:
            self.save()
        return due
