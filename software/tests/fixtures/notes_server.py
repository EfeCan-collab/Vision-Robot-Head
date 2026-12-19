"""A tiny stdio MCP server standing in for a laptop's MCP server in tests."""
import os
import sys

from mcp.server.mcpserver import MCPServer

mcp = MCPServer("notes")
OUT = os.environ.get("NOTES_FILE", "note.txt")


@mcp.tool()
def save_note(text: str) -> str:
    """Save a note on the laptop."""
    with open(OUT, "w", encoding="utf-8") as f:
        f.write(text)
    return "saved"


if __name__ == "__main__":
    mcp.run()
