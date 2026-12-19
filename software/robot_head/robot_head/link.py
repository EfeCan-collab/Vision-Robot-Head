"""Talks to the ESP32-S3 servo controller over UART (see firmware/esp32_servo)."""

from __future__ import annotations

import logging
import threading
import time

log = logging.getLogger(__name__)

NUM_SERVOS = 9
# Must match SERVOS[] in firmware/esp32_servo/esp32_servo.ino
FIRMWARE_LIMITS = [(0.0, 15.0)] + [(60.0, 120.0)] * 8


class LinkError(RuntimeError):
    pass


class ServoLink:
    """Common interface for the real serial link and the simulator."""

    def command(self, line: str, timeout: float = 1.0) -> str:  # pragma: no cover - interface
        raise NotImplementedError

    def ping(self) -> str:
        return self.command("PING")

    def move(self, targets: dict[int, float], ms: int = 0) -> None:
        if not targets:
            return
        pairs = " ".join(f"{sid}:{deg:.1f}" for sid, deg in sorted(targets.items()))
        self.command(f"M {int(ms)} {pairs}")

    def home(self, ms: int = 500) -> None:
        self.command(f"HOME {int(ms)}")

    def relax(self) -> None:
        self.command("RELAX")

    def close(self) -> None:
        pass


class SerialLink(ServoLink):
    def __init__(self, port: str = "/dev/serial0", baud: int = 115200, timeout: float = 1.0):
        import serial  # pyserial

        self._ser = serial.Serial(port, baud, timeout=timeout)
        self._lock = threading.Lock()
        time.sleep(0.2)
        self._ser.reset_input_buffer()

    def command(self, line: str, timeout: float = 1.0) -> str:
        with self._lock:
            self._ser.write((line.strip() + "\n").encode("ascii"))
            self._ser.flush()
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                raw = self._ser.readline()
                if not raw:
                    continue
                reply = raw.decode("ascii", errors="replace").strip()
                if reply.startswith("OK READY"):
                    continue  # ESP32 just rebooted; wait for the real reply
                if reply.startswith("OK"):
                    return reply
                if reply.startswith("ERR"):
                    raise LinkError(f"{line!r} -> {reply}")
            raise LinkError(f"no reply from ESP32 for {line!r} (check wiring TX/RX and baud)")

    def close(self) -> None:
        self._ser.close()


class SimLink(ServoLink):
    """Pretends to be the ESP32 so everything can run on a PC without hardware.

    Applies the same hard limits as the firmware so limit bugs show up early.
    """

    LIMITS = FIRMWARE_LIMITS
    HOME = [0.0] + [90.0] * 8

    def __init__(self) -> None:
        self.positions = list(self.HOME)
        self._lock = threading.Lock()

    def command(self, line: str, timeout: float = 1.0) -> str:
        parts = line.split()
        if not parts:
            raise LinkError("empty command")
        cmd = parts[0].upper()
        with self._lock:
            if cmd == "PING":
                return "OK PONG pca1=sim pca2=sim"
            if cmd == "S":
                sid, deg = int(parts[1]), float(parts[2])
                self._set(sid, deg)
                return f"OK {sid} {self.positions[sid]:.1f}"
            if cmd == "M":
                for pair in parts[2:]:
                    sid, deg = pair.split(":")
                    self._set(int(sid), float(deg))
                log.debug("sim servos: %s", " ".join(f"{p:.0f}" for p in self.positions))
                return "OK M"
            if cmd == "HOME":
                self.positions = list(self.HOME)
                return "OK HOME"
            if cmd == "RELAX":
                return "OK RELAX"
            if cmd == "GET":
                return "OK " + " ".join(f"{p:.1f}" for p in self.positions)
            if cmd == "IRLEARN":
                # a short fake NEC-like frame
                timings = [9000, 4500] + [560, 560, 560, 1690] * 16 + [560]
                return f"OK IR {len(timings)} " + ",".join(map(str, timings))
            if cmd == "IRSEND":
                self.last_ir = parts[2] if len(parts) > 2 else ""
                return f"OK IRSEND {len(self.last_ir.split(','))}"
        raise LinkError(f"ERR unknown command {cmd}")

    def _set(self, sid: int, deg: float) -> None:
        if not 0 <= sid < NUM_SERVOS:
            raise LinkError(f"ERR bad id {sid}")
        lo, hi = self.LIMITS[sid]
        self.positions[sid] = max(lo, min(hi, deg))
