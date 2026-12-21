"""Universal remote: learns IR codes from any TV/AC remote and replays them.

Codes are raw timings captured by the ESP32's IR receiver, stored on the Pi in
ir_codes.json under names like "tv_power" or "ac_cool_23".
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

from .link import LinkError, ServoLink


class IrRemote:
    def __init__(self, link: ServoLink, path: str | Path = "ir_codes.json"):
        self.link = link
        self.path = Path(path)
        self._lock = threading.Lock()
        self.codes: dict[str, dict] = {}
        if self.path.exists():
            self.codes = json.loads(self.path.read_text(encoding="utf-8"))

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.codes, indent=1), encoding="utf-8")
        tmp.replace(self.path)

    @staticmethod
    def _clean(name: str) -> str:
        name = name.strip().lower().replace(" ", "_")
        if not name or not all(c.isalnum() or c in "_-" for c in name):
            raise ValueError("code name may only use letters, digits, _ and -")
        return name

    def learn(self, name: str, description: str = "", timeout_s: float = 10) -> dict:
        name = self._clean(name)
        reply = self.link.command(f"IRLEARN {int(timeout_s * 1000)}", timeout=timeout_s + 3)
        parts = reply.split()
        if len(parts) < 4 or parts[1] != "IR":
            raise LinkError(f"unexpected reply {reply[:80]!r}")
        timings = [int(t) for t in parts[3].split(",")]
        with self._lock:
            self.codes[name] = {"khz": 38, "timings": timings, "description": description}
            self._save()
        return {"name": name, "edges": len(timings)}

    def send(self, name: str, repeat: int = 1) -> str:
        name = self._clean(name)
        code = self.codes.get(name)
        if not code:
            raise ValueError(f"no IR code named {name!r}. Known: {', '.join(sorted(self.codes)) or 'none yet'}")
        line = f"IRSEND {code['khz']} " + ",".join(map(str, code["timings"]))
        for _ in range(max(1, min(repeat, 5))):
            self.link.command(line, timeout=3)
        return name

    def list(self) -> list[dict]:
        return [{"name": n, "description": c.get("description", "")} for n, c in sorted(self.codes.items())]

    def delete(self, name: str) -> bool:
        with self._lock:
            found = self.codes.pop(self._clean(name), None) is not None
            if found:
                self._save()
        return found
