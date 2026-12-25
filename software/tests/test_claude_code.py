"""The built-in Claude Code MCP server, with a stand-in `claude` command.

    python tests/test_claude_code.py      (Linux/macOS: the stand-in is a script)
"""

import json
import os
import sys
import tempfile
from pathlib import Path

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

HERE = Path(__file__).parent


async def main() -> None:
    root = Path(tempfile.mkdtemp())
    (root / "site").mkdir()
    env = dict(os.environ, PATH=f"{HERE / 'fixtures' / 'fake_bin'}{os.pathsep}{os.environ['PATH']}",
               CLAUDE_CODE_ROOT=str(root))
    params = StdioServerParameters(command=sys.executable, args=["-m", "robot_app", "mcp", "claude_code"],
                                   env=env, cwd=str(root))
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as s:
            await s.initialize()
            folders = json.loads((await s.call_tool("claude_code_folders", {})).content[0].text)
            assert folders["folders"] == ["site"], folders
            bad = await s.call_tool("claude_code_start", {"task": "x", "folder": "../.."})
            assert bad.is_error, "jobs must stay inside the projects folder"
            job = json.loads((await s.call_tool("claude_code_start", {"task": 'add "dark" mode',
                                                                      "folder": "site"})).content[0].text)
            for _ in range(50):
                st = json.loads((await s.call_tool("claude_code_status", {"job_id": job["job_id"]})).content[0].text)
                if st["state"] != "running":
                    break
                await anyio.sleep(0.1)
            assert st["state"] == "done" and st["result"] == "Added dark mode." and st["session_id"] == "s-123", st
            await s.call_tool("claude_code_start", {"task": "add tests", "continue_job": job["job_id"]})
            await anyio.sleep(1.5)
            done = (root / "site" / "DONE.txt").read_text()
            assert done.startswith("add tests |") and "--resume s-123" in done and "acceptEdits" in done, done
    print("OK: all checks passed")


if __name__ == "__main__":
    anyio.run(main)
