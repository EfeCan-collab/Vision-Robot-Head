"""Connects to every configured MCP server (local stdio programs on this PC and
remote HTTP servers such as the robot) and merges their tools."""

from __future__ import annotations

import logging
from contextlib import AsyncExitStack
from dataclasses import dataclass

import httpx2
from anthropic.lib.tools.mcp import async_mcp_tool
from mcp import ClientSession, StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client

from .config import ServerConfig

log = logging.getLogger(__name__)


@dataclass
class HubTool:
    server: str
    name: str
    tool: object  # anthropic BetaAsyncFunctionTool
    require_approval: bool


class McpHub:
    def __init__(self, servers: list[ServerConfig]):
        self.servers = [s for s in servers if s.enabled]
        self.tools: dict[str, HubTool] = {}
        self.status: dict[str, str] = {}
        self.instructions: dict[str, str] = {}
        self._stack = AsyncExitStack()

    async def __aenter__(self) -> "McpHub":
        await self._stack.__aenter__()
        for s in self.servers:
            try:
                # Its own stack, so a server that can't be reached is cleaned up right here. Left open, its
                # cancelled transport would take the whole brain down with it (e.g. robot still booting).
                async with AsyncExitStack() as stack:
                    await self._connect(s, stack)
                    await self._stack.enter_async_context(stack.pop_all())
            except Exception as e:  # one broken server must not stop the app
                self._failed(s.name, e)
            else:
                if s.name not in self.status:  # the transport swallowed its own error while closing
                    self._failed(s.name, ConnectionError("could not connect"))
        return self

    def _failed(self, name: str, error: Exception) -> None:
        self.status[name] = f"failed: {error!r}"
        log.warning("MCP server %s failed to start: %r", name, error)

    async def __aexit__(self, *exc) -> None:
        await self._stack.__aexit__(*exc)

    async def _connect(self, s: ServerConfig, stack: AsyncExitStack) -> None:
        if s.url:
            http = await stack.enter_async_context(
                httpx2.AsyncClient(headers=s.headers or None, timeout=httpx2.Timeout(30.0, read=300.0)))
            read, write = await stack.enter_async_context(streamable_http_client(s.url, http_client=http))
        else:
            params = StdioServerParameters(command=s.command, args=s.args, env=s.env or None, cwd=s.cwd)
            read, write = await stack.enter_async_context(stdio_client(params))
        session = await stack.enter_async_context(ClientSession(read, write))
        init = await session.initialize()
        if getattr(init, "instructions", None):
            self.instructions[s.name] = init.instructions

        listed = await session.list_tools()
        added = 0
        for t in listed.tools:
            if t.name in self.tools:
                log.warning("tool %s from %s skipped: %s already has a tool with that name",
                            t.name, s.name, self.tools[t.name].server)
                continue
            self.tools[t.name] = HubTool(s.name, t.name, async_mcp_tool(t, session), s.require_approval)
            added += 1
        self.status[s.name] = f"connected, {added} tools"

    def tool_params(self) -> list:
        # sorted so the tool list is identical every request (keeps the prompt cache warm)
        return [self.tools[name].tool.to_dict() for name in sorted(self.tools)]

    def server_notes(self) -> str:
        parts = [f"## Notes from MCP server '{name}'\n{text.strip()}" for name, text in sorted(self.instructions.items())]
        return "\n\n".join(parts)
