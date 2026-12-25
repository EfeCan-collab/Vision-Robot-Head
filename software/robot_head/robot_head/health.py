"""What the maintenance page shows: the state of every part that can be checked.

Only real readings are reported. The servos send nothing back, so a single broken
servo can't be detected here; `run("test_face")` moves them so the owner can look.
Head temperature and servo current have no sensor in the current firmware and stay None.

Served as a plain HTTP route, not as MCP tools: maintenance is for the owner's app.
"""

from __future__ import annotations

import shutil
import time
from pathlib import Path

from .head import Head
from .neck import NeckPose

CPU_TEMP = Path("/sys/class/thermal/thermal_zone0/temp")
UPTIME = Path("/proc/uptime")
ACTIONS = ("test_face", "test_jaw", "test_neck", "fan_on", "fan_off", "relax", "wake")


def _number(path: Path) -> float | None:
    try:
        return float(path.read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def _flag(reply: str, key: str) -> bool | None:
    """Reads "key=1" from a reply; None if this firmware doesn't report it."""
    for word in reply.split():
        name, _, value = word.partition("=")
        if name == key and value:
            return value != "0"
    return None


def _switch(head: Head, command: str) -> bool | None:
    """State of the relay or the fan; None if the firmware doesn't know the command."""
    try:
        return head.link.command(command).split()[-1] == "1"
    except Exception:
        return None


def read(head: Head, camera, voice, listener=None) -> dict:
    controller, ping = {"ok": True, "error": ""}, ""
    try:
        ping = head.link.ping()
    except Exception as e:
        controller = {"ok": False, "error": str(e) or repr(e)}
    alive = controller["ok"]
    temp, uptime = _number(CPU_TEMP), _number(UPTIME)
    return {
        "simulated": "=sim" in ping,
        "pi": {
            "cpu_temp_c": None if temp is None else round(temp / 1000, 1),
            "uptime_s": None if uptime is None else int(uptime),
            "disk_free_gb": round(shutil.disk_usage("/").free / 1e9, 1),
        },
        "controller": controller,
        "face_board": _flag(ping, "pca1") if alive else None,
        "body_board": _flag(ping, "pca2") if alive else None,
        "servo_power": _switch(head, "RELAY") if alive else None,
        "fan": _switch(head, "FAN") if alive else None,
        "neck": {"on": head.neck.enabled, "calibrated": bool(head.neck.cal.get("enabled"))},
        "expression": head.state.expression,
        "camera_enabled": camera.enabled,
        "listening": listener is not None,
        "head_temp_c": None,
        "servo_current_a": None,
    }


def run(head: Head, action: str) -> None:
    if action == "test_face":
        head.pause_idle(8)
        for x, y in ((-1, 0), (1, 0), (0, 1), (0, -1), (0, 0)):
            head.look(x, y)
            time.sleep(0.4)
        head.blink(2)
        for name in ("happy", "sad", "neutral"):
            head.expression(name)
            time.sleep(0.8)
    elif action == "test_jaw":
        head.pause_idle(4)
        for openness in (1.0, 0.0, 1.0, 0.0):
            head.set_jaw(openness, ms=300)
            time.sleep(0.5)
    elif action == "test_neck":
        if not head.neck.enabled:
            raise ValueError("the neck is off until it is calibrated")
        head.pause_idle(8)
        for pose in (NeckPose(yaw=-20), NeckPose(yaw=20), NeckPose(pitch=8), NeckPose(roll=8), NeckPose()):
            head.move_neck(*pose.as_tuple(), ms=900)
    elif action in ("fan_on", "fan_off"):
        head.link.command(f"FAN {int(action == 'fan_on')}")
    elif action == "relax":
        head.relax()
    elif action == "wake":
        head.home()
        head.start_idle()
    else:
        raise ValueError(f"unknown action {action!r}; use one of {', '.join(ACTIONS)}")
