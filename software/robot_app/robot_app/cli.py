"""Command line entry points.

  python -m robot_app brain      [--config ...] [--local]   the robot's AI server (run on the Pi)
  python -m robot_app companion  --robot ... --key ...      lend this laptop's MCP servers to the robot
  python -m robot_app chat       [--config ...]             terminal chat (no browser)
  python -m robot_app tools      [--config ...]             list connected MCP servers and tools
  python -m robot_app app                                   the desktop app (window)
  python -m robot_app mcp home_assistant                    run a built-in MCP server on stdio
  python -m robot_app mcp robot --robot ... --key ...       the robot as a stdio MCP server (Claude Desktop)
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

import anthropic
import anyio

from .agent import Agent
from .config import default_config_path, load_config
from .mcp_hub import McpHub

HELP = "commands: /tools  /reset  /yolo (stop asking for approval this session)  /quit"


class TerminalUI:
    def __init__(self) -> None:
        self.auto_approve = False
        self.agent: Agent | None = None

    def text(self, text: str) -> None:
        print(f"\nrobot> {text}")

    def tool_call(self, server: str, name: str, args: dict) -> None:
        print(f"  · {server}/{name} {json.dumps(args, ensure_ascii=False)[:160]}")

    def tool_result(self, name: str, ok: bool, summary: str) -> None:
        print(f"    {'ok' if ok else 'FAILED'}: {summary}")

    def notice(self, text: str) -> None:
        print(f"  ! {text}")

    async def approve(self, server: str, name: str, args: dict) -> bool:
        if self.auto_approve:
            return True
        answer = await anyio.to_thread.run_sync(
            input, f"    allow {server}/{name}? [y]es / [n]o / [a]lways for this tool: ")
        answer = answer.strip().lower()
        if answer.startswith("a") and self.agent:
            self.agent.always_allowed.add(name)
            return True
        return answer.startswith("y")


def print_tools(hub: McpHub) -> None:
    for server, status in hub.status.items():
        print(f"[{server}] {status}")
        for t in sorted(hub.tools.values(), key=lambda t: t.name):
            if t.server == server:
                flag = " (asks first)" if t.require_approval else ""
                print(f"    {t.name}{flag}")


async def run_chat(config_path: str) -> None:
    cfg = load_config(config_path)
    ui = TerminalUI()
    print("connecting to MCP servers...")
    async with McpHub(cfg.servers) as hub:
        print_tools(hub)
        if "robot-head" in hub.status and not hub.status["robot-head"].startswith("connected"):
            print("  ! robot not reachable. Is `python -m robot_head serve` running and the URL/token right?")
        agent = Agent(cfg, hub, ui)
        ui.agent = agent
        print(f"\nmodel {cfg.model}, effort {cfg.effort}. {HELP}")
        while True:
            try:
                line = await anyio.to_thread.run_sync(input, "\nyou> ")
            except (EOFError, KeyboardInterrupt):
                break
            line = line.strip()
            if not line:
                continue
            if line in ("/quit", "/exit"):
                break
            if line == "/tools":
                print_tools(hub)
                continue
            if line == "/reset":
                agent.reset()
                print("  conversation cleared")
                continue
            if line == "/yolo":
                ui.auto_approve = True
                print("  tool calls will run without asking until you restart")
                continue
            try:
                await agent.send(line)
            except anthropic.AuthenticationError:
                print("  ! API key rejected. Set ANTHROPIC_API_KEY (or api_key in config.json).")
            except anthropic.RateLimitError:
                print("  ! Rate limited by the API. Wait a moment and try again.")
            except anthropic.APIStatusError as e:
                print(f"  ! API error {e.status_code}: {e.message}")
            except anthropic.APIConnectionError:
                print("  ! Could not reach the Claude API. Check your internet connection.")


async def run_tools(config_path: str) -> None:
    cfg = load_config(config_path)
    async with McpHub(cfg.servers) as hub:
        print_tools(hub)


USAGE = __doc__


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    cmd, rest = (argv[0], argv[1:]) if argv and not argv[0].startswith("-") else ("brain", argv)

    if cmd == "companion":
        from .companion import main as companion_main
        return companion_main(rest)
    if cmd == "mcp":
        if rest[:1] == ["home_assistant"]:
            from .builtin.home_assistant import main as ha_main
            return ha_main(rest[1:])
        if rest[:1] == ["claude_code"]:
            from .builtin.claude_code import main as cc_main
            return cc_main(rest[1:])
        if rest[:1] == ["robot"]:
            from .bridge import main as bridge_main
            return bridge_main(rest[1:])
        raise SystemExit("usage: python -m robot_app mcp [home_assistant|claude_code|robot]")
    if cmd == "app":
        from .desktop import main as desktop_main
        return desktop_main(rest)
    if cmd not in ("brain", "chat", "tools"):
        raise SystemExit(USAGE)

    p = argparse.ArgumentParser(prog=f"python -m robot_app {cmd}")
    p.add_argument("--config", default=None, help="settings file (default: ./config.json or the app folder)")
    if cmd == "brain":
        p.add_argument("--port", type=int, default=8790)
        p.add_argument("--local", action="store_true", help="only this computer can open the chat page")
        p.add_argument("--open", action="store_true", help="open the chat page in the browser")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(rest)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING,
                        format="%(levelname)s %(name)s: %(message)s")
    config_path = Path(args.config) if args.config else default_config_path()

    if cmd == "brain":
        from .web import run
        return run(config_path, port=args.port, local_only=args.local, open_browser=args.open)
    runner = run_chat if cmd == "chat" else run_tools
    try:
        anyio.run(runner, str(config_path))
    except FileNotFoundError as e:
        print(f"config file not found: {e.filename}. Copy config.example.json to config.json first.")
        sys.exit(1)
