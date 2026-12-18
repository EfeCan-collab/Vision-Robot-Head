"""Terminal chat for the robot head.

  python -m robot_app chat  [--config config.json]
  python -m robot_app tools [--config config.json]
"""

from __future__ import annotations

import argparse
import json
import logging
import sys

import anthropic
import anyio

from .agent import Agent
from .config import load_config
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


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="python -m robot_app")
    p.add_argument("command", nargs="?", default="chat", choices=["chat", "tools"])
    p.add_argument("--config", default="config.json")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING,
                        format="%(levelname)s %(name)s: %(message)s")
    runner = run_chat if args.command == "chat" else run_tools
    try:
        anyio.run(runner, args.config)
    except FileNotFoundError as e:
        print(f"config file not found: {e.filename}. Copy config.example.json to config.json first.")
        sys.exit(1)
