"""Entry point for the packaged laptop companion (RobotHeadCompanion.exe).

The .exe also starts the app's built-in MCP servers as child processes
(`RobotHeadCompanion.exe mcp home_assistant`), so route those through the CLI.
"""
import sys

from robot_app.cli import main

if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(line_buffering=True)  # show progress lines right away in the console
        except Exception:
            pass
    args = sys.argv[1:]
    if args[:1] != ["mcp"] and args[:1] != ["companion"]:
        args = ["companion", *args]
    try:
        main(args)
    finally:
        if getattr(sys, "frozen", False) and sys.stdin and sys.stdin.isatty() and args[:1] != ["mcp"]:
            input("\nPress Enter to close.")
