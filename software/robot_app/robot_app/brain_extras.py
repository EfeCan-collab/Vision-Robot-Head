"""Brain features for the desktop app:

* mDNS: the robot announces itself on the Wi-Fi as `_robothead._tcp`, so the
  app can list it without anyone typing an address.
* Pairing: the app asks to pair, the robot says a 4-digit code out loud (and
  shows it on the chat page and in its log), you type the code into the app,
  and the app receives the app key. No key copying.
* /robot-mcp: the robot's own MCP server, made reachable from the network
  through the brain (app key required), so Claude Desktop and other MCP
  clients can drive the robot.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import socket
import time
from dataclasses import dataclass, field

import httpx2
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

log = logging.getLogger(__name__)

SERVICE_TYPE = "_robothead._tcp.local."
PAIR_TTL_S = 120
PAIR_MAX_TRIES = 5
PAIR_MAX_FAILURES_PER_HOUR = 15  # stops guessing all 10,000 codes over many requests


# ------------------------------------------------------------------ mDNS ---
class Announcer:
    def __init__(self, name: str, port: int):
        self.name = name
        self.port = port
        self._zc = None
        self._info = None

    async def start(self) -> None:
        try:
            from zeroconf import ServiceInfo
            from zeroconf.asyncio import AsyncZeroconf
        except ImportError:
            log.warning("zeroconf not installed; the app won't find the robot automatically")
            return
        ip = _lan_ip()
        host = socket.gethostname()
        self._info = ServiceInfo(
            SERVICE_TYPE,
            f"{self.name}.{SERVICE_TYPE}",
            addresses=[socket.inet_aton(ip)],
            port=self.port,
            properties={"name": self.name, "v": "1"},
            server=f"{host}.local.",
        )
        self._zc = AsyncZeroconf()
        try:
            await self._zc.async_register_service(self._info, allow_name_change=True)
            log.info("announced %s on %s:%d", self.name, ip, self.port)
        except Exception:
            log.exception("mDNS announcement failed")

    async def stop(self) -> None:
        if self._zc:
            try:
                await self._zc.async_unregister_all_services()
                await self._zc.async_close()
            except Exception:
                pass


def _lan_ip() -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
        except OSError:
            return "127.0.0.1"


# --------------------------------------------------------------- pairing ---
@dataclass
class PairRequest:
    id: str
    device: str
    code: str
    created: float = field(default_factory=time.monotonic)
    tries: int = 0


class Pairing:
    def __init__(self, key: str, announce):
        self.key = key
        self.announce = announce  # async fn(code, device) that tells the user the code
        self.requests: dict[str, PairRequest] = {}
        self.failures: list[float] = []
        self._tasks: set[asyncio.Task] = set()  # wrong codes in the last hour, over all requests

    def _cleanup(self) -> None:
        now = time.monotonic()
        for rid in [r.id for r in self.requests.values() if now - r.created > PAIR_TTL_S]:
            del self.requests[rid]

    async def _announce(self, code: str, device: str) -> None:
        try:
            await self.announce(code, device)
        except Exception:
            log.exception("could not announce pairing code")

    def _locked(self) -> bool:
        now = time.monotonic()
        self.failures = [t for t in self.failures if now - t < 3600]
        return len(self.failures) >= PAIR_MAX_FAILURES_PER_HOUR

    async def start(self, request: Request):
        self._cleanup()
        if self._locked():
            return JSONResponse({"error": "too many wrong codes; pairing is paused for up to an hour"},
                                status_code=429)
        if len(self.requests) >= 5:
            return JSONResponse({"error": "too many pairing requests, wait a minute"}, status_code=429)
        body = await _json(request)
        device = "".join(c for c in str(body.get("device", "a computer")) if c.isprintable())[:40]
        req = PairRequest(secrets.token_hex(8), device, f"{secrets.randbelow(10000):04d}")
        self.requests[req.id] = req
        log.warning("PAIRING CODE for %s: %s", device, req.code)
        task = asyncio.create_task(self._announce(req.code, device))  # speaking takes seconds; answer now
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return JSONResponse({"pair_id": req.id, "expires_in": PAIR_TTL_S})

    def verify(self, body: dict) -> JSONResponse | None:
        """Checks a pairing code. None if it's right (and uses it up), else the error response."""
        self._cleanup()
        req = self.requests.get(str(body.get("pair_id", "")))
        if req is None:
            return JSONResponse({"error": "pairing expired, start again"}, status_code=404)
        if self._locked():
            return JSONResponse({"error": "too many wrong codes; pairing is paused for up to an hour"},
                                status_code=429)
        req.tries += 1
        if not secrets.compare_digest(str(body.get("code", "")).strip(), req.code):
            self.failures.append(time.monotonic())
            if req.tries >= PAIR_MAX_TRIES:
                del self.requests[req.id]
                return JSONResponse({"error": "too many wrong codes, start again"}, status_code=403)
            return JSONResponse({"error": "wrong code", "tries_left": PAIR_MAX_TRIES - req.tries}, status_code=403)
        del self.requests[req.id]
        return None

    async def finish(self, request: Request):
        error = self.verify(await _json(request))
        return error or JSONResponse({"key": self.key})


async def _json(request: Request) -> dict:
    try:
        body = await request.json()
        return body if isinstance(body, dict) else {}
    except Exception:
        return {}


# ------------------------------------------------------- robot MCP proxy ---
FORWARD_REQ = ("content-type", "accept", "mcp-session-id", "mcp-protocol-version", "last-event-id")
FORWARD_RESP = ("content-type", "mcp-session-id", "cache-control")


async def proxy_robot_mcp(request: Request, robot_url: str, robot_headers: dict) -> Response:
    """Streams one HTTP exchange to the robot's MCP server (POST, GET for SSE, DELETE)."""
    headers = {k: v for k, v in request.headers.items() if k.lower() in FORWARD_REQ}
    headers.update(robot_headers)
    body = await request.body()
    client = httpx2.AsyncClient(timeout=httpx2.Timeout(30.0, read=None))
    try:
        upstream = await client.send(
            client.build_request(request.method, robot_url, headers=headers, content=body or None),
            stream=True,
        )
    except httpx2.HTTPError as e:
        await client.aclose()
        return JSONResponse({"error": f"robot server unreachable: {e!r}"}, status_code=502)

    async def close():
        await upstream.aclose()
        await client.aclose()

    out_headers = {k: v for k, v in upstream.headers.items() if k.lower() in FORWARD_RESP}
    return StreamingResponse(upstream.aiter_raw(), status_code=upstream.status_code,
                             headers=out_headers, background=BackgroundTask(close))
