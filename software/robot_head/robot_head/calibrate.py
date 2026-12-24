"""Interactive servo calibration. Run on the Pi with the servo power connected.

  python -m robot_head calibrate            (real hardware)
  python -m robot_head calibrate --sim      (try it without hardware)

For each joint you nudge the servo and store the angle as center/min/max or
open/closed. Results go to calibration.json, which the server reads.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .head import load_calibration
from .link import FIRMWARE_LIMITS, SerialLink, SimLink
from .neck import DEFAULT_NECK_CAL, US_PER_DEG

HELP = """
commands:
  list                 show joints and stored values
  sel <joint>          select a joint (e.g. sel left_eye_x)
  + / -                nudge 1 degree      ++ / --  nudge 5 degrees
  go <deg>             move to an angle
  set <field>          store current angle as center|min|max|open|closed
  test                 sweep the selected joint between its stored values
  save                 write calibration.json
  home | relax | quit

neck trims (rods unhooked from the cranks, so a single leg can move freely):
  neck on | neck off   let the firmware drive the neck servos
  leg <1-6>            select a neck leg; it goes to its neutral pulse (90 deg + trim)
  + / -  ++ / --       with a leg selected: change its trim by 2 / 10 us until the crank is level
  yaw                  select the head yaw servo S7; + / - move its center by 1 / 5 deg
  When all six are level, set "enabled": true under "neck" and save.
"""


def _limit(sid: int, deg: float) -> float:
    lo, hi = FIRMWARE_LIMITS[sid]
    if not lo <= deg <= hi:
        print(f"  firmware limit for servo {sid} is {lo:.0f}-{hi:.0f} deg (change SERVOS[] in the .ino to widen)")
    return max(lo, min(hi, deg))


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="python -m robot_head calibrate")
    p.add_argument("--sim", action="store_true")
    p.add_argument("--serial", default="/dev/serial0")
    p.add_argument("--calibration", default="calibration.json")
    args = p.parse_args(argv)

    link = SimLink() if args.sim else SerialLink(args.serial)
    print("controller:", link.ping())
    cal = load_calibration(args.calibration)
    cal.pop("_comment", None)
    neck = cal.setdefault("neck", {})
    for k, v in DEFAULT_NECK_CAL.items():
        neck.setdefault(k, v if not isinstance(v, (list, dict)) else type(v)(v))
    link.home(500)
    joint, angle = None, 90.0
    leg = None  # 0..5 for a neck leg, "yaw" for S7

    def neck_send():
        if leg == "yaw":
            link.move({neck["yaw"]["id"]: float(neck["yaw"]["center"])}, 300)
        else:
            link.move({neck["ids"][leg]: 90.0 + neck["trim_us"][leg] / US_PER_DEG}, 300)
    print(HELP)
    while True:
        try:
            line = input(f"[{joint or '-'} {angle:.0f}°] > ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not line:
            continue
        cmd, *rest = line.split()
        try:
            if cmd == "list":
                for name, c in cal.items():
                    print(f"  {name:14s} {c}")
            elif cmd == "neck":
                print("  ", link.command(f"NECK {1 if rest and rest[0] == 'on' else 0}"))
                leg = None
            elif cmd == "leg":
                leg, joint = int(rest[0]) - 1, None
                if not 0 <= leg < 6:
                    raise ValueError("leg is 1-6")
                neck_send()
                print(f"  leg S{leg + 1} trim {neck['trim_us'][leg]} us")
            elif cmd == "yaw":
                leg, joint = "yaw", None
                neck_send()
                print(f"  yaw center {neck['yaw']['center']} deg")
            elif cmd in ("+", "-", "++", "--") and leg is not None:
                sign = 1 if cmd[0] == "+" else -1
                if leg == "yaw":
                    neck["yaw"]["center"] = round(neck["yaw"]["center"] + sign * (5 if len(cmd) == 2 else 1), 1)
                    print(f"  yaw center {neck['yaw']['center']} deg")
                else:
                    t = neck["trim_us"][leg] + sign * (10 if len(cmd) == 2 else 2)
                    neck["trim_us"][leg] = max(-200, min(200, t))
                    print(f"  leg S{leg + 1} trim {neck['trim_us'][leg]} us")
                neck_send()
            elif cmd == "sel":
                joint, leg = rest[0], None
                if joint == "neck":
                    raise ValueError("use neck on / leg <n> / yaw for the neck")
                c = cal[joint]
                angle = float(c.get("center", c.get("open", c.get("closed", 90))))
                link.move({c["id"]: angle}, 300)
            elif cmd in ("+", "-", "++", "--") and joint:
                step = (5 if len(cmd) == 2 else 1) * (1 if cmd[0] == "+" else -1)
                angle = _limit(cal[joint]["id"], angle + step)
                link.move({cal[joint]["id"]: angle}, 100)
            elif cmd == "go" and joint:
                angle = _limit(cal[joint]["id"], float(rest[0]))
                link.move({cal[joint]["id"]: angle}, 300)
            elif cmd == "set" and joint:
                cal[joint][rest[0]] = round(angle, 1)
                print(f"  {joint}.{rest[0]} = {angle:.1f}")
            elif cmd == "test" and joint:
                c = cal[joint]
                keys = [k for k in ("min", "center", "max", "closed", "open") if k in c]
                import time
                for k in keys + keys[::-1]:
                    link.move({c["id"]: c[k]}, 400)
                    time.sleep(0.6)
            elif cmd == "save":
                Path(args.calibration).write_text(json.dumps(cal, indent=2), encoding="utf-8")
                print(f"  saved {args.calibration}")
            elif cmd == "home":
                link.home(500)
            elif cmd == "relax":
                link.relax()
            elif cmd in ("quit", "exit", "q"):
                break
            else:
                print(HELP)
        except Exception as e:  # keep the session alive on typos
            print("  error:", e)
    try:
        link.command("NECK 0")
    except Exception:
        pass
    link.relax()
