"""Model connection catalogue and protected API key storage.

Connections live in SQLite. Optional API keys are sealed with Windows DPAPI for
the current account (base64 fallback when DPAPI is unavailable) and only a
reference is kept in ``model_connections.api_key_ref``. Public API responses
never include the key, only ``has_api_key``.
"""

from __future__ import annotations

import base64
import ctypes
import os
import threading
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from orchestrator.session_store import SessionStore, new_id, utc_now

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "configs" / "hippo.yaml"
BUILTIN_ID = "local-llama"
DEFAULT_BASE_URL = "http://127.0.0.1:8080/v1"
DEFAULT_MODEL_NAME = "local-qwen35-4b"
DEFAULT_CONTEXT_TOKENS = 8192
DEFAULT_MAX_OUTPUT_TOKENS = 512
BASE_MODEL_KEY = "base_model_id"
ROLES = ("general", "quick", "thinking")

_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}

_key_lock = threading.Lock()


class ConnectionError(ValueError):
    """A settings problem the user can fix in the form."""


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.c_uint32),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


ENTROPY = b"hippo-model-connections"


def _dpapi(data: bytes, *, protect: bool, entropy: bytes = ENTROPY) -> bytes | None:
    if os.name != "nt":
        return None
    try:
        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
    except (AttributeError, OSError):
        return None
    buffer_in = ctypes.create_string_buffer(data)
    buffer_entropy = ctypes.create_string_buffer(entropy)
    blob_in = _DataBlob(len(data), ctypes.cast(buffer_in, ctypes.POINTER(ctypes.c_char)))
    blob_entropy = _DataBlob(
        len(entropy), ctypes.cast(buffer_entropy, ctypes.POINTER(ctypes.c_char))
    )
    blob_out = _DataBlob()
    call = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    try:
        worked = call(
            ctypes.byref(blob_in),
            None,
            ctypes.byref(blob_entropy),
            None,
            None,
            0,
            ctypes.byref(blob_out),
        )
        if not worked:
            return None
        return ctypes.string_at(blob_out.pbData, int(blob_out.cbData))
    except (AttributeError, OSError, ValueError):
        return None
    finally:
        if blob_out.pbData:
            kernel32.LocalFree(blob_out.pbData)


def seal_key(text: str) -> str:
    raw = str(text or "").encode("utf-8")
    sealed = _dpapi(raw, protect=True)
    if sealed is None:
        return "plain:" + base64.b64encode(raw).decode("ascii")
    return "dpapi:" + base64.b64encode(sealed).decode("ascii")


def unseal_key(stored: str | None) -> str:
    text = str(stored or "")
    if not text:
        return ""
    scheme, _, payload = text.partition(":")
    try:
        raw = base64.b64decode(payload)
    except Exception:
        return ""
    if scheme == "dpapi":
        opened = _dpapi(raw, protect=False)
        if opened is None:
            return ""
        raw = opened
    return raw.decode("utf-8", errors="replace")


def _load_llm_settings() -> dict[str, Any]:
    try:
        config = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return {}
    blocks = config.get("blocks") if isinstance(config, dict) else None
    llm = (blocks or {}).get("llm") if isinstance(blocks, dict) else None
    settings = (llm or {}).get("settings") if isinstance(llm, dict) else None
    return settings if isinstance(settings, dict) else {}


def local_connection_defaults() -> dict[str, Any]:
    settings = _load_llm_settings()
    base_url = str(settings.get("responses_api_base_url") or DEFAULT_BASE_URL).strip()
    model_name = str(settings.get("model_name") or DEFAULT_MODEL_NAME).strip()
    api_key = str(settings.get("responses_api_api_key") or "").strip()
    return {
        "id": BUILTIN_ID,
        "label": "Local llama.cpp",
        "base_url": base_url,
        "model_name": model_name,
        "enabled": True,
        "allow_subagent": False,
        "require_approval": False,
        "context_tokens": DEFAULT_CONTEXT_TOKENS,
        "max_output_tokens": DEFAULT_MAX_OUTPUT_TOKENS,
        "api_key_ref": seal_key(api_key) if api_key else None,
        "role": "general",
        "builtin": True,
    }


def ensure_defaults(store: SessionStore) -> None:
    if not store.list_model_connections():
        store.insert_model_connection(local_connection_defaults())
    base_id = store.get_setting(BASE_MODEL_KEY)
    if not base_id or store.get_model_connection(base_id) is None:
        store.set_setting(BASE_MODEL_KEY, BUILTIN_ID)


def is_local_url(base_url: str) -> bool:
    host = (urlsplit(str(base_url or "")).hostname or "").lower()
    return host in _LOCAL_HOSTS


def public_connection(row: dict[str, Any]) -> dict[str, Any]:
    data = dict(row)
    key_ref = data.pop("api_key_ref", None)
    data["builtin"] = bool(data.get("builtin"))
    data["enabled"] = bool(data.get("enabled"))
    data["allow_subagent"] = bool(data.get("allow_subagent"))
    data["require_approval"] = bool(data.get("require_approval"))
    data["has_api_key"] = bool(key_ref)
    data["role"] = str(data.get("role") or "general")
    data["is_local"] = is_local_url(data.get("base_url", ""))
    data["endpoint_host"] = urlsplit(str(data.get("base_url") or "")).netloc
    return data


def _clean_text(value: Any, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def _positive_int(value: Any, name: str, *, required: bool = False) -> int | None:
    if value is None or value == "":
        if required:
            raise ConnectionError(f"{name} is required.")
        return None
    if isinstance(value, bool):
        raise ConnectionError(f"{name} must be a whole number.")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ConnectionError(f"{name} must be a whole number.") from None
    if number <= 0 or number > 2_000_000:
        raise ConnectionError(f"{name} must be between 1 and 2,000,000.")
    return number


def validate_payload(data: dict[str, Any], *, partial: bool = False) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ConnectionError("Send a JSON object.")
    allowed = {
        "label",
        "base_url",
        "model_name",
        "api_key",
        "clear_api_key",
        "context_tokens",
        "max_output_tokens",
        "enabled",
        "allow_subagent",
        "require_approval",
        "role",
    }
    unknown = set(data) - allowed
    if unknown:
        raise ConnectionError(f"Unknown field: {sorted(unknown)[0]}.")
    clean: dict[str, Any] = {}
    if "label" in data or not partial:
        label = _clean_text(data.get("label"), 80)
        if not label:
            raise ConnectionError("Give the connection a label.")
        clean["label"] = label
    if "base_url" in data or not partial:
        base_url = str(data.get("base_url") or "").strip().rstrip("/")
        parsed = urlsplit(base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ConnectionError("Base URL must start with http:// or https:// and include a host.")
        if parsed.username or parsed.password:
            raise ConnectionError("Do not put a login inside the base URL.")
        if parsed.scheme != "https" and not is_local_url(base_url):
            raise ConnectionError("Remote connections must use HTTPS.")
        clean["base_url"] = base_url
    if "model_name" in data or not partial:
        model_name = _clean_text(data.get("model_name"), 160)
        if not model_name:
            raise ConnectionError("Enter the exact model name.")
        clean["model_name"] = model_name
    if "context_tokens" in data:
        clean["context_tokens"] = _positive_int(data.get("context_tokens"), "Context tokens")
    if "max_output_tokens" in data:
        clean["max_output_tokens"] = _positive_int(
            data.get("max_output_tokens"), "Max output tokens"
        )
    for flag in ("enabled", "allow_subagent", "require_approval"):
        if flag in data:
            if not isinstance(data[flag], bool):
                raise ConnectionError(f"{flag} must be true or false.")
            clean[flag] = data[flag]
    if "role" in data:
        role = str(data.get("role") or "").strip().lower()
        if role not in ROLES:
            raise ConnectionError("Role must be general, quick, or thinking.")
        clean["role"] = role
    if data.get("clear_api_key") is True:
        clean["api_key_ref"] = None
    else:
        api_key = data.get("api_key")
        if api_key is not None and str(api_key) != "":
            if len(str(api_key)) > 4000:
                raise ConnectionError("That API key is too long.")
            clean["api_key_ref"] = seal_key(str(api_key))
    return clean


def add_connection(store: SessionStore, data: dict[str, Any]) -> dict[str, Any]:
    clean = validate_payload(data, partial=False)
    row = store.insert_model_connection(clean)
    return row


def update_connection(store: SessionStore, connection_id: str, data: dict[str, Any]) -> dict[str, Any]:
    existing = store.get_model_connection(connection_id)
    if existing is None:
        raise KeyError(connection_id)
    clean = validate_payload(data, partial=True)
    updated = store.update_model_connection(connection_id, **clean)
    return updated or existing


def delete_connection(store: SessionStore, connection_id: str) -> None:
    existing = store.get_model_connection(connection_id)
    if existing is None:
        raise KeyError(connection_id)
    if existing.get("builtin"):
        raise ConnectionError("The built-in local connection cannot be deleted. Disable it instead.")
    if store.get_setting(BASE_MODEL_KEY) == connection_id:
        raise ConnectionError("Select another base model first.")
    store.delete_model_connection(connection_id)


def select_base_model(store: SessionStore, connection_id: str) -> dict[str, Any]:
    existing = store.get_model_connection(connection_id)
    if existing is None:
        raise KeyError(connection_id)
    if not existing.get("enabled"):
        raise ConnectionError("That connection is disabled. Enable it first.")
    store.set_setting(BASE_MODEL_KEY, connection_id)
    return existing


def get_base_connection(store: SessionStore) -> dict[str, Any] | None:
    base_id = store.get_setting(BASE_MODEL_KEY) or BUILTIN_ID
    row = store.get_model_connection(base_id)
    if row is None or not row.get("enabled"):
        return None
    return row


def connection_secret(row: dict[str, Any]) -> str:
    return unseal_key(row.get("api_key_ref"))
