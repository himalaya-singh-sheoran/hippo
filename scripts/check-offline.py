#!/usr/bin/env python3
"""Local-only readiness check for a clean install.

Checks the parts of the offline promise that can be checked without starting
the voice stack:

- the LLM, STT and TTS endpoints in configs/hippo.yaml point at loopback;
- the launchers set the Hugging Face offline flags;
- the Python environment and the local model files are present.

Web search, stock quotes and job boards are user-requested tools; they are not
part of the voice loop and do not start with it. This check does not launch
anything and writes nothing. Run it after a fresh setup:

    .\\.venv\\Scripts\\python.exe scripts\\check-offline.py
"""

from __future__ import annotations

import sys
from pathlib import Path
from urllib.parse import urlsplit

import yaml

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "configs" / "hippo.yaml"
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
REQUIRED_FILES = (
    ".venv/Scripts/python.exe",
    "models/qwen35-4b/Qwen3.5-4B-UD-Q4_K_XL.gguf",
    "data/llama-cuda-12.4/bin/llama-server.exe",
    "models/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8/encoder.int8.onnx",
    "models/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8/decoder.int8.onnx",
    "models/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8/joiner.int8.onnx",
    "models/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8/tokens.txt",
    "models/goonj-1-82M/kokoro_hindi_final.pth",
    "models/goonj-1-82M/config.json",
    "models/goonj-1-82M/voices/en_priya.pt",
    "data/nltk_data/tokenizers/punkt_tab/english/abbrev_types.txt",
    "data/nltk_data/taggers/averaged_perceptron_tagger_eng/averaged_perceptron_tagger_eng.weights.json",
)
# The launchers that must set the offline flags themselves. start-all.ps1
# delegates to start-everything.ps1 and sets none of them, so the real
# launcher is what gets checked (checking start-all.ps1 failed this script
# forever after the delegation was introduced).
OFFLINE_SCRIPTS = ("scripts/start-everything.ps1", "scripts/start-hippo.ps1", "scripts/start-tts.ps1")
OFFLINE_FLAGS = ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "HF_HUB_DISABLE_TELEMETRY")


def _endpoint_host(url: str) -> str:
    parts = urlsplit(str(url or "").strip())
    return (parts.hostname or "").lower()


def _loopback(url: str) -> bool:
    return _endpoint_host(url) in LOOPBACK


def check() -> list[str]:
    problems: list[str] = []
    if not CONFIG_PATH.is_file():
        return [f"config not found: {CONFIG_PATH}"]
    try:
        config = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        return [f"could not read the config: {exc}"]

    blocks = config.get("blocks") or {}
    endpoints = {
        "STT": ((blocks.get("stt") or {}).get("settings") or {}).get("openai_stt_base_url"),
        "TTS": ((blocks.get("tts") or {}).get("settings") or {}).get("openai_tts_base_url"),
        "LLM": ((blocks.get("llm") or {}).get("settings") or {}).get("responses_api_base_url"),
    }
    for name, url in endpoints.items():
        if not url:
            problems.append(f"{name} endpoint is not set")
        elif not _loopback(str(url)):
            problems.append(f"{name} endpoint is not loopback: {url}")
        else:
            print(f"[OK] {name} endpoint is local: {url}")

    for script in OFFLINE_SCRIPTS:
        path = ROOT / script
        if not path.is_file():
            problems.append(f"launcher missing: {script}")
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        missing = [flag for flag in OFFLINE_FLAGS if flag not in text]
        if missing:
            problems.append(f"{script} does not set: {', '.join(missing)}")
        else:
            print(f"[OK] {script} sets the offline flags")

    for relative in REQUIRED_FILES:
        path = ROOT / relative
        if not path.is_file():
            problems.append(f"missing file: {relative}")
        else:
            print(f"[OK] {relative}")

    return problems


def main() -> int:
    problems = check()
    if problems:
        for item in problems:
            print(f"[FAIL] {item}")
        print("Offline check failed. Run the setup steps in README.md first.")
        return 1
    print("Offline readiness check passed. This checks config and files only; it does not start a voice turn.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
