"""Settings the owner can change while the robot runs: camera on/off, the voice
and the wake words. Saved in robot_settings.json so they survive a reboot.

They are changed through the plain HTTP route /settings, never through an MCP
tool. That way no AI client can switch the camera back on by itself.
"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path

from .media import Camera, Voice

log = logging.getLogger(__name__)

LIMITS = {"speed": (0.5, 2.0), "pitch": (-6.0, 6.0), "volume": (0.1, 1.5)}


class RobotSettings:
    def __init__(self, path: str | Path, camera: Camera, voice: Voice, listener=None):
        self.path = Path(path)
        self.camera = camera
        self.voice = voice
        self.listener = listener
        self._lock = threading.Lock()
        self.data = {"camera_enabled": True, "voice": {}, "wake_words": []}
        if self.path.exists():
            try:
                self.data.update(json.loads(self.path.read_text(encoding="utf-8")))
            except Exception:
                # Fail private: with unreadable settings we can't know the camera was allowed.
                log.exception("could not read %s; the camera stays off until it is switched on again", self.path)
                self.data["camera_enabled"] = False
        self.camera.enabled = bool(self.data["camera_enabled"])
        try:
            self._apply_voice(self.data["voice"], install=False)
        except Exception:
            log.exception("could not restore the voice, using the default one")
        self._apply_wake_words()

    def _apply_voice(self, v: dict, install: bool = True) -> None:
        if v.get("name"):
            self.voice.use_voice(v["name"], install=install)
        self.voice.speed = v.get("speed", 1.0)
        self.voice.pitch = v.get("pitch", 0.0)
        self.voice.volume = v.get("volume", 1.0)

    def _apply_wake_words(self) -> None:
        if self.listener:
            self.listener.set_wake_words(self.data["wake_words"])

    def update(self, new: dict) -> dict:
        """Merges the given settings in, applies and saves them. Raises ValueError on bad values."""
        with self._lock:
            unknown = set(new) - set(self.data)
            if unknown:
                raise ValueError(f"unknown settings: {', '.join(sorted(unknown))}")
            if "camera_enabled" in new:
                if not isinstance(new["camera_enabled"], bool):
                    raise ValueError("camera_enabled must be true or false")
                self.camera.enabled = self.data["camera_enabled"] = new["camera_enabled"]
                self._save()  # privacy first: stored even if another setting below is refused
            if "voice" in new:
                voice = {**self.data["voice"], **_check_voice(new["voice"])}
                self._apply_voice(voice)
                self.data["voice"] = voice
            if "wake_words" in new:
                self.data["wake_words"] = [str(w).strip() for w in new["wake_words"] if str(w).strip()][:10]
                self._apply_wake_words()
            self._save()
        return self.describe()

    def describe(self) -> dict:
        return {
            **self.data,
            "voices": self.voice.available_voices(),
            "listening": self.listener is not None,
            # words the speech model can't recognize; the owner should pick a similar real word
            "unknown_wake_words": self.listener.unknown_wake_words() if self.listener else [],
        }

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)


def _check_voice(v: dict) -> dict:
    out = {}
    for key, value in v.items():
        if key == "name":
            out[key] = str(value)
        elif key in LIMITS:
            lo, hi = LIMITS[key]
            if not lo <= float(value) <= hi:
                raise ValueError(f"voice {key} must be between {lo} and {hi}")
            out[key] = float(value)
        else:
            raise ValueError(f"unknown voice setting {key!r}")
    return out
