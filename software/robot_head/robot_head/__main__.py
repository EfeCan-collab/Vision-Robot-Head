import sys


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "serve"
    rest = sys.argv[2:]
    if cmd == "serve":
        from .server import main as run
    elif cmd == "calibrate":
        from .calibrate import main as run
    else:
        print("usage: python -m robot_head [serve|calibrate] [options]   (add --help after a command)")
        sys.exit(2)
    run(rest)


if __name__ == "__main__":
    main()
