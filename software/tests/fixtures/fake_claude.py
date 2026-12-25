"""Turns a scripted Messages API reply into the server-sent events the SDK
expects when it streams (`"stream": true`)."""

import json


def sse_body(msg: dict) -> str:
    out = []

    def ev(kind: str, data: dict) -> None:
        out.append(f"event: {kind}\ndata: {json.dumps({'type': kind, **data})}\n\n")

    usage = msg.get("usage") or {"input_tokens": 1, "output_tokens": 1}
    ev("message_start", {"message": {**msg, "content": [], "stop_reason": None,
                                     "usage": {"input_tokens": usage.get("input_tokens", 1), "output_tokens": 0}}})
    for i, block in enumerate(msg["content"]):
        t = block["type"]
        if t == "text":
            ev("content_block_start", {"index": i, "content_block": {"type": "text", "text": ""}})
            text = block["text"]
            for j in range(0, len(text), 8):
                ev("content_block_delta", {"index": i, "delta": {"type": "text_delta", "text": text[j:j + 8]}})
        elif t == "thinking":
            ev("content_block_start", {"index": i, "content_block": {"type": "thinking", "thinking": "", "signature": ""}})
            ev("content_block_delta", {"index": i, "delta": {"type": "thinking_delta", "thinking": block.get("thinking", "")}})
            ev("content_block_delta", {"index": i, "delta": {"type": "signature_delta", "signature": block.get("signature", "")}})
        elif t == "tool_use":
            ev("content_block_start", {"index": i, "content_block": {"type": "tool_use", "id": block["id"],
                                                                     "name": block["name"], "input": {}}})
            ev("content_block_delta", {"index": i, "delta": {"type": "input_json_delta",
                                                             "partial_json": json.dumps(block["input"])}})
        ev("content_block_stop", {"index": i})
    ev("message_delta", {"delta": {"stop_reason": msg["stop_reason"], "stop_sequence": None},
                         "usage": {"output_tokens": usage.get("output_tokens", 1)}})
    ev("message_stop", {})
    return "".join(out)
