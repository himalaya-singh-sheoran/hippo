"""Pause, classify and resume an answer after a semantic barge-in.

The helpers are transport free so they can be checked without audio devices.
They run only while Hippo holds a paused answer.
"""

from __future__ import annotations

import io
import json
import re
import urllib.request
import uuid
import wave
from dataclasses import dataclass, field

import numpy as np

_WORD_SPLIT = re.compile(r"[^0-9a-z\u0900-\u097f]+")

WAIT_PHRASES = (
    "wait",
    "wait a minute",
    "wait a second",
    "hold on",
    "hold",
    "one moment",
    "one second",
    "just a moment",
    "just a second",
    "stop",
    "ruko",
    "ruk jao",
    "rukiye",
    "ek minute",
    "ek second",
    "thoda ruko",
    "abhi nahi",
    "not now",
)
RESUME_PHRASES = (
    "go on",
    "go ahead",
    "continue",
    "carry on",
    "resume",
    "yes",
    "yeah",
    "yep",
    "haan",
    "haan ji",
    "han",
    "haanji",
    "ok",
    "okay",
    "theek hai",
    "thik hai",
    "sahi hai",
    "aage bolo",
    "bolo",
    "sunao",
)


def _normalize(text: str) -> str:
    return " ".join(part for part in _WORD_SPLIT.split(text.lower()) if part)


def _contains_phrase(text: str, phrase: str) -> bool:
    return f" {phrase} " in f" {text} "


def classify_interruption(text: str) -> str:
    """Return ``wait``, ``resume``, ``other`` or ``empty`` for a pause utterance."""
    normalized = _normalize(text)
    if not normalized:
        return "empty"
    if any(_contains_phrase(normalized, phrase) for phrase in WAIT_PHRASES):
        return "wait"
    if any(_contains_phrase(normalized, phrase) for phrase in RESUME_PHRASES):
        return "resume"
    return "other"


@dataclass
class UtteranceCollector:
    """Gather held microphone audio until the caller stops speaking."""

    sample_rate: int = 16000
    speech_rms: float = 320.0
    end_silence_ms: float = 500.0
    max_utterance_ms: float = 6000.0
    _audio: bytearray = field(default_factory=bytearray)
    _started: bool = False
    _silence_ms: float = 0.0
    _first_at: float = 0.0

    @property
    def has_speech(self) -> bool:
        return self._started

    def push(self, pcm: bytes, now: float) -> bytes | None:
        """Add one PCM chunk; return the complete utterance when it ends."""
        if not self._audio:
            self._first_at = now
        if pcm:
            self._audio.extend(pcm)
            block = np.frombuffer(pcm, dtype="<i2")
            rms = float(np.sqrt(np.mean(block.astype(np.float64) ** 2))) if block.size else 0.0
            if rms >= self.speech_rms:
                self._started = True
                self._silence_ms = 0.0
            elif self._started:
                self._silence_ms += len(pcm) / 2 / self.sample_rate * 1000.0
        if self._started and self._silence_ms >= self.end_silence_ms:
            return bytes(self._audio)
        if self._audio and (now - self._first_at) * 1000.0 >= self.max_utterance_ms:
            return bytes(self._audio)
        return None


def transcribe_pcm(
    pcm: bytes,
    url: str,
    model: str,
    sample_rate: int = 16000,
    timeout: float = 10.0,
) -> str:
    """Send mono 16-bit PCM as WAV to the local OpenAI-compatible STT server."""
    if not pcm:
        return ""
    wav_buffer = io.BytesIO()
    with wave.open(wav_buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm)
    boundary = uuid.uuid4().hex
    body = b"".join(
        (
            f"--{boundary}\r\n".encode(),
            b'Content-Disposition: form-data; name="model"\r\n\r\n',
            model.encode(),
            b"\r\n",
            f"--{boundary}\r\n".encode(),
            b'Content-Disposition: form-data; name="response_format"\r\n\r\njson\r\n',
            f"--{boundary}\r\n".encode(),
            b'Content-Disposition: form-data; name="file"; filename="pause.wav"\r\n',
            b"Content-Type: audio/wav\r\n\r\n",
            wav_buffer.getvalue(),
            b"\r\n",
            f"--{boundary}--\r\n".encode(),
        )
    )
    request = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    return str(payload.get("text", "")).strip()
