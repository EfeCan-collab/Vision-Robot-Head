"""Full system check without hardware or a real API key:

  fake Claude API  <-  brain (robot_app)  ->  robot server (--sim)
                              ^
                     laptop companion (stdio MCP 'notes')

The fake Claude API asks for a robot tool and a laptop tool; the test checks
both ran and that the results went back to "Claude". Then it sends a voice
utterance the way the robot's microphone listener does.

    python tests/test_brain_e2e.py
"""

import asyncio
import json
import os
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
from websockets.asyncio.client import connect

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE / "fixtures"))
from fake_claude import sse_body  # noqa: E402
API_PORT, ROBOT_PORT, BRAIN_PORT = 8798, 8799, 8797
PY = sys.executable

received: list[dict] = []


def reply(body: dict) -> dict:
    """Scripted 'Claude': decides from the conversation what to do next."""
    msgs = body["messages"]
    last = msgs[-1]
    content = last["content"]
    if isinstance(content, str) or (isinstance(content, list) and content and content[0].get("type") == "text"):
        text = content if isinstance(content, str) else content[0]["text"]
        if "microphone" in text:
            return {"stop_reason": "tool_use", "content": [
                {"type": "tool_use", "id": "v1", "name": "speak", "input": {"text": "I heard you!", "emotion": "happy"}}]}
        return {"stop_reason": "tool_use", "content": [
            {"type": "thinking", "thinking": "", "signature": "sig"},
            {"type": "tool_use", "id": "a1", "name": "look", "input": {"x": -0.5, "y": 0.1}},
            {"type": "tool_use", "id": "a2", "name": "save_note", "input": {"text": "buy milk"}},
            {"type": "tool_use", "id": "a3", "name": "speak", "input": {"text": "Saved it on your laptop.", "emotion": "happy"}},
            {"type": "tool_use", "id": "a4", "name": "snapshot", "input": {}}]}
    return {"stop_reason": "end_turn", "content": [{"type": "text", "text": "Done"}]}


async def messages(request: Request):
    body = await request.json()
    received.append(body)
    r = reply(body)
    msg = {"id": f"msg_{len(received)}", "type": "message", "role": "assistant",
           "model": body["model"], "stop_reason": r["stop_reason"], "stop_sequence": None,
           "content": r["content"], "usage": {"input_tokens": 1000, "output_tokens": 50}}
    if body.get("stream"):
        return Response(sse_body(msg), media_type="text/event-stream")
    return JSONResponse(msg)


async def main() -> None:
    tmp = Path(tempfile.mkdtemp())
    (tmp / "config.json").write_text(json.dumps({
        "api_key": "test-key",
        "robot": {"url": f"http://127.0.0.1:{ROBOT_PORT}/mcp", "token": "robot-token"},
    }))
    (tmp / "app_key.txt").write_text("app-key")
    (tmp / "companion.json").write_text(json.dumps({"mcpServers": {
        "notes": {"command": PY, "args": [str(HERE / "fixtures" / "notes_server.py")],
                  "env": {"NOTES_FILE": str(tmp / "note.txt")}}}}))

    api = uvicorn.Server(uvicorn.Config(Starlette(routes=[Route("/v1/messages", messages, methods=["POST"])]),
                                        host="127.0.0.1", port=API_PORT, log_level="warning"))
    api_task = asyncio.create_task(api.serve())

    env = dict(os.environ, ANTHROPIC_BASE_URL=f"http://127.0.0.1:{API_PORT}")
    procs = [subprocess.Popen([PY, "-m", "robot_head", "serve", "--sim", "--no-idle", "--host", "127.0.0.1",
                               "--port", str(ROBOT_PORT), "--token", "robot-token",
                               "--alarms-file", str(tmp / "alarms.json")], cwd=tmp)]
    time.sleep(3)
    procs.append(subprocess.Popen([PY, "-m", "robot_app", "brain", "--config", str(tmp / "config.json"),
                                   "--port", str(BRAIN_PORT)], env=env, cwd=tmp))
    time.sleep(4)
    procs.append(subprocess.Popen([PY, "-m", "robot_app", "companion", "--robot", f"127.0.0.1:{BRAIN_PORT}",
                                   "--key", "app-key", "--config", str(tmp / "companion.json"),
                                   "--name", "test-laptop", "--yes"], cwd=tmp))
    try:
        # wrong key is refused
        async with httpx2.AsyncClient() as http:
            r = await http.get(f"http://127.0.0.1:{BRAIN_PORT}/api/config?k=nope")
            assert r.status_code == 403, r.status_code

        async with connect(f"ws://127.0.0.1:{BRAIN_PORT}/ws?k=app-key") as ws:
            events = []

            async def wait_for(pred, timeout=30):
                end = time.monotonic() + timeout
                while time.monotonic() < end:
                    ev = json.loads(await asyncio.wait_for(ws.recv(), end - time.monotonic()))
                    events.append(ev)
                    if pred(ev):
                        return ev
                raise AssertionError(f"timed out; last events: {events[-5:]}")

            await wait_for(lambda e: e["type"] == "status" and any(t["name"] == "save_note" for t in e.get("tools", [])))
            print("laptop tools visible on the brain")
            await ws.send(json.dumps({"type": "chat", "text": "remember to buy milk"}))
            await wait_for(lambda e: e["type"] == "text" and e["text"] == "Done")
            live = [e for e in events if e["type"] == "text_delta"]
            final = next(e for e in events if e["type"] == "text" and e["text"] == "Done")
            assert live and "".join(e["text"] for e in live if e["id"] == final.get("id")) == "Done", live
            print("chat turn finished (reply streamed)")
            img = next((e for e in events if e["type"] == "image"), None)
            assert img and img["src"].startswith("data:image/png;base64,"), "laptop picture must reach the chat"
            print("picture from the laptop shown in the chat")

            async with httpx2.AsyncClient() as http:
                r = await http.post(f"http://127.0.0.1:{BRAIN_PORT}/api/utterance",
                                    headers={"X-App-Key": "app-key"}, json={"text": "hello robot"})
                assert r.status_code == 200
            await wait_for(lambda e: e["type"] == "tool_result" and e["name"] == "speak" and "spoke" in e["summary"]
                           and any(x.get("type") == "user" and x.get("voice") for x in events))
            status = await wait_for(lambda e: e["type"] == "status" and e.get("busy") is False and e.get("usage"))
            print("voice turn finished, cost estimate:", status["usage"]["cost_usd"])

        results = {b["tool_use_id"]: b for b in received[1]["messages"][2]["content"]}
        assert not results["a1"].get("is_error"), results["a1"]
        assert results["a2"]["content"][0]["text"] == "saved", results["a2"]
        assert not results["a3"].get("is_error"), results["a3"]
        assert (tmp / "note.txt").read_text() == "buy milk"
        assert "fallbacks" not in received[0], "Haiku must not get the fallbacks parameter"
        assert received[0]["model"] == "claude-haiku-5-5"
        print("OK: all checks passed")
    finally:
        for p in procs:
            p.terminate()
        api.should_exit = True
        await api_task


if __name__ == "__main__":
    asyncio.run(main())
