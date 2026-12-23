"""Read and update the voice pipeline stages in configs/hippo.yaml.

The voice server reads ``blocks`` (vad, stt, llm, tts) from the YAML file.
This module exposes those settings to the UI so a compatible model or endpoint
can be swapped in without hand-editing the file. Updates are written at the
line level, so comments and the rest of the file stay intact. The voice server
must be restarted for a change to take effect.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "configs" / "hippo.yaml"

STAGE_FIELDS: dict[str, dict[str, Any]] = {
    "vad": {
        "backend": {"choices": ["silero"]},
        "settings": {
            "thresh": "float",
            "min_silence_ms": "int",
            "min_speech_ms": "int",
            "min_speech_continuation_ms": "int",
            "interrupt_min_speech_ms": "int",
            "interrupt_min_level_dbfs": "float",
            "speculative_reopen_ms": "int",
            "smart_turn": "bool",
            "smart_turn_max_wait_ms": "int",
            "smart_turn_incomplete_delay_ms": "int",
            "smart_turn_cpu_count": "int",
        },
    },
    "stt": {
        "backend": {"choices": ["openai"]},
        "settings": {
            "openai_stt_base_url": "str",
            "openai_stt_model": "str",
            "openai_stt_response_format": "str",
            "openai_stt_timeout": "int",
        },
    },
    "llm": {
        # chat-completions works with any OpenAI-compatible endpoint
        # (llama.cpp, Ollama, vLLM, OpenAI, ...); responses-api is the
        # OpenAI Responses API shape that llama.cpp also speaks.
        "backend": {"choices": ["chat-completions", "responses-api"]},
        "settings": {
            "model_name": "str",
            "responses_api_base_url": "str",
            "responses_api_api_key": "str",
            "responses_api_stream": "bool",
            "stream_batch_sentences": "int",
            "chat_size": "int",
        },
    },
    "tts": {
        "backend": {"choices": ["openai"]},
        "settings": {
            "openai_tts_base_url": "str",
            "openai_tts_model": "str",
            "openai_tts_voice": "str",
            "openai_tts_response_format": "str",
            "openai_tts_sample_rate": "int",
            "openai_tts_speed": "float",
            "openai_tts_timeout": "int",
        },
    },
}

STAGE_LABELS = {
    "vad": "Voice activity (VAD)",
    "stt": "Speech to text (STT)",
    "llm": "Language model (LLM)",
    "tts": "Text to speech (TTS)",
}


class PipelineError(ValueError):
    """A pipeline setting the user can fix in the form."""


def _read_text(path: Path) -> str:
    with path.open("r", encoding="utf-8", newline="") as stream:
        return stream.read()


def _load_yaml(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(_read_text(path)) or {}
    except (OSError, yaml.YAMLError):
        return {}
    return data if isinstance(data, dict) else {}


def load_pipeline(config_path: Path | str | None = None) -> dict[str, Any]:
    path = Path(config_path) if config_path else CONFIG_PATH
    config = _load_yaml(path)
    blocks = config.get("blocks") if isinstance(config.get("blocks"), dict) else {}
    stages: dict[str, Any] = {}
    for stage, spec in STAGE_FIELDS.items():
        block = blocks.get(stage) if isinstance(blocks.get(stage), dict) else {}
        settings = block.get("settings") if isinstance(block.get("settings"), dict) else {}
        values: dict[str, Any] = {}
        for key, kind in spec["settings"].items():
            raw = settings.get(key)
            if raw is None:
                values[key] = None
            elif kind == "bool":
                values[key] = bool(raw)
            elif kind == "int":
                try:
                    values[key] = int(raw)
                except (TypeError, ValueError):
                    values[key] = None
            elif kind == "float":
                try:
                    values[key] = float(raw)
                except (TypeError, ValueError):
                    values[key] = None
            else:
                values[key] = str(raw)
        stages[stage] = {
            "label": STAGE_LABELS.get(stage, stage),
            "kind": str(block.get("kind") or stage),
            "backend": str(block.get("backend") or ""),
            "settings": values,
        }
    return {"stages": stages, "config_file": "hippo.yaml"}


def load_voice_prompt(config_path: Path | str | None = None) -> str:
    path = Path(config_path) if config_path else CONFIG_PATH
    config = _load_yaml(path)
    blocks = config.get("blocks") if isinstance(config.get("blocks"), dict) else {}
    llm = blocks.get("llm") if isinstance(blocks.get("llm"), dict) else {}
    settings = llm.get("settings") if isinstance(llm.get("settings"), dict) else {}
    return str(settings.get("init_chat_prompt") or "")


def _coerce(stage: str, key: str, kind: str, value: Any) -> Any:
    if kind == "bool":
        if not isinstance(value, bool):
            raise PipelineError(f"{stage}.{key} must be true or false.")
        return value
    if kind == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            raise PipelineError(f"{stage}.{key} must be a whole number.")
        return value
    if kind == "float":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise PipelineError(f"{stage}.{key} must be a number.")
        return float(value)
    text = str(value if value is not None else "").strip()
    if not text:
        raise PipelineError(f"{stage}.{key} cannot be empty.")
    if key.endswith("_base_url"):
        if not (text.startswith("http://") or text.startswith("https://")):
            raise PipelineError(f"{stage}.{key} must start with http:// or https://.")
    return text


def _validate_stage(stage: str, payload: Any) -> tuple[str | None, dict[str, Any]]:
    spec = STAGE_FIELDS.get(stage)
    if spec is None:
        raise PipelineError(f"Unknown pipeline stage: {stage}.")
    if not isinstance(payload, dict):
        raise PipelineError(f"Stage {stage} must be an object.")
    allowed = {"backend", "settings"}
    unknown = set(payload) - allowed
    if unknown:
        raise PipelineError(f"Unknown field for {stage}: {sorted(unknown)[0]}.")
    backend: str | None = None
    if "backend" in payload:
        backend = str(payload.get("backend") or "").strip()
        choices = spec["backend"]["choices"]
        if backend not in choices:
            raise PipelineError(
                f"{stage}.backend must be one of: {', '.join(choices)}."
            )
    settings: dict[str, Any] = {}
    raw_settings = payload.get("settings")
    if raw_settings is not None:
        if not isinstance(raw_settings, dict):
            raise PipelineError(f"{stage}.settings must be an object.")
        unknown = set(raw_settings) - set(spec["settings"])
        if unknown:
            raise PipelineError(f"Unknown setting for {stage}: {sorted(unknown)[0]}.")
        for key, value in raw_settings.items():
            settings[key] = _coerce(stage, key, spec["settings"][key], value)
    return backend, settings


def _format_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    if text == "":
        return '""'
    dumped = yaml.safe_dump(text, default_flow_style=True, allow_unicode=True).strip()
    if dumped.endswith("\n..."):
        dumped = dumped[:-4].strip()
    if "\n" in dumped:
        return json.dumps(text, ensure_ascii=False)
    return dumped


def _find_path(lines: list[str], path: list[str]) -> tuple[int | None, int | None]:
    stack: list[tuple[int, str]] = []
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if stripped.startswith("- ") or ":" not in stripped:
            continue
        key = stripped.split(":", 1)[0].strip()
        while stack and stack[-1][0] >= indent:
            stack.pop()
        stack.append((indent, key))
        if [item[1] for item in stack] == path:
            return index, indent
    return None, None


def _is_block_indicator(line: str) -> bool:
    if ":" not in line:
        return False
    value = line.split(":", 1)[1].strip()
    return value in {">", ">-", ">+", "|", "|-", "|+"}


def _replace_block(
    lines: list[str], index: int, indent: int, key: str, text: str, newline: str
) -> None:
    end = index + 1
    while end < len(lines):
        line = lines[end]
        if line.strip() == "":
            end += 1
            continue
        if len(line) - len(line.lstrip(" ")) > indent:
            end += 1
            continue
        break
    removed = lines[index + 1 : end]
    trailing = 0
    for line in reversed(removed):
        if line.strip() == "":
            trailing += 1
        else:
            break
    new_block = [" " * indent + f"{key}: |-{newline}"]
    for part in str(text).splitlines():
        if part.strip():
            new_block.append(" " * (indent + 2) + part.rstrip() + newline)
        else:
            new_block.append(newline)
    lines[index:end] = new_block + [newline] * trailing


def _update_yaml_text(text: str, updates: list[tuple[list[str], Any]]) -> str:
    lines = text.splitlines(keepends=True)
    newline = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"
    if lines and not lines[-1].endswith(("\n", "\r")):
        lines[-1] += newline
    all_found = all(_find_path(lines, path)[0] is not None for path, _ in updates)
    if all_found:
        for path, value in updates:
            index, indent = _find_path(lines, path)
            if index is None or indent is None:
                continue
            key = path[-1]
            if isinstance(value, str) and ("\n" in value or _is_block_indicator(lines[index])):
                _replace_block(lines, index, indent, key, value, newline)
            else:
                lines[index] = " " * indent + f"{key}: {_format_scalar(value)}{newline}"
        new_text = "".join(lines)
    else:
        data = yaml.safe_load(text) or {}
        for path, value in updates:
            node = data
            for key in path[:-1]:
                if not isinstance(node.get(key), dict):
                    node[key] = {}
                node = node[key]
            node[path[-1]] = value
        new_text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
    parsed = yaml.safe_load(new_text) or {}
    for path, value in updates:
        node: Any = parsed
        for key in path:
            if not isinstance(node, dict) or key not in node:
                raise PipelineError("The config update did not apply.")
            node = node[key]
        if node != value:
            raise PipelineError("The config update did not apply.")
    return new_text


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="") as stream:
            stream.write(text)
        os.replace(temp_name, path)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def save_pipeline(
    config_path: Path | str | None, payload: dict[str, Any]
) -> dict[str, Any]:
    path = Path(config_path) if config_path else CONFIG_PATH
    if not isinstance(payload, dict):
        raise PipelineError("Send a JSON object.")
    if "stages" in payload:
        if not isinstance(payload.get("stages"), dict):
            raise PipelineError("stages must be an object.")
        stages_payload = payload["stages"]
    else:
        stages_payload = payload
    unknown = set(stages_payload) - set(STAGE_FIELDS)
    if unknown:
        raise PipelineError(f"Unknown pipeline stage: {sorted(unknown)[0]}.")
    if not stages_payload:
        raise PipelineError("Nothing to update.")
    updates: list[tuple[list[str], Any]] = []
    for stage, stage_payload in stages_payload.items():
        backend, settings = _validate_stage(stage, stage_payload)
        if backend is not None:
            updates.append((["blocks", stage, "backend"], backend))
        for key, value in settings.items():
            updates.append((["blocks", stage, "settings", key], value))
    try:
        text = _read_text(path)
    except OSError as exc:
        raise PipelineError(f"Could not read {path.name}: {exc}") from exc
    new_text = _update_yaml_text(text, updates)
    _write_atomic(path, new_text)
    return load_pipeline(path)


def set_voice_prompt(config_path: Path | str | None, text: str) -> str:
    path = Path(config_path) if config_path else CONFIG_PATH
    if not isinstance(text, str):
        raise PipelineError("The voice system prompt must be text.")
    clean = text.strip()
    if not clean:
        raise PipelineError("The voice system prompt cannot be empty.")
    try:
        current = _read_text(path)
    except OSError as exc:
        raise PipelineError(f"Could not read {path.name}: {exc}") from exc
    new_text = _update_yaml_text(
        current, [(["blocks", "llm", "settings", "init_chat_prompt"], clean)]
    )
    _write_atomic(path, new_text)
    return clean
