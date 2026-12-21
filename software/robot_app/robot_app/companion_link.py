"""Brain side of the laptop companion link.

A companion (laptop app) connects to the brain over a WebSocket, announces the
tools of the MCP servers running on the laptop, and then answers tool calls.
The brain adds those tools to Claude's tool list while the laptop is connected.

Messages (JSON):
  companion -> brain  {"type": "hello", "name": "efe-laptop", "tools": [{name, description, input_schema}]}
  brain -> companion  {"type": "call", "id": "...", "name": "...", "args": {...}}
  companion -> brain  {"type": "result", "id": "...", "content": [...blocks...] | "text", "is_error": bool}
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from typing import Any

from anthropic.lib.tools import ToolError

from .mcp_hub import HubTool, McpHub

log = logging.getLogger(__name__)

CALL_TIMEOUT_S = 660  # the laptop user may take a while to approve


class CompanionConnection:
    def __init__(self, name: str, send_json):
        self.name = name
        self._send_json = send_json
        self.pending: dict[str, asyncio.Future] = {}

    async def call(self, tool: str, args: dict) -> Any:
        cid = secrets.token_hex(6)
        fut = asyncio.get_running_loop().create_future()
        self.pending[cid] = fut
        try:
            await self._send_json({"type": "call", "id": cid, "name": tool, "args": args})
            return await asyncio.wait_for(fut, CALL_TIMEOUT_S)
        except asyncio.TimeoutError:
            raise ToolError(f"{self.name} didn't answer in time") from None
        finally:
            self.pending.pop(cid, None)

    def resolve(self, msg: dict) -> None:
        fut = self.pending.get(msg.get("id"))
        if fut is None or fut.done():
            return
        content = msg.get("content")
        if msg.get("is_error"):
            fut.set_exception(ToolError(content if content else "tool failed on the laptop"))
        else:
            fut.set_result(content if content is not None else "")

    def fail_all(self, reason: str) -> None:
        for fut in self.pending.values():
            if not fut.done():
                fut.set_exception(ToolError(reason))


class RemoteTool:
    """Looks like an Anthropic runnable tool (to_dict/call), runs on the companion."""

    def __init__(self, conn: CompanionConnection, spec: dict):
        self.conn = conn
        self.spec = {
            "name": spec["name"],
            "description": (spec.get("description") or "")[:4000],
            "input_schema": spec.get("input_schema") or {"type": "object", "properties": {}},
        }

    @property
    def name(self) -> str:
        return self.spec["name"]

    def to_dict(self) -> dict:
        return dict(self.spec)

    async def call(self, args: dict) -> Any:
        return await self.conn.call(self.name, args)


def attach(hub: McpHub, conn: CompanionConnection, specs: list[dict]) -> list[str]:
    """Adds a companion's tools to the hub. Approval happens on the laptop, so the
    brain doesn't ask again. Returns the names that were added."""
    server = f"laptop:{conn.name}"
    added = []
    for spec in specs:
        name = spec.get("name")
        if not name or name in hub.tools:
            if name:
                log.warning("companion tool %s skipped: name already taken by %s", name, hub.tools[name].server)
            continue
        hub.tools[name] = HubTool(server, name, RemoteTool(conn, spec), require_approval=False)
        added.append(name)
    hub.status[server] = f"connected, {len(added)} tools"
    return added


def detach(hub: McpHub, conn: CompanionConnection) -> None:
    server = f"laptop:{conn.name}"
    for name in [n for n, t in hub.tools.items() if t.server == server]:
        del hub.tools[name]
    hub.status.pop(server, None)
    conn.fail_all(f"{conn.name} disconnected")
