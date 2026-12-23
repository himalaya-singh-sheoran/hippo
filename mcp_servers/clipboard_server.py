#!/usr/bin/env python3
"""Clipboard history MCP server over stdio (Windows).

Keeps a local history of copied **text** so the user can search or reuse it:

- ``clipboard_get``      read the current clipboard and record it
- ``clipboard_set``      replace the clipboard text (approval gated)
- ``clipboard_history``  the most recent items
- ``clipboard_search``   find an item by words
- ``clipboard_clear_history``  delete every item

Design (from the research in docs/PENDING.md §2.5):

- ``pywin32`` (already installed) does the clipboard I/O; Qt's QClipboard is
  not pulled into a stdio server.
- A daemon thread polls ``GetClipboardSequenceNumber()`` every 0.75 s and
  records new text items. ``HIPO_CLIPBOARD_WATCH=0`` (or
  ``tools.clipboard.watch: false``) pauses capture; the tools still work.
- Windows privacy opt-out formats are honoured before reading:
  ``ExcludeClipboardContentFromMonitorProcessing``,
  ``CanIncludeInClipboardHistory`` = 0 and ``CanUploadToCloudClipboard`` = 0.
  This is how password managers exclude their clipboard items.
- A heuristic secret screen skips text that looks like a token
  (``sk-``, ``ghp_``, ``AKIA``, JWT prefixes, PEM private keys, single long
  alphanumeric runs). It is a filter, not a guarantee; the opt-out formats
  above are the real control.
- Storage: ``clipboard_history`` in ``data/hippo.db``. Text content is never
  logged. Dedupe against the newest row, cap 50 items, 30-day retention,
  pruned on insert.

Only JSON-RPC replies go to stdout; stdout is the MCP channel.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from orchestrator import ext_store  # noqa: E402

CONFIG_PATH = ext_store.config_path()
IS_WINDOWS = os.name == "nt"

POLL_SECONDS = 0.75
MAX_CHARS = 4000
MAX_ITEMS = 50
RETENTION_DAYS = 30
SNIPPET_CHARS = 80

SECRET_PREFIXES = (
    "sk-", "sk_", "ghp_", "gho_", "github_pat_", "xoxb-", "xoxp-", "xapp-",
    "AKIA", "ASIA", "AIza", "glpat-", "hf_", "eyJ",
)
LONG_TOKEN_RE = re.compile(r"[A-Za-z0-9]{16,}")

logger = logging.getLogger("hippo.clipboard")


class ClipboardError(Exception):
    """A refusal the user can hear as one short sentence."""


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def _settings() -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "watch": True,
        "max_chars": MAX_CHARS,
        "max_items": MAX_ITEMS,
        "retention_days": RETENTION_DAYS,
    }
    try:
        config = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        config = {}
    section = ((config.get("tools") or {}).get("clipboard") or {}) if isinstance(config, dict) else {}
    if isinstance(section, dict):
        if isinstance(section.get("watch"), bool):
            defaults["watch"] = section["watch"]
        for key, fallback in (
            ("max_chars", MAX_CHARS),
            ("max_items", MAX_ITEMS),
            ("retention_days", RETENTION_DAYS),
        ):
            try:
                defaults[key] = max(1, int(section.get(key, fallback)))
            except (TypeError, ValueError):
                pass
    return defaults


def _watch_enabled() -> bool:
    override = ext_store.get_env("CLIPBOARD_WATCH")
    if override:
        return override.strip().lower() not in {"0", "false", "no", "off"}
    return bool(_settings()["watch"])


# ---------------------------------------------------------------------------
# Clipboard I/O (thin win32 wrappers; the tests patch these)
# ---------------------------------------------------------------------------

def _windows_only() -> None:
    if not IS_WINDOWS:
        raise ClipboardError("Clipboard history works on Windows only.")


def _sequence() -> int:
    """The Windows clipboard sequence number; changes on every clipboard write."""
    _windows_only()
    import win32clipboard

    return int(win32clipboard.GetClipboardSequenceNumber())


def _read_text() -> str | None:
    """The current CF_UNICODETEXT text, or None when unavailable.

    Opens the clipboard with a short retry because another application may
    hold it. Returns None for empty text; raises nothing for a busy clipboard
    (the caller treats it as "nothing to record").
    """
    _windows_only()
    import win32clipboard

    last_error: Exception | None = None
    for attempt in range(5):
        try:
            win32clipboard.OpenClipboard()
            try:
                if not win32clipboard.IsClipboardFormatAvailable(
                    win32clipboard.CF_UNICODETEXT
                ):
                    return None
                text = win32clipboard.GetClipboardData(win32clipboard.CF_UNICODETEXT)
                return text if isinstance(text, str) and text else None
            finally:
                win32clipboard.CloseClipboard()
        except Exception as exc:  # clipboard busy or a format problem
            last_error = exc
            time.sleep(0.02 * (attempt + 1))
    logger.debug("Clipboard read failed: %s", last_error)
    return None


def _write_text(text: str) -> None:
    _windows_only()
    import win32clipboard

    win32clipboard.OpenClipboard()
    try:
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardData(win32clipboard.CF_UNICODETEXT, text)
    finally:
        win32clipboard.CloseClipboard()


def _is_private() -> bool:
    """True when the clipboard item opts out of history (password managers)."""
    _windows_only()
    import win32clipboard

    formats = (
        "ExcludeClipboardContentFromMonitorProcessing",
        "CanIncludeInClipboardHistory",
        "CanUploadToCloudClipboard",
    )
    try:
        win32clipboard.OpenClipboard()
    except Exception:
        return False
    try:
        for name in formats:
            try:
                fmt = win32clipboard.RegisterClipboardFormat(name)
            except Exception:
                continue
            if not win32clipboard.IsClipboardFormatAvailable(fmt):
                continue
            if name == "ExcludeClipboardContentFromMonitorProcessing":
                return True
            try:
                data = win32clipboard.GetClipboardData(fmt)
                value = int.from_bytes(bytes(data[:4]), "little") if data else 1
                if value == 0:
                    return True
            except Exception:
                continue
        return False
    finally:
        try:
            win32clipboard.CloseClipboard()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Secret screen (heuristic)
# ---------------------------------------------------------------------------

def _is_sensitive(text: str) -> bool:
    stripped = str(text or "").strip()
    if not stripped:
        return True
    if "-----BEGIN" in stripped and "PRIVATE KEY" in stripped:
        return True
    for prefix in SECRET_PREFIXES:
        if stripped.startswith(prefix):
            return True
    if LONG_TOKEN_RE.fullmatch(stripped.replace("\n", "")):
        return True
    return False


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

def _connect() -> sqlite3.Connection:
    path = ext_store.db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=15.0)
    db.row_factory = sqlite3.Row
    with db:
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS clipboard_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                content_hash TEXT NOT NULL,
                text TEXT NOT NULL,
                length INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        db.execute(
            "CREATE INDEX IF NOT EXISTS idx_clipboard_created ON clipboard_history(created_at)"
        )
    return db


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _record(text: str) -> bool:
    """Store one text item. Returns False when it was skipped or a duplicate."""
    settings = _settings()
    cleaned = str(text or "")[: int(settings["max_chars"])]
    if not cleaned.strip():
        return False
    if _is_sensitive(cleaned):
        return False
    digest = _hash(cleaned)
    with _connect() as db:
        newest = db.execute(
            "SELECT content_hash FROM clipboard_history ORDER BY created_at DESC, id DESC LIMIT 1"
        ).fetchone()
        if newest is not None and str(newest["content_hash"]) == digest:
            return False  # the same text is already the newest row
        db.execute(
            "INSERT INTO clipboard_history (content_hash, text, length) VALUES (?, ?, ?)",
            (digest, cleaned, len(cleaned)),
        )
        retention = int(settings["retention_days"])
        max_items = int(settings["max_items"])
        db.execute(
            "DELETE FROM clipboard_history WHERE created_at < datetime('now', ?)",
            (f"-{retention} days",),
        )
        db.execute(
            "DELETE FROM clipboard_history WHERE id NOT IN "
            "(SELECT id FROM clipboard_history ORDER BY created_at DESC, id DESC LIMIT ?)",
            (max_items,),
        )
    return True


def _capture_current() -> bool:
    """Read the clipboard once and record it when appropriate."""
    try:
        if _is_private():
            return False
        text = _read_text()
    except ClipboardError:
        return False
    except Exception:
        logger.debug("Clipboard capture failed", exc_info=True)
        return False
    if text is None:
        return False
    return _record(text)


# ---------------------------------------------------------------------------
# Watcher thread
# ---------------------------------------------------------------------------

_stop = threading.Event()
_watcher: threading.Thread | None = None


def _watch_loop() -> None:
    last_seq = 0
    try:
        last_seq = _sequence()
    except Exception:
        return
    while not _stop.is_set():
        _stop.wait(POLL_SECONDS)
        if _stop.is_set():
            break
        if not _watch_enabled():
            continue
        try:
            seq = _sequence()
        except Exception:
            continue
        if seq != last_seq:
            last_seq = seq
            _capture_current()


def start_watcher() -> None:
    """Start the polling thread once (no-op when capture is paused)."""
    global _watcher
    if _watcher is not None and _watcher.is_alive():
        return
    if not IS_WINDOWS or not _watch_enabled():
        return
    _stop.clear()
    _watcher = threading.Thread(target=_watch_loop, name="hippo-clipboard", daemon=True)
    _watcher.start()


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

def _snippet(text: str) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= SNIPPET_CHARS else flat[: SNIPPET_CHARS - 1].rstrip() + "…"


def clipboard_get(args: dict[str, Any]) -> str:
    del args
    _windows_only()
    try:
        if _is_private():
            return "That clipboard item is marked private."
        text = _read_text()
    except ClipboardError:
        raise
    except Exception:
        raise ClipboardError("I couldn't read the clipboard.") from None
    if text is None:
        return "The clipboard is empty."
    recorded = _record(text)
    head = _snippet(text)
    if _is_sensitive(text):
        return f"The clipboard holds: {head} That looks like a secret, so I won't keep it."
    if not recorded:
        return f"The clipboard holds: {head}"
    return f"The clipboard holds: {head} I saved it to the history."


def clipboard_set(args: dict[str, Any]) -> str:
    text = str(args.get("text") or "")
    if not text.strip():
        raise ClipboardError("Tell me what text to put on the clipboard.")
    _windows_only()
    settings = _settings()
    text = text[: int(settings["max_chars"])]
    try:
        _write_text(text)
    except ClipboardError:
        raise
    except Exception:
        raise ClipboardError("I couldn't put that on the clipboard.") from None
    _record(text)
    return "Clipboard updated."


def clipboard_history(args: dict[str, Any]) -> str:
    try:
        limit = int(args.get("limit") or 10)
    except (TypeError, ValueError):
        limit = 10
    limit = max(1, min(50, limit))
    with _connect() as db:
        rows = db.execute(
            "SELECT id, text, created_at FROM clipboard_history "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    if not rows:
        return "The clipboard history is empty."
    lines = [
        f"#{row['id']} {str(row['created_at'])[:16]} - {_snippet(row['text'])}"
        for row in rows
    ]
    return f"{len(rows)} recent clipboard item(s):\n" + "\n".join(lines)


def clipboard_search(args: dict[str, Any]) -> str:
    query = " ".join(str(args.get("query") or "").split())
    if not query:
        raise ClipboardError("Tell me what to search for in the clipboard history.")
    try:
        limit = int(args.get("limit") or 5)
    except (TypeError, ValueError):
        limit = 5
    limit = max(1, min(20, limit))
    pattern = "%" + query.replace("%", "").lower() + "%"
    with _connect() as db:
        rows = db.execute(
            "SELECT id, text, created_at FROM clipboard_history "
            "WHERE lower(text) LIKE ? ORDER BY created_at DESC, id DESC LIMIT ?",
            (pattern, limit),
        ).fetchall()
    if not rows:
        return f"I found nothing in the clipboard history for {query!r}."
    lines = [
        f"#{row['id']} {str(row['created_at'])[:16]} - {_snippet(row['text'])}"
        for row in rows
    ]
    return f"{len(rows)} match(es):\n" + "\n".join(lines)


def clipboard_clear_history(args: dict[str, Any]) -> str:
    del args
    with _connect() as db:
        db.execute("DELETE FROM clipboard_history")
    return "Clipboard history cleared."


HANDLERS: dict[str, Callable[[dict[str, Any]], str]] = {
    "clipboard_get": clipboard_get,
    "clipboard_set": clipboard_set,
    "clipboard_history": clipboard_history,
    "clipboard_search": clipboard_search,
    "clipboard_clear_history": clipboard_clear_history,
}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "clipboard_get",
        "description": (
            "Read the text currently on the Windows clipboard and save it to the "
            "local clipboard history. Items marked private by another app (for "
            "example a password manager) are refused. Use it when the user asks "
            "what they just copied."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "clipboard_set",
        "description": (
            "Replace the Windows clipboard text with something the user wrote. "
            "The user confirms out loud first; whatever is copied is replaced."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string", "description": "The text to copy"}},
            "required": ["text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "clipboard_history",
        "description": "List the most recent text items kept in the local clipboard history.",
        "inputSchema": {
            "type": "object",
            "properties": {"limit": {"type": "integer", "description": "How many items, 1-50, default 10"}},
            "additionalProperties": False,
        },
    },
    {
        "name": "clipboard_search",
        "description": "Search the local clipboard history for words the user copied earlier.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Words to look for"},
                "limit": {"type": "integer", "description": "How many matches, 1-20, default 5"},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "clipboard_clear_history",
        "description": "Delete every item from the local clipboard history.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
]


def _ok(text: str) -> dict[str, Any]:
    return {
        "ok": True,
        "result": text,
        "error": None,
        "content": [{"type": "text", "text": text}],
        "isError": False,
    }


def _fail(text: str) -> dict[str, Any]:
    return {
        "ok": False,
        "result": None,
        "error": text,
        "content": [{"type": "text", "text": text}],
        "isError": True,
    }


def call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    handler = HANDLERS.get(name)
    if handler is None:
        return _fail(f"I don't have a tool called {name!r}.")
    try:
        return _ok(handler(arguments))
    except ClipboardError as exc:
        return _fail(str(exc))
    except Exception:  # a tool must never kill the server
        logger.exception("Clipboard tool %s failed", name)
        return _fail("Something went wrong with the clipboard. Let me try again.")


def handle_message(message: dict[str, Any]) -> dict[str, Any] | None:
    method = message.get("method")
    request_id = message.get("id")
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": str(
                    message.get("params", {}).get("protocolVersion") or "2024-11-05"
                ),
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "hippo-clipboard", "version": "1.0"},
            },
        }
    if method in {"notifications/initialized", "notifications/cancelled"}:
        return None
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = message.get("params") or {}
        name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32602, "message": "arguments must be an object"},
            }
        return {"jsonrpc": "2.0", "id": request_id, "result": call_tool(name, arguments)}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if request_id is None:
        return None
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": -32601, "message": f"Unknown method {method}"},
    }


def main() -> None:
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    start_watcher()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(message, dict):
            continue
        response = handle_message(message)
        if response is not None:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
