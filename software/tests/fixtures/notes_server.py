"""A tiny stdio MCP server standing in for a laptop's MCP server in tests."""
import os
import sys

from mcp.server.mcpserver import Image, MCPServer

# 1x1 transparent PNG
PIXEL = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                      "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")

mcp = MCPServer("notes")
OUT = os.environ.get("NOTES_FILE", "note.txt")


@mcp.tool()
def save_note(text: str) -> str:
    """Save a note on the laptop."""
    with open(OUT, "w", encoding="utf-8") as f:
        f.write(text)
    return "saved"


@mcp.tool()
def snapshot() -> Image:
    """A picture from the laptop (stands in for a CAD screenshot)."""
    return Image(data=PIXEL, format="png")


if __name__ == "__main__":
    mcp.run()
