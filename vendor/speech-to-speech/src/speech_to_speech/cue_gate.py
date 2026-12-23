"""Project's local Cue integration for realtime semantic barge-in."""

from __future__ import annotations

import os
from pathlib import Path
from threading import Lock
from typing import Any

import numpy as np
import cue_turn

# The model weights are read once per process. The engine warms Cue up before
# the first connection and the session creates a new stream from this cached
# model instead of reloading it every time a chat session starts.
_MODEL_CACHE: dict[tuple[str, str], Any] = {}
_MODEL_CACHE_LOCK = Lock()


def _load_model(model_path: Path, device: str) -> Any:
    key = (str(model_path.resolve()), device)
    with _MODEL_CACHE_LOCK:
        model = _MODEL_CACHE.get(key)
        if model is None:
            model = cue_turn.load(str(model_path), device=device)
            _MODEL_CACHE[key] = model
        return model


class CueGate:
    """Own a streaming Cue v5 session and accept aligned mono PCM chunks."""

    def __init__(
        self,
        model_dir: str | Path,
        *,
        device: str = "cpu",
        sample_rate: int = 16000,
        agent_sample_rate: int = 24000,
        settings: dict[str, Any] | None = None,
    ) -> None:
        model_path = Path(model_dir)
        if not model_path.is_absolute():
            model_path = Path(
                os.environ.get("HIPO_PROJECT_ROOT") or Path.cwd()
            ) / model_path
        if not model_path.is_dir():
            raise FileNotFoundError(f"Cue model directory does not exist: {model_path}")
        self.sample_rate = sample_rate
        self.agent_sample_rate = agent_sample_rate
        self.model = _load_model(model_path, device)
        self.stream = self.model.stream(
            sample_rate=sample_rate,
            agent_sample_rate=agent_sample_rate,
            profile="balanced",
            **(settings or {}),
        )
        self._lock = Lock()

    def feed(
        self,
        microphone_pcm: bytes,
        *,
        assistant_speaking: bool,
        played_pcm: bytes | None = None,
    ) -> list[dict[str, Any]]:
        caller = np.frombuffer(microphone_pcm, dtype="<i2")
        if played_pcm:
            agent = np.frombuffer(played_pcm, dtype="<i2")
        else:
            # Advance Cue's agent timeline with silence when no output frame is
            # available; otherwise the two audio streams drift out of alignment.
            agent = np.zeros(
                round(len(caller) * self.agent_sample_rate / self.sample_rate), dtype=np.int16
            )
        with self._lock:
            return list(self.stream.feed(caller, assistant_speaking, agent_audio=agent))

    @staticmethod
    def interruption(decisions: list[dict[str, Any]]) -> str | None:
        for item in reversed(decisions):
            if item.get("decision") in {"STOP", "PAUSE"}:
                return item["decision"]
        return None
