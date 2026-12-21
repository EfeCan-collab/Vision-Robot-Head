"""Entry point for the packaged Windows app (RobotHead.exe).

  RobotHead.exe                      opens the desktop app (window)
  RobotHead.exe companion ...        terminal companion (old RobotHeadCompanion.exe)
  RobotHead.exe mcp robot ...        stdio MCP bridge, used by Claude Desktop
  RobotHead.exe mcp home_assistant   built-in MCP server, started by the app

It is built as a console program so the `mcp ...` modes get working stdin and
stdout pipes; when the app is opened by double-click, the console window that
Windows creates for it is hidden right away.
"""
import sys

from robot_app.cli import main


def _hide_own_console() -> None:
    """Hide the console only if it was created for us (double-click), not a terminal the user opened."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        k32 = ctypes.windll.kernel32
        procs = (ctypes.c_uint * 4)()
        if k32.GetConsoleProcessList(procs, 4) == 1:
            ctypes.windll.user32.ShowWindow(k32.GetConsoleWindow(), 0)  # SW_HIDE
    except Exception:
        pass


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(line_buffering=True)  # show progress lines right away in a console
        except Exception:
            pass
    args = sys.argv[1:]
    if not args or args[0].startswith("-") and args[0] not in ("-h", "--help"):
        args = ["app", *args]
    if args[0] == "app" and "--browser" not in args:
        _hide_own_console()
    try:
        main(args)
    finally:
        interactive = args[0] in ("companion", "chat", "tools") and sys.stdin and sys.stdin.isatty()
        if getattr(sys, "frozen", False) and interactive:
            input("\nPress Enter to close.")
