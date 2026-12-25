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
from pathlib import Path

from .head import Head

log = logging.getLogger(__name__)

# Pi Camera Module 3 through the rpicam-apps that ship with Raspberry Pi OS Bookworm.
DEFAULT_CAMERA_CMD = "rpicam-still -n -t 300 --width 1280 --height 960 -q 85 -e jpg -o -"
# espeak-ng is instant on a Pi Zero 2 W but sounds robotic. For a far more human voice
# install piper (install.sh can do it) and use e.g.
#   piper --model /opt/piper/voices/en_US-lessac-low.onnx --length_scale {length} --output_file {wav}
# Placeholders: {wav} output file, {voice} language/voice, {speed} words/min, {pitch} 0-99,
# {volume} espeak loudness 0-200, {length} piper speed factor (1 = normal, >1 slower). Text is sent on stdin.
DEFAULT_TTS_CMD = "espeak-ng --stdin -v {voice} -s {speed} -p {pitch} -a {volume} -w {wav}"

# How the voice changes with emotion: (speed wpm, pitch, piper length_scale)
VOICE_STYLE = {
    "neutral": (165, 50, 1.0), "happy": (175, 62, 0.95), "excited": (190, 70, 0.85),
    "surprised": (180, 70, 0.9), "curious": (170, 58, 1.0), "thinking": (150, 48, 1.1),
    "confused": (155, 55, 1.05), "sleepy": (130, 38, 1.3), "bored": (145, 42, 1.15),
    "suspicious": (150, 44, 1.1), "angry": (175, 38, 0.95), "sad": (135, 35, 1.25),
    "shy": (150, 55, 1.1), "scared": (190, 68, 0.85),
}
DEFAULT_PLAY_CMD = "aplay -q {wav}"


# Piper voices the owner can switch to; downloaded the first time they are used (about 60 MB).
PIPER_VOICES = {
    "tr": ["tr_TR-dfki-medium", "tr_TR-fahrettin-medium", "tr_TR-fettah-medium"],
    "en": ["en_US-lessac-low", "en_US-amy-low", "en_US-kathleen-low", "en_US-ryan-low", "en_US-danny-low"],
}


class CameraOff(RuntimeError):
    """The owner switched the camera off."""


class Camera:
    def __init__(self, command: str = DEFAULT_CAMERA_CMD, simulate: bool = False):
        self.command = command
        self.simulate = simulate
        self.enabled = True  # the owner's privacy switch, see settings.py

    def _check(self) -> None:
        if not self.enabled:
            raise CameraOff("The camera is switched off by the owner. Don't try again until they switch it on.")

    def capture(self) -> tuple[bytes, str]:
        """Returns (image bytes, format) where format is 'jpeg' or 'png'."""
        self._check()
        if self.simulate:
            return _placeholder_png(), "png"
        proc = subprocess.run(shlex.split(self.command), capture_output=True, timeout=15)
        if proc.returncode != 0 or not proc.stdout:
            raise RuntimeError(f"camera command failed: {proc.stderr.decode(errors='replace')[-400:]}")
        self._check()  # switched off while the photo was being taken: throw it away
        return proc.stdout, "jpeg"


class Voice:
    def __init__(self, head: Head, tts_cmd: str = DEFAULT_TTS_CMD, play_cmd: str = DEFAULT_PLAY_CMD,
                 simulate: bool = False, voice: str = "en-us", piper_model: str | None = None):
        self.head = head
        self.tts_cmd = tts_cmd
        self.voice = voice
        self.piper_model = piper_model
        self._piper = None  # loaded on first use, then kept in memory (fast)
        self.speaking_until = 0.0  # the microphone ignores audio until then (no self-hearing)
        self.play_cmd = play_cmd
        self.simulate = simulate
        self._lock = threading.Lock()  # one sentence at a time
        # the owner's taste, on top of the emotion styles (see settings.py)
        self.speed = 1.0  # 1 = normal, 2 = twice as fast
        self.pitch = 0.0  # semitones, negative = deeper
        self.volume = 1.0

    # ---------------------------------------------------- choosing a voice --
    def available_voices(self) -> list[dict]:
        if not self.piper_model:
            return []
        folder = Path(self.piper_model).parent
        installed = {p.stem for p in folder.glob("*.onnx")}
        names = installed.union(*PIPER_VOICES.values())
        current = Path(self.piper_model).stem
        return [{"name": n, "installed": n in installed, "current": n == current} for n in sorted(names)]

    def use_voice(self, name: str, install: bool = True) -> None:
        if not self.piper_model:
            raise ValueError("this robot uses the basic espeak voice; only speed, pitch and volume can change")
        folder = Path(self.piper_model).parent
        model = folder / f"{name}.onnx"
        if name not in {v["name"] for v in self.available_voices()}:
            raise ValueError(f"unknown voice {name!r}")
        if not (model.exists() and Path(f"{model}.json").exists()):
            if not install:
                raise ValueError(f"voice {name!r} is not installed")
            from piper_tts.download_voices import download_voice

            log.info("downloading voice %s", name)
            download_voice(name, folder)
        if str(model) != str(self.piper_model):
            with self._lock:
                self.piper_model = str(model)
                self._piper = None  # loaded again on the next sentence

    def speak(self, text: str, emotion: str = "neutral") -> float:
        """Speaks text out loud and moves the jaw with the loudness. Returns seconds spoken."""
        text = text.strip()
        if not text:
            return 0.0
        style = VOICE_STYLE.get(emotion, VOICE_STYLE["neutral"])
        with self._lock:
            self.speaking_until = time.monotonic() + 3600
            try:
                return self._speak_locked(text, style)
            finally:
                self.speaking_until = time.monotonic() + 0.7

    def _speak_locked(self, text: str, style: tuple) -> float:
        if self.simulate:
            duration = max(0.6, len(text) / 14.0)  # about 14 characters per second
            envelope = [abs(((i * 7) % 10) - 5) / 5 for i in range(int(duration * 20))]
            self._animate_jaw(envelope, 0.05)
            return duration

        fd, wav_path = tempfile.mkstemp(suffix=".wav")
        os.close(fd)
        try:
            self._synthesize(text, wav_path, style)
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

    def _synthesize(self, text: str, wav_path: str, style: tuple) -> None:
        speed, pitch, length = style
        length /= self.speed
        if self.piper_model:
            from piper_tts import PiperVoice, SynthesisConfig  # pip install piper-tts

            if self._piper is None:
                log.info("loading piper voice %s", self.piper_model)
                self._piper = PiperVoice.load(self.piper_model)
            with wave.open(wav_path, "wb") as wav:
                # shifting the pitch below also changes the tempo, so stretch the speech to match
                self._piper.synthesize_wav(text, wav, SynthesisConfig(
                    length_scale=length * _pitch_ratio(self.pitch), volume=self.volume))
            _shift_pitch(wav_path, self.pitch)
            return
        # text goes on stdin, which avoids any quoting problems
        cmd = self.tts_cmd.format(wav=wav_path, voice=self.voice, speed=round(speed * self.speed),
                                  pitch=round(min(99, max(0, pitch + 5 * self.pitch))), length=length,
                                  volume=round(100 * self.volume))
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


def _pitch_ratio(semitones: float) -> float:
    return 2 ** (semitones / 12)


def _shift_pitch(path: str, semitones: float) -> None:
    """Raises or lowers the voice by playing the same samples at another rate."""
    if abs(semitones) < 0.05:
        return
    with wave.open(path, "rb") as w:
        params, frames = w.getparams(), w.readframes(w.getnframes())
    with wave.open(path, "wb") as w:
        w.setparams(params)
        w.setframerate(round(params.framerate * _pitch_ratio(semitones)))
        w.writeframes(frames)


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
