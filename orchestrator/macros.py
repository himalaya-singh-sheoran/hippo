"""Voice macro storage: named lists of tool steps under ``data/macros``.

A macro is one JSON file, ``<slug>.json``, with a name, a short description and
a list of steps. Each step is ``{"tool": "<tool name>", "args": {...}}``. The
macros MCP server reads and writes the files; ``macro_run`` in the voice layer
plays the steps back through the tool registry.

Sandbox rule: a macro may only chain tools that run without spoken approval.
Tools in :data:`BLOCKED_TOOLS` (the approval-gated set plus the internal
server-side helpers) are refused at save time, and the runner refuses any step
whose tool has become approval-gated since. Sending mail or applying to a job
must stay a spoken, per-call decision.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]

from orchestrator import ext_store  # noqa: E402


logger = logging.getLogger(__name__)

# Tools a macro may never contain. Mirrors the approval-gated set in
# voice_tools.build_tool_registry plus the internal helpers the voice layer
# calls itself. Keeping the list here lets the MCP server enforce it without
# importing the voice module.
BLOCKED_TOOLS = frozenset(
    {
        "web_fetch",
        "send_email",
        "job_apply_draft",
        "job_apply_confirm",
        "fs_create_file",
        "fs_append_file",
        "email_get_draft",
        "email_contact_status",
        "email_preview_events",
        "background_jobs_updates",
        "job_search_run",
        "job_draft_get",
        "macro_run",
        "browser_click",
        "browser_type",
        "browser_open",
        "browser_close",
        "browser_read",
        "browser_search",
        "browser_tabs",
        "browser_screenshot",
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
        # Phase 4: approval-gated writes stay out of macros — a skill's text
        # joins the instructions, and doc_build creates a new Office file.
        "skill_save",
        "skill_delete",
        "skill_import",
        "doc_build",
    }
)

MAX_STEPS = 12
MAX_STEP_ARGS_CHARS = 2000
MAX_NAME_CHARS = 40
MAX_DESCRIPTION_CHARS = 120
NAME_RE = re.compile(r"[a-z0-9][a-z0-9 -]*")


class MacroError(Exception):
    """A refusal the user can hear as one short sentence."""


def macros_dir() -> Path:
    env = ext_store.get_env("MACROS_DIR", "").strip()
    if env:
        return Path(env)
    return ROOT / "data" / "macros"


def _slug(name: str) -> str:
    text = re.sub(r"\s+", " ", str(name or "").strip().lower())
    if not text or len(text) > MAX_NAME_CHARS or not NAME_RE.fullmatch(text):
        raise MacroError(
            "Macro names use lowercase letters, numbers, spaces and hyphens "
            f"and stay under {MAX_NAME_CHARS} characters."
        )
    return text.replace(" ", "-")


def _clean_steps(steps: Any) -> list[dict[str, Any]]:
    if not isinstance(steps, list) or not steps:
        raise MacroError("A macro needs at least one step.")
    if len(steps) > MAX_STEPS:
        raise MacroError(f"A macro has at most {MAX_STEPS} steps.")
    cleaned: list[dict[str, Any]] = []
    for index, step in enumerate(steps, start=1):
        if not isinstance(step, dict):
            raise MacroError(f"Step {index} is not an object.")
        tool = str(step.get("tool") or "").strip()
        if not tool or not re.fullmatch(r"[a-z0-9_]+", tool):
            raise MacroError(f"Step {index} has no tool name.")
        if tool in BLOCKED_TOOLS:
            raise MacroError(
                f"Step {index} uses {tool}, which needs spoken approval. "
                "A macro can only chain tools that run without a yes."
            )
        args = step.get("args") if isinstance(step.get("args"), dict) else {}
        if len(json.dumps(args, ensure_ascii=False, default=str)) > MAX_STEP_ARGS_CHARS:
            raise MacroError(f"Step {index} has too much data in its arguments.")
        cleaned.append({"tool": tool, "args": args})
    return cleaned


def _path(name: str) -> Path:
    return macros_dir() / f"{_slug(name)}.json"


def _record(name: str, description: str, steps: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "name": _slug(name),
        "description": str(description or "").strip()[:MAX_DESCRIPTION_CHARS],
        "steps": steps,
    }


def save(name: str, steps: Any, description: str = "") -> dict[str, Any]:
    """Create or replace a macro. Raises :class:`MacroError` on a refusal."""
    record = _record(name, description, _clean_steps(steps))
    path = macros_dir() / f"{record['name']}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(record, updated_at=time.strftime("%Y-%m-%dT%H:%M:%S"))
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("Saved macro %s (%d steps)", record["name"], len(record["steps"]))
    return record


def load(name: str) -> dict[str, Any]:
    path = _path(name)
    if not path.is_file():
        raise MacroError(f"I have no macro called {str(name or '').strip()!r}.")
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise MacroError(f"The macro {str(name or '').strip()!r} is damaged; delete and remake it.")
    if not isinstance(record, dict) or not isinstance(record.get("steps"), list):
        raise MacroError(f"The macro {str(name or '').strip()!r} is damaged; delete and remake it.")
    return record


def delete(name: str) -> str:
    path = _path(name)
    if not path.is_file():
        raise MacroError(f"I have no macro called {str(name or '').strip()!r}.")
    path.unlink()
    return f"Deleted the macro {path.stem.replace('-', ' ')}."


def summaries() -> list[dict[str, Any]]:
    """All macros, newest change first."""
    folder = macros_dir()
    if not folder.is_dir():
        return []
    found: list[tuple[float, dict[str, Any]]] = []
    for path in folder.glob("*.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            logger.warning("Skipping a damaged macro file: %s", path.name)
            continue
        if not isinstance(record, dict):
            continue
        found.append(
            (
                path.stat().st_mtime,
                {
                    "name": str(record.get("name") or path.stem),
                    "description": str(record.get("description") or ""),
                    "steps": len(record.get("steps") or []),
                },
            )
        )
    found.sort(key=lambda item: item[0], reverse=True)
    return [item[1] for item in found]


def export_text(name: str) -> str:
    record = load(name)
    shareable = {key: record[key] for key in ("name", "description", "steps") if key in record}
    return json.dumps(shareable, ensure_ascii=False, indent=2)


def import_text(text: str) -> dict[str, Any]:
    """Save a macro from shared JSON text. The name inside the file wins."""
    try:
        record = json.loads(str(text or ""))
    except json.JSONDecodeError:
        raise MacroError("That is not valid macro JSON.")
    if not isinstance(record, dict):
        raise MacroError("That is not valid macro JSON.")
    return save(str(record.get("name") or ""), record.get("steps"), str(record.get("description") or ""))
