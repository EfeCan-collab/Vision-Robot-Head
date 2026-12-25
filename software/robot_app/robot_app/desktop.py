"""Robot Head desktop app.

One window to: find the robot on the Wi-Fi, pair with a spoken code, set the
Claude API key and model, manage MCP servers (on this computer or on the
robot), approve tool calls from this computer, chat, and add the robot to
Claude Desktop.

  python -m robot_app app            (RobotHead.exe when packaged)
  python -m robot_app app --browser  (open in the browser instead of a window)

The brain keeps running on the robot's Pi; this app is its control center
and, while it's open, lends this computer's MCP servers to the robot.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import secrets
import shutil
import socket
import sys
import threading
import time
from importlib import resources
from pathlib import Path
from urllib.parse import quote

import httpx2
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from .assets import asset
from .brain_extras import SERVICE_TYPE
from .companion import Companion, claude_desktop_config, clean_name, load_servers
from .config import builtin_command, read_raw, user_config_dir, write_raw
from .mcp_hub import McpHub

log = logging.getLogger(__name__)


# ------------------------------------------------------------- discovery ---
class Discovery:
    """Keeps a live list of robots announcing `_robothead._tcp` on the Wi-Fi."""

    def __init__(self) -> None:
        self.robots: dict[str, dict] = {}
        self._zc = None
        self._browser = None

    async def start(self) -> None:
        try:
            from zeroconf import ServiceStateChange
            from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo, AsyncZeroconf
        except ImportError:
            return
        self._zc = AsyncZeroconf()

        def on_change(zeroconf, service_type, name, state_change):
            if state_change is ServiceStateChange.Removed:
                self.robots.pop(name, None)
            else:
                asyncio.ensure_future(resolve(name))

        async def resolve(name: str) -> None:
            info = AsyncServiceInfo(SERVICE_TYPE, name)
            if await info.async_request(self._zc.zeroconf, 3000):
                addrs = info.parsed_addresses()
                if addrs:
                    props = {k.decode(): (v.decode() if v else "") for k, v in info.properties.items()}
                    self.robots[name] = {"name": props.get("name") or name.split(".")[0],
                                         "host": addrs[0], "port": info.port}

        self._browser = AsyncServiceBrowser(self._zc.zeroconf, SERVICE_TYPE, handlers=[on_change])

    async def stop(self) -> None:
        if self._browser:
            await self._browser.async_cancel()
        if self._zc:
            await self._zc.async_close()


# ------------------------------------------------------------- companion ---
class DesktopCompanion(Companion):
    """Companion that asks for approval in the app window instead of the terminal."""

    def __init__(self, *a, events: "Events", ask_phone, **kw):
        super().__init__(*a, **kw)
        self.events = events
        self.ask_phone = ask_phone  # () -> bool: also ask on the phone app?

    def say(self, text: str) -> None:
        log.info(text.strip())
        self.events.fire({"type": "log", "text": text.strip()})

    async def ask_user(self, server: str, tool: str, args: dict) -> str:
        """Asks in this window and, if enabled, on the phone too. The first answer wins."""
        if not self.ask_phone() or self.ws is None:
            return await self.events.ask(server, tool, args)
        rid = secrets.token_hex(6)
        local = asyncio.ensure_future(self.events.ask(server, tool, args))
        remote = asyncio.ensure_future(self.ask_remote(rid, tool, args))
        done, _ = await asyncio.wait({local, remote}, return_when=asyncio.FIRST_COMPLETED)
        if local in done:
            remote.cancel()
            await self.cancel_remote(rid)
            return local.result()
        answer = remote.result()
        if answer is None:  # the robot link dropped; keep waiting here
            return await local
        local.cancel()
        return answer


class Events:
    def __init__(self) -> None:
        self.sockets: set[WebSocket] = set()
        self.pending: dict[str, asyncio.Future] = {}
        self.log: list[dict] = []

    def fire(self, event: dict) -> None:
        if event["type"] == "log":
            self.log = (self.log + [event])[-50:]
        for ws in list(self.sockets):
            asyncio.ensure_future(self._send(ws, event))

    async def _send(self, ws: WebSocket, event: dict) -> None:
        try:
            await ws.send_json(event)
        except Exception:
            self.sockets.discard(ws)

    async def ask(self, server: str, tool: str, args: dict) -> str:
        rid = secrets.token_hex(6)
        fut = asyncio.get_running_loop().create_future()
        self.pending[rid] = fut
        self.fire({"type": "approve", "id": rid, "server": server, "name": tool, "args": args})
        try:
            return await asyncio.wait_for(fut, timeout=600)
        except asyncio.TimeoutError:
            return "no"
        finally:
            self.pending.pop(rid, None)
            self.fire({"type": "approved", "id": rid})


class Runner:
    """Runs this computer's MCP servers + the link to the robot as one task, restartable."""

    def __init__(self, app: "DesktopApp"):
        self.app = app
        self.task: asyncio.Task | None = None
        self.hub: McpHub | None = None
        self.companion: DesktopCompanion | None = None

    def restart(self) -> None:
        if self.task:
            self.task.cancel()
        self.task = asyncio.ensure_future(self._run())

    async def _run(self) -> None:
        robot = self.app.state.get("robot")
        servers = load_servers(self.app.local_mcp_path) if self.app.local_mcp_path.exists() else []
        try:
            async with McpHub(servers) as hub:
                self.hub = hub
                self.app.events.fire({"type": "refresh"})
                if not robot or not hub.tools:
                    await asyncio.Event().wait()  # nothing to share; keep the servers up until restarted
                url = f"ws://{robot['host']}:{robot['port']}/companion?k={robot['key']}"
                self.companion = DesktopCompanion(hub, url, socket.gethostname(), False, events=self.app.events,
                                                  ask_phone=lambda: self.app.state.get("phone_approval", True))
                await self.companion.run_forever()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("local MCP runner failed")
            self.app.events.fire({"type": "log", "text": f"Local MCP servers failed: {e!r}"})
        finally:
            self.hub = None
            self.companion = None

    def status(self) -> dict:
        hub, comp = self.hub, self.companion
        return {
            "servers": dict(hub.status) if hub else {},
            "tools": sorted(hub.tools) if hub else [],
            "linked": bool(comp and comp.connected),
            "rejected": bool(comp and comp.rejected),
        }


# ------------------------------------------------------------------- app ---
# parts of the brain's API the window may call (accounts and pairing stay out)
ROBOT_API = {"config", "profile", "voices", "camera", "notes", "calendar", "memories", "tvs", "health"}
START = "<script>start();</script>"


def app_page() -> str:
    """The phone app's page plus the parts only a computer has (desktop.html)."""
    web = resources.files("robot_app").joinpath("web")
    page = web.joinpath("phone.html").read_text(encoding="utf-8")
    if START not in page:
        raise RuntimeError("phone.html has no start line for the desktop app to replace")
    return page.replace(START, web.joinpath("desktop.html").read_text(encoding="utf-8"))


class DesktopApp:
    def __init__(self, local_key: str):
        self.local_key = local_key
        self.dir = user_config_dir()
        self.state_path = self.dir / "desktop.json"
        self.local_mcp_path = self.dir / "companion.json"
        self.state = read_raw(self.state_path)
        self.events = Events()
        self.discovery = Discovery()
        self.runner = Runner(self)
        self.window = None  # the pywebview window, when there is one
        self.quit = lambda: None  # set by main()

    def save_state(self) -> None:
        write_raw(self.state_path, self.state)

    def robot_base(self, host: str | None = None, port: int | None = None) -> str:
        r = self.state.get("robot") or {}
        return f"http://{host or r.get('host')}:{port or r.get('port', 8790)}"

    # ------------------------------------------------------------ routes --
    def ok(self, req) -> bool:
        host = (req.headers.get("host") or "").split(":")[0]
        got = req.query_params.get("k") or req.headers.get("x-app-key", "")
        return host in ("127.0.0.1", "localhost") and secrets.compare_digest(got.encode(), self.local_key.encode())

    async def index(self, req: Request):
        if not self.ok(req):
            return Response("Open Robot Head from its own window.", status_code=403)
        return HTMLResponse(app_page())

    async def get_state(self, req: Request):
        if not self.ok(req):
            return Response(status_code=403)
        robot = self.state.get("robot")
        local = read_raw(self.local_mcp_path).get("mcpServers", {}) if self.local_mcp_path.exists() else {}
        cd = claude_desktop_config()
        cd_servers = read_raw(cd).get("mcpServers", {}) if cd.exists() else {}
        return JSONResponse({
            "robot": {**robot, "url": self.robot_base()} if robot else None,
            "discovered": sorted(self.discovery.robots.values(), key=lambda r: r["name"]),
            "local_mcp": local,
            "local": self.runner.status(),
            "claude_desktop": {"found": cd.exists() or cd.parent.exists(), "path": str(cd),
                               "importable": sorted(set(cd_servers) - set(local) - {"robot-head"}),
                               "connected": "robot-head" in cd_servers},
            "log": self.events.log[-20:],
            "lang": self.state.get("lang"),
            "computer_name": clean_name(socket.gethostname()),
            "builtin": {"claude_code": list(builtin_command("claude_code"))},
            "phone_approval": self.state.get("phone_approval", True),
            "background": self.state.get("background", True),
            "has_window": self.window is not None,
            "autostart": {"supported": autostart_supported(), "on": autostart_enabled()},
        })

    async def pair_start(self, req: Request):
        if not self.ok(req):
            return Response(status_code=403)
        body = await req.json()
        host, port = str(body.get("host", "")).strip(), int(body.get("port") or 8790)
        try:
            async with httpx2.AsyncClient(timeout=10) as c:
                info = (await c.get(f"{self.robot_base(host, port)}/api/info")).json()
                if info.get("app") != "robothead":
                    return JSONResponse({"error": "That address isn't a Robot Head."}, status_code=400)
                r = await c.post(f"{self.robot_base(host, port)}/api/pair/start",
                                 json={"device": socket.gethostname()})
        except Exception as e:
            return JSONResponse({"error": f"Can't reach the robot at {host}:{port} ({e.__class__.__name__})."},
                                status_code=502)
        return JSONResponse({**r.json(), "name": info.get("name")}, status_code=r.status_code)

    async def pair_finish(self, req: Request):
        if not self.ok(req):
            return Response(status_code=403)
        body = await req.json()
        host, port = str(body.get("host", "")).strip(), int(body.get("port") or 8790)
        try:
            async with httpx2.AsyncClient(timeout=10) as c:
                r = await c.post(f"{self.robot_base(host, port)}/api/pair/finish",
                                 json={"pair_id": body.get("pair_id"), "code": body.get("code")})
        except Exception as e:
            return JSONResponse({"error": f"Can't reach the robot ({e.__class__.__name__})."}, status_code=502)
        data = r.json()
        if r.status_code != 200:
            return JSONResponse(data, status_code=r.status_code)
        self.state["robot"] = {"name": body.get("name") or host, "host": host, "port": port, "key": data["key"]}
        self.save_state()
        self.runner.restart()
        return JSONResponse({"ok": True})

    async def forget(self, req: Request):
        if not self.ok(req):
            return Response(status_code=403)
        self.state.pop("robot", None)
        self.save_state()
        self.runner.restart()
        return JSONResponse({"ok": True})

    async def robot_config(self, req: Request):
        """Reads/writes the brain's settings (API key, model, robot-side MCP servers)."""
        return await self.to_robot(req, "/api/config")

    async def robot_api(self, req: Request):
        """Passes the shared pages' calls on to the brain, with the robot's key added here."""
        path = req.path_params["path"]
        if path.split("/")[0] not in ROBOT_API or ".." in path:
            return Response(status_code=404)
        return await self.to_robot(req, "/api/" + quote(path))

    async def to_robot(self, req: Request, path: str):
        if not self.ok(req):
            return Response(status_code=403)
        robot = self.state.get("robot")
        if not robot:
            return JSONResponse({"error": "not paired"}, status_code=400)
        query = [(k, v) for k, v in req.query_params.multi_items() if k != "k"]
        try:
            # a new voice is downloaded while the call waits, so give answers time
            async with httpx2.AsyncClient(timeout=httpx2.Timeout(300, connect=10)) as c:
                r = await c.request(req.method, self.robot_base() + path, params=query, content=await req.body(),
                                    headers={"X-App-Key": robot["key"], "Content-Type": "application/json"})
        except Exception as e:
            return JSONResponse({"error": f"Can't reach the robot ({e.__class__.__name__})."}, status_code=502)
        if r.status_code == 403:
            return JSONResponse({"error": "The robot no longer accepts this computer. Pair again."}, status_code=403)
        return Response(r.content, status_code=r.status_code, media_type="application/json")

    async def robot_relay(self, req: Request):
        """Remote access status from the robot, plus a QR code of the phone link."""
        if not self.ok(req):
            return Response(status_code=403)
        robot = self.state.get("robot")
        if not robot:
            return JSONResponse({"error": "not paired"}, status_code=400)
        try:
            async with httpx2.AsyncClient(timeout=10, headers={"X-App-Key": robot["key"]}) as c:
                r = await c.get(f"{self.robot_base()}/api/relay")
        except Exception as e:
            return JSONResponse({"error": f"Can't reach the robot ({e.__class__.__name__})."}, status_code=502)
        if r.status_code != 200:
            return JSONResponse({"error": f"robot answered {r.status_code}"}, status_code=502)
        data = r.json()
        if data.get("link"):
            data["qr_svg"] = qr_svg(data["link"])
        return JSONResponse(data)

    async def local_mcp(self, req: Request):
        """Replaces this computer's MCP server list ({"name": {...}, ...})."""
        if not self.ok(req):
            return Response(status_code=403)
        servers = await req.json()
        if not isinstance(servers, dict):
            return JSONResponse({"error": "expected an object of servers"}, status_code=400)
        raw = read_raw(self.local_mcp_path) if self.local_mcp_path.exists() else {}
        raw["mcpServers"] = servers
        write_raw(self.local_mcp_path, raw)
        self.runner.restart()
        return JSONResponse({"ok": True})

    async def import_claude_desktop(self, req: Request):
        if not self.ok(req):
            return Response(status_code=403)
        cd = claude_desktop_config()
        cd_servers = read_raw(cd).get("mcpServers", {}) if cd.exists() else {}
        raw = read_raw(self.local_mcp_path) if self.local_mcp_path.exists() else {}
        servers = raw.setdefault("mcpServers", {})
        added = [n for n in cd_servers if n not in servers and n != "robot-head"]
        for n in added:
            servers[n] = cd_servers[n]
        write_raw(self.local_mcp_path, raw)
        self.runner.restart()
        return JSONResponse({"added": added})

    async def connect_claude_desktop(self, req: Request):
        """Adds the robot to Claude Desktop's MCP servers (a backup of the file is kept)."""
        if not self.ok(req):
            return Response(status_code=403)
        robot = self.state.get("robot")
        if not robot:
            return JSONResponse({"error": "not paired"}, status_code=400)
        cd = claude_desktop_config()
        raw = read_raw(cd) if cd.exists() else {}
        if cd.exists():
            shutil.copy2(cd, cd.with_suffix(f".backup-{int(time.time())}.json"))
        cmd, args = builtin_command("robot")
        raw.setdefault("mcpServers", {})["robot-head"] = {
            "command": cmd, "args": args + ["--robot", f"{robot['host']}:{robot['port']}", "--key", robot["key"]]}
        write_raw(cd, raw)
        return JSONResponse({"ok": True, "path": str(cd)})

    async def set_lang(self, req: Request):
        if not self.ok(req):
            return Response(status_code=403)
        self.state["lang"] = (await req.json()).get("lang")
        self.save_state()
        return JSONResponse({"ok": True})

    async def set_prefs(self, req: Request):
        if not self.ok(req):
            return Response(status_code=403)
        body = await req.json()
        if "phone_approval" in body:
            self.state["phone_approval"] = bool(body["phone_approval"])
        if "background" in body:
            self.state["background"] = bool(body["background"])
        if "autostart" in body and autostart_supported():
            try:
                set_autostart(bool(body["autostart"]))
            except OSError as e:
                return JSONResponse({"error": f"couldn't change Windows startup: {e}"}, status_code=500)
        self.save_state()
        return JSONResponse({"ok": True})

    async def show(self, req: Request):
        """A second launch of the app asks the running one to show its window."""
        if not self.ok(req):
            return Response(status_code=403)
        if self.window is not None:
            with contextlib.suppress(Exception):
                self.window.show()
                self.window.restore()
        return JSONResponse({"ok": True})

    async def quit_app(self, req: Request):
        if not self.ok(req):
            return Response(status_code=403)
        asyncio.get_running_loop().call_later(0.3, self.quit)
        return JSONResponse({"ok": True})

    async def ws(self, ws: WebSocket):
        if not self.ok(ws):
            await ws.close(code=4403)
            return
        await ws.accept()
        self.events.sockets.add(ws)
        try:
            while True:
                msg = await ws.receive_json()
                if msg.get("type") == "approve":
                    fut = self.events.pending.get(msg.get("id"))
                    if fut and not fut.done():
                        fut.set_result(msg.get("answer", "no"))
        except WebSocketDisconnect:
            pass
        finally:
            self.events.sockets.discard(ws)

    def asgi(self) -> Starlette:
        @contextlib.asynccontextmanager
        async def lifespan(app):
            await self.discovery.start()
            self.runner.restart()
            yield
            if self.runner.task:
                self.runner.task.cancel()
            await self.discovery.stop()

        return Starlette(routes=[
            Route("/", self.index),
            Route("/api/state", self.get_state),
            Route("/api/pair/start", self.pair_start, methods=["POST"]),
            Route("/api/pair/finish", self.pair_finish, methods=["POST"]),
            Route("/api/forget", self.forget, methods=["POST"]),
            Route("/assets/{name}", asset),
            Route("/robot/api/{path:path}", self.robot_api, methods=["GET", "POST", "PUT", "DELETE"]),
            Route("/api/robot/config", self.robot_config, methods=["GET", "PUT"]),
            Route("/api/robot/relay", self.robot_relay, methods=["GET"]),
            Route("/api/local/mcp", self.local_mcp, methods=["PUT"]),
            Route("/api/local/import-claude-desktop", self.import_claude_desktop, methods=["POST"]),
            Route("/api/claude-desktop/connect", self.connect_claude_desktop, methods=["POST"]),
            Route("/api/lang", self.set_lang, methods=["POST"]),
            Route("/api/prefs", self.set_prefs, methods=["POST"]),
            Route("/api/show", self.show, methods=["POST"]),
            Route("/api/quit", self.quit_app, methods=["POST"]),
            WebSocketRoute("/ws", self.ws),
        ], lifespan=lifespan)


# ------------------------------------------------ autostart / one instance ---
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def autostart_supported() -> bool:
    """Start-with-Windows works for the packaged RobotHead.exe."""
    return sys.platform == "win32" and getattr(sys, "frozen", False)


def autostart_enabled() -> bool:
    if not autostart_supported():
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, "RobotHead")
            return True
    except OSError:
        return False


def set_autostart(on: bool) -> None:
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, "RobotHead", 0, winreg.REG_SZ, f'"{sys.executable}" app --hidden')
        else:
            with contextlib.suppress(OSError):
                winreg.DeleteValue(k, "RobotHead")


def _instance_file() -> Path:
    return user_config_dir() / "instance.json"


def show_running_instance() -> bool:
    """If the app is already running, bring its window up and return True."""
    info = read_raw(_instance_file()) if _instance_file().exists() else {}
    if not info.get("port"):
        return False
    try:
        r = httpx2.post(f"http://127.0.0.1:{info['port']}/api/show", headers={"X-App-Key": info.get("key", "")},
                        timeout=2)
        return r.status_code == 200
    except Exception:
        return False


def qr_svg(text: str) -> str | None:
    """An SVG QR code, so the phone can open the link with its camera."""
    try:
        import io

        import segno
    except ImportError:
        return None
    buf = io.BytesIO()
    segno.make(text, error="m").save(buf, kind="svg", scale=6, border=2, dark="#1d1d1f", light="#ffffff")
    return buf.getvalue().decode("utf-8")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="robot_app app")
    p.add_argument("--browser", action="store_true", help="open in the web browser instead of an app window")
    p.add_argument("--hidden", action="store_true", help="start in the background (used when starting with Windows)")
    p.add_argument("--port", type=int, default=0)
    p.add_argument("--no-open", action="store_true", help="don't open anything (for tests)")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING)

    if not args.no_open and show_running_instance():
        return  # already running: its window was brought up

    key = secrets.token_urlsafe(16)
    port = args.port or _free_port()
    url = f"http://127.0.0.1:{port}/?k={key}"
    app = DesktopApp(key)
    server = uvicorn.Server(uvicorn.Config(app.asgi(), host="127.0.0.1", port=port, log_level="warning"))

    def quit_all() -> None:
        server.should_exit = True
        if app.window is not None:
            with contextlib.suppress(Exception):
                app.window.destroy()

    app.quit = quit_all

    if args.no_open:
        print(url, flush=True)
        server.run()
        return

    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.05)
    write_raw(_instance_file(), {"port": port, "key": key})
    try:
        if not args.browser and _run_window(app, url, args.hidden):
            return
        _run_browser(url, thread, server)
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        with contextlib.suppress(OSError):
            if read_raw(_instance_file()).get("port") == port:
                _instance_file().unlink()


def _run_window(app: DesktopApp, url: str, hidden: bool) -> bool:
    try:
        import webview  # pywebview: a native window (Edge WebView2 on Windows)
    except Exception as e:
        print(f"Couldn't open an app window ({e!r}); opening the browser instead.", file=sys.stderr)
        return False
    window = webview.create_window("Robot Head", url, width=1100, height=760, min_size=(420, 560), hidden=hidden)
    app.window = window
    quitting = {"now": False}
    inner_quit = app.quit

    def quit_all() -> None:
        quitting["now"] = True
        inner_quit()

    app.quit = quit_all

    def on_closing():
        # "keep running in the background": closing only hides the window, so the robot
        # can still use this computer's MCP servers. Opening RobotHead again shows it.
        if app.state.get("background", True) and not quitting["now"]:
            window.hide()
            return False
        return True

    window.events.closing += on_closing
    try:
        webview.start()
    except Exception as e:
        print(f"Couldn't open an app window ({e!r}); opening the browser instead.", file=sys.stderr)
        app.window = None
        return False
    return True


def _run_browser(url: str, thread: threading.Thread, server) -> None:
    import webbrowser

    if sys.platform == "win32":  # the packaged app hides its console; show it so it can be closed
        with contextlib.suppress(Exception):
            import ctypes

            ctypes.windll.user32.ShowWindow(ctypes.windll.kernel32.GetConsoleWindow(), 5)  # SW_SHOW
    webbrowser.open(url)
    print(f"Robot Head is running at {url}\nClose this window to quit.")
    try:
        while thread.is_alive():
            thread.join(0.5)
    except KeyboardInterrupt:
        server.should_exit = True
