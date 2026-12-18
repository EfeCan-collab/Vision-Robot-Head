"""Loads config.json. The `mcpServers` block uses the same format as Claude Desktop,
so you can paste servers from there directly."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_SYSTEM = """\
You are the mind of a physical robot head on the user's desk. You can see
through its camera, speak through its speaker and move its eyes, eyelids and
jaw using the robot-head tools. You can also use the other tools connected on
the user's PC.

Talk to the user out loud with the `speak` tool (short sentences, one or two
per call) and keep your written replies brief. Look at the user or at what you
talk about, and use expressions that fit the moment. When asked what you see,
call `capture_image` first instead of guessing.
"""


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
    model: str = "claude-opus-5-5"
    effort: str = "medium"
    max_tokens: int = 16000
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


def load_config(path: str | Path) -> AppConfig:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    raw = _expand(raw)
    cfg = AppConfig(
        model=raw.get("model", AppConfig.model),
        effort=raw.get("effort", AppConfig.effort),
        max_tokens=int(raw.get("max_tokens", AppConfig.max_tokens)),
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
