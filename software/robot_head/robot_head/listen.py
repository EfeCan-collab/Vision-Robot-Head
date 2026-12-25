"""Always-on microphone: free offline speech recognition (Vosk) on the Pi.

What it hears is sent to the brain's /api/utterance endpoint when
  * the sentence contains the wake word (e.g. "robot, what time is it?"), or
  * you're already in a conversation (it spoke or heard you in the last
    `follow_up_s` seconds), so you don't have to repeat the wake word.
It ignores audio while the robot itself is talking, so it doesn't hear itself.

Models (download once, ~40-50 MB): https://alphacephei.com/vosk/models
  English: vosk-model-small-en-us-0.15     Turkish: vosk-model-small-tr-0.3
"""

from __future__ import annotations

import difflib
import json
import logging
import shlex
import subprocess
import threading
import time
import urllib.request

from .head import Head
from .media import Voice

log = logging.getLogger(__name__)

RATE = 16000
CHUNK = 4000  # 0.125 s of 16-bit mono audio


class Listener:
    def __init__(self, voice: Voice, head: Head, model_path: str, brain_url: str, brain_key: str,
                 wake_words: list[str], mic_cmd: str, follow_up_s: float = 20.0):
        self.voice = voice
        self.head = head
        self.model_path = model_path
        self.brain_url = brain_url.rstrip("/")
        self.brain_key = brain_key
        self.base_wake_words = [w.strip().lower() for w in wake_words if w.strip()]
        self.wake_words = list(self.base_wake_words)
        self._model = None
        self.mic_cmd = mic_cmd
        self.follow_up_s = follow_up_s
        self.last_activity = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="listener", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    # ------------------------------------------------------- wake words --
    def set_wake_words(self, words: list[str]) -> None:
        """The robot's own name(s). The word it was installed with always keeps working."""
        self.wake_words = list(dict.fromkeys([w.strip().lower() for w in words if w.strip()] + self.base_wake_words))

    def unknown_wake_words(self) -> list[str]:
        """Wake words that are missing from the speech model's vocabulary, so it can never hear them."""
        if self._model is None:
            return []
        return [w for w in self.wake_words
                if any(self._model.vosk_model_find_word(part) < 0 for part in w.split())]

    def has_wake_word(self, text: str) -> bool:
        """True if a wake word was said. Longer names may differ a little ("robota", "jarvıs")."""
        heard = text.lower().split()
        for wake in self.wake_words:
            n = len(wake.split())
            for i in range(len(heard) - n + 1):
                said = " ".join(heard[i:i + n])
                if said == wake:
                    return True
                if len(wake) >= 5 and difflib.SequenceMatcher(None, said, wake).ratio() >= 0.8:
                    return True
        return False

    # ------------------------------------------------------------ logic --
    def should_send(self, text: str, now: float) -> bool:
        if not text:
            return False
        if self.has_wake_word(text):
            return True
        return now - max(self.last_activity, self.voice.speaking_until) < self.follow_up_s

    def handle_text(self, text: str) -> None:
        now = time.monotonic()
        if not self.should_send(text, now):
            log.debug("ignored (no wake word): %s", text)
            return
        self.last_activity = now
        log.info("heard: %s", text)
        self.head.pause_idle(3)
        try:
            self.head.expression("curious", 0.4, ms=200)  # "I'm listening" cue
        except Exception:
            pass
        self.post(text)

    def post(self, text: str) -> None:
        req = urllib.request.Request(
            f"{self.brain_url}/api/utterance",
            data=json.dumps({"text": text}).encode(),
            headers={"Content-Type": "application/json", "X-App-Key": self.brain_key},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                r.read()
        except Exception as e:
            log.warning("could not reach the brain at %s: %r", self.brain_url, e)

    # ------------------------------------------------------------ audio --
    def _run(self) -> None:
        from vosk import KaldiRecognizer, Model, SetLogLevel  # pip install vosk

        SetLogLevel(-1)
        log.info("loading speech model %s", self.model_path)
        model = self._model = Model(self.model_path)
        while not self._stop.is_set():
            rec = KaldiRecognizer(model, RATE)
            proc = subprocess.Popen(shlex.split(self.mic_cmd), stdout=subprocess.PIPE)
            log.info("listening (wake words: %s)", ", ".join(self.wake_words) or "none")
            try:
                while not self._stop.is_set():
                    data = proc.stdout.read(CHUNK)
                    if not data:
                        break
                    if time.monotonic() < self.voice.speaking_until:
                        rec.Reset()  # drop what we heard of our own voice
                        continue
                    if rec.AcceptWaveform(data):
                        text = json.loads(rec.Result()).get("text", "").strip()
                        if text:
                            self.handle_text(text)
            finally:
                proc.terminate()
            if not self._stop.is_set():
                log.warning("microphone stopped; restarting in 2 s")
                time.sleep(2)
