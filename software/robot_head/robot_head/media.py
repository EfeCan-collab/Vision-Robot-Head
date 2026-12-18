"""Camera capture and text-to-speech with jaw movement."""

from __future__ import annotations

import array
import logging
import os
import shlex
import struct
import subprocess
import tempfile
import threading
import time
import wave
import zlib

from .head import Head

log = logging.getLogger(__name__)

# Pi Camera Module 3 through the rpicam-apps that ship with Raspberry Pi OS Bookworm.
DEFAULT_CAMERA_CMD = "rpicam-still -n -t 300 --width 1280 --height 960 -q 85 -e jpg -o -"
# espeak-ng is instant on a Pi Zero 2 W. For a nicer voice install piper and use e.g.
#   piper --model en_US-lessac-medium.onnx --output_file {wav}   (text is sent on stdin)
DEFAULT_TTS_CMD = "espeak-ng --stdin -v en-us -s 165 -w {wav}"
DEFAULT_PLAY_CMD = "aplay -q {wav}"


class Camera:
    def __init__(self, command: str = DEFAULT_CAMERA_CMD, simulate: bool = False):
        self.command = command
        self.simulate = simulate

    def capture(self) -> tuple[bytes, str]:
        """Returns (image bytes, format) where format is 'jpeg' or 'png'."""
        if self.simulate:
            return _placeholder_png(), "png"
        proc = subprocess.run(shlex.split(self.command), capture_output=True, timeout=15)
        if proc.returncode != 0 or not proc.stdout:
            raise RuntimeError(f"camera command failed: {proc.stderr.decode(errors='replace')[-400:]}")
        return proc.stdout, "jpeg"


class Voice:
    def __init__(self, head: Head, tts_cmd: str = DEFAULT_TTS_CMD, play_cmd: str = DEFAULT_PLAY_CMD,
                 simulate: bool = False):
        self.head = head
        self.tts_cmd = tts_cmd
        self.play_cmd = play_cmd
        self.simulate = simulate
        self._lock = threading.Lock()  # one sentence at a time

    def speak(self, text: str) -> float:
        """Speaks text out loud and moves the jaw with the loudness. Returns seconds spoken."""
        text = text.strip()
        if not text:
            return 0.0
        with self._lock:
            if self.simulate:
                duration = max(0.6, len(text) / 14.0)  # about 14 characters per second
                envelope = [abs(((i * 7) % 10) - 5) / 5 for i in range(int(duration * 20))]
                self._animate_jaw(envelope, 0.05)
                return duration

            fd, wav_path = tempfile.mkstemp(suffix=".wav")
            os.close(fd)
            try:
                self._synthesize(text, wav_path)
                envelope, step = _wav_envelope(wav_path, step_s=0.05)
                player = subprocess.Popen(shlex.split(self.play_cmd.format(wav=wav_path)))
                self._animate_jaw(envelope, step)
                player.wait(timeout=120)
                return len(envelope) * step
            finally:
                try:
                    os.remove(wav_path)
                except OSError:
                    pass

    def _synthesize(self, text: str, wav_path: str) -> None:
        cmd = self.tts_cmd.format(wav=wav_path)
        if "{text}" in self.tts_cmd:
            cmd = self.tts_cmd.format(wav=wav_path, text=shlex.quote(text))
            proc = subprocess.run(shlex.split(cmd), capture_output=True, timeout=60)
        else:
            # text on stdin avoids any quoting problems
            proc = subprocess.run(shlex.split(cmd), input=text.encode("utf-8"), capture_output=True, timeout=60)
        if proc.returncode != 0:
            raise RuntimeError(f"TTS failed: {proc.stderr.decode(errors='replace')[-400:]}")

    def _animate_jaw(self, envelope: list[float], step: float) -> None:
        self.head.pause_idle(len(envelope) * step + 1)
        start = time.monotonic()
        for i, level in enumerate(envelope):
            # small threshold so the jaw does not chatter on silence
            self.head.set_jaw(0.0 if level < 0.08 else min(1.0, 0.2 + level), ms=int(step * 1000))
            delay = start + (i + 1) * step - time.monotonic()
            if delay > 0:
                time.sleep(delay)
        self.head.set_jaw(0.0, ms=120)


def _wav_envelope(path: str, step_s: float = 0.05) -> tuple[list[float], float]:
    """Loudness per step, normalized to 0..1. Pure python (audioop is gone in 3.13)."""
    with wave.open(path, "rb") as w:
        if w.getsampwidth() != 2:
            raise RuntimeError("expected 16-bit WAV from the TTS command")
        channels, rate = w.getnchannels(), w.getframerate()
        frames = w.readframes(w.getnframes())
    samples = array.array("h", frames)
    if channels > 1:
        samples = samples[::channels]
    chunk = max(1, int(rate * step_s))
    levels = []
    for i in range(0, len(samples), chunk):
        block = samples[i : i + chunk]
        levels.append((sum(s * s for s in block) / len(block)) ** 0.5)
    peak = max(levels) if levels else 1.0
    return [lv / peak if peak else 0.0 for lv in levels], step_s


def _placeholder_png(width: int = 160, height: int = 120) -> bytes:
    """A small gradient image so the camera tool works in simulator mode."""
    rows = bytearray()
    for y in range(height):
        rows.append(0)
        for x in range(width):
            rows += bytes((40 + x * 200 // width, 60 + y * 150 // height, 140))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(rows))) + chunk(b"IEND", b"")
