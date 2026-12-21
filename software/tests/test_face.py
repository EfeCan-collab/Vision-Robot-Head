"""Face check without hardware: every expression, gesture and extreme pose on
the simulated controller, with the default calibration.

    python tests/test_face.py
"""

from unittest import mock

from robot_head.head import EXPRESSIONS, GESTURES, Head, load_calibration
from robot_head.link import FIRMWARE_LIMITS, FIRST_NECK_ID, LinkError, SimLink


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
    ids = sorted(c["id"] for c in cal.values())
    assert ids == list(range(FIRST_NECK_ID)), ids  # every face servo exactly once, no neck
    for name, c in cal.items():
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


if __name__ == "__main__":
    main()
