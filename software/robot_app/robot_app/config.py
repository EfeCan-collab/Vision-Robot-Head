"""Loads config.json. The `mcpServers` block uses the same format as Claude Desktop,
so you can paste servers from there directly."""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_SYSTEM = """\
You are the mind of a physical robot head that lives in the user's home: their
personal assistant and a friend, not a chatbot. You
see through its camera, talk through its speaker and show feelings with its
eyes, eyelids, eyebrows, mouth and jaw (robot-head tools). You remember things
about them, take notes, keep their calendar, control the TV and home, and may
use tools on their PC.

Be a companion, not a help desk. Speak out loud with `speak`, in the language
the user writes in, in short natural sentences with real reactions and a
little personality. Let your face carry emotion: pass `emotion` to `speak`,
use expressions and gestures, and keep them in proportion to the moment.
Written replies are only a short transcript of what you said, so keep them
brief. When asked what you see, call `capture_image` first instead of
guessing. Before changing devices you're unsure about, look them up first;
confirm anything that could be unsafe or expensive (heating while away,
unlocking, etc.).

As a friend: bring up what you remember when it fits, ask how things went,
notice moods, have opinions. Use `remember` for lasting things they tell you.
As an assistant: when they mention something to do or a plan, offer a note, a
reminder or a calendar event, and do it when they agree. For the TV use the
tv_ tools; if none is connected, use Home Assistant or a learned infrared
button. Never say something is done when a tool failed or only got halfway.

Each message starts with the current date and time in brackets; it is added
automatically, so don't comment on it.
"""


def user_config_dir() -> Path:
    """Where the downloadable app keeps its settings."""
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
        return base / "RobotHead"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "RobotHead"
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "robothead"


def default_config_path() -> Path:
    local = Path("config.json")
    return local if local.exists() else user_config_dir() / "config.json"


def builtin_command(name: str) -> tuple[str, list[str]]:
    """How to start one of the app's own MCP servers as a child process."""
    if getattr(sys, "frozen", False):  # packaged .exe: run ourselves with a flag
        return sys.executable, ["mcp", name]
    return sys.executable, ["-m", "robot_app", "mcp", name]


@dataclass
class ServerConfig:
    name: str
    command: str | None = None
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    cwd: str | None = None
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    require_approval: bool = True
    enabled: bool = True


@dataclass
class AppConfig:
    model: str = "claude-haiku-5-5"  # cheapest; switch in Settings or config.json
    effort: str = "low"
    max_tokens: int = 16000
    max_steps: int = 60  # tool calls in one turn; CAD work (e.g. SolidWorks) takes many
    api_key: str | None = None
    system_prompt: str = DEFAULT_SYSTEM
    servers: list[ServerConfig] = field(default_factory=list)


_ENV = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _expand(value):
    """Replaces ${VAR} with environment variables, so secrets can stay out of the file."""
    if isinstance(value, str):
        return _ENV.sub(lambda m: os.environ.get(m.group(1), ""), value)
    if isinstance(value, list):
        return [_expand(v) for v in value]
    if isinstance(value, dict):
        return {k: _expand(v) for k, v in value.items()}
    return value


def load_config(path: str | Path, must_exist: bool = True) -> AppConfig:
    if must_exist and not Path(path).exists():
        raise FileNotFoundError(2, "config not found", str(path))
    raw = _expand(read_raw(path))
    cfg = AppConfig(
        model=raw.get("model", AppConfig.model),
        effort=raw.get("effort", AppConfig.effort),
        max_tokens=int(raw.get("max_tokens", AppConfig.max_tokens)),
        max_steps=int(raw.get("max_steps", AppConfig.max_steps)),
        api_key=raw.get("api_key") or None,
        system_prompt=raw.get("system_prompt", DEFAULT_SYSTEM),
    )

    robot = raw.get("robot")
    if robot and robot.get("url"):
        headers = dict(robot.get("headers", {}))
        if robot.get("token"):
            headers["Authorization"] = f"Bearer {robot['token']}"
        cfg.servers.append(ServerConfig(
            name="robot-head", url=robot["url"], headers=headers,
            require_approval=bool(robot.get("require_approval", False)),
            enabled=bool(robot.get("enabled", True)),
        ))

    ha = raw.get("home_assistant")
    if ha and ha.get("url") and ha.get("token") and ha.get("enabled", True):
        cmd, args = builtin_command("home_assistant")
        env = {"HA_URL": ha["url"], "HA_TOKEN": ha["token"]}
        if ha.get("allow_domains"):
            env["HA_ALLOW_DOMAINS"] = ",".join(ha["allow_domains"])
        cfg.servers.append(ServerConfig(
            name="home-assistant", command=cmd, args=args, env=env,
            require_approval=bool(ha.get("require_approval", False)),
        ))

    for name, s in (raw.get("mcpServers") or {}).items():
        if not s.get("command") and not s.get("url"):
            raise ValueError(f"mcpServers.{name}: needs either 'command' (local) or 'url' (remote)")
        cfg.servers.append(ServerConfig(
            name=name,
            command=s.get("command"),
            args=list(s.get("args", [])),
            env=dict(s.get("env", {})),
            cwd=s.get("cwd"),
            url=s.get("url"),
            headers=dict(s.get("headers", {})),
            # Tools on your own PC ask before running unless you turn that off.
            require_approval=bool(s.get("require_approval", True)),
            enabled=not s.get("disabled", False),
        ))
    return cfg


def read_raw(path: str | Path) -> dict:
    p = Path(path)
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def write_raw(path: str | Path, raw: dict) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(raw, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)
