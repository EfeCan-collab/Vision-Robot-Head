"""The robot's brain server: Claude conversation loop, MCP connections, a chat
page for any phone/laptop browser, the endpoint laptop companions connect to,
and the endpoint the robot's microphone sends what it heard to.

Run on the Pi:      python -m robot_app brain
Run on a PC:        python -m robot_app brain --local   (only this PC can open it)

Every request needs the app key (in the URL as ?k=..., or the X-App-Key header).
It's created on first start and saved next to the settings file.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
import socket
import time
import webbrowser
from datetime import datetime
from importlib import resources
from pathlib import Path

import anthropic
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from .accounts import Accounts
from .agent import MODELS, Agent
from .assets import asset
from .assistant import Assistant, RobotUnreachable
from .assistant_api import assistant_routes
from .brain_extras import Announcer, Pairing, proxy_robot_mcp
from .companion_link import CompanionConnection, attach, detach
from .config import load_config, read_raw, write_raw
from .relay import RelayClient, phone_link, relay_identity
from .mcp_hub import McpHub
from .store import FMT, Store
from .tv import TvManager

log = logging.getLogger(__name__)

REMINDER_CHECK_S = 10
LOOK_AROUND_HOURS = range(9, 22)  # never comments on what it sees at night
SECRET_FIELDS = [("api_key",), ("robot", "token"), ("home_assistant", "token")]
MASK = "••••••••"


def _get(d: dict, path: tuple):
    for k in path:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


def _set(d: dict, path: tuple, value) -> None:
    for k in path[:-1]:
        d = d.setdefault(k, {})
    d[path[-1]] = value


MAX_IMAGES_IN_HISTORY = 6


class WebUI:
    """AgentUI that forwards events to every open browser tab."""

    def __init__(self) -> None:
        self.sockets: set[WebSocket] = set()
        self.pending: dict[str, asyncio.Future] = {}
        self.open_cards: dict[str, dict] = {}
        self._live: str | None = None  # id of the reply being streamed
        self._send_lock = asyncio.Lock()  # approval cards still waiting, re-sent to pages that reconnect
        self.agent: Agent | None = None
        self.history: list[dict] = []  # replayed to tabs that connect later

    async def _send(self, event: dict, keep: bool = True) -> None:
        if keep and event["type"] in ("user", "text", "tool_call", "tool_result", "notice", "image"):
            history = self.history + [event]
            images = [e for e in history if e["type"] == "image"]
            if len(images) > MAX_IMAGES_IN_HISTORY:  # pictures are big; keep only the latest few
                drop = {id(e) for e in images[:-MAX_IMAGES_IN_HISTORY]}
                history = [e for e in history if id(e) not in drop]
            self.history = history[-300:]
        async with self._send_lock:  # FIFO, so streamed pieces arrive in order
            for ws in list(self.sockets):
                try:
                    await ws.send_json(event)
                except Exception:
                    self.sockets.discard(ws)

    def _fire(self, event: dict) -> None:
        asyncio.get_running_loop().create_task(self._send(event))

    # AgentUI protocol
    def tool_image(self, name: str, media_type: str, data: str) -> None:
        if media_type.startswith("image/") and len(data) < 4_000_000:
            self._fire({"type": "image", "name": name, "src": f"data:{media_type};base64,{data}"})

    def text_delta(self, delta: str) -> None:
        """Part of a reply while Claude is still writing (not kept in history)."""
        if self._live is None:
            self._live = secrets.token_hex(4)
        self.loop_fire({"type": "text_delta", "id": self._live, "text": delta}, keep=False)

    def text_cancel(self) -> None:
        if self._live is not None:
            self.loop_fire({"type": "text_cancel", "id": self._live}, keep=False)
            self._live = None

    def text(self, text: str) -> None:
        event = {"type": "text", "text": text}
        if self._live is not None:
            event["id"], self._live = self._live, None
        self._fire(event)

    def loop_fire(self, event: dict, keep: bool) -> None:
        asyncio.get_running_loop().create_task(self._send(event, keep=keep))

    def tool_call(self, server: str, name: str, args: dict) -> None:
        self._fire({"type": "tool_call", "server": server, "name": name, "args": args})

    def tool_result(self, name: str, ok: bool, summary: str) -> None:
        self._fire({"type": "tool_result", "name": name, "ok": ok, "summary": summary})

    def notice(self, text: str) -> None:
        self._fire({"type": "notice", "text": text})

    async def ask(self, server: str, name: str, args: dict, rid: str | None = None, **extra) -> str:
        """Shows an approval card on every open page; returns "yes", "no", "always" or
        "cancelled" (answered somewhere else, e.g. in the desktop app's own window)."""
        rid = rid or secrets.token_hex(6)
        fut = asyncio.get_running_loop().create_future()
        self.pending[rid] = fut
        card = {"type": "approve", "id": rid, "server": server, "name": name, "args": args, **extra}
        self.open_cards[rid] = card
        await self._send(card, keep=False)
        try:
            answer = await asyncio.wait_for(fut, timeout=600)
        except asyncio.TimeoutError:
            answer = "no"
        finally:
            self.pending.pop(rid, None)
            self.open_cards.pop(rid, None)
        await self._send({"type": "approved", "id": rid, "answer": answer}, keep=False)
        return answer

    async def approve(self, server: str, name: str, args: dict) -> bool:
        answer = await self.ask(server, name, args)
        if answer == "always" and self.agent:
            self.agent.always_allowed.add(name)
        return answer in ("yes", "always")


class Session:
    """Owns the MCP connections and the conversation. Runs as one long task so the
    MCP clients are opened and closed in the same task (required by anyio)."""

    def __init__(self, config_path: Path, ui: WebUI):
        self.config_path = config_path
        self.ui = ui
        self.queue: asyncio.Queue = asyncio.Queue()
        self.status: dict = {"state": "starting", "servers": {}, "tools": [], "models": MODELS}
        self.hub: McpHub | None = None
        self.agent: Agent | None = None
        self.companions: dict[str, tuple[CompanionConnection, list[dict]]] = {}
        self.assistant = Assistant(Store(config_path.parent / "assistant.json"),
                                   TvManager(config_path.parent / "tvs.json"))
        self.assistant.on_change = self.show_assistant
        self.assistant.on_camera_off = self.forget_photos
        self._last_look = time.monotonic()

    async def show_assistant(self) -> None:
        """Tells open pages about the camera, the name and anything that waits for a yes."""
        a = self.assistant
        await self.set_status(camera=a.camera_on, robot_name=a.store.profile["name"], pending=a.pending_list())

    async def forget_photos(self) -> None:
        """The camera was switched off: its photos leave the conversation and the open pages."""
        if self.agent:
            self.agent.forget_photos()
        self.ui.history = [e for e in self.ui.history if not (e["type"] == "image" and e["name"] == "capture_image")]
        await self.ui._send({"type": "history", "events": self.ui.history}, keep=False)

    async def background(self) -> None:
        """Announces calendar events and, if the owner wants it, looks around now and then."""
        while True:
            await asyncio.sleep(REMINDER_CHECK_S)
            try:
                for event, start in self.assistant.store.due_reminders(datetime.now()):
                    await self.announce(event, start)
                self._maybe_look_around()
                await self._retry_robot()
            except Exception:
                log.exception("background check failed")

    async def announce(self, event: dict, start: datetime) -> None:
        turkish = self.assistant.speaks_turkish
        when = "" if len(event["start"]) <= 10 else f"{start:%H:%M}"
        text = f"{'Hatırlatma' if turkish else 'Reminder'}: {event['title']}" + (f", {when}" if when else "")
        self.ui.notice(f"📅 {text} ({start.strftime(FMT)})")
        speak = self.hub.tools.get("speak") if self.hub else None
        if speak:
            try:
                await speak.tool.call({"text": text, "emotion": "happy"})
            except Exception:
                log.exception("could not say the reminder out loud")

    async def _retry_robot(self) -> None:
        """The robot server may start later than the brain (e.g. at boot): connect once it answers."""
        if self.status.get("state") == "ready" and self.status["servers"].get("robot-head", "").startswith("failed"):
            try:
                await self.assistant.robot_settings()
            except (RobotUnreachable, ValueError):
                return
            await self.queue.put(("reload", None))

    def _maybe_look_around(self) -> None:
        minutes = self.assistant.store.profile["camera_comments_minutes"]
        if (minutes and self.assistant.camera_on and not self.status.get("busy") and self.queue.empty()
                and datetime.now().hour in LOOK_AROUND_HOURS
                and time.monotonic() - self._last_look >= minutes * 60):
            self._last_look = time.monotonic()
            self.queue.put_nowait(("look", None))

    async def refresh_tools(self) -> None:
        hub = self.hub
        if hub is None:
            return
        tools = [{"name": t.name, "server": t.server, "asks": t.require_approval}
                 for t in sorted(hub.tools.values(), key=lambda t: (t.server, t.name))]
        await self.set_status(servers=dict(hub.status), tools=tools)

    async def add_companion(self, conn: CompanionConnection, specs: list[dict]) -> list[str]:
        old = self.companions.get(conn.name)
        if old and self.hub:
            detach(self.hub, old[0])
        self.companions[conn.name] = (conn, specs)
        added = attach(self.hub, conn, specs) if self.hub else []
        await self.refresh_tools()
        self.ui.notice(f"{conn.name} connected with {len(added)} tools")
        return added

    async def remove_companion(self, conn: CompanionConnection) -> None:
        current = self.companions.get(conn.name)
        if current and current[0] is conn:
            del self.companions[conn.name]
            if self.hub:
                detach(self.hub, conn)
            await self.refresh_tools()
            self.ui.notice(f"{conn.name} disconnected")

    async def set_status(self, **kw) -> None:
        self.status.update(kw)
        await self.ui._send({"type": "status", **self.status}, keep=False)

    async def run(self) -> None:
        while True:
            try:
                cfg = load_config(self.config_path, must_exist=False)
            except Exception as e:
                await self.set_status(state="error", error=f"config.json problem: {e}")
                await self._wait_for_reload()
                continue
            await self.set_status(state="connecting", error=None, model=cfg.model)
            async with McpHub(cfg.servers) as hub:
                self.hub = hub
                self.assistant.robot = next((s for s in cfg.servers if s.name == "robot-head" and s.enabled), None)
                self.assistant.attach(hub)
                for conn, specs in self.companions.values():
                    attach(hub, conn, specs)
                try:
                    agent = Agent(cfg, hub, self.ui, assistant=self.assistant)
                except anthropic.AnthropicError as e:
                    agent = None
                    await self.set_status(error=f"Claude client: {e}")
                self.ui.agent = self.agent = agent
                needs_setup = not (cfg.api_key or _env_key())
                await self.set_status(state="ready", needs_setup=needs_setup, model=cfg.model)
                await self.refresh_tools()
                await self.assistant.sync_robot()
                await self.show_assistant()
                try:
                    if not await self._serve(agent):
                        return
                finally:
                    self.hub = None

    async def _serve(self, agent: Agent | None) -> bool:
        """Handles chat until a reload is requested. Returns False to stop for good."""
        while True:
            kind, payload = await self.queue.get()
            if kind == "reload":
                return True
            if kind == "stop":
                return False
            if kind == "reset" and agent:
                agent.reset()
                self.ui.history.clear()
                await self.ui._send({"type": "cleared"}, keep=False)
            if kind == "look" and (agent is None or self.status.get("needs_setup") or not self.assistant.camera_on):
                continue  # the camera may have been switched off while this waited
            if kind in ("chat", "voice", "look"):
                if kind != "look":
                    await self.ui._send({"type": "user", "text": payload, "voice": kind == "voice"})
                if agent is None or self.status.get("needs_setup"):
                    self.ui.notice("Add your Claude API key in Settings first (console.anthropic.com → API keys).")
                    continue
                await self.set_status(busy=True)
                try:
                    # Tell Claude when the words were heard by the microphone, so it answers out loud.
                    if kind == "look":
                        await agent.look_around()
                    else:
                        await agent.send(f"(heard through your microphone) {payload}" if kind == "voice" else payload)
                except anthropic.AuthenticationError:
                    self.ui.notice("Your API key was rejected. Check it in Settings.")
                except anthropic.RateLimitError:
                    self.ui.notice("Rate limited by the Claude API. Wait a moment and try again.")
                except anthropic.APIStatusError as e:
                    self.ui.notice(f"Claude API error {e.status_code}: {e.message}")
                except anthropic.APIConnectionError:
                    self.ui.notice("Can't reach the Claude API. Check your internet connection.")
                except Exception as e:
                    log.exception("turn failed")
                    self.ui.notice(f"Something went wrong: {e!r}")
                finally:
                    await self.set_status(busy=False, usage=dict(agent.usage))

    async def _wait_for_reload(self) -> None:
        while True:
            kind, _ = await self.queue.get()
            if kind == "reload":
                return


def _env_key() -> bool:
    import os
    return bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))


def build_app(config_path: Path, key: str, local_only: bool = False, port: int = 8790,
              announce: bool = True, robot_name: str | None = None) -> Starlette:
    ui = WebUI()
    session = Session(config_path, ui)
    robot_name = robot_name or socket.gethostname()

    async def tell_pair_code(code: str, device: str) -> None:
        # shown on pages that are open right now, not kept in the chat history
        await ui._send({"type": "notice", "text": f"Pairing code for {device}: {code}"}, keep=False)
        hub = session.hub
        speak = hub.tools.get("speak") if hub else None
        if speak:
            spaced = ", ".join(code)
            await speak.tool.call({"text": f"{spaced}. {spaced}.", "emotion": "happy"})

    pairing = Pairing(key, tell_pair_code)
    accounts = Accounts(config_path.parent / "accounts.json")

    async def signup(req: Request):
        return await accounts.signup(req, pairing)
    local_hosts = {"127.0.0.1", "localhost"}

    def authorized(req) -> bool:
        host = (req.headers.get("host") or "").split(":")[0]
        if local_only and host not in local_hosts:
            return False
        got = req.query_params.get("k") or req.headers.get("x-app-key", "")
        # the robot's app key (paired computers) or a personal account's session token (phones)
        return secrets.compare_digest(got.encode(), key.encode()) or accounts.user_for(got) is not None

    def page(name: str) -> str:
        return resources.files("robot_app").joinpath(f"web/{name}").read_text(encoding="utf-8")

    async def phone(req: Request):
        """The phone app. Holds no secrets: it pairs with the spoken code and keeps the key
        on the phone; every API call still needs the key."""
        if local_only and (req.headers.get("host") or "").split(":")[0] not in local_hosts:
            return Response(status_code=403)
        return HTMLResponse(page("phone.html"), headers={"Cache-Control": "no-cache"})

    async def classic(req: Request):
        if not authorized(req):
            return Response("Open the app from the link it printed / opened.", status_code=403)
        return HTMLResponse(page("index.html"))

    async def manifest(req: Request):
        return JSONResponse({
            "name": robot_name if robot_name != socket.gethostname() else "Robot Head",
            "short_name": "Robot", "start_url": "./", "scope": "./", "display": "standalone",
            "background_color": "#ffffff", "theme_color": "#1f3a93",
            "icons": [{"src": "icon-192.png", "sizes": "192x192", "type": "image/png"},
                      {"src": "icon-512.png", "sizes": "512x512", "type": "image/png"}],
        }, media_type="application/manifest+json")

    async def icon(req: Request):
        size = req.path_params["size"]
        if size not in ("180", "192", "512"):
            return Response(status_code=404)
        data = resources.files("robot_app").joinpath(f"web/icon-{size}.png").read_bytes()
        return Response(data, media_type="image/png", headers={"Cache-Control": "max-age=86400"})

    async def get_config(req: Request):
        if not authorized(req):
            return Response(status_code=403)
        raw = read_raw(config_path)
        for path in SECRET_FIELDS:
            if _get(raw, path):
                _set(raw, path, MASK)
        return JSONResponse({"path": str(config_path), "config": raw})

    async def put_config(req: Request):
        if not authorized(req):
            return Response(status_code=403)
        new = await req.json()
        if not isinstance(new, dict):
            return JSONResponse({"error": "config must be a JSON object"}, status_code=400)
        old = read_raw(config_path)
        for path in SECRET_FIELDS:  # masked value = keep the stored secret
            if _get(new, path) == MASK:
                _set(new, path, _get(old, path))
        write_raw(config_path, new)
        await session.queue.put(("reload", None))
        restart_relay()
        return JSONResponse({"ok": True})

    async def ws_endpoint(ws: WebSocket):
        if not authorized(ws):
            await ws.close(code=4403)
            return
        await ws.accept()
        ui.sockets.add(ws)
        await ws.send_json({"type": "history", "events": ui.history})
        await ws.send_json({"type": "status", **session.status})
        for card in list(ui.open_cards.values()):
            await ws.send_json(card)
        try:
            while True:
                msg = await ws.receive_json()
                t = msg.get("type")
                if t == "chat" and str(msg.get("text", "")).strip():
                    await session.queue.put(("chat", str(msg["text"]).strip()))
                elif t == "approve" and msg.get("id") in ui.pending:
                    fut = ui.pending[msg["id"]]
                    if not fut.done():
                        fut.set_result(msg.get("answer", "no"))
                elif t == "reset":
                    await session.queue.put(("reset", None))
                elif t == "reconnect":
                    await session.queue.put(("reload", None))
        except WebSocketDisconnect:
            pass
        finally:
            ui.sockets.discard(ws)

    async def utterance(req: Request):
        """The robot's microphone listener posts what it heard here."""
        if not authorized(req):
            return Response(status_code=403)
        body = await req.json()
        text = str(body.get("text", "")).strip()
        if text:
            await session.queue.put(("voice", text))
        return JSONResponse({"ok": True, "busy": bool(session.status.get("busy"))})

    async def companion_ws(ws: WebSocket):
        if not authorized(ws):
            await ws.close(code=4403)
            return
        await ws.accept()
        conn = None
        try:
            hello = await ws.receive_json()
            if hello.get("type") != "hello":
                await ws.close(code=4400)
                return
            name = "".join(c for c in str(hello.get("name", "laptop")) if c.isalnum() or c in "-_.")[:40] or "laptop"
            conn = CompanionConnection(name, ws.send_json)
            added = await session.add_companion(conn, list(hello.get("tools") or []))
            await ws.send_json({"type": "welcome", "accepted": added})
            asks: dict[str, asyncio.Task] = {}

            async def ask_pages(msg: dict) -> None:
                # the laptop asks for approval on the phone / chat pages too; first answer wins
                answer = await ui.ask(f"laptop:{name}", str(msg.get("name")), msg.get("args") or {},
                                      rid=f"c-{name}-{msg.get('id')}", computer=name)
                if answer != "cancelled":
                    with contextlib.suppress(Exception):
                        await ws.send_json({"type": "answer", "id": msg.get("id"), "answer": answer})

            while True:
                msg = await ws.receive_json()
                t = msg.get("type")
                if t == "result":
                    conn.resolve(msg)
                elif t == "ask":
                    task = asyncio.create_task(ask_pages(msg))
                    asks[str(msg.get("id"))] = task
                    task.add_done_callback(lambda _t, i=str(msg.get("id")): asks.pop(i, None))
                elif t == "ask_cancel":
                    fut = ui.pending.get(f"c-{name}-{msg.get('id')}")
                    if fut and not fut.done():
                        fut.set_result("cancelled")
        except WebSocketDisconnect:
            pass
        finally:
            if conn:
                for rid, fut in list(ui.pending.items()):
                    if rid.startswith(f"c-{conn.name}-") and not fut.done():
                        fut.set_result("cancelled")
                await session.remove_companion(conn)

    async def info(req: Request):
        return JSONResponse({"name": robot_name, "app": "robothead", "version": 2})

    async def robot_mcp(req: Request):
        if not authorized(req):
            return Response(status_code=403)
        cfg = load_config(config_path, must_exist=False)
        robot = next((s for s in cfg.servers if s.name == "robot-head" and s.url), None)
        if robot is None:
            return JSONResponse({"error": "no robot server configured on the brain"}, status_code=404)
        return await proxy_robot_mcp(req, robot.url, robot.headers)

    announcer = Announcer(robot_name, port)

    relay = {"url": "", "client": None, "task": None}

    def restart_relay() -> None:
        """(Re)connects to the Cloudflare relay set in config.json ("relay": {"url": ...})."""
        url = str((read_raw(config_path).get("relay") or {}).get("url") or "").strip() if config_path.exists() else ""
        if local_only or (url == relay["url"] and relay["task"]):
            return
        if relay["task"]:
            relay["task"].cancel()
        relay.update(url=url, client=None, task=None)
        if url:
            ident = relay_identity(config_path.parent)
            relay["client"] = RelayClient(url, ident["robot_id"], ident["secret"], port)
            relay["task"] = asyncio.create_task(relay["client"].run_forever())
            log.warning("phone link (from anywhere): %s", phone_link(url, ident["robot_id"]))

    async def relay_status(req: Request):
        """Where phones reach this robot from outside (only for signed-in devices)."""
        if not authorized(req):
            return Response(status_code=403)
        client = relay["client"]
        if client is None:
            return JSONResponse({"enabled": False})
        ident = relay_identity(config_path.parent)
        return JSONResponse({"enabled": True, "connected": client.connected, "error": client.error,
                             "link": phone_link(relay["url"], ident["robot_id"])})

    @contextlib.asynccontextmanager
    async def lifespan(app):
        task = asyncio.create_task(session.run())
        background = asyncio.create_task(session.background())
        if announce and not local_only:
            await announcer.start()
        restart_relay()
        yield
        if relay["task"]:
            relay["task"].cancel()
        await announcer.stop()
        background.cancel()
        await session.assistant.tvs.close()
        await session.queue.put(("stop", None))
        try:
            await asyncio.wait_for(task, timeout=5)
        except (asyncio.TimeoutError, Exception):
            task.cancel()

    return Starlette(
        routes=[
            Route("/", phone),
            Route("/classic", classic),
            Route("/manifest.webmanifest", manifest),
            Route("/icon-{size}.png", icon),
            Route("/assets/{name}", asset),
            Route("/api/config", get_config, methods=["GET"]),
            Route("/api/config", put_config, methods=["PUT"]),
            Route("/api/utterance", utterance, methods=["POST"]),
            Route("/api/info", info, methods=["GET"]),
            Route("/api/relay", relay_status, methods=["GET"]),
            Route("/api/pair/start", pairing.start, methods=["POST"]),
            Route("/api/pair/finish", pairing.finish, methods=["POST"]),
            Route("/api/account/status", accounts.status, methods=["GET"]),
            Route("/api/account/signup", signup, methods=["POST"]),
            Route("/api/account/login", accounts.login, methods=["POST"]),
            Route("/api/account/me", accounts.me, methods=["GET"]),
            Route("/api/account/logout", accounts.logout, methods=["POST"]),
            Route("/api/account/password", accounts.change_password, methods=["POST"]),
            Route("/api/account/users", accounts.list_users, methods=["GET"]),
            Route("/api/account/remove", accounts.remove_user, methods=["POST"]),
            Route("/robot-mcp", robot_mcp, methods=["GET", "POST", "DELETE"]),
            WebSocketRoute("/ws", ws_endpoint),
            WebSocketRoute("/companion", companion_ws),
            *assistant_routes(session.assistant, authorized),
        ],
        lifespan=lifespan,
    )


def load_or_create_key(config_path: Path) -> str:
    key_file = config_path.parent / "app_key.txt"
    if key_file.exists():
        return key_file.read_text().strip()
    key = secrets.token_urlsafe(16)
    key_file.parent.mkdir(parents=True, exist_ok=True)
    key_file.write_text(key)
    return key


def _lan_ip() -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
        except OSError:
            return "127.0.0.1"


def run(config_path: Path, port: int = 8790, local_only: bool = False, open_browser: bool = False) -> None:
    key = load_or_create_key(config_path)
    host = "127.0.0.1" if local_only else "0.0.0.0"
    shown = "127.0.0.1" if local_only else _lan_ip()
    url = f"http://{shown}:{port}/?k={key}"
    print("Robot brain running.")
    print(f"  Chat page (open on your phone or laptop): {url}")
    if not local_only:
        print(f"  Also works as: http://{socket.gethostname()}.local:{port}/?k={key}")
    print(f"  App key (for the laptop companion): {key}")
    print(f"  Settings file: {config_path}")
    app = build_app(config_path, key, local_only=local_only, port=port)
    if open_browser:
        import threading
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    uvicorn.run(app, host=host, port=port, log_level="warning")
