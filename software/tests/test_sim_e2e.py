"""End-to-end check without hardware or an API key.

Starts the robot server in simulator mode, connects the PC app's MCP hub to it,
and drives the agent loop with canned Claude responses (mocked HTTP), so the
real SDK request building is exercised.

    python tests/test_sim_e2e.py
"""

import json
from pathlib import Path
import subprocess
import tempfile
import sys
import time

import anyio
import httpx2

sys.path.insert(0, str(Path(__file__).parent / "fixtures"))
from fake_claude import sse_body  # noqa: E402
from anthropic import AsyncAnthropic

from robot_app.agent import Agent
from robot_app.config import AppConfig, ServerConfig
from robot_app.mcp_hub import McpHub

PORT = 8799
TOKEN = "test-token"

SCRIPT = [
    {"stop_reason": "tool_use", "content": [
        {"type": "thinking", "thinking": "", "signature": "sig"},
        {"type": "tool_use", "id": "t1", "name": "look", "input": {"x": 0.5, "y": -0.2}},
        {"type": "tool_use", "id": "t2", "name": "capture_image", "input": {}},
        {"type": "tool_use", "id": "t3", "name": "set_expression", "input": {"name": "nope"}},
        {"type": "tool_use", "id": "t4", "name": "speak", "input": {"text": "Hello there"}},
    ]},
    {"stop_reason": "end_turn", "content": [{"type": "text", "text": "Done"}]},
]


async def main() -> None:
    sent = []

    def handler(request):
        body = json.loads(request.content)
        sent.append(body)
        step = SCRIPT[len(sent) - 1]
        msg = {
            "id": f"msg_{len(sent)}", "type": "message", "role": "assistant", "model": body["model"],
            "stop_reason": step["stop_reason"], "stop_sequence": None, "content": step["content"],
            "usage": {"input_tokens": 1, "output_tokens": 1}}
        if body.get("stream"):
            return httpx2.Response(200, text=sse_body(msg), headers={"content-type": "text/event-stream"})
        return httpx2.Response(200, json=msg)

    class UI:
        def text(self, t): print("text:", t)
        def tool_call(self, s, n, a): print("call:", s, n, a)
        def tool_result(self, n, ok, s): print("result:", n, ok, s)
        def notice(self, t): print("notice:", t)
        async def approve(self, s, n, a): return True

    cfg = AppConfig(servers=[ServerConfig(
        name="robot-head", url=f"http://127.0.0.1:{PORT}/mcp",
        headers={"Authorization": f"Bearer {TOKEN}"}, require_approval=False)])
    async with McpHub(cfg.servers) as hub:
        assert hub.status["robot-head"].startswith("connected"), hub.status
        client = AsyncAnthropic(api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)))
        await Agent(cfg, hub, UI(), client=client).send("look right")

    results = {r["tool_use_id"]: r for r in sent[1]["messages"][2]["content"]}
    assert not results["t1"].get("is_error")
    assert results["t2"]["content"][0]["type"] == "image"
    assert results["t3"]["is_error"] and "choose from" in results["t3"]["content"][0]["text"]
    assert not results["t4"].get("is_error")
    assert sent[1]["messages"][1]["content"][0]["type"] == "thinking"  # thinking replayed unchanged
    print("OK: all checks passed")


if __name__ == "__main__":
    server = subprocess.Popen([sys.executable, "-m", "robot_head", "serve", "--sim", "--no-idle",
                               "--host", "127.0.0.1", "--port", str(PORT), "--token", TOKEN],
                              cwd=tempfile.mkdtemp())  # not software/, where the source folder would shadow the package
    try:
        time.sleep(3)
        anyio.run(main)
    finally:
        server.terminate()
