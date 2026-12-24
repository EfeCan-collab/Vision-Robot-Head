"""Laptop companion: lends the MCP servers on this laptop to the robot.

  python -m robot_app companion --robot robothead.local --key <app key>

It starts the MCP servers listed in companion.json (same "mcpServers" format as
Claude Desktop, or use --claude-desktop to reuse Claude Desktop's own list),
connects to the robot's brain over Wi-Fi or Tailscale, and runs tools when the
robot asks, after you approve them here. Close it and the robot simply loses
those tools until you connect again.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import socket
import sys
from pathlib import Path

import anyio
from anthropic.lib.tools import ToolError
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from .config import ServerConfig, _expand, user_config_dir
from .mcp_hub import McpHub

log = logging.getLogger(__name__)


def clean_name(name: str) -> str:
    """The computer name as the robot shows it (the brain keeps only these characters)."""
    return "".join(c for c in str(name) if c.isalnum() or c in "-_.")[:40] or "laptop"


def claude_desktop_config() -> Path:
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA", "")) / "Claude" / "claude_desktop_config.json"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    return Path.home() / ".config" / "Claude" / "claude_desktop_config.json"


def load_servers(path: Path) -> list[ServerConfig]:
    raw = _expand(json.loads(path.read_text(encoding="utf-8")))
    servers = []
    for name, s in (raw.get("mcpServers") or {}).items():
        if s.get("disabled"):
            continue
        servers.append(ServerConfig(
            name=name, command=s.get("command"), args=list(s.get("args", [])), env=dict(s.get("env", {})),
            cwd=s.get("cwd"), url=s.get("url"), headers=dict(s.get("headers", {})),
            require_approval=bool(s.get("require_approval", True)),
        ))
    return servers


class Companion:
    def __init__(self, hub: McpHub, url: str, name: str, auto_approve: bool):
        self.hub = hub
        self.url = url
        self.name = name
        self.auto_approve = auto_approve
        self.always: set[str] = set()
        self._ask_lock = asyncio.Lock()
        self.connected = False
        self.rejected = False  # the robot refused the key (re-pair needed)
        self.accepted: list[str] = []
        self.ws = None  # open link to the robot, if any
        self._remote: dict[str, asyncio.Future] = {}

    def say(self, text: str) -> None:
        """Progress messages; the desktop app shows these in its window."""
        print(text)

    async def ask_user(self, server: str, tool: str, args: dict) -> str:
        """Returns "yes", "no" or "always". The terminal version asks on stdin."""
        async with self._ask_lock:  # one question at a time
            self.say(f"\nThe robot wants to run {server}/{tool}")
            self.say("  " + json.dumps(args, ensure_ascii=False, indent=1)[:800].replace("\n", "\n  "))
            answer = await anyio.to_thread.run_sync(input, "  allow? [y]es / [n]o / [a]lways for this tool: ")
        answer = answer.strip().lower()
        return "always" if answer.startswith("a") else "yes" if answer.startswith("y") else "no"

    async def ask_remote(self, rid: str, tool: str, args: dict) -> str | None:
        """Asks on the robot's chat pages (the phone app). None if the link drops."""
        ws = self.ws
        if ws is None:
            return None
        fut = asyncio.get_running_loop().create_future()
        self._remote[rid] = fut
        try:
            await ws.send(json.dumps({"type": "ask", "id": rid, "name": tool, "args": args}, default=str))
            return await fut
        except (ConnectionClosed, OSError):
            return None
        finally:
            self._remote.pop(rid, None)

    async def cancel_remote(self, rid: str) -> None:
        ws = self.ws
        if ws is not None:
            with contextlib.suppress(ConnectionClosed, OSError):
                await ws.send(json.dumps({"type": "ask_cancel", "id": rid}))

    async def approve(self, server: str, tool: str, args: dict) -> bool:
        if self.auto_approve or tool in self.always or not self.hub.tools[tool].require_approval:
            return True
        answer = await self.ask_user(server, tool, args)
        if answer == "always":
            self.always.add(tool)
            return True
        return answer == "yes"

    async def handle_call(self, ws, msg: dict) -> None:
        cid, tool, args = msg.get("id"), msg.get("name"), msg.get("args") or {}
        hub_tool = self.hub.tools.get(tool)
        reply = {"type": "result", "id": cid}
        if hub_tool is None:
            reply.update(is_error=True, content=f"unknown tool {tool!r} on {self.name}")
        elif not await self.approve(hub_tool.server, tool, args):
            self.say(f"  declined {tool}")
            reply.update(is_error=True, content="The user declined this tool call on their laptop.")
        else:
            try:
                reply["content"] = await hub_tool.tool.call(args)
                self.say(f"  ran {hub_tool.server}/{tool}")
            except ToolError as e:
                reply.update(is_error=True, content=e.content)
            except Exception as e:
                reply.update(is_error=True, content=f"tool failed: {e!r}")
        try:
            await ws.send(json.dumps(reply, default=str))
        except ConnectionClosed:
            pass

    async def run_forever(self) -> None:
        delay = 2
        while True:
            try:
                async with connect(self.url, max_size=32 * 1024 * 1024, open_timeout=10) as ws:
                    tools = [t.tool.to_dict() for t in self.hub.tools.values()]
                    await ws.send(json.dumps({"type": "hello", "name": self.name, "tools": tools}))
                    welcome = json.loads(await ws.recv())
                    accepted = welcome.get("accepted", [])
                    self.connected, self.accepted, self.ws = True, accepted, ws
                    self.say(f"Connected to the robot. It can now use {len(accepted)} tools from this laptop.")
                    skipped = sorted(set(t["name"] for t in tools) - set(accepted))
                    if skipped:
                        self.say(f"  (skipped, name already used on the robot: {', '.join(skipped)})")
                    delay = 2
                    tasks: set[asyncio.Task] = set()
                    try:
                        async for raw in ws:
                            msg = json.loads(raw)
                            if msg.get("type") == "call":
                                task = asyncio.create_task(self.handle_call(ws, msg))
                                tasks.add(task)
                                task.add_done_callback(tasks.discard)
                            elif msg.get("type") == "answer":
                                fut = self._remote.get(str(msg.get("id")))
                                if fut and not fut.done():
                                    fut.set_result(str(msg.get("answer", "no")))
                    finally:
                        self.ws = None
                        for fut in self._remote.values():
                            if not fut.done():
                                fut.set_result(None)
                        for task in tasks:
                            task.cancel()
                    self.connected = False
                    self.say("Robot closed the connection.")
            except InvalidStatus as e:
                self.connected = False
                code = e.response.status_code
                if code == 403:
                    self.rejected = True
                    self.say("The robot rejected the app key. Copy it again from the robot's startup message.")
                    return
                self.say(f"Robot answered HTTP {code}; retrying in {delay}s")
            except (OSError, ConnectionClosed, asyncio.TimeoutError) as e:
                self.connected = False
                self.say(f"Not connected ({e.__class__.__name__}). Is the robot on and reachable? Retrying in {delay}s")
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)


async def amain(args) -> None:
    if args.claude_desktop:
        cfg_path = claude_desktop_config()
    else:
        cfg_path = Path(args.config) if args.config else user_config_dir() / "companion.json"
        if not args.config and not cfg_path.exists() and claude_desktop_config().exists():
            print("No companion.json yet, using Claude Desktop's MCP servers.")
            cfg_path = claude_desktop_config()
    if not cfg_path.exists():
        print(f"No MCP server list at {cfg_path}.")
        print('Create it with {"mcpServers": {...}} (same format as Claude Desktop), or use --claude-desktop.')
        return
    servers = load_servers(cfg_path)
    print(f"Starting {len(servers)} MCP servers from {cfg_path} ...")
    async with McpHub(servers) as hub:
        for server, status in hub.status.items():
            print(f"  [{server}] {status}")
        if not hub.tools:
            print("No tools available, nothing to share.")
            return
        robot = args.robot if ":" in args.robot.split("]")[-1] else f"{args.robot}:8790"
        url = f"ws://{robot}/companion?k={args.key}"
        await Companion(hub, url, args.name, args.yes).run_forever()


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="python -m robot_app companion", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--robot", default=os.environ.get("ROBOT_HOST", "robothead.local"),
                   help="robot address: robothead.local, its IP, or its Tailscale name (default port 8790)")
    p.add_argument("--key", default=os.environ.get("ROBOT_APP_KEY", ""), help="the robot's app key")
    p.add_argument("--config", help="MCP server list (default: companion.json in the app's settings folder)")
    p.add_argument("--claude-desktop", action="store_true", help="use Claude Desktop's MCP server list")
    p.add_argument("--name", default=socket.gethostname(), help="how this laptop shows up on the robot")
    p.add_argument("--yes", action="store_true", help="run tools without asking (only for servers you trust)")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING)

    # First run of the downloaded app: ask once, remember the answers.
    saved_path = user_config_dir() / "companion_settings.json"
    saved = json.loads(saved_path.read_text(encoding="utf-8")) if saved_path.exists() else {}
    if not args.key:
        args.key = saved.get("key", "")
        if saved.get("robot") and args.robot == "robothead.local":
            args.robot = saved["robot"]
    if not args.key and sys.stdin and sys.stdin.isatty():
        print("First-time setup. The robot prints these when its brain starts.")
        args.robot = input(f"Robot address [{args.robot}]: ").strip() or args.robot
        args.key = input("App key: ").strip()
        if args.key:
            saved_path.parent.mkdir(parents=True, exist_ok=True)
            saved_path.write_text(json.dumps({"robot": args.robot, "key": args.key}), encoding="utf-8")
            print(f"Saved to {saved_path}")
    if not args.key:
        p.error("--key is required (the robot prints it when the brain starts; or set ROBOT_APP_KEY)")
    try:
        anyio.run(amain, args)
    except KeyboardInterrupt:
        pass
