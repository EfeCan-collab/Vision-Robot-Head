"""Turns the chatbot into the owner's assistant and companion: a name and character
they choose, things it remembers about them, notes, a calendar and the camera switch.

Some actions need a yes from the owner first (changing the calendar, switching the
camera on). The robot proposes, asks out loud, and the change is only possible after
the owner has said something again, or tapped yes in the app. That rule is enforced
here, not just requested in the prompt.
"""

from __future__ import annotations

import json
import logging
import secrets
import time
from datetime import datetime, timedelta

import httpx2
from anthropic.lib.tools import ToolError, beta_async_tool

from .config import ServerConfig
from .mcp_hub import HubTool, McpHub
from .store import PERSONALITIES, Store, parse_time
from .tv import TvManager

log = logging.getLogger(__name__)

SERVER = "assistant"
PENDING_TTL_S = 600


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False)


class RobotUnreachable(RuntimeError):
    pass


class Assistant:
    def __init__(self, store: Store, tvs: TvManager):
        self.store = store
        self.tvs = tvs
        self.robot: ServerConfig | None = None  # the robot_head server, set on every (re)connect
        self.camera_on: bool | None = None  # None = not known yet
        self.robot_voice = ""  # the installed voice, e.g. "tr_TR-dfki-medium"
        self.turn = 0  # counts messages from the owner
        self.pending: dict[str, dict] = {}
        self.on_change = None  # async callback: something the app shows has changed
        self.on_camera_off = None  # async callback: forget the photos in the conversation

    # --------------------------------------------------------- prompt --
    def prompt(self) -> str:
        p = self.store.profile
        lines = [
            f"## Who you are\nYour name is {p['name']}. The owner chose it; answer to it.",
            f"Character: {PERSONALITIES[p['personality']]}",
        ]
        if p["personality_text"]:
            lines.append(f"The owner also described you like this: {p['personality_text']}")
        if p["owner_name"]:
            lines.append(f"The owner's name is {p['owner_name']}.")
        if p["language"]:
            lines.append(f"Speak {p['language']} unless they talk to you in another language.")
        if self.camera_on is False:
            lines.append("Your camera is switched off by the owner. Respect that and don't ask to turn it on.")
        facts = "\n".join(f"- [{m['id']}] {m['fact']}" for m in self.store.data["memories"])
        lines.append("## What you remember about the owner\n" + (facts or "Nothing yet. Get to know them."))
        return "\n".join(lines)

    @property
    def speaks_turkish(self) -> bool:
        p = self.store.profile
        return (p["language"] or p["voice"].get("name") or self.robot_voice).lower().startswith(("tr", "tü", "tu"))

    # -------------------------------------------------- robot settings --
    async def robot_settings(self, changes: dict | None = None) -> dict:
        """Reads or changes the settings kept by the robot server (camera, voice, wake words)."""
        if self.robot is None or not self.robot.url:
            raise RobotUnreachable("no robot is connected")
        url = self.robot.url.rsplit("/", 1)[0] + "/settings"
        try:
            # a new voice may have to be downloaded first
            async with httpx2.AsyncClient(headers=self.robot.headers, timeout=300) as http:
                r = await (http.put(url, json=changes) if changes is not None else http.get(url))
        except httpx2.HTTPError as e:
            raise RobotUnreachable(f"can't reach the robot: {e!r}") from e
        if r.status_code == 400:
            raise ValueError(r.json()["error"])
        if r.status_code != 200:
            raise RobotUnreachable(f"the robot answered {r.status_code}: {r.text[:200]}")
        state = r.json()
        self.camera_on = state["camera_enabled"]
        self.robot_voice = next((v["name"] for v in state["voices"] if v["current"]), "")
        return state

    async def robot_health(self, action: str | None = None) -> dict:
        """State of the robot's parts for the maintenance page; `action` runs a test or a switch first."""
        if self.robot is None or not self.robot.url:
            raise RobotUnreachable("no robot is connected")
        url = self.robot.url.rsplit("/", 1)[0] + "/health"
        try:
            async with httpx2.AsyncClient(headers=self.robot.headers, timeout=30 if action else 8) as http:
                r = await (http.post(url, json={"action": action}) if action else http.get(url))
        except httpx2.HTTPError as e:
            raise RobotUnreachable(f"can't reach the robot: {e!r}") from e
        if r.status_code == 400:
            raise ValueError(r.json()["error"])
        if r.status_code == 404:
            raise RobotUnreachable("the robot software is too old for this page; update it")
        if r.status_code != 200:
            raise RobotUnreachable(f"the robot answered {r.status_code}: {r.text[:200]}")
        return r.json()

    def _wake_words(self, profile: dict) -> list[str]:
        return [profile["name"], *profile["wake_words"]]

    async def sync_robot(self) -> None:
        """After a (re)connect: the robot gets the owner's voice and wake words."""
        p = self.store.profile
        try:
            await self.robot_settings({"wake_words": self._wake_words(p), "voice": p["voice"]})
        except (RobotUnreachable, ValueError) as e:
            log.warning("could not send the profile to the robot: %s", e)

    async def set_profile(self, changes: dict) -> dict:
        """Checks and applies profile changes. A voice the robot refuses is not saved."""
        clean = self.store.check_profile(changes)
        robot = {}
        if "voice" in clean:
            robot["voice"] = clean["voice"]
        if "wake_words" in clean or "name" in clean:
            robot["wake_words"] = self._wake_words({**self.store.profile, **clean})
        state, warning = {}, ""
        if robot:
            try:
                state = await self.robot_settings(robot)
            except RobotUnreachable as e:
                warning = f"saved, but the robot gets it when it reconnects ({e})"
        out = {"profile": self.store.update_profile(clean)}
        if state.get("unknown_wake_words"):
            warning = ("speech recognition doesn't know these names: " + ", ".join(state["unknown_wake_words"])
                       + ". Add a similar sounding real word to wake_words.")
        if warning:
            out["warning"] = warning
        await self._changed()
        return out

    async def set_camera(self, enabled: bool) -> None:
        await self.robot_settings({"camera_enabled": enabled})
        if not enabled and self.on_camera_off:
            await self.on_camera_off()
        await self._changed()

    async def _changed(self) -> None:
        if self.on_change:
            await self.on_change()

    # ---------------------------------------------- owner's permission --
    async def propose(self, kind: str, summary: str, payload: dict) -> str:
        self._expire()
        pid = secrets.token_hex(3)
        self.pending[pid] = {"id": pid, "kind": kind, "summary": summary, "payload": payload,
                             "turn": self.turn, "created": time.monotonic()}
        await self._changed()
        return _json({"pending_id": pid, "summary": summary,
                      "next": "Read this back to the owner and ask if it's right. When they say yes, call "
                              "confirm_pending with this id. If they say no, call cancel_pending."})

    def _expire(self) -> None:
        now = time.monotonic()
        self.pending = {k: v for k, v in self.pending.items() if now - v["created"] < PENDING_TTL_S}

    def pending_list(self) -> list[dict]:
        self._expire()
        return [{k: p[k] for k in ("id", "kind", "summary", "payload")} for p in self.pending.values()]

    async def answer(self, pending_id: str, approve: bool, from_app: bool = False) -> str:
        self._expire()
        p = self.pending.get(pending_id)
        if p is None:
            raise ValueError("nothing is waiting under that id (it may have expired); propose it again")
        if approve and not from_app and self.turn <= p["turn"]:
            raise ValueError("the owner hasn't answered yet. Ask them and wait for their reply.")
        if not approve:
            del self.pending[pending_id]
            result = "cancelled"
        else:
            result = await self._execute(p["kind"], p["payload"])
            self.pending.pop(pending_id, None)
        await self._changed()
        return result

    async def _execute(self, kind: str, payload: dict) -> str:
        if kind == "calendar_add":
            return "added " + _json(self.store.add_event(payload))
        if kind == "calendar_delete":
            return "deleted" if self.store.delete("events", payload["id"]) else "it was already gone"
        if kind == "camera_on":
            await self.set_camera(True)
            return "the camera is on"
        if kind == "camera_comments":
            self.store.update_profile({"camera_comments_minutes": payload["minutes"]})
            return f"looking around every {self.store.profile['camera_comments_minutes']} minutes"
        raise ValueError(f"unknown action {kind}")

    # ------------------------------------------------------------ tools --
    def attach(self, hub: McpHub) -> None:
        tools = [*self._tools(), *self.tvs.tools()]
        for tool in tools:
            hub.tools[tool.name] = HubTool(SERVER, tool.name, _Friendly(tool), require_approval=False)
        hub.status[SERVER] = f"connected, {len(tools)} tools"

    def _tools(self) -> list:
        store = self.store

        @beta_async_tool
        async def remember(fact: str) -> str:
            """Remember one lasting fact about the owner for future conversations: people, preferences,
            routines, plans, things they told you with feeling. One short sentence. Not for passwords
            or things that are only true today."""
            return _json(store.add_memory(fact))

        @beta_async_tool
        async def forget(memory_id: str) -> str:
            """Forget a remembered fact, by the id in square brackets. Do it whenever the owner asks,
            and when a fact turns out to be wrong or outdated."""
            return "forgotten" if store.delete("memories", memory_id) else "no memory with that id"

        @beta_async_tool
        async def note_add(text: str, title: str = "") -> str:
            """Write down a note for the owner, in their own words."""
            note = store.add_note(text, title)
            await self._changed()
            return _json(note)

        @beta_async_tool
        async def note_list(search: str = "") -> str:
            """The owner's notes, newest first. search: optional words that must appear."""
            return _json(store.find_notes(search)[:50])

        @beta_async_tool
        async def note_delete(note_id: str) -> str:
            """Delete a note the owner asked you to delete."""
            gone = store.delete("notes", note_id)
            await self._changed()
            return _json({"deleted": gone}) if gone else "no note with that id"

        @beta_async_tool
        async def calendar_list(first_day: str = "", days: int = 7) -> str:
            """The owner's calendar, kept on the robot. first_day: YYYY-MM-DD, default today."""
            start = parse_time(first_day) if first_day else datetime.now().replace(hour=0, minute=0, second=0)
            return _json(store.agenda(start, start + timedelta(days=max(1, min(days, 400)))))

        @beta_async_tool
        async def calendar_add(title: str, start: str, end: str = "", repeat: str = "none",
                               remind_minutes: int = 30, details: str = "") -> str:
            """Propose a calendar event; it is only added after the owner says yes. Offer this when they
            mention an appointment or plan. start/end: YYYY-MM-DD HH:MM, or YYYY-MM-DD for all day.
            repeat: none, daily, weekly, monthly or yearly. You announce the event out loud
            remind_minutes before it starts (-1 = don't)."""
            event = store.make_event(title, start, end, repeat, remind_minutes, details)
            again = "" if repeat == "none" else f", {repeat}"
            when = parse_time(event["start"]).strftime("%A ") + event["start"]
            return await self.propose("calendar_add", f"{event['title']}, {when}{again}", event)

        @beta_async_tool
        async def calendar_delete(event_id: str) -> str:
            """Propose deleting an event (for a repeating event: all of it). Needs the owner's yes.
            To change an event, delete it and add the new version."""
            event = next((e for e in store.data["events"] if e["id"] == event_id), None)
            if event is None:
                raise ValueError("no event with that id; see calendar_list")
            return await self.propose("calendar_delete", f"delete {event['title']}, {event['start']}", {"id": event_id})

        @beta_async_tool
        async def camera_off() -> str:
            """Switch your camera off as soon as the owner wants privacy. It stays off until they want it on."""
            await self.set_camera(False)
            return "The camera is off and the photos in this conversation are forgotten."

        @beta_async_tool
        async def camera_on() -> str:
            """Propose switching your camera back on. Only when the owner asked for it."""
            return await self.propose("camera_on", "switch the camera on", {})

        @beta_async_tool
        async def camera_comments(minutes: int) -> str:
            """How often you look around by yourself during the day and comment on what you see.
            0 = never. Only change it when the owner asks; turning it on needs their yes."""
            if minutes <= 0:
                store.update_profile({"camera_comments_minutes": 0})
                await self._changed()
                return "you no longer look around by yourself"
            minutes = max(5, minutes)
            return await self.propose("camera_comments", f"look around every {minutes} minutes", {"minutes": minutes})

        @beta_async_tool
        async def confirm_pending(pending_id: str) -> str:
            """Carry out something you proposed, after the owner clearly said yes to it."""
            return await self.answer(pending_id, True)

        @beta_async_tool
        async def cancel_pending(pending_id: str) -> str:
            """Drop something you proposed because the owner said no or changed their mind."""
            return await self.answer(pending_id, False)

        @beta_async_tool
        async def customize_robot(name: str | None = None, wake_words: list[str] | None = None,
                                  owner_name: str | None = None, language: str | None = None,
                                  personality: str | None = None, personality_text: str | None = None,
                                  voice: str | None = None, voice_speed: float | None = None,
                                  voice_pitch: float | None = None, voice_volume: float | None = None) -> str:
            """Change who you are when the owner asks: your name (it also becomes the wake word), character
            or voice. Give only what changes. wake_words: other spellings the microphone may hear for the
            name. personality: friendly, calm, funny, professional or motivator; personality_text: anything
            else, in the owner's words. voice_speed: 0.5-2, 1 is normal. voice_pitch: -6 (deep) to 6 (high).
            voice_volume: 0.1-1.5. voice: a name from list_voices."""
            changes = {k: v for k, v in {
                "name": name, "wake_words": wake_words, "owner_name": owner_name, "language": language,
                "personality": personality, "personality_text": personality_text}.items() if v is not None}
            sound = {k: v for k, v in {"name": voice, "speed": voice_speed, "pitch": voice_pitch,
                                       "volume": voice_volume}.items() if v is not None}
            if sound:
                changes["voice"] = sound
            return _json(await self.set_profile(changes))

        @beta_async_tool
        async def list_voices() -> str:
            """Voices you can switch to. One that isn't installed yet is downloaded first (a few minutes)."""
            return _json((await self.robot_settings())["voices"])

        return [remember, forget, note_add, note_list, note_delete, calendar_list, calendar_add, calendar_delete,
                camera_off, camera_on, camera_comments, confirm_pending, cancel_pending, customize_robot, list_voices]


class _Friendly:
    """Gives Claude the plain reason when a tool can't do something."""

    def __init__(self, tool):
        self.tool = tool

    def to_dict(self) -> dict:
        return self.tool.to_dict()

    async def call(self, args: dict):
        try:
            return await self.tool.call(args)
        except (ValueError, RuntimeError, OSError) as e:
            raise ToolError(str(e) or repr(e)) from e
