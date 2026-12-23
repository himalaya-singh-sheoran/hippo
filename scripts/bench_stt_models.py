"""Compare STT models on the same WAV files.

Use this to pick an STT model with numbers, not guesses. Two backends are
accepted per --model-dir and detected from the folder contents:

* sherpa-onnx Parakeet folders (encoder.int8.onnx + tokens.txt): decoded the
  same way as `scripts/hippo_stt_server.py` (nemo_transducer, greedy, int8).
* faster-whisper CTranslate2 folders (model.bin, e.g. from
  scripts/download-whisper.ps1): greedy, language="en", no VAD filter — the
  same call the server's faster-whisper backend makes.

Example:
    python scripts/bench_stt_models.py \
        --wav-dir logs/stt_audio \
        --reference data/wer_reference.txt \
        --model-dir models/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8 \
        --model-dir models/faster-whisper-small-int8
"""

from __future__ import annotations

import argparse
import json
import time
import wave
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import sherpa_onnx
from scipy.signal import resample_poly

from benchmark import _edit_distance, _normalize

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def build_recognizer(model_dir: Path, threads: int) -> sherpa_onnx.OfflineRecognizer:
    files = {
        "encoder": model_dir / "encoder.int8.onnx",
        "decoder": model_dir / "decoder.int8.onnx",
        "joiner": model_dir / "joiner.int8.onnx",
        "tokens": model_dir / "tokens.txt",
    }
    missing = [str(path) for path in files.values() if not path.is_file()]
    if missing:
        raise SystemExit(f"Missing model files: {', '.join(missing)}")
    return sherpa_onnx.OfflineRecognizer.from_transducer(
        **{name: str(path) for name, path in files.items()},
        model_type="nemo_transducer",
        num_threads=threads,
        sample_rate=16000,
        feature_dim=80,
        decoding_method="greedy_search",
        provider="cpu",
    )


def build_whisper(model_dir: Path, threads: int):
    """Load a CTranslate2 Whisper folder, like the server's faster-whisper backend."""
    from faster_whisper import WhisperModel

    required = {"model.bin", "config.json", "tokenizer.json", "vocabulary.txt"}
    missing = sorted(name for name in required if not (model_dir / name).is_file())
    if missing:
        raise SystemExit(f"Missing faster-whisper files in {model_dir}: {', '.join(missing)}")
    return WhisperModel(str(model_dir), device="cpu", compute_type="int8", cpu_threads=threads)


def build_model(model_dir: Path, threads: int):
    """Return (backend_name, model) for a Parakeet or faster-whisper folder."""
    if (model_dir / "model.bin").is_file():
        return "faster-whisper", build_whisper(model_dir, threads)
    return "sherpa-onnx", build_recognizer(model_dir, threads)


def decode_samples(backend: str, model, samples: np.ndarray) -> str:
    if backend == "sherpa-onnx":
        stream = model.create_stream()
        stream.accept_waveform(16000, samples)
        model.decode_stream(stream)
        return stream.result.text.strip()
    segments, _info = model.transcribe(
        samples,
        language="en",
        beam_size=1,
        vad_filter=False,
        condition_on_previous_text=False,
    )
    return " ".join(segment.text.strip() for segment in segments).strip()


def read_wav(path: Path) -> tuple[np.ndarray, float]:
    """Mono float32 at 16 kHz, the rate the server uses."""
    with wave.open(str(path), "rb") as wav:
        if wav.getnchannels() != 1 or wav.getsampwidth() != 2:
            raise SystemExit(f"{path} is not mono 16-bit PCM")
        rate = wav.getframerate()
        seconds = wav.getnframes() / rate
        samples = np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2")
    audio = samples.astype(np.float32) / 32768.0
    if rate != 16000:
        audio = resample_poly(audio, 16000, rate).astype(np.float32)
    return audio, seconds


def main() -> int:
    parser = argparse.ArgumentParser(description="A/B two Parakeet folders on one audio set")
    parser.add_argument("--wav-dir", type=Path, required=True)
    parser.add_argument("--model-dir", type=Path, action="append", required=True)
    parser.add_argument("--reference", type=Path, help="One line per wav, in file-name order")
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--quiet", action="store_true", help="Do not write the JSON file")
    args = parser.parse_args()

    wavs = sorted(args.wav_dir.glob("*.wav"))
    if not wavs:
        raise SystemExit(f"No .wav files in {args.wav_dir}")
    audio = [read_wav(path) for path in wavs]
    total_seconds = sum(seconds for _, seconds in audio)

    references: list[list[str]] | None = None
    if args.reference:
        lines = [
            line.strip()
            for line in args.reference.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        if len(lines) != len(wavs):
            print(f"WARN: {len(lines)} reference lines for {len(wavs)} wav files; WER is skipped")
        else:
            references = [_normalize(line) for line in lines]

    report: dict[str, Any] = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "wav_dir": str(args.wav_dir),
        "files": len(wavs),
        "audio_seconds": round(total_seconds, 2),
        "models": {},
    }

    print("model                          WER      p50 ms   RTF    files")
    print("-" * 66)
    for model_dir in args.model_dir:
        name = model_dir.name
        backend, model = build_model(model_dir, args.threads)
        # One warm-up pass on the first clip, so load time stays out of the times.
        decode_samples(backend, model, audio[0][0])

        times_ms: list[float] = []
        heard: list[str] = []
        for samples, _ in audio:
            started = time.perf_counter()
            heard.append(decode_samples(backend, model, samples))
            times_ms.append((time.perf_counter() - started) * 1000)

        times_ms.sort()
        p50 = times_ms[len(times_ms) // 2]
        rtf = (sum(times_ms) / 1000.0) / total_seconds if total_seconds else 0.0

        errors = words = 0
        lines_out: list[dict[str, Any]] = []
        if references is not None:
            for index, (ref_words, text) in enumerate(zip(references, heard), start=1):
                distance = _edit_distance(ref_words, _normalize(text))
                errors += distance
                words += len(ref_words)
                lines_out.append({"line": index, "reference": " ".join(ref_words), "heard": text, "errors": distance})

        wer = (errors / words * 100.0) if words else None
        report["models"][name] = {
            "backend": backend,
            "wer_percent": round(wer, 2) if wer is not None else None,
            "errors": errors,
            "words": words,
            "p50_ms": round(p50, 1),
            "rtf": round(rtf, 3),
            "transcripts": heard,
            "lines": lines_out,
        }
        wer_text = f"{wer:6.2f}%" if wer is not None else "   n/a"
        label = name.removeprefix("sherpa-onnx-nemo-parakeet-tdt-")
        print(f"{label[:30]:30} {wer_text} {p50:8.1f} {rtf:6.3f} {len(wavs):5}")

    if not args.quiet:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        out = PROJECT_ROOT / "logs" / f"stt_ab_{stamp}.json"
        out.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"\nSaved: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
