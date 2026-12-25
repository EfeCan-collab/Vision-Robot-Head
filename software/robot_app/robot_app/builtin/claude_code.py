"""Built-in MCP server that hands coding jobs to Claude Code on this computer.

From the phone: "Robot, have Claude Code add a dark mode to my website" ->
the robot calls claude_code_start, Claude Code works in the project folder
on the computer (with your own Claude Code login), and the robot reports back
with claude_code_status.

Needs Claude Code installed on the computer (`claude` on PATH). Settings
(environment variables, filled in by the desktop app's preset):
  CLAUDE_CODE_ROOT             projects folder; jobs may only run inside it (required)
  CLAUDE_CODE_PERMISSION_MODE  acceptEdits (default: edits files, no unapproved shell
                               commands), plan (read-only plans) or default
  CLAUDE_CODE_ALLOWED_TOOLS    extra tools to auto-approve, e.g. "Bash(npm test)"

  RobotHead.exe mcp claude_code      python -m robot_app mcp claude_code
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import shutil
import time
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

MODES = ("acceptEdits", "plan", "default")
MAX_JOBS = 20


class Job:
    def __init__(self, task: str, folder: Path, resume: str | None):
        self.id = secrets.token_hex(3)
        self.task, self.folder, self.resume = task, folder, resume
        self.started = time.time()
        self.finished: float | None = None
        self.proc: asyncio.subprocess.Process | None = None
        self.result: dict | None = None
        self.error: str | None = None

    def summary(self, full: bool = False) -> dict:
        state = "running" if self.finished is None else ("failed" if self.error else "done")
        out = {"job_id": self.id, "state": state, "folder": str(self.folder), "task": self.task[:200],
               "minutes": round(((self.finished or time.time()) - self.started) / 60, 1)}
        if self.result:
            text = str(self.result.get("result", ""))
            out["result"] = text if full else text[:600]
            out["cost_usd"] = self.result.get("total_cost_usd")
            out["session_id"] = self.result.get("session_id")
        if self.error:
            out["error"] = self.error[-1500:]
        return out


def build_server(root: Path, mode: str, allowed_tools: str) -> MCPServer:
    jobs: dict[str, Job] = {}
    mcp = MCPServer(
        "claude-code",
        instructions=(
            "Runs coding jobs with Claude Code on the user's computer. Jobs take minutes: start one with "
            "claude_code_start, tell the user it's running, and check it with claude_code_status when "
            "they ask. To follow up on a finished job, pass its job_id as continue_job. Folders are "
            f"relative to the projects folder {root}. Use claude_code_folders to see the projects."
        ),
    )

    def resolve(folder: str) -> Path:
        path = (root / folder).resolve() if folder else root
        if path != root and root not in path.parents:
            raise ToolError(f"folder must be inside the projects folder {root}")
        if not path.is_dir():
            raise ToolError(f"no such folder: {path}")
        return path

    async def run(job: Job) -> None:
        exe = shutil.which("claude")
        if not exe:
            job.error = "Claude Code isn't installed on this computer (no `claude` command)."
            job.finished = time.time()
            return
        cmd = [exe, "-p", "--output-format", "json", "--permission-mode", mode]
        if allowed_tools:
            cmd += ["--allowedTools", allowed_tools]
        if job.resume:
            cmd += ["--resume", job.resume]
        try:
            # the task goes in on stdin, so quotes and newlines need no escaping
            job.proc = await asyncio.create_subprocess_exec(
                *cmd, cwd=job.folder, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            out, err = await job.proc.communicate(job.task.encode("utf-8"))
            text = out.decode("utf-8", "replace").strip()
            try:
                job.result = json.loads(text.splitlines()[-1]) if text else None
            except json.JSONDecodeError:
                job.result = {"result": text}
            if job.proc.returncode != 0 or (job.result or {}).get("is_error"):
                job.error = (err.decode("utf-8", "replace") or str((job.result or {}).get("result", ""))
                             or f"exit code {job.proc.returncode}")
        except Exception as e:  # noqa: BLE001 - report anything to the user
            job.error = repr(e)
        finally:
            job.finished = time.time()

    @mcp.tool()
    async def claude_code_folders() -> str:
        """Lists the project folders Claude Code can work in."""
        names = sorted(p.name for p in root.iterdir() if p.is_dir() and not p.name.startswith("."))
        return json.dumps({"projects_folder": str(root), "folders": names[:200]}, ensure_ascii=False)

    @mcp.tool()
    async def claude_code_start(task: str, folder: str = "", continue_job: str = "") -> str:
        """Starts a Claude Code job and returns at once with a job_id. task: what to do, in plain words
        (include file names, how to test). folder: project folder name inside the projects folder.
        continue_job: job_id of an earlier job to continue its conversation."""
        if not task.strip():
            raise ToolError("task is empty")
        resume = None
        if continue_job:
            prev = jobs.get(continue_job)
            if not prev or not (prev.result or {}).get("session_id"):
                raise ToolError("that job can't be continued (unknown or has no session yet)")
            resume, path = prev.result["session_id"], prev.folder
        else:
            path = resolve(folder)
        if sum(1 for j in jobs.values() if j.finished is None) >= 3:
            raise ToolError("3 Claude Code jobs are already running; wait for one to finish")
        job = Job(task, path, resume)
        jobs[job.id] = job
        for old in sorted(jobs.values(), key=lambda j: j.started)[:-MAX_JOBS]:
            if old.finished:
                jobs.pop(old.id, None)
        asyncio.ensure_future(run(job))
        return json.dumps({"job_id": job.id, "state": "running", "folder": str(path),
                           "note": "Claude Code is working; check back with claude_code_status."})

    @mcp.tool()
    async def claude_code_status(job_id: str = "") -> str:
        """Shows one job (with Claude Code's full final answer) or, without job_id, all recent jobs."""
        if job_id:
            job = jobs.get(job_id)
            if not job:
                raise ToolError(f"no job {job_id}")
            return json.dumps(job.summary(full=True), ensure_ascii=False)
        return json.dumps([j.summary() for j in sorted(jobs.values(), key=lambda j: -j.started)],
                          ensure_ascii=False)

    @mcp.tool()
    async def claude_code_stop(job_id: str) -> str:
        """Stops a running job."""
        job = jobs.get(job_id)
        if not job or job.finished is not None:
            raise ToolError("no running job with that id")
        if job.proc and job.proc.returncode is None:
            job.proc.terminate()
        return f"stopping job {job_id}"

    return mcp


def main(argv: list[str] | None = None) -> None:
    root_s = os.environ.get("CLAUDE_CODE_ROOT", "")
    if not root_s:
        raise SystemExit("CLAUDE_CODE_ROOT is not set (the projects folder Claude Code may work in)")
    root = Path(os.path.expanduser(root_s)).resolve()
    if not root.is_dir():
        raise SystemExit(f"CLAUDE_CODE_ROOT {root} is not a folder")
    mode = os.environ.get("CLAUDE_CODE_PERMISSION_MODE", "acceptEdits")
    if mode not in MODES:
        raise SystemExit(f"CLAUDE_CODE_PERMISSION_MODE must be one of {', '.join(MODES)}")
    build_server(root, mode, os.environ.get("CLAUDE_CODE_ALLOWED_TOOLS", "")).run()
