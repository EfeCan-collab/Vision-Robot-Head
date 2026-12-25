"""Desktop app check, without hardware or a real API key:

  desktop app (python -m robot_app app)  --pairs with-->  brain  ->  robot (--sim)
        |  lends 'notes' MCP                                  ^
        '-> Claude Desktop bridge (mcp robot) ----------------'

Steps: find the robot over mDNS (if the network allows it), pair with the
spoken code, set the API key through the app, add an MCP server on "this
computer" and check the robot sees its tools, run a tool from the laptop
with the approval card, connect Claude Desktop and list the robot's tools
through the stdio bridge it was given.

    python tests/test_desktop_e2e.py
"""

import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx2
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from websockets.asyncio.client import connect

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE / "fixtures"))
from fake_claude import sse_body  # noqa: E402
ROBOT_PORT, BRAIN_PORT, APP_PORT, API_PORT = 8789, 8788, 8787, 8786
PY = sys.executable
BRAIN = f"http://127.0.0.1:{BRAIN_PORT}"


async def fake_claude(request: Request):
    """Asks for the laptop's save_note tool once, then finishes."""
    body = await request.json()
    last = body["messages"][-1]["content"]
    done = isinstance(last, list) and last and last[0].get("type") == "tool_result"
    content = ([{"type": "text", "text": "Done"}] if done else
               [{"type": "tool_use", "id": "n1", "name": "save_note", "input": {"text": "from the app"}}])
    msg = {"id": "msg_1", "type": "message", "role": "assistant", "model": body["model"],
           "stop_reason": "end_turn" if done else "tool_use", "stop_sequence": None,
           "content": content, "usage": {"input_tokens": 100, "output_tokens": 10}}
    if body.get("stream"):
        return Response(sse_body(msg), media_type="text/event-stream")
    return JSONResponse(msg)


async def wait_ws(ws, pred, timeout=30, seen=None):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        ev = json.loads(await asyncio.wait_for(ws.recv(), end - time.monotonic()))
        if seen is not None:
            seen.append(ev)
        if pred(ev):
            return ev
    raise AssertionError("timed out waiting for an event")


async def poll(fn, timeout=30):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        got = await fn()
        if got:
            return got
        await asyncio.sleep(0.5)
    raise AssertionError("timed out")


async def main() -> None:
    tmp = Path(tempfile.mkdtemp())
    home = tmp / "home"
    (home / ".config").mkdir(parents=True)
    brain_dir = tmp / "brain"
    brain_dir.mkdir()
    (brain_dir / "config.json").write_text(json.dumps({
        "robot": {"url": f"http://127.0.0.1:{ROBOT_PORT}/mcp", "token": "robot-token"}}))
    (brain_dir / "app_key.txt").write_text("brain-key")

    env = dict(os.environ, HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"), APPDATA=str(home))
    env.pop("ANTHROPIC_API_KEY", None)
    env["ANTHROPIC_BASE_URL"] = f"http://127.0.0.1:{API_PORT}"
    api = uvicorn.Server(uvicorn.Config(Starlette(routes=[Route("/v1/messages", fake_claude, methods=["POST"])]),
                                        host="127.0.0.1", port=API_PORT, log_level="warning"))
    api_task = asyncio.create_task(api.serve())
    procs = [subprocess.Popen([PY, "-m", "robot_head", "serve", "--sim", "--no-idle", "--host", "127.0.0.1",
                               "--port", str(ROBOT_PORT), "--token", "robot-token",
                               "--alarms-file", str(tmp / "alarms.json")], cwd=tmp)]
    time.sleep(3)
    procs.append(subprocess.Popen([PY, "-m", "robot_app", "brain", "--config", str(brain_dir / "config.json"),
                                   "--port", str(BRAIN_PORT)], cwd=brain_dir, env=env))
    app = subprocess.Popen([PY, "-m", "robot_app", "app", "--no-open", "--port", str(APP_PORT)],
                           cwd=tmp, env=env, stdout=subprocess.PIPE, text=True)
    procs.append(app)
    try:
        url = app.stdout.readline().strip()
        key = re.search(r"k=([^&\s]+)", url).group(1)
        base = f"http://127.0.0.1:{APP_PORT}"
        H = {"X-App-Key": key}
        time.sleep(3)
        async with httpx2.AsyncClient(timeout=30) as c:
            assert (await c.get(base + "/")).status_code == 403, "the app page must need its key"
            page = await c.get(url)
            assert page.status_code == 200 and "Robot Head" in page.text

            # 1. mDNS discovery (multicast may be blocked in containers; only reported)
            found = []
            for _ in range(10):
                found = (await c.get(base + "/api/state", headers=H)).json()["discovered"]
                if found:
                    break
                await asyncio.sleep(0.5)
            print("mDNS discovery:", found or "nothing found (multicast blocked here?)")

            # 2. pairing: the brain says the code out loud; we read it from the chat-page notice
            async with connect(f"ws://127.0.0.1:{BRAIN_PORT}/ws?k=brain-key") as brain_ws:
                r = await c.post(base + "/api/pair/start", headers=H, json={"host": "127.0.0.1", "port": BRAIN_PORT})
                assert r.status_code == 200, r.text
                pair = r.json()
                bad = await c.post(base + "/api/pair/finish", headers=H,
                                   json={"host": "127.0.0.1", "port": BRAIN_PORT, "pair_id": pair["pair_id"],
                                         "code": "0000x"})
                assert bad.status_code != 200, "a wrong code must be refused"
                ev = await wait_ws(brain_ws, lambda e: e["type"] == "notice" and "Pairing code" in e["text"])
                code = ev["text"].rsplit(" ", 1)[-1]
            r = await c.post(base + "/api/pair/finish", headers=H,
                             json={"host": "127.0.0.1", "port": BRAIN_PORT, "pair_id": pair["pair_id"],
                                   "code": code, "name": pair.get("name")})
            assert r.status_code == 200, r.text
            state = json.loads((home / ".config" / "robothead" / "desktop.json").read_text())
            assert state["robot"]["key"] == "brain-key", "pairing must hand over the robot's key"
            print("paired with code", code)

            # 3. API key + model on the robot, through the app
            cfg = (await c.get(base + "/api/robot/config", headers=H)).json()["config"]
            assert not cfg.get("api_key"), cfg
            r = await c.put(base + "/api/robot/config", headers=H,
                            json={**cfg, "api_key": "sk-ant-test-1234", "model": "claude-haiku-5-5"})
            assert r.status_code == 200, r.text
            saved = json.loads((brain_dir / "config.json").read_text())
            assert saved["api_key"] == "sk-ant-test-1234" and saved["robot"]["token"] == "robot-token", saved
            cfg = (await c.get(base + "/api/robot/config", headers=H)).json()["config"]
            assert "sk-ant-test-1234" not in json.dumps(cfg), "the key must come back masked"
            r = await c.put(base + "/api/robot/config", headers=H, json={**cfg, "effort": "low"})
            saved = json.loads((brain_dir / "config.json").read_text())
            assert saved["api_key"] == "sk-ant-test-1234", "saving the masked form must keep the key"
            print("API key saved on the robot (shown masked)")

            st = (await c.get(base + "/api/state", headers=H)).json()
            assert st["background"] is True and st["phone_approval"] is True and st["autostart"]["supported"] is False
            await c.post(base + "/api/prefs", headers=H, json={"background": False})
            assert (await c.get(base + "/api/state", headers=H)).json()["background"] is False
            await c.post(base + "/api/prefs", headers=H, json={"background": True})
            assert (await c.post(base + "/api/show", headers=H)).status_code == 200

            # 4. an MCP server on this computer; the robot sees its tools
            notes = {"command": PY, "args": [str(HERE / "fixtures" / "notes_server.py")],
                     "env": {"NOTES_FILE": str(tmp / "note.txt")}}
            r = await c.put(base + "/api/local/mcp", headers=H, json={"notes": notes})
            assert r.status_code == 200

            async def linked():
                s = (await c.get(base + "/api/state", headers=H)).json()["local"]
                return s if s["linked"] and "save_note" in s["tools"] else None

            await poll(linked)
            async with connect(f"ws://127.0.0.1:{BRAIN_PORT}/ws?k=brain-key") as brain_ws, \
                    connect(f"ws://127.0.0.1:{APP_PORT}/ws?k={key}") as app_ws:
                await wait_ws(brain_ws, lambda e: e["type"] == "status"
                              and any(t["name"] == "save_note" for t in e.get("tools", [])))
                print("laptop MCP tools visible on the robot")
                await brain_ws.send(json.dumps({"type": "chat", "text": "note this"}))
                ask = await wait_ws(app_ws, lambda e: e["type"] == "approve")
                assert ask["name"] == "save_note" and ask["args"] == {"text": "from the app"}, ask
                await app_ws.send(json.dumps({"type": "approve", "id": ask["id"], "answer": "yes"}))
                await wait_ws(brain_ws, lambda e: e["type"] == "text" and e["text"] == "Done")
            assert (tmp / "note.txt").read_text() == "from the app"
            print("laptop tool ran after approval in the app window")

            # 4a. the window shows the phone app's page; its calls go through the app to the robot
            page = (await c.get(base + "/", params={"k": key})).text
            assert "<script>start();</script>" not in page and 'id="v-health"' in page and 'id="preset-list"' in page
            assert (await c.get(base + "/assets/head.webp")).headers["content-type"] == "image/webp"
            assert (await c.get(base + "/assets/desktop.html")).status_code == 404
            assert (await c.get(base + "/robot/api/notes")).status_code == 403  # needs the window's key
            assert (await c.post(base + "/robot/api/notes", headers=H, json={"text": "M3 screws"})).status_code == 200
            assert [n["text"] for n in (await c.get(base + "/robot/api/notes", headers=H)).json()] == ["M3 screws"]
            assert (await c.get(base + "/robot/api/calendar?from=2030-01-07&days=7", headers=H)).json()["events"] == []
            assert (await c.get(base + "/robot/api/health", headers=H)).json()["simulated"] is True
            for path in ("account/status", "pair/start", "notes/..%2Faccount/status"):
                assert (await c.get(base + "/robot/api/" + path, headers=H)).status_code == 404, path
            print("desktop window reaches the robot's notes, calendar and maintenance")

            # 4b. the phone app: page loads without a key, pairs with the spoken code
            page = await c.get(BRAIN + "/")
            assert page.status_code == 200 and "manifest.webmanifest" in page.text
            assert (await c.get(BRAIN + "/manifest.webmanifest")).json()["display"] == "standalone"
            assert (await c.get(BRAIN + "/icon-180.png")).headers["content-type"] == "image/png"
            assert (await c.get(BRAIN + "/api/account/status")).json() == {"has_accounts": False}
            async with connect(f"ws://127.0.0.1:{BRAIN_PORT}/ws?k=brain-key") as brain_ws:
                pid = (await c.post(BRAIN + "/api/pair/start", json={"device": "iPhone"})).json()["pair_id"]
                ev = await wait_ws(brain_ws, lambda e: e["type"] == "notice" and "Pairing code for iPhone" in e["text"])
                weak = await c.post(BRAIN + "/api/account/signup", json={
                    "pair_id": pid, "code": ev["text"][-4:], "username": "efe", "password": "short"})
                assert weak.status_code == 400, weak.text
                r = await c.post(BRAIN + "/api/account/signup", json={
                    "pair_id": pid, "code": ev["text"][-4:], "username": "Efe", "password": "robot-pass-1"})
                assert r.status_code == 200, r.text
                signup = r.json()
            assert signup["role"] == "owner" and signup["username"] == "efe"
            token = signup["token"]
            assert (await c.get(BRAIN + "/api/account/me", headers={"X-App-Key": token})).json()["username"] == "efe"
            assert (await c.get(BRAIN + "/api/config", headers={"X-App-Key": token})).status_code == 200
            stored = (brain_dir / "accounts.json").read_text()
            assert "robot-pass-1" not in stored and token not in stored, "passwords and tokens must be hashed"
            bad = await c.post(BRAIN + "/api/account/login", json={"username": "efe", "password": "nope-nope"})
            assert bad.status_code == 403
            r = await c.post(BRAIN + "/api/account/login", json={"username": "efe", "password": "robot-pass-1"})
            token2 = r.json()["token"]
            async with connect(f"ws://127.0.0.1:{BRAIN_PORT}/ws?k={token2}") as ws:
                await wait_ws(ws, lambda e: e["type"] == "status")
            await c.post(BRAIN + "/api/account/logout", headers={"X-App-Key": token2})
            assert (await c.get(BRAIN + "/api/config", headers={"X-App-Key": token2})).status_code == 403
            print("phone account: sign up with the spoken code, log in, log out")

            # 4c. approve a laptop tool from the phone; the card in the app window goes away
            async with connect(f"ws://127.0.0.1:{BRAIN_PORT}/ws?k=brain-key") as phone_ws, \
                    connect(f"ws://127.0.0.1:{APP_PORT}/ws?k={key}") as app_ws:
                await wait_ws(phone_ws, lambda e: e["type"] == "status")
                await phone_ws.send(json.dumps({"type": "chat", "text": "note this from the phone"}))
                card = await wait_ws(phone_ws, lambda e: e["type"] == "approve")
                assert card["name"] == "save_note" and card.get("computer"), card
                local = await wait_ws(app_ws, lambda e: e["type"] == "approve")
                await phone_ws.send(json.dumps({"type": "approve", "id": card["id"], "answer": "yes"}))
                await wait_ws(app_ws, lambda e: e["type"] == "approved" and e["id"] == local["id"])
                await wait_ws(phone_ws, lambda e: e["type"] == "text" and e["text"] == "Done")
            print("laptop tool approved from the phone; the app window's card closed")

            # 4d. answering in the app window closes the phone's card
            (tmp / "note.txt").unlink()
            async with connect(f"ws://127.0.0.1:{BRAIN_PORT}/ws?k=brain-key") as phone_ws, \
                    connect(f"ws://127.0.0.1:{APP_PORT}/ws?k={key}") as app_ws:
                await wait_ws(phone_ws, lambda e: e["type"] == "status")
                await phone_ws.send(json.dumps({"type": "chat", "text": "again"}))
                card = await wait_ws(phone_ws, lambda e: e["type"] == "approve")
                local = await wait_ws(app_ws, lambda e: e["type"] == "approve")
                await app_ws.send(json.dumps({"type": "approve", "id": local["id"], "answer": "no"}))
                gone = await wait_ws(phone_ws, lambda e: e["type"] == "approved" and e["id"] == card["id"])
                assert gone["answer"] == "cancelled", gone
                await wait_ws(phone_ws, lambda e: e["type"] == "text" and e["text"] == "Done")
            assert not (tmp / "note.txt").exists(), "a declined call must not run"
            print("declined in the app window; the phone's card closed")

            # 5. Claude Desktop: import + connect, then use the bridge it was given
            cd = home / ".config" / "Claude" / "claude_desktop_config.json"
            cd.parent.mkdir(parents=True)
            cd.write_text(json.dumps({"mcpServers": {"files": {"command": "npx", "args": ["x"], "disabled": True}}}))
            r = (await c.post(base + "/api/local/import-claude-desktop", headers=H)).json()
            assert r["added"] == ["files"], r
            r = await c.post(base + "/api/claude-desktop/connect", headers=H)
            assert r.status_code == 200, r.text
            entry = json.loads(cd.read_text())["mcpServers"]["robot-head"]
            assert "files" in json.loads(cd.read_text())["mcpServers"], "existing servers must be kept"
            assert list(cd.parent.glob("*.backup-*.json")), "a backup must be made"

        params = StdioServerParameters(command=entry["command"], args=entry["args"], env=env)
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as s:
                await s.initialize()
                names = {t.name for t in (await s.list_tools()).tools}
                assert {"look", "speak", "set_expression"} <= names, names
                res = await s.call_tool("set_expression", {"name": "happy"})
                assert not res.is_error, res
        print("Claude Desktop bridge lists", len(names), "robot tools and runs them")

        # 6. the app's own event socket (approval cards) accepts its key only
        async with connect(f"ws://127.0.0.1:{APP_PORT}/ws?k={key}") as ws:
            pass
        try:
            async with connect(f"ws://127.0.0.1:{APP_PORT}/ws?k=wrong") as ws:
                await ws.recv()
            raise AssertionError("wrong key accepted")
        except AssertionError:
            raise
        except Exception:
            pass
        print("OK: all checks passed")
    finally:
        for p in procs:
            p.terminate()
        api.should_exit = True
        await api_task


if __name__ == "__main__":
    asyncio.run(main())
