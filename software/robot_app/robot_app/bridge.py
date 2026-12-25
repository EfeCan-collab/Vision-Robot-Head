"""stdio <-> robot bridge, so Claude Desktop (or any MCP client that runs local
commands) can use the robot's tools:

  RobotHead.exe mcp robot --robot robothead.local:8790 --key <app key>
  python -m robot_app mcp robot --robot ... --key ...

The desktop app's "Connect to Claude Desktop" button writes this into
Claude Desktop's config for you.
"""

from __future__ import annotations

import argparse
import logging
import sys

import anyio
import httpx2
import mcp_types as types
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

log = logging.getLogger(__name__)


async def serve(robot: str, key: str) -> None:
    host = robot if ":" in robot.split("]")[-1] else f"{robot}:8790"
    url = f"http://{host}/robot-mcp"
    async with httpx2.AsyncClient(headers={"X-App-Key": key}, timeout=httpx2.Timeout(30.0, read=300.0)) as http:
        async with streamable_http_client(url, http_client=http) as (read, write):
            async with ClientSession(read, write) as upstream:
                init = await upstream.initialize()

                async def list_tools(ctx, params):
                    return await upstream.list_tools()

                async def call_tool(ctx, params: types.CallToolRequestParams):
                    return await upstream.call_tool(params.name, params.arguments or {})

                server = Server(
                    "robot-head",
                    instructions=getattr(init, "instructions", None),
                    on_list_tools=list_tools,
                    on_call_tool=call_tool,
                )
                async with stdio_server() as (s_read, s_write):
                    await server.run(s_read, s_write, server.create_initialization_options())


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="robot_app mcp robot")
    p.add_argument("--robot", required=True, help="robot address, e.g. robothead.local:8790")
    p.add_argument("--key", required=True, help="the robot's app key")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    anyio.run(serve, args.robot, args.key)
