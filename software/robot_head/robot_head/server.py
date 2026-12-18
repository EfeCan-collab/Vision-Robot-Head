"""MCP server that exposes the robot head as tools.

Runs on the Raspberry Pi Zero 2 W. The PC app (robot_app) connects to it over
the network like to any other MCP server, so the robot is "just another MCP".
Any other MCP client (Claude Desktop, Claude Code, ...) can drive it too.
"""

from __future__ import annotations

import argparse
import hmac
import json
import logging
import os
import secrets
from pathlib import Path

import anyio
import uvicorn
from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .head import EXPRESSIONS, Head, load_calibration
from .link import SerialLink, SimLink
from .media import DEFAULT_CAMERA_CMD, DEFAULT_PLAY_CMD, DEFAULT_TTS_CMD, Camera, Voice

log = logging.getLogger("robot_head")

INSTRUCTIONS = """\
You are embodied in a physical robot head (InMoov-style) with two moving eyes,
eyelids, a jaw, a camera behind the forehead and a speaker. Use `speak` to talk
out loud, `capture_image` to see, and the eye/eyelid/expression tools to show
attention and emotion. Gaze x is -1 (your left) to +1 (your right), y is -1
(down) to +1 (up). Keep movements natural: look at what you talk about, blink
now and then, and return to a neutral expression when done.
"""


async def _run(fn, *args):
    """Runs blocking hardware code in a thread; errors go back to the AI as readable text."""
    try:
        return await anyio.to_thread.run_sync(fn, *args)
    except Exception as e:
        log.warning("%s failed: %r", getattr(fn, "__name__", fn), e)
        raise ToolError(str(e) or repr(e)) from e


def build_server(head: Head, camera: Camera, voice: Voice) -> MCPServer:
    mcp = MCPServer("robot-head", instructions=INSTRUCTIONS, version="0.1.0")

    @mcp.tool()
    async def look(x: float, y: float) -> str:
        """Point both eyes. x: -1 (robot's left) .. 1 (robot's right). y: -1 (down) .. 1 (up). 0,0 is straight ahead."""
        head.pause_idle(6)
        await _run(head.look, x, y)
        return f"looking at x={head.state.gaze[0]:.2f} y={head.state.gaze[1]:.2f}"

    @mcp.tool()
    async def set_eyelids(upper: float, lower: float = 1.0) -> str:
        """Set eyelid openness, 0 = closed, 1 = fully open. Squint with ~0.4, sleepy upper lid ~0.3."""
        head.pause_idle(6)
        await _run(head.set_lids, upper, lower)
        return f"eyelids upper={head.state.lids[0]:.2f} lower={head.state.lids[1]:.2f}"

    @mcp.tool()
    async def blink(times: int = 1) -> str:
        """Blink 1-5 times."""
        await _run(head.blink, times)
        return "blinked"

    @mcp.tool()
    async def set_jaw(openness: float) -> str:
        """Open the jaw, 0 = closed .. 1 = fully open (mechanically limited to 15 degrees). `speak` moves the jaw by itself."""
        head.pause_idle(6)
        await _run(head.set_jaw, openness)
        return f"jaw={head.state.jaw:.2f}"

    @mcp.tool(description=f"Show a facial expression. One of: {', '.join(EXPRESSIONS)}.")
    async def set_expression(name: str) -> str:
        await _run(head.expression, name)
        return f"expression={name}"

    @mcp.tool()
    async def speak(text: str) -> str:
        """Say text out loud through the robot's speakers, moving the jaw. Keep it to one or two sentences per call."""
        seconds = await _run(voice.speak, text)
        return f"spoke for {seconds:.1f}s"

    @mcp.tool()
    async def capture_image() -> Image:
        """Take a photo with the camera in the robot's forehead (what the robot sees right now)."""
        data, fmt = await _run(camera.capture)
        return Image(data=data, format=fmt)

    @mcp.tool()
    async def set_idle_motion(enabled: bool) -> str:
        """Turn automatic blinking and small eye movements on or off."""
        await _run(head.start_idle if enabled else head.stop_idle)
        return f"idle motion {'on' if enabled else 'off'}"

    @mcp.tool()
    async def head_status() -> str:
        """Current gaze, eyelids, jaw, expression and servo controller status."""
        return json.dumps(await _run(head.status))

    @mcp.tool()
    async def go_home() -> str:
        """Move every servo to its rest position (eyes centered, lids open, jaw closed)."""
        await _run(head.home)
        return "home"

    return mcp


class BearerAuth:
    """Tiny ASGI middleware: every request must carry `Authorization: Bearer <token>`."""

    def __init__(self, app, token: str):
        self.app = app
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            got = dict(scope.get("headers") or []).get(b"authorization", b"")
            if not hmac.compare_digest(got, self.expected):
                await send({"type": "http.response.start", "status": 401,
                            "headers": [(b"content-type", b"text/plain")]})
                await send({"type": "http.response.body", "body": b"unauthorized"})
                return
        await self.app(scope, receive, send)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="python -m robot_head serve", description="Robot head MCP server")
    p.add_argument("--sim", action="store_true", help="no hardware: simulate servos, camera and speech")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--serial", default="/dev/serial0", help="UART to the ESP32 (Pi pins 8/10)")
    p.add_argument("--baud", type=int, default=115200)
    p.add_argument("--calibration", default="calibration.json")
    p.add_argument("--token", default=os.environ.get("ROBOT_TOKEN"),
                   help="shared secret the PC app must send (default: $ROBOT_TOKEN, or generated)")
    p.add_argument("--no-auth", action="store_true", help="disable the token check (trusted networks only)")
    p.add_argument("--camera-cmd", default=DEFAULT_CAMERA_CMD)
    p.add_argument("--tts-cmd", default=DEFAULT_TTS_CMD)
    p.add_argument("--play-cmd", default=DEFAULT_PLAY_CMD)
    p.add_argument("--no-idle", action="store_true", help="do not start idle blinking on boot")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    link = SimLink() if args.sim else SerialLink(args.serial, args.baud)
    log.info("servo controller: %s", link.ping())
    head = Head(link, load_calibration(args.calibration))
    head.home()
    if not args.no_idle:
        head.start_idle()
    camera = Camera(args.camera_cmd, simulate=args.sim)
    voice = Voice(head, args.tts_cmd, args.play_cmd, simulate=args.sim)

    app = build_server(head, camera, voice).streamable_http_app(host=args.host)
    if not args.no_auth:
        token = args.token
        if not token:
            token_file = Path("robot_token.txt")
            if token_file.exists():
                token = token_file.read_text().strip()
            else:
                token = secrets.token_urlsafe(24)
                token_file.write_text(token)
            log.info("robot token (put this in the PC app's config.json): %s", token)
        app = BearerAuth(app, token)

    log.info("robot head MCP server on http://%s:%d/mcp", args.host, args.port)
    try:
        uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    finally:
        head.stop_idle()
        try:
            link.relax()
        except Exception:
            pass
        link.close()
