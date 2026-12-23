"""Loopback OpenAI-compatible PCM endpoint for the local goonj Kokoro voice."""

from __future__ import annotations

import os
import re
import threading
import time
from pathlib import Path
from typing import Iterator

import numpy as np
import torch
from fastapi import FastAPI, HTTPException
from fastapi.responses import Response, StreamingResponse
from kokoro import KModel, KPipeline
from pydantic import BaseModel, Field
from hippo_telemetry import record_event
from hippo_env import get_env

ROOT = Path(__file__).resolve().parents[1]
MODEL_DIR = Path(get_env("GOONJ_DIR", ROOT / "models" / "goonj-1-82M"))
WEIGHTS = MODEL_DIR / "kokoro_hindi_final.pth"
CONFIG = MODEL_DIR / "config.json"
VOICE = MODEL_DIR / "voices" / "en_priya.pt"
SAMPLE_RATE = 24000

for required in (WEIGHTS, CONFIG, VOICE):
    if not required.is_file():
        raise FileNotFoundError(f"Missing local goonj asset: {required}. Run scripts/download-goonj.ps1.")

torch.set_num_threads(int(get_env("TTS_THREADS", "4")))
try:
    # One inter-op thread is enough; extra ones compete with STT and the LLM.
    torch.set_num_interop_threads(1)
except RuntimeError:
    pass


def _pin_to_affinity() -> None:
    """Keep TTS threads on the performance CPUs when HIPO_TTS_CPU_AFFINITY is set.

    On an Intel hybrid laptop, Windows sometimes puts the torch threads on the
    slow E-cores. Measured on the i5-13450HX: the same 2.5 s of speech took
    4.3 s on all cores but 0.8 s on CPUs 0-11 (6 P-cores with hyperthreads).
    That jitter made speech fall behind playback and left gaps between pieces.
    """
    raw = str(get_env("TTS_CPU_AFFINITY", "")).strip()
    if not raw:
        return
    try:
        import psutil

        cpus: list[int] = []
        for part in raw.split(","):
            part = part.strip()
            if not part:
                continue
            if "-" in part:
                low, high = part.split("-", 1)
                cpus.extend(range(int(low), int(high) + 1))
            else:
                cpus.append(int(part))
        if cpus:
            psutil.Process().cpu_affinity(cpus)
            print(f"TTS pinned to CPUs {raw}.", flush=True)
    except Exception as exc:  # noqa: BLE001 - pinning is best effort
        print(f"TTS CPU pin skipped: {exc}", flush=True)


def _set_priority() -> None:
    """Run synthesis at High priority when HIPO_TTS_PRIORITY=high.

    Playback must never starve: with goonj pinned to its own P-cores
    (HIPO_TTS_CPU_AFFINITY) and above Normal priority, its threads win the
    scheduler against STT/VAD work elsewhere on the package, so chunks keep
    arriving ahead of the 128 ms playback buffer. Best effort, like pinning.
    """
    if str(get_env("TTS_PRIORITY", "")).strip().lower() not in {"high", "high_priority_class"}:
        return
    if os.name != "nt":
        return
    try:
        import ctypes

        high_priority_class = 0x00000080
        kernel32 = ctypes.windll.kernel32
        # The pseudo-handle from GetCurrentProcess() is 64-bit; without an
        # explicit restype ctypes truncates it to c_int and SetPriorityClass
        # rejects it (WinError 6, invalid handle).
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        kernel32.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel32.SetPriorityClass.restype = ctypes.c_int
        if kernel32.SetPriorityClass(kernel32.GetCurrentProcess(), high_priority_class):
            print("TTS running at High priority.", flush=True)
        else:
            print(f"TTS priority raise failed (WinError {kernel32.GetLastError()}).", flush=True)
    except Exception as exc:  # noqa: BLE001 - priority is best effort
        print(f"TTS priority raise skipped: {exc}", flush=True)


_pin_to_affinity()
_set_priority()


def _resolve_device() -> str:
    """Kokoro-82M synthesizes ~56x faster than real time on CUDA vs ~2x on CPU.

    On CPU the TTS also shares threads with Parakeet STT and Cue, so the voice
    buffer drains between sentences (late first audio, audible gaps). Prefer the
    GPU; ``HIPO_TTS_DEVICE`` can force ``cpu`` or ``cuda``. A GPU that is busy or
    out of memory falls back to CPU so speech never goes silent.
    """
    requested = str(get_env("TTS_DEVICE", "auto")).strip().lower()
    if requested in {"cuda", "gpu"}:
        return "cuda"
    if requested == "cpu":
        return "cpu"
    if torch.cuda.is_available():
        return "cuda"
    return "cpu"


def _load_kmodel(device: str):
    return (
        KModel(repo_id="hexgrad/Kokoro-82M", config=str(CONFIG), model=str(WEIGHTS))
        .to(device)
        .eval()
    )


_device = _resolve_device()
print(f"Loading local goonj weights from {MODEL_DIR} on {_device.upper()}...", flush=True)
try:
    model = _load_kmodel(_device)
except RuntimeError as exc:  # CUDA out of memory, or no usable GPU after all
    if _device != "cpu":
        print(f"CUDA TTS unavailable ({exc}); falling back to CPU.", flush=True)
        _device = "cpu"
        model = _load_kmodel("cpu")
    else:
        raise
print("Loading Kokoro English phonemizer...", flush=True)
pipeline = KPipeline(lang_code="a", repo_id="hexgrad/Kokoro-82M", model=model)
# KPipeline.load_voice() only caches an averaged voice, so a path argument
# reads the voice file again on every call. Load it once and pass the tensor.
VOICE_PACK = pipeline.load_single_voice(str(VOICE))
print(f"goonj model is ready on {_device.upper()}.", flush=True)

app = FastAPI(title="Hippo local TTS", docs_url=None, redoc_url=None)


class SpeechRequest(BaseModel):
    model: str = "goonj-1-82M"
    input: str = Field(min_length=1, max_length=4000)
    voice: str = "en_priya"
    response_format: str = "pcm"
    speed: float = Field(default=1.0, ge=0.5, le=2.0)


# The model synthesizes a whole piece before it yields any audio, at about
# 20 ms per character. A long first sentence would stay silent for seconds, so
# cut it into short pieces: the first piece is small enough to speak early, the
# later pieces can stay longer for natural prosody. The client plays each piece
# as it arrives.
_SENTENCE_BOUNDARY = re.compile(r"(?<=[.!?;:])\s+")
_CLAUSE_BOUNDARY = re.compile(r"(?<=[,;:—])\s+")
_SENTENCE_END = re.compile(r"[.!?…;:]\s*$")
# Larger pieces = fewer TTS calls = fewer pauses (Kokoro handles longer text fine).
# The first piece decides how soon the listener hears anything, so it stays
# small; each later piece then grows by TTS_PIECE_GROWTH (capped at the next-piece
# limit). Growing means the early speech arrives fast while later pieces amortise
# the per-piece phonemizer/call overhead, which keeps CPU synthesis ahead of
# playback instead of stuttering between pieces.
_FIRST_PIECE_CHARS = int(get_env("TTS_FIRST_CHARS", "60"))
_NEXT_PIECE_CHARS = int(get_env("TTS_NEXT_CHARS", "400"))
_PIECE_GROWTH = float(get_env("TTS_PIECE_GROWTH", "1.5"))
# Words that can start a new piece without sounding broken.
_BREAK_WORDS = frozenset(
    {"and", "but", "that", "which", "because", "so", "or", "when", "while", "if"}
)


def split_sentences(text: str) -> list[str]:
    parts = [part.strip() for part in _SENTENCE_BOUNDARY.split(text) if part.strip()]
    return parts or [text]


def _split_at_words(text: str, limit: int) -> tuple[str, str]:
    """Cut at a conjunction near the limit, or at a plain word boundary."""
    words = text.split()
    head: list[str] = []
    used = 0
    overflow = None
    for index, word in enumerate(words):
        extra = len(word) + (1 if head else 0)
        if head and used + extra > limit:
            overflow = index
            break
        head.append(word)
        used += extra
    if overflow is None:
        return " ".join(head), ""
    # Prefer a break before the last conjunction word in the head.
    for index in range(overflow - 1, 0, -1):
        if words[index].strip(".,;:—").lower() in _BREAK_WORDS:
            return " ".join(words[:index]), " ".join(words[index:])
    return " ".join(head), " ".join(words[overflow:])


def split_pieces(text: str) -> list[str]:
    """Cut text into a small first piece, then pieces that grow geometrically."""
    pieces: list[str] = []

    def limit() -> int:
        if not pieces:
            return _FIRST_PIECE_CHARS
        # Grow by TTS_PIECE_GROWTH per piece, capped at the next-piece limit.
        grown = _FIRST_PIECE_CHARS * (_PIECE_GROWTH ** len(pieces))
        return int(min(grown, _NEXT_PIECE_CHARS))

    def add(part: str) -> None:
        part = part.strip()
        if part:
            pieces.append(part)

    for sentence in split_sentences(text):
        clauses = [part.strip() for part in _CLAUSE_BOUNDARY.split(sentence) if part.strip()]
        buffer = ""
        for clause in clauses:
            while len(clause) > limit():
                head, rest = _split_at_words(clause, limit())
                add(buffer)
                buffer = ""
                add(head)
                clause = rest
            if not clause:
                continue
            candidate = f"{buffer} {clause}".strip() if buffer else clause
            if len(candidate) <= limit():
                buffer = candidate
            else:
                add(buffer)
                buffer = clause
        add(buffer)
    return pieces or [text]


def trim_silence(pcm: np.ndarray, head_ms: int = 20, tail_ms: int = 120) -> np.ndarray:
    """Drop the padding each segment carries, then keep a short natural pause."""
    loud = np.flatnonzero(np.abs(pcm) > 0.01)
    if loud.size == 0:
        return pcm[:0]
    head = head_ms * SAMPLE_RATE // 1000
    tail = tail_ms * SAMPLE_RATE // 1000
    start = max(0, int(loud[0]) - head)
    end = min(pcm.size, int(loud[-1]) + tail)
    return pcm[start:end]


def synthesize(text: str, speed: float) -> Iterator[bytes]:
    for piece in split_pieces(text):
        # A mid-sentence piece needs no long pause after it.
        tail_ms = 120 if _SENTENCE_END.search(piece) else 30
        with torch.inference_mode():
            for chunk in pipeline(piece, voice=VOICE_PACK, speed=speed):
                if chunk.audio is None:
                    continue
                audio = chunk.audio.detach().cpu().numpy().astype(np.float32, copy=False)
                pcm = trim_silence(np.clip(audio, -1.0, 1.0), tail_ms=tail_ms)
                if pcm.size:
                    yield (pcm * 32767.0).astype("<i2", copy=False).tobytes()


def _warm_up() -> None:
    """Touch the weights once so the first spoken answer does not page them in."""
    try:
        for _ in synthesize("Hello, I am ready.", 1.0):
            pass
        print("goonj warm-up done.", flush=True)
    except Exception:
        print("goonj warm-up failed.", flush=True)


threading.Thread(target=_warm_up, daemon=True).start()


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "model": "goonj-1-82M", "device": _device}


@app.post("/v1/audio/speech")
def speech(request: SpeechRequest) -> Response:
    if request.response_format not in {"pcm", "wav"}:
        raise HTTPException(status_code=400, detail="response_format must be pcm or wav")
    started = time.perf_counter()
    chunks = synthesize(request.input, request.speed)
    if request.response_format == "wav":
        import io
        import soundfile as sf

        audio = b"".join(chunks)
        if not audio:
            raise HTTPException(status_code=500, detail="TTS generated no audio")
        record_event(
            "tts",
            request.input,
            (time.perf_counter() - started) * 1000,
            audio_duration_ms=len(audio) / (SAMPLE_RATE * 2) * 1000,
            audio_bytes=len(audio),
            details={"model": request.model, "voice": request.voice, "format": "wav"},
        )
        buffer = io.BytesIO()
        sf.write(buffer, np.frombuffer(audio, dtype="<i2"), SAMPLE_RATE, format="WAV", subtype="PCM_16")
        return Response(content=buffer.getvalue(), media_type="audio/wav")
    def tracked_chunks() -> Iterator[bytes]:
        first_audio_ms: float | None = None
        total_bytes = 0
        try:
            for chunk in chunks:
                if first_audio_ms is None:
                    first_audio_ms = (time.perf_counter() - started) * 1000
                total_bytes += len(chunk)
                yield chunk
        finally:
            total_ms = (time.perf_counter() - started) * 1000
            record_event(
                "tts",
                request.input,
                total_ms,
                audio_duration_ms=total_bytes / (SAMPLE_RATE * 2) * 1000,
                audio_bytes=total_bytes,
                details={
                    "model": request.model,
                    "voice": request.voice,
                    "format": "pcm",
                    "first_audio_ms": round(first_audio_ms, 2) if first_audio_ms is not None else None,
                },
            )

    return StreamingResponse(tracked_chunks(), media_type="audio/pcm")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8091, log_level="info")
