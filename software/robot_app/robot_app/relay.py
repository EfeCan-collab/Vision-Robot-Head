"""Robot side of the Cloudflare relay (see /relay in the repository).

The brain keeps one outgoing WebSocket open to the relay. Requests that phones
send to https://<relay>/r/<robot id>/... arrive over it and are replayed
against the brain's own local server, so every page and API (accounts,
chat, approvals) works from anywhere without opening ports.

config.json:
  "relay": {"url": "https://robothead-relay.<you>.workers.dev"}
The robot id and secret are created on first start and kept in relay.json
next to config.json. The phone link is printed at startup and shown in the
desktop app.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import secrets
from pathlib import Path

import httpx2
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

log = logging.getLogger(__name__)

# headers passed back to the phone
RESP_HEADERS = ("content-type", "cache-control", "retry-after")


def relay_identity(config_dir: Path) -> dict:
    """Loads or creates this robot's relay id and secret."""
    path = config_dir / "relay.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("robot_id") and data.get("secret"):
            return data
    except (OSError, ValueError):
        pass
    alphabet = "abcdefghijklmnopqrstuvwxyz0123456789"
    data = {"robot_id": "".join(secrets.choice(alphabet) for _ in range(20)),
            "secret": secrets.token_urlsafe(32)}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    with contextlib.suppress(OSError):
        path.chmod(0o600)
    return data


def phone_link(relay_url: str, robot_id: str) -> str:
    return f"{relay_url.rstrip('/')}/r/{robot_id}/"


class RelayClient:
    def __init__(self, relay_url: str, robot_id: str, secret: str, local_port: int):
        base = relay_url.rstrip("/")
        self.ws_url = base.replace("https://", "wss://", 1).replace("http://", "ws://", 1) + f"/r/{robot_id}/_robot"
        self.secret = secret
        self.local = f"http://127.0.0.1:{local_port}"
        self.local_ws = f"ws://127.0.0.1:{local_port}"
        self.phones: dict[str, asyncio.Queue] = {}
        self.connected = False
        self.error: str | None = None

    async def run_forever(self) -> None:
        delay = 1
        async with httpx2.AsyncClient(timeout=httpx2.Timeout(30.0)) as http:
            while True:
                try:
                    async with connect(self.ws_url, additional_headers={"Authorization": f"Bearer {self.secret}"},
                                       max_size=32 * 1024 * 1024, ping_interval=25, open_timeout=15) as ws:
                        self.connected, self.error, delay = True, None, 1
                        log.info("connected to the relay")
                        await self._serve(ws, http)
                except asyncio.CancelledError:
                    raise
                except InvalidStatus as e:
                    code = e.response.status_code
                    self.error = f"relay answered HTTP {code}"
                    if code == 403:
                        self.error = "the relay knows this robot id with another secret (delete relay.json?)"
                        log.error(self.error)
                except (OSError, ConnectionClosed, asyncio.TimeoutError) as e:
                    self.error = f"relay unreachable ({e.__class__.__name__})"
                finally:
                    self.connected = False
                    for q in self.phones.values():
                        q.put_nowait(None)
                    self.phones.clear()
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)

    async def _serve(self, ws, http: httpx2.AsyncClient) -> None:
        tasks: set[asyncio.Task] = set()
        send_lock = asyncio.Lock()

        async def send(frame: dict) -> None:
            async with send_lock:
                await ws.send(json.dumps(frame))

        def spawn(coro) -> None:
            t = asyncio.create_task(coro)
            tasks.add(t)
            t.add_done_callback(tasks.discard)

        try:
            async for raw in ws:
                try:
                    f = json.loads(raw)
                except ValueError:
                    continue
                kind = f.get("t")
                if kind == "http":
                    spawn(self._http(f, http, send))
                elif kind == "ws_open":
                    q: asyncio.Queue = asyncio.Queue()
                    self.phones[f["id"]] = q
                    spawn(self._phone(f["id"], f.get("path", "/ws"), q, send))
                elif kind == "ws_msg":
                    q = self.phones.get(f.get("id"))
                    if q:
                        q.put_nowait(f.get("data", ""))
                elif kind == "ws_close":
                    q = self.phones.pop(f.get("id"), None)
                    if q:
                        q.put_nowait(None)
        finally:
            for t in tasks:
                t.cancel()

    async def _http(self, f: dict, http: httpx2.AsyncClient, send) -> None:
        reply = {"t": "http_res", "id": f.get("id"), "status": 502, "headers": {}, "body": ""}
        path = str(f.get("path") or "/")
        if not path.startswith("/") or path.startswith("//"):
            reply["status"] = 400
        else:
            try:
                body = base64.b64decode(f.get("body") or "")
                r = await http.request(f.get("method", "GET"), self.local + path,
                                       headers=f.get("headers") or {}, content=body or None)
                reply.update(status=r.status_code, body=base64.b64encode(r.content).decode(),
                             headers={k: v for k, v in r.headers.items() if k.lower() in RESP_HEADERS})
            except httpx2.HTTPError as e:
                reply["body"] = base64.b64encode(f"robot error: {e!r}".encode()).decode()
        with contextlib.suppress(ConnectionClosed):
            await send(reply)

    async def _phone(self, pid: str, path: str, q: asyncio.Queue, send) -> None:
        """One phone WebSocket, replayed against the brain's local /ws."""
        code = 1000
        try:
            async with connect(self.local_ws + path, max_size=32 * 1024 * 1024) as local:
                async def up() -> None:
                    while (msg := await q.get()) is not None:
                        await local.send(msg)
                    await local.close()

                up_task = asyncio.create_task(up())
                try:
                    async for msg in local:
                        await send({"t": "ws_msg", "id": pid, "data": msg if isinstance(msg, str) else ""})
                finally:
                    up_task.cancel()
                code = local.close_code or 1000
        except InvalidStatus as e:
            code = 4403 if e.response.status_code == 403 else 1011
        except ConnectionClosed as e:
            code = e.rcvd.code if e.rcvd else 1000
        except OSError:
            code = 1011
        finally:
            self.phones.pop(pid, None)
            with contextlib.suppress(Exception):
                await send({"t": "ws_close", "id": pid, "code": code})
