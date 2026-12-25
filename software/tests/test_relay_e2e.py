"""Phone -> Cloudflare relay -> robot, with the relay running locally in wrangler.

  phone (this test)  ->  relay (wrangler dev)  ->  brain  ->  robot (--sim)

Needs Node.js and `npm install` in /relay (wrangler). Run from the repo:
    python software/tests/test_relay_e2e.py
"""

import asyncio
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx2
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

HERE = Path(__file__).parent
RELAY_DIR = HERE.parent.parent / "relay"
sys.path.insert(0, str(HERE / "fixtures"))
from fake_claude import sse_body  # noqa: E402

ROBOT_PORT, BRAIN_PORT, RELAY_PORT, API_PORT = 8779, 8778, 8777, 8776
PY = sys.executable
RELAY = f"http://127.0.0.1:{RELAY_PORT}"


async def fake_claude(request: Request):
    body = await request.json()
    msg = {"id": "m1", "type": "message", "role": "assistant", "model": body["model"], "stop_reason": "end_turn",
           "stop_sequence": None, "content": [{"type": "text", "text": "Merhaba, buradayım!"}],
           "usage": {"input_tokens": 10, "output_tokens": 5}}
    return Response(sse_body(msg), media_type="text/event-stream")


async def wait_ws(ws, pred, timeout=30):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        ev = json.loads(await asyncio.wait_for(ws.recv(), end - time.monotonic()))
        if pred(ev):
            return ev
    raise AssertionError("timed out")


async def main() -> None:
    if not (RELAY_DIR / "node_modules").exists() or not shutil.which("npx"):
        print("SKIP: run `npm install` in relay/ first (needs Node.js)")
        return
    tmp = Path(tempfile.mkdtemp())
    (tmp / "config.json").write_text(json.dumps({
        "api_key": "test", "relay": {"url": RELAY},
        "robot": {"url": f"http://127.0.0.1:{ROBOT_PORT}/mcp", "token": "t"}}))
    (tmp / "app_key.txt").write_text("brain-key")
    env = dict(os.environ, ANTHROPIC_BASE_URL=f"http://127.0.0.1:{API_PORT}")

    api = uvicorn.Server(uvicorn.Config(Starlette(routes=[Route("/v1/messages", fake_claude, methods=["POST"])]),
                                        host="127.0.0.1", port=API_PORT, log_level="warning"))
    api_task = asyncio.create_task(api.serve())
    procs = [subprocess.Popen(["npx", "wrangler", "dev", "--port", str(RELAY_PORT), "--ip", "127.0.0.1",
                               "--persist-to", str(tmp / "wrangler")], cwd=RELAY_DIR,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True),
             subprocess.Popen([PY, "-m", "robot_head", "serve", "--sim", "--no-idle", "--host", "127.0.0.1",
                               "--port", str(ROBOT_PORT), "--token", "t", "--alarms-file", str(tmp / "a.json")],
                              cwd=tmp)]
    try:
        async with httpx2.AsyncClient(timeout=30) as c:
            for _ in range(60):
                try:
                    if (await c.get(RELAY + "/")).status_code == 200:
                        break
                except httpx2.HTTPError:
                    pass
                await asyncio.sleep(1)
            robot_id = None
            # robot offline: friendly page
            assert (await c.get(RELAY + "/r/abcdefghijklmnop1234/")).status_code == 503

            procs.append(subprocess.Popen([PY, "-m", "robot_app", "brain", "--config", str(tmp / "config.json"),
                                           "--port", str(BRAIN_PORT)], cwd=tmp, env=env))
            for _ in range(30):
                if (tmp / "relay.json").exists():
                    break
                await asyncio.sleep(0.5)
            ident = json.loads((tmp / "relay.json").read_text())
            robot_id = ident["robot_id"]
            base = f"{RELAY}/r/{robot_id}"
            for _ in range(30):
                r = await c.get(base + "/")
                if r.status_code == 200:
                    break
                await asyncio.sleep(1)
            assert r.status_code == 200 and "<html" in r.text, r.status_code
            assert (await c.get(f"{RELAY}/r/{robot_id}", follow_redirects=False)).status_code == 301
            icon = await c.get(base + "/icon-180.png")
            assert icon.content == (HERE.parent / "robot_app/robot_app/web/icon-180.png").read_bytes()
            print("phone page and icons served through the relay")

            st = (await c.get(base + "/api/relay", headers={"X-App-Key": "brain-key"})).json()
            assert st["connected"] and st["link"] == base + "/", st
            assert (await c.get(base + "/api/relay")).status_code == 403

            # sign up through the relay (the code is read on the robot's own page)
            async with connect(f"ws://127.0.0.1:{BRAIN_PORT}/ws?k=brain-key") as local:
                pid = (await c.post(base + "/api/pair/start", json={"device": "iPhone"})).json()["pair_id"]
                ev = await wait_ws(local, lambda e: e["type"] == "notice" and "Pairing code" in e["text"])
            r = await c.post(base + "/api/account/signup", json={"pair_id": pid, "code": ev["text"][-4:],
                                                                 "username": "efe", "password": "robot-pass-1"})
            assert r.status_code == 200, r.text
            token = r.json()["token"]
            print("signed up through the relay")

            # chat through the relay, streamed
            t0 = time.monotonic()
            async with connect(f"ws://127.0.0.1:{RELAY_PORT}/r/{robot_id}/ws?k={token}") as ws:
                await wait_ws(ws, lambda e: e["type"] == "status")
                t_open = time.monotonic() - t0
                t1 = time.monotonic()
                await ws.send(json.dumps({"type": "chat", "text": "selam"}))
                first = await wait_ws(ws, lambda e: e["type"] == "text_delta")
                print(f"  open {t_open:.2f}s, first words {time.monotonic() - t1:.2f}s after sending")
                await wait_ws(ws, lambda e: e["type"] == "text" and e["text"] == "Merhaba, buradayım!")
            print(f"chat through the relay works, streamed ({first['text']!r}...), {time.monotonic() - t0:.2f}s")

            # a bad token is refused through the relay too
            try:
                async with connect(f"ws://127.0.0.1:{RELAY_PORT}/r/{robot_id}/ws?k=nope") as ws:
                    await ws.recv()
                raise AssertionError("bad token accepted")
            except AssertionError:
                raise
            except Exception as e:
                code = getattr(getattr(e, "rcvd", None), "code", None)
                assert code == 4403 or isinstance(e, InvalidStatus), repr(e)

            # someone else can't take over this robot id
            try:
                async with connect(f"ws://127.0.0.1:{RELAY_PORT}/r/{robot_id}/_robot",
                                   additional_headers={"Authorization": "Bearer " + "x" * 40}):
                    pass
                raise AssertionError("robot id taken over")
            except InvalidStatus as e:
                assert e.response.status_code == 403
            print("relay refuses bad tokens and other robots")
        print("OK: all checks passed")
    finally:
        os.killpg(procs[0].pid, signal.SIGTERM)  # wrangler and its workerd child
        for p in procs[1:]:
            p.terminate()
        api.should_exit = True
        await api_task


if __name__ == "__main__":
    asyncio.run(main())
