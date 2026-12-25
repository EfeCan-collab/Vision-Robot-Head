"""The Claude conversation loop.

A manual tool loop (instead of the SDK's tool runner) so that every tool call
from an MCP server on your PC can be shown to you and approved first.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any, Protocol

from anthropic import AsyncAnthropic
from anthropic.lib.tools import ToolError

from .assistant import Assistant
from .config import AppConfig
from .mcp_hub import McpHub

log = logging.getLogger(__name__)

FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Models that support server-side fallback when a safety classifier declines.
# (Haiku doesn't; for it we just report the refusal.)
FALLBACK_MODELS = ("claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2", "claude-fable-5-1", "claude-opus-5")

# Shown in the app's model picker. USD per million tokens: input, output, cache read.
# Used only for the app's running cost estimate; check the Claude Console for real billing.
MODELS = [
    {"id": "claude-haiku-5-5", "label": "Haiku 5.5 (cheapest, ~$1-3/month)", "price": [0.10, 0.50, 0.01]},
    {"id": "claude-sonnet-5-5", "label": "Sonnet 5.5 (smarter)", "price": [2.0, 10.0, 0.10]},
    {"id": "claude-opus-5-5", "label": "Opus 5.5 (smartest)", "price": [4.0, 20.0, 0.20]},
]


class AgentUI(Protocol):
    def text(self, text: str) -> None: ...
    def tool_call(self, server: str, name: str, args: dict) -> None: ...
    def tool_result(self, name: str, ok: bool, summary: str) -> None: ...
    def notice(self, text: str) -> None: ...
    async def approve(self, server: str, name: str, args: dict) -> bool: ...


class Agent:
    def __init__(self, cfg: AppConfig, hub: McpHub, ui: AgentUI, client: AsyncAnthropic | None = None,
                 assistant: Assistant | None = None):
        self.cfg = cfg
        self.hub = hub
        self.ui = ui
        # No api_key in config -> the SDK reads ANTHROPIC_API_KEY (or an `ant auth login` profile).
        self.client = client or (AsyncAnthropic(api_key=cfg.api_key) if cfg.api_key else AsyncAnthropic())
        self.messages: list[dict[str, Any]] = []
        self.always_allowed: set[str] = set()
        self.usage = {"input": 0, "cache_read": 0, "cache_write": 0, "output": 0, "cost_usd": 0.0}
        self.assistant = assistant
        self._photo_ids: set[str] = set()  # tool calls whose result is a photo from the robot's camera

    @property
    def system(self) -> str:
        """Built for every request, because the owner can change the profile and memories mid-conversation."""
        parts = [self.cfg.system_prompt, self.hub.server_notes(), self.assistant.prompt() if self.assistant else ""]
        return "\n\n".join(p for p in parts if p)

    def reset(self) -> None:
        self.messages.clear()

    def forget_photos(self) -> None:
        """Removes the camera's photos from the conversation (the owner switched the camera off)."""
        for message in self.messages:
            if message["role"] != "user" or isinstance(message["content"], str):
                continue
            for block in message["content"]:
                if block.get("tool_use_id") in self._photo_ids:
                    block["content"] = "[photo removed: the owner switched the camera off]"
        self._photo_ids.clear()

    def _count(self, response) -> None:
        """Running token and cost estimate for this session (cache writes at 125% of input)."""
        u = response.usage
        price = next((m["price"] for m in MODELS if self.cfg.model.startswith(m["id"])), None)
        inp, out = u.input_tokens or 0, u.output_tokens or 0
        cr = getattr(u, "cache_read_input_tokens", 0) or 0
        cw = getattr(u, "cache_creation_input_tokens", 0) or 0
        self.usage["input"] += inp
        self.usage["output"] += out
        self.usage["cache_read"] += cr
        self.usage["cache_write"] += cw
        if price:
            pin, pout, pcache = price
            self.usage["cost_usd"] += (inp * pin + cr * pcache + cw * pin * 1.25 + out * pout) / 1e6

    async def look_around(self) -> None:
        """Nobody spoke: the robot looks through its camera and comments only if it's worth it."""
        start = len(self.messages)
        await self.send("(Nobody spoke. You are looking around by yourself: take one photo with capture_image. "
                        "If something is new, funny or worth caring about, say one short sentence with speak. "
                        "If nobody is there or nothing changed, stay silent.)", from_owner=False)
        spoke = any(getattr(b, "type", "") == "tool_use" and b.name == "speak"
                    for m in self.messages[start:] if m["role"] == "assistant" for b in m["content"])
        if not spoke:
            del self.messages[start:]  # nothing happened, so it shouldn't cost anything later

    async def send(self, user_text: str, from_owner: bool = True) -> None:
        """Runs one user turn to completion, calling tools as Claude asks."""
        turn_start = len(self.messages)
        if self.assistant:
            user_text = f"[{datetime.now():%A %Y-%m-%d %H:%M}] {user_text}"
            if from_owner:
                self.assistant.turn += 1
        self.messages.append({"role": "user", "content": user_text})

        extra = {}
        if self.cfg.model.startswith(FALLBACK_MODELS):
            # retry on a substitute model if a safety classifier declines
            extra = {"betas": [FALLBACK_BETA], "fallbacks": "default"}

        delta = getattr(self.ui, "text_delta", None)
        for _ in range(self.cfg.max_steps):
            # Streamed, so the words show up on the phone while Claude is still writing.
            async with self.client.beta.messages.stream(
                model=self.cfg.model,
                max_tokens=self.cfg.max_tokens,
                system=self.system,
                messages=self.messages,
                tools=self.hub.tool_params(),
                thinking={"type": "adaptive"},
                output_config={"effort": self.cfg.effort},
                cache_control={"type": "ephemeral"},  # caches tools + system + history between calls
                **extra,
            ) as stream:
                if delta:
                    async for event in stream:
                        if event.type == "text":
                            delta(event.text)
                response = await stream.get_final_message()
            self._count(response)

            if response.stop_reason == "refusal":
                # Drop the declined turn so the conversation stays usable.
                del self.messages[turn_start:]
                if hasattr(self.ui, "text_cancel"):
                    self.ui.text_cancel()
                self.ui.notice("Claude declined this request. Try rephrasing it.")
                return

            # Keep the whole content (thinking blocks included) exactly as returned.
            self.messages.append({"role": "assistant", "content": response.content})
            for block in response.content:
                if block.type == "text" and block.text.strip():
                    self.ui.text(block.text)

            if response.stop_reason == "max_tokens":
                self.ui.notice("Reply was cut off (max_tokens). Raise max_tokens in config.json if this repeats.")
                if any(b.type == "tool_use" for b in response.content):
                    del self.messages[turn_start:]
                return
            if response.stop_reason != "tool_use":
                return

            results = []
            for block in response.content:
                if block.type == "tool_use":
                    results.append(await self._run_tool(block))
            self.messages.append({"role": "user", "content": results})

        self.ui.notice(f"Stopped after {self.cfg.max_steps} tool steps in one turn "
                       "(raise max_steps in config.json for longer jobs). Say 'continue' to go on.")

    async def _run_tool(self, block) -> dict:
        args = block.input if isinstance(block.input, dict) else {}
        hub_tool = self.hub.tools.get(block.name)
        if hub_tool is None:
            return _error(block.id, f"Unknown tool {block.name!r}.")

        self.ui.tool_call(hub_tool.server, block.name, args)
        if hub_tool.require_approval and block.name not in self.always_allowed:
            if not await self.ui.approve(hub_tool.server, block.name, args):
                self.ui.tool_result(block.name, False, "declined by user")
                return _error(block.id, "The user declined this tool call.")

        try:
            content = await hub_tool.tool.call(args)
        except ToolError as e:  # the MCP server reported an error
            self.ui.tool_result(block.name, False, str(e)[:200])
            return {"type": "tool_result", "tool_use_id": block.id, "content": e.content, "is_error": True}
        except Exception as e:  # bad arguments, server gone, unsupported content, ...
            log.exception("tool %s failed", block.name)
            self.ui.tool_result(block.name, False, repr(e)[:200])
            return _error(block.id, f"Tool failed: {e!r}")

        self.ui.tool_result(block.name, True, _summary(content))
        if block.name == "capture_image" and hub_tool.server == "robot-head":
            self._photo_ids.add(block.id)
        show = getattr(self.ui, "tool_image", None)
        if show and isinstance(content, list):  # e.g. a SolidWorks screenshot or a camera photo
            for b in content:
                src = b.get("source") if isinstance(b, dict) and b.get("type") == "image" else None
                if src and src.get("type") == "base64":
                    show(block.name, src.get("media_type", "image/png"), src.get("data", ""))
        return {"type": "tool_result", "tool_use_id": block.id, "content": content}


def _error(tool_use_id: str, text: str) -> dict:
    return {"type": "tool_result", "tool_use_id": tool_use_id, "content": text, "is_error": True}


def _summary(content: Any) -> str:
    if isinstance(content, str):
        return content[:200]
    parts = []
    for b in content or []:
        if b.get("type") == "text":
            parts.append(b["text"][:200])
        else:
            parts.append(f"[{b.get('type')}]")
    return " ".join(parts)[:200] or json.dumps(content)[:200]
