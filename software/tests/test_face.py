"""Face check without hardware: every expression, gesture and extreme pose on
the simulated controller, with the default calibration.

    python tests/test_face.py
"""

from unittest import mock

from robot_head.head import EXPRESSIONS, GESTURES, NECK_GESTURES, Head, load_calibration
from robot_head.link import FIRMWARE_LIMITS, FIRST_NECK_ID, NUM_SERVOS, LinkError, SimLink
from robot_head.neck import check, ik


class RecordingLink(SimLink):
    def __init__(self):
        super().__init__()
        self.sent = []

    def command(self, line, timeout=1.0):
        self.sent.append(line)
        return super().command(line, timeout)


def main() -> None:
    cal = load_calibration(None)
    cal.pop("_comment")
    neck_cal = cal["neck"]
    assert neck_cal["enabled"] is False  # never on before the trims are measured
    face = {k: v for k, v in cal.items() if k != "neck"}
    ids = sorted(c["id"] for c in face.values())
    assert ids == list(range(FIRST_NECK_ID)), ids  # every face servo exactly once, no neck
    for name, c in face.items():
        lo, hi = FIRMWARE_LIMITS[c["id"]]
        for k in ("center", "min", "max", "open", "closed"):
            if k in c:
                assert lo <= c[k] <= hi, (name, k, c[k], lo, hi)

    link = RecordingLink()
    head = Head(link, cal)
    with mock.patch("time.sleep"):
        for e in EXPRESSIONS:
            head.expression(e, 1.0)
        for g in GESTURES:
            if g in NECK_GESTURES:
                try:
                    head.gesture(g)
                    raise AssertionError("neck gesture ran with the neck off")
                except ValueError:
                    pass
            else:
                head.gesture(g)
        head.look(1, 1); head.look(-1, -1)
        head.set_brows(1, -1, side="left"); head.set_brows(-1, 1)
        head.set_mouth(1, 1); head.set_mouth(-1, -1)
        head.set_lids(0, 0); head.set_jaw(1)

    moved = set()
    for line in link.sent:
        if line.startswith("M "):
            for pair in line.split()[2:]:
                sid, deg = pair.split(":")
                sid, deg = int(sid), float(deg)
                lo, hi = FIRMWARE_LIMITS[sid]
                assert lo <= deg <= hi, (line, sid, deg)
                moved.add(sid)
    assert moved == set(range(FIRST_NECK_ID)), moved

    try:
        link.command("S 15 90")
        raise AssertionError("neck should be refused")
    except LinkError:
        pass
    assert link.command("FAN 1") == "OK FAN 1"
    print(f"OK: {len(EXPRESSIONS)} expressions, {len(GESTURES)} gestures, {len(moved)} face servos within limits")
    neck_check(cal)


def neck_check(cal) -> None:
    # same numbers as stewart_ik_sw.py / the digital twin for roll 15
    th = ik(roll=15)["theta"]
    ref = [-17.356, 25.749, -7.571, -8.014, 23.592, -15.133]
    assert max(abs(a - b) for a, b in zip(th, ref)) < 0.005, th

    cal = {**cal, "neck": {**cal["neck"], "enabled": True, "trim_us": [10, -10, 0, 20, -20, 5]}}
    link = RecordingLink()
    head = Head(link, cal)
    assert head.neck.enable() and link.positions  # NECK 1 accepted
    with mock.patch("time.sleep"):
        for e in EXPRESSIONS:
            head.expression(e, 1.0)
        for g in NECK_GESTURES:
            head.gesture(g)
        c = cal["neck"]
        for p in (c["max_pitch"], -c["max_pitch"]):
            for r in (c["max_roll"], -c["max_roll"]):
                for lift in (c["max_lift"], -c["max_lift"]):
                    head.move_neck(p, r, 75, lift)
                    head.move_neck(p * 3, r * 3, 200, lift * 3)  # clamped to the safe box
        head.home()

    neck_moves = 0
    legs = c["ids"]
    for line in link.sent:
        if not line.startswith("M "):
            continue
        pairs = dict(pair.split(":") for pair in line.split()[2:])
        for sid, deg in pairs.items():
            lo, hi = FIRMWARE_LIMITS[int(sid)]
            assert lo <= float(deg) <= hi, (line, sid, deg)
        if str(legs[0]) in pairs:
            neck_moves += 1
            # every leg is always sent together, so the platform never sees a half pose
            assert all(str(i) in pairs for i in legs), line
    assert neck_moves > 100, neck_moves
    assert all(not check(ik(pitch=p, roll=r, y=l)) for p in (-12, 12) for r in (-12, 12) for l in (-5, 5))
    assert len(link.positions) == NUM_SERVOS
    print(f"OK: neck IK matches the reference, {neck_moves} neck steps all inside the limits")


if __name__ == "__main__":
    main()
