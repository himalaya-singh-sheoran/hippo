"""Validated tool and MCP-server overrides for the UI.

Global overrides live in ``configs/tools.local.yaml`` (atomic replace, typed
allowlist) so ``configs/hippo.yaml`` is never rewritten from the browser.
Per-session overrides live in SQLite (``tool_settings``).

Only safe fields can change: enabled state, description, keywords, timeout,
maximum model result characters, and approval policy ``default`` or ``always``.
Mandatory approval tools can never be weakened.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any

import yaml

from orchestrator.session_store import SessionStore
from orchestrator import ext_store  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
LOCAL_PATH = Path(ext_store.get_env("TOOLS_LOCAL") or (ROOT / "configs" / "tools.local.yaml"))

ALLOWED_FIELDS = {
    "enabled",
    "description",
    "keywords",
    "timeout_seconds",
    "max_result_chars",
    "approval_policy",
}
TIMEOUT_MIN = 1.0
TIMEOUT_MAX = 120.0
RESULT_MIN = 100
RESULT_MAX = 20000
DEFAULT_TIMEOUT = 15.0
DEFAULT_RESULT_CHARS = 2000

# Tools that must always ask before acting. The UI can add approvals with
# "always" but cannot remove these.
MANDATORY_APPROVAL_TOOLS = {
    "web_fetch",
    "send_email",
    "job_apply_confirm",
    "fs_create_file",
    "fs_append_file",
    "browser_click",
    "browser_type",
    "screen_ocr",
    "clipboard_set",
    "git_stage",
    "git_commit",
    "git_branch_create",
    "sandbox_run",
    "vault_get",
    "vault_add",
    "vault_delete",
    "vault_import",
    # Phase 4 skills: a skill's text joins the agent's instructions, and
    # doc_build writes a new Office file — both need a spoken/typed yes.
    "skill_save",
    "skill_delete",
    "skill_import",
    "doc_build",
}

# Templates used when the model asks for one of the mandatory tools.
APPROVAL_PROMPTS = {
    "web_fetch": "Fetch {url}?",
    "send_email": "Send that email?",
    "job_apply_confirm": "Save that application draft?",
    "fs_create_file": "Create {path}?",
    "fs_append_file": "Add to {path}?",
    "browser_click": "Click {selector} on the page?",
    "browser_type": "Type into {selector}?",
    "screen_ocr": "Read the screen and extract its text?",
    "clipboard_set": "Replace the clipboard text?",
    "git_stage": "Stage those files?",
    "git_commit": "Commit with that message?",
    "git_branch_create": "Create that branch?",
    "sandbox_run": "Run this code in the sandbox?",
    "vault_get": "Reveal a saved secret from the vault for {name}?",
    "vault_add": "Save that secret in the vault?",
    "vault_delete": "Delete that vault item?",
    "vault_import": "Import those saved items into the vault?",
    "skill_save": "Save the skill {name}? Its text joins Hippo's instructions.",
    "skill_delete": "Delete the skill {name}?",
    "skill_import": "Import that skill? Its text joins Hippo's instructions.",
    "doc_build": "Create that {format} file at {path}?",
}


class SettingsError(ValueError):
    """An invalid settings edit that the API returns as HTTP 400."""


def validate_patch(patch: Any) -> dict[str, Any]:
    if not isinstance(patch, dict):
        raise SettingsError("Send a JSON object.")
    unknown = set(patch) - ALLOWED_FIELDS
    if unknown:
        raise SettingsError(f"Field is read-only or unknown: {sorted(unknown)[0]}.")
    clean: dict[str, Any] = {}
    if "enabled" in patch:
        if not isinstance(patch["enabled"], bool):
            raise SettingsError("enabled must be true or false.")
        clean["enabled"] = patch["enabled"]
    if "description" in patch:
        if not isinstance(patch["description"], str):
            raise SettingsError("description must be text.")
        text = " ".join(patch["description"].split())[:500]
        clean["description"] = text
    if "keywords" in patch:
        value = patch["keywords"]
        if isinstance(value, list):
            if len(value) > 30 or any(not isinstance(item, str) for item in value):
                raise SettingsError("keywords must be a short list of words.")
            value = ", ".join(" ".join(item.split()) for item in value if item.strip())
        if not isinstance(value, str):
            raise SettingsError("keywords must be text.")
        clean["keywords"] = " ".join(value.split())[:300]
    if "timeout_seconds" in patch:
        value = patch["timeout_seconds"]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise SettingsError("timeout_seconds must be a number.")
        if not TIMEOUT_MIN <= float(value) <= TIMEOUT_MAX:
            raise SettingsError(
                f"timeout_seconds must be between {int(TIMEOUT_MIN)} and {int(TIMEOUT_MAX)}."
            )
        clean["timeout_seconds"] = float(value)
    if "max_result_chars" in patch:
        value = patch["max_result_chars"]
        if isinstance(value, bool) or not isinstance(value, int):
            raise SettingsError("max_result_chars must be a whole number.")
        if not RESULT_MIN <= value <= RESULT_MAX:
            raise SettingsError(
                f"max_result_chars must be between {RESULT_MIN} and {RESULT_MAX}."
            )
        clean["max_result_chars"] = value
    if "approval_policy" in patch:
        value = patch["approval_policy"]
        if value not in {"default", "always"}:
            raise SettingsError("approval_policy must be 'default' or 'always'.")
        clean["approval_policy"] = value
    return clean


def _load_local(path: Path = LOCAL_PATH) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        return {}
    except (OSError, yaml.YAMLError) as exc:
        raise SettingsError(f"Could not read {path.name}: {exc}") from exc
    return data if isinstance(data, dict) else {}


def _save_local(data: dict[str, Any], path: Path = LOCAL_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = yaml.safe_dump(data, sort_keys=True, allow_unicode=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def local_tools(path: Path = LOCAL_PATH) -> dict[str, dict[str, Any]]:
    data = _load_local(path)
    tools = data.get("tools")
    if not isinstance(tools, dict):
        return {}
    return {str(name): dict(value) for name, value in tools.items() if isinstance(value, dict)}


def server_overrides(path: Path = LOCAL_PATH) -> dict[str, dict[str, Any]]:
    data = _load_local(path)
    servers = data.get("servers")
    if not isinstance(servers, dict):
        return {}
    return {str(name): dict(value) for name, value in servers.items() if isinstance(value, dict)}


def server_enabled(name: str, *, path: Path = LOCAL_PATH) -> bool:
    override = server_overrides(path).get(name)
    if override is not None and "enabled" in override:
        return bool(override["enabled"])
    return True


def set_server_enabled(name: str, enabled: bool, *, path: Path = LOCAL_PATH) -> None:
    if not isinstance(enabled, bool):
        raise SettingsError("enabled must be true or false.")
    data = _load_local(path)
    servers = data.get("servers")
    if not isinstance(servers, dict):
        servers = {}
    entry = servers.get(name)
    entry = dict(entry) if isinstance(entry, dict) else {}
    entry["enabled"] = enabled
    servers[name] = entry
    data["servers"] = servers
    _save_local(data, path)


def set_global(tool_name: str, patch: Any, *, path: Path = LOCAL_PATH) -> dict[str, Any]:
    clean = validate_patch(patch)
    data = _load_local(path)
    tools = data.get("tools")
    if not isinstance(tools, dict):
        tools = {}
    current = tools.get(tool_name)
    current = dict(current) if isinstance(current, dict) else {}
    current.update(clean)
    tools[tool_name] = current
    data["tools"] = tools
    _save_local(data, path)
    return get_global(tool_name, path=path)


def reset_global(tool_name: str, *, path: Path = LOCAL_PATH) -> None:
    data = _load_local(path)
    tools = data.get("tools")
    if not isinstance(tools, dict) or tool_name not in tools:
        return
    tools.pop(tool_name, None)
    if tools:
        data["tools"] = tools
    else:
        data.pop("tools", None)
    if data:
        _save_local(data, path)
    else:
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def get_global(tool_name: str, *, path: Path = LOCAL_PATH) -> dict[str, Any]:
    return dict(local_tools(path).get(tool_name) or {})


def get_session(store: SessionStore, session_id: str, tool_name: str) -> dict[str, Any]:
    items = store.get_tool_settings(session_id, tool_name)
    if not items:
        return {}
    item = dict(items[0])
    item.pop("scope", None)
    item.pop("tool_name", None)
    item.pop("revision", None)
    item.pop("updated_at", None)
    return {key: value for key, value in item.items() if value is not None}


def set_session(
    store: SessionStore, session_id: str, tool_name: str, patch: Any
) -> dict[str, Any]:
    clean = validate_patch(patch)
    store.upsert_tool_setting(session_id, tool_name, clean)
    return get_session(store, session_id, tool_name)


def reset_session(store: SessionStore, session_id: str, tool_name: str) -> None:
    store.delete_tool_setting(session_id, tool_name)


def effective(
    store: SessionStore,
    session_id: str | None,
    tool_name: str,
    *,
    path: Path = LOCAL_PATH,
) -> dict[str, Any]:
    """Merge global file overrides then session overrides."""
    merged: dict[str, Any] = {
        "enabled": True,
        "description": None,
        "keywords": "",
        "timeout_seconds": DEFAULT_TIMEOUT,
        "max_result_chars": DEFAULT_RESULT_CHARS,
        "approval_policy": "default",
    }
    merged.update(get_global(tool_name, path=path))
    if session_id:
        merged.update(get_session(store, session_id, tool_name))
    return merged
