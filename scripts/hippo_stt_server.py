"""Loopback OpenAI-compatible STT endpoint for the voice pipeline.

Two interchangeable CPU backends behind the same POST /v1/audio/transcriptions
API (the pipeline never sees the difference, and the ``model`` form field is
ignored on purpose so configs/hippo.yaml can name either one):

* ``sherpa-onnx`` (default): Parakeet TDT 0.6B v3 int8 ONNX.
* ``faster-whisper``: Whisper small/base int8 via CTranslate2. Pick it with
  ``HIPO_STT_BACKEND=faster-whisper`` after scripts/download-whisper.ps1.

Parakeet measured ~2.5 s for 4 s of speech under full pipeline load; the
faster-whisper backend exists to benchmark smaller/faster alternatives on the
same recorded audio (HIPO_STT_RECORD_DIR) before a swap is kept.
"""

from __future__ import annotations

import asyncio
import io
import os
import time
import wave
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Lock
from typing import AsyncIterator

import numpy as np
import sherpa_onnx
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import PlainTextResponse
from hippo_telemetry import record_event
from hippo_env import get_env

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MODEL_DIR = Path(
    get_env("PARAKEET_MODEL_DIR",
        PROJECT_ROOT / "models" / "sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8",
    )
)
THREADS = int(get_env("STT_THREADS", "4"))

# Backend selection. "sherpa-onnx" keeps the historical Parakeet behaviour;
# "faster-whisper" loads a CTranslate2 Whisper model instead. Anything else is
# a startup error so a typo never silently serves the wrong model.
BACKEND = str(get_env("STT_BACKEND", "sherpa-onnx")).strip().lower()
if BACKEND not in {"sherpa-onnx", "faster-whisper"}:
    raise RuntimeError(f"HIPO_STT_BACKEND must be 'sherpa-onnx' or 'faster-whisper', got {BACKEND!r}")
WHISPER_MODEL_DIR = Path(
    get_env("WHISPER_MODEL_DIR", PROJECT_ROOT / "models" / "faster-whisper-small-int8")
)
WHISPER_COMPUTE_TYPE = str(get_env("WHISPER_COMPUTE_TYPE", "int8")).strip().lower()
# Parakeet TDT 0.6B v3 is English-only, so pin Whisper to English too. Auto
# detection can flip a Hinglish clip to Hindi and answer in Devanagari script,
# which breaks every downstream text consumer.
WHISPER_LANGUAGE = str(get_env("WHISPER_LANGUAGE", "en")).strip().lower() or None


def _pin_to_affinity() -> None:
    """Keep STT worker threads off the slow E-cores when affinity is set."""
    raw = str(get_env("STT_CPU_AFFINITY", "")).strip()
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
            print(f"STT pinned to CPUs {raw}.", flush=True)
    except Exception as exc:  # noqa: BLE001 - pinning is best effort
        print(f"STT CPU pin skipped: {exc}", flush=True)


_pin_to_affinity()
# Optional: keep the audio of each request, so two models can be compared on
# the same speech. Off unless HIPO_STT_RECORD_DIR is set. A relative path is
# taken from the project root, not from the folder the server was started in.
def resolve_record_dir() -> Path | None:
    raw = get_env("STT_RECORD_DIR")
    if not raw:
        return None
    path = Path(raw).expanduser()
    return path if path.is_absolute() else PROJECT_ROOT / path


RECORD_DIR = resolve_record_dir()
RECORD_MAX = int(get_env("STT_RECORD_MAX", "60"))
record_lock = Lock()
record_count = 0


def create_recognizer() -> sherpa_onnx.OfflineRecognizer:
    required = {
        "encoder": MODEL_DIR / "encoder.int8.onnx",
        "decoder": MODEL_DIR / "decoder.int8.onnx",
        "joiner": MODEL_DIR / "joiner.int8.onnx",
        "tokens": MODEL_DIR / "tokens.txt",
    }
    missing = [str(path) for path in required.values() if not path.is_file()]
    if missing:
        raise RuntimeError(f"Parakeet int8 model files are missing: {', '.join(missing)}")
    return sherpa_onnx.OfflineRecognizer.from_transducer(
        **{name: str(path) for name, path in required.items()},
        model_type="nemo_transducer",
        num_threads=THREADS,
        sample_rate=16000,
        feature_dim=80,
        decoding_method="greedy_search",
        provider="cpu",
    )


def create_whisper_model():
    """Load a CTranslate2 Whisper model for the faster-whisper backend."""
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise RuntimeError(
            "HIPO_STT_BACKEND=faster-whisper needs the faster-whisper package. "
            "Run 'uv sync' after scripts/download-whisper.ps1, or set "
            "HIPO_STT_BACKEND=sherpa-onnx to keep Parakeet."
        ) from exc
    required = {"model.bin", "config.json", "tokenizer.json", "vocabulary.txt"}
    missing = sorted(name for name in required if not (WHISPER_MODEL_DIR / name).is_file())
    if missing:
        raise RuntimeError(
            f"faster-whisper model files are missing in {WHISPER_MODEL_DIR}: {', '.join(missing)}. "
            "Run scripts/download-whisper.ps1."
        )
    print(
        f"Loading faster-whisper '{WHISPER_MODEL_DIR.name}' (compute_type={WHISPER_COMPUTE_TYPE}, "
        f"cpu_threads={THREADS})...",
        flush=True,
    )
    return WhisperModel(
        str(WHISPER_MODEL_DIR),
        device="cpu",
        compute_type=WHISPER_COMPUTE_TYPE,
        cpu_threads=THREADS,
    )


recognizer: sherpa_onnx.OfflineRecognizer | None = None
whisper_model = None
recognizer_lock = Lock()


def _active_model():
    return recognizer if BACKEND == "sherpa-onnx" else whisper_model


def _model_label() -> str:
    return MODEL_DIR.name if BACKEND == "sherpa-onnx" else WHISPER_MODEL_DIR.name


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    global recognizer, whisper_model
    if RECORD_DIR is None:
        print("STT recording is off; set HIPO_STT_RECORD_DIR to keep the audio.", flush=True)
    else:
        RECORD_DIR.mkdir(parents=True, exist_ok=True)
        print(f"STT recording is on: {RECORD_DIR} (max {RECORD_MAX} files)", flush=True)
    if BACKEND == "sherpa-onnx":
        recognizer = create_recognizer()
    else:
        whisper_model = create_whisper_model()
    print(f"STT backend ready: {BACKEND} ({_model_label()}).", flush=True)
    yield
    recognizer = None
    whisper_model = None


app = FastAPI(title="Hippo local STT", docs_url=None, redoc_url=None, lifespan=lifespan)


@app.get("/health")
def health() -> dict[str, str]:
    return {
        "status": "ok" if _active_model() is not None else "loading",
        "backend": BACKEND,
        "model": _model_label(),
    }


def save_audio(payload: bytes) -> None:
    """Keep the WAV when HIPO_STT_RECORD_DIR is set, up to RECORD_MAX files."""
    global record_count
    if RECORD_DIR is None:
        return
    with record_lock:
        if record_count >= RECORD_MAX:
            return
        RECORD_DIR.mkdir(parents=True, exist_ok=True)
        record_count += 1
        path = RECORD_DIR / f"turn_{record_count:03d}.wav"
    path.write_bytes(payload)


def _transcribe_parakeet(samples: np.ndarray) -> str:
    if recognizer is None:
        raise HTTPException(status_code=503, detail="Parakeet is still loading.")
    with recognizer_lock:
        stream = recognizer.create_stream()
        stream.accept_waveform(16000, samples)
        recognizer.decode_stream(stream)
        return stream.result.text.strip()


def _transcribe_whisper(samples: np.ndarray) -> str:
    if whisper_model is None:
        raise HTTPException(status_code=503, detail="faster-whisper is still loading.")
    with recognizer_lock:
        # Greedy decoding, like Parakeet's greedy_search, and no built-in VAD:
        # the pipeline already ran Silero VAD, and a second VAD pass only adds
        # latency. Short clips need no anti-hallucination history handling.
        segments, _info = whisper_model.transcribe(
            samples,
            language=WHISPER_LANGUAGE,
            beam_size=1,
            vad_filter=False,
            condition_on_previous_text=False,
        )
        return " ".join(segment.text.strip() for segment in segments).strip()


def transcribe_wav(payload: bytes) -> str:
    try:
        with wave.open(io.BytesIO(payload), "rb") as wav:
            if wav.getnchannels() != 1 or wav.getsampwidth() != 2 or wav.getframerate() != 16000:
                raise HTTPException(status_code=400, detail="Expected mono 16 kHz 16-bit PCM WAV audio.")
            samples = np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2").astype(np.float32) / 32768.0
    except (wave.Error, EOFError) as exc:
        raise HTTPException(status_code=400, detail="Invalid WAV audio.") from exc

    if samples.size == 0:
        return ""
    if BACKEND == "sherpa-onnx":
        return _transcribe_parakeet(samples)
    return _transcribe_whisper(samples)


@app.post("/v1/audio/transcriptions")
async def transcriptions(
    file: UploadFile = File(...),
    model: str | None = Form(default=None),
    response_format: str = Form(default="json"),
):
    del model
    if response_format not in {"json", "text"}:
        raise HTTPException(status_code=400, detail="response_format must be json or text.")
    payload = await file.read()
    save_audio(payload)
    try:
        with wave.open(io.BytesIO(payload), "rb") as wav:
            audio_duration_ms = wav.getnframes() / wav.getframerate() * 1000
    except (wave.Error, EOFError, ZeroDivisionError):
        audio_duration_ms = None
    started = time.perf_counter()
    text = await asyncio.to_thread(transcribe_wav, payload)
    record_event(
        "stt",
        text,
        (time.perf_counter() - started) * 1000,
        audio_duration_ms=audio_duration_ms,
        audio_bytes=len(payload),
        details={"model": _model_label(), "backend": BACKEND},
    )
    if response_format == "text":
        return PlainTextResponse(text)
    return {"text": text}
