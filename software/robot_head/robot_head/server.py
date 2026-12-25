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
from starlette.requests import Request
from starlette.responses import JSONResponse
from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from datetime import datetime

from . import health
from .alarms import AlarmClock
from .head import EXPRESSIONS, GESTURES, Head, load_calibration
from .ir import IrRemote
from .link import SerialLink, SimLink
from .media import DEFAULT_CAMERA_CMD, DEFAULT_PLAY_CMD, DEFAULT_TTS_CMD, Camera, Voice
from .settings import RobotSettings

log = logging.getLogger("robot_head")

INSTRUCTIONS = """\
You are embodied in a physical robot head (InMoov-style) with two moving eyes,
eyelids, eyebrows (inner and outer part on each side), mouth corners, an upper
lip, a jaw, a camera behind the forehead and a speaker, on a motorized neck
(nod/tilt platform plus head turn) when it is switched on (`head_status` says).

Talk like a person, not an assistant: short spoken sentences, contractions,
natural reactions ("oh!", "hmm", "ha"). Pass the matching `emotion` to `speak`
so face and voice fit what you say, and use `set_expression` (with intensity)
or `gesture` between sentences. Subtle beats exaggerated: intensity 0.3-0.6 for
everyday moods, 1.0 for big moments. Look at what you talk about; gaze x is -1
(your left) to +1 (your right), y is -1 (down) to +1 (up). Use `capture_image`
to see instead of guessing. Alarms, timers and reminders live on the robot and
are announced out loud; call `get_time` before setting one if unsure of the time.
"""


RING_INTRO = {
    "en": {"timer": "Time's up!", "reminder": "Reminder:", "alarm": "Alarm!"},
    "tr": {"timer": "Süre doldu!", "reminder": "Hatırlatma:", "alarm": "Alarm!"},
}


async def _run(fn, *args):
    """Runs blocking hardware code in a thread; errors go back to the AI as readable text."""
    try:
        return await anyio.to_thread.run_sync(fn, *args)
    except Exception as e:
        log.warning("%s failed: %r", getattr(fn, "__name__", fn), e)
        raise ToolError(str(e) or repr(e)) from e


def build_server(head: Head, camera: Camera, voice: Voice, clock: AlarmClock,
                 ir: IrRemote | None = None, settings: RobotSettings | None = None) -> MCPServer:
    mcp = MCPServer("robot-head", instructions=INSTRUCTIONS, version="0.3.0")

    if settings is not None:
        # Not an MCP tool on purpose: only the owner's app may switch the camera on.
        @mcp.custom_route("/settings", methods=["GET", "PUT"])
        async def robot_settings(request: Request) -> JSONResponse:
            if request.method == "GET":
                return JSONResponse(settings.describe())
            try:
                return JSONResponse(await anyio.to_thread.run_sync(settings.update, await request.json()))
            except (ValueError, TypeError, AttributeError) as e:
                return JSONResponse({"error": str(e)}, status_code=400)
            except Exception as e:  # e.g. the voice download failed
                log.exception("settings update failed")
                return JSONResponse({"error": f"could not apply the settings: {e!r}"}, status_code=502)

        @mcp.custom_route("/health", methods=["GET", "POST"])
        async def robot_health(request: Request) -> JSONResponse:
            """GET: the state of the parts. POST {"action": ...}: a test or a switch, then the new state."""
            try:
                if request.method == "POST":
                    await anyio.to_thread.run_sync(health.run, head, (await request.json())["action"])
                return JSONResponse(await anyio.to_thread.run_sync(
                    health.read, head, camera, voice, settings.listener))
            except (ValueError, TypeError, KeyError) as e:
                return JSONResponse({"error": str(e)}, status_code=400)
            except Exception as e:  # e.g. the servo controller doesn't answer
                log.exception("maintenance action failed")
                return JSONResponse({"error": str(e) or repr(e)}, status_code=502)

    if ir is not None:
        @mcp.tool()
        async def ir_send(name: str, repeat: int = 1) -> str:
            """Press a learned remote-control button (TV, AC, ...) by its name, e.g. "tv_power", "ac_cool_23"."""
            return "sent " + await _run(ir.send, name, repeat)

        @mcp.tool()
        async def ir_list_codes() -> str:
            """Remote-control buttons the robot has learned."""
            return json.dumps(ir.list())

        @mcp.tool()
        async def ir_learn(name: str, description: str = "") -> str:
            """Learn a remote button: tell the user to point the remote at the robot's forehead and press
            the button within 10 seconds, then call this. Name it like "tv_power" or "ac_cool_23"."""
            return json.dumps(await _run(ir.learn, name, description))

        @mcp.tool()
        async def ir_delete_code(name: str) -> str:
            """Forget a learned remote button."""
            return "deleted" if await _run(ir.delete, name) else "no such code"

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
        """Open the jaw, 0 = closed .. 1 = fully open (mechanically limited to about 18 degrees). `speak` moves the jaw by itself."""
        head.pause_idle(6)
        await _run(head.set_jaw, openness)
        return f"jaw={head.state.jaw:.2f}"

    @mcp.tool()
    async def set_eyebrows(inner: float, outer: float | None = None, side: str = "both") -> str:
        """Move the eyebrows. inner/outer: -1 lowered .. 0 neutral .. 1 raised (outer defaults to inner).
        side: "both", "left" or "right". Inner down + outer up = angry; inner up + outer down = sad/worried."""
        head.pause_idle(6)
        if side not in ("both", "left", "right"):
            raise ToolError("side must be both, left or right")
        await _run(head.set_brows, inner, outer, side)
        return f"eyebrows side={side} inner={inner:.2f} outer={outer if outer is not None else inner:.2f}"

    @mcp.tool()
    async def set_mouth(smile: float, upper_lip: float = 0.0) -> str:
        """Mouth corners and upper lip. smile: -1 corners down .. 0 neutral .. 1 big smile.
        upper_lip: -1 down .. 1 raised (a sneer or a toothy grin). `speak` moves the jaw by itself."""
        head.pause_idle(6)
        await _run(head.set_mouth, smile, upper_lip)
        return f"mouth smile={head.state.smile:.2f} upper_lip={head.state.lip:.2f}"

    @mcp.tool()
    async def move_neck(pitch: float = 0.0, roll: float = 0.0, yaw: float = 0.0, lift: float = 0.0) -> str:
        """Move the head on its neck. pitch: degrees, + = look down, - = look up (about +-12).
        roll: degrees, + = tilt toward your right shoulder (about +-12). yaw: degrees, + = turn to your
        right (up to 75). lift: mm, + = up (about +-5). 0,0,0,0 is straight. Expressions move the neck a
        little by themselves; combine with `look` for a natural glance."""
        head.pause_idle(6)
        p = await _run(head.move_neck, pitch, roll, yaw, lift)
        return f"neck pitch={p.pitch:.1f} roll={p.roll:.1f} yaw={p.yaw:.1f} lift={p.lift:.1f}"

    @mcp.tool(description=f"Show a facial expression. name is one of: {', '.join(EXPRESSIONS)}. "
                          "intensity 0..1 blends from neutral (0.3 subtle, 1 full).")
    async def set_expression(name: str, intensity: float = 0.7) -> str:
        await _run(head.expression, name, intensity)
        return f"expression={name} intensity={intensity:.2f}"

    @mcp.tool(description=f"Play a short face animation. One of: {', '.join(GESTURES)}.")
    async def gesture(name: str) -> str:
        await _run(head.gesture, name)
        return f"did {name}"

    @mcp.tool(description="Say text out loud through the robot's speakers; the jaw moves with the voice. "
                          "One or two short sentences per call. emotion sets the face and the tone of voice, "
                          f"one of: {', '.join(EXPRESSIONS)}.")
    async def speak(text: str, emotion: str = "neutral") -> str:
        if emotion in EXPRESSIONS and emotion != "neutral":
            await _run(head.expression, emotion, 0.6)
        seconds = await _run(voice.speak, text, emotion)
        return f"spoke for {seconds:.1f}s"

    @mcp.tool()
    async def get_time() -> str:
        """The robot's local date and time."""
        return datetime.now().strftime("%A %Y-%m-%d %H:%M:%S")

    @mcp.tool()
    async def set_alarm(time: str, label: str = "Alarm", repeat_days: list[str] | None = None) -> str:
        """Set an alarm the robot announces out loud. time: "HH:MM" (next occurrence) or "YYYY-MM-DD HH:MM".
        repeat_days: optional, e.g. ["mon","tue","wed","thu","fri"] for weekdays (time must be HH:MM)."""
        a = await _run(clock.add_alarm, time, label, repeat_days)
        return json.dumps(a.describe())

    @mcp.tool()
    async def set_timer(seconds: float, label: str = "Timer") -> str:
        """Start a countdown timer; the robot announces the label when it ends."""
        a = await _run(clock.add_timer, seconds, label)
        return json.dumps(a.describe())

    @mcp.tool()
    async def set_reminder(time: str, text: str) -> str:
        """Remind the user out loud at a time: "HH:MM" or "YYYY-MM-DD HH:MM". text is what the robot will say."""
        a = await _run(clock.add_reminder, time, text)
        return json.dumps(a.describe())

    @mcp.tool()
    async def list_alarms() -> str:
        """All pending alarms, timers and reminders with their ids."""
        return json.dumps({"now": datetime.now().strftime("%a %Y-%m-%d %H:%M:%S"), "items": clock.list()})

    @mcp.tool()
    async def cancel_alarm(alarm_id: str) -> str:
        """Cancel an alarm, timer or reminder by id (see list_alarms)."""
        if not await _run(clock.cancel, alarm_id):
            raise ToolError(f"no alarm with id {alarm_id!r}")
        return "cancelled"

    @mcp.tool()
    async def capture_image() -> Image:
        """Take a photo with the camera in the robot's forehead (what the robot sees right now).
        Fails while the owner has the camera switched off."""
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
    p.add_argument("--voice", default=os.environ.get("ROBOT_VOICE", "en-us"),
                   help="espeak-ng voice/language, e.g. en-us or tr (Turkish)")
    p.add_argument("--alarms-file", default="alarms.json")
    p.add_argument("--settings-file", default="robot_settings.json", help="camera switch, voice and wake words")
    p.add_argument("--ir", action="store_true", help="enable the IR universal remote (needs the IR LED/receiver)")
    p.add_argument("--piper-model", default=os.environ.get("ROBOT_PIPER_MODEL"),
                   help="path to a Piper .onnx voice for a natural voice (pip install piper-tts)")
    v = p.add_argument_group("voice conversation (microphone)")
    v.add_argument("--listen", action="store_true", help="listen on the microphone and send speech to the brain")
    v.add_argument("--vosk-model", default=os.environ.get("ROBOT_VOSK_MODEL", "vosk-model"),
                   help="folder of the Vosk speech model")
    v.add_argument("--wake-word", default=os.environ.get("ROBOT_WAKE_WORD", "robot"),
                   help="comma-separated words that start a conversation")
    v.add_argument("--brain-url", default="http://127.0.0.1:8790")
    v.add_argument("--brain-key-file", default=str(Path.home() / ".config" / "robothead" / "app_key.txt"))
    v.add_argument("--mic-cmd", default="arecord -q -D default -f S16_LE -r 16000 -c 1 -t raw")
    p.add_argument("--no-idle", action="store_true", help="do not start idle blinking on boot")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    link = SimLink() if args.sim else SerialLink(args.serial, args.baud)
    log.info("servo controller: %s", link.ping())
    head = Head(link, load_calibration(args.calibration))
    head.home()
    try:
        log.info("neck: %s", "on" if head.neck.enable() else "off (neck.enabled is false in the calibration)")
    except Exception:
        log.exception("could not turn the neck on; running with the face only")
    if not args.no_idle:
        head.start_idle()
    camera = Camera(args.camera_cmd, simulate=args.sim)
    voice = Voice(head, args.tts_cmd, args.play_cmd, simulate=args.sim, voice=args.voice,
                  piper_model=args.piper_model)

    def ring(alarm) -> None:
        log.info("ringing %s: %s", alarm.kind, alarm.label)
        head.expression("surprised", 0.8)
        head.gesture("double_blink")
        intro = RING_INTRO["tr" if args.voice.startswith("tr") else "en"][alarm.kind]
        for _ in range(1 if alarm.kind == "reminder" else 2):
            voice.speak(f"{intro} {alarm.label}", "excited")
        head.expression("neutral")

    clock = AlarmClock(args.alarms_file, ring)
    clock.start()

    listener = None
    if args.listen:
        from .listen import Listener

        key_file = Path(args.brain_key_file)
        if not key_file.exists():
            raise SystemExit(f"--listen needs the brain's app key at {key_file}; start the brain once first")
        listener = Listener(voice, head, args.vosk_model, args.brain_url, key_file.read_text().strip(),
                            args.wake_word.split(","), args.mic_cmd)

    ir = IrRemote(link) if args.ir else None
    settings = RobotSettings(args.settings_file, camera, voice, listener)
    if listener:
        listener.start()
    app = build_server(head, camera, voice, clock, ir, settings).streamable_http_app(host=args.host)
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
        if listener:
            listener.stop()
        clock.stop()
        head.stop_idle()
        try:
            link.relax()
        except Exception:
            pass
        link.close()
