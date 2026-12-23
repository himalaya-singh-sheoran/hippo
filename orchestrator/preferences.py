"""Pinned preferences: short personal facts Hippo must never forget.

Facts such as name, city, email signature or a default recipient live in the
``preferences`` table of ``data/hippo.db`` under the key ``pinned_facts``. The
value is sealed with Windows DPAPI for the current Windows account, with a
base64 fallback only when DPAPI is not available (for example on another OS).

The voice client adds the formatted block to the session instructions at start
and after every save, so rolling-history compaction cannot drop it.
"""

from __future__ import annotations

import base64
import ctypes
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from orchestrator import ext_store

ROOT = Path(__file__).resolve().parents[1]
KEY = "pinned_facts"
MAX_FACTS = 30
MAX_KEY_CHARS = 40
MAX_VALUE_CHARS = 300

ENTROPY = b"hippo-preferences"


def db_path() -> Path:
    """HIPO_KNOWLEDGE_DB or HIPO_JOBS_DB wins, else data/hippo.db (legacy move)."""
    return ext_store.resolve(("KNOWLEDGE_DB", "JOBS_DB"))


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.c_uint32),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _dpapi(data: bytes, *, protect: bool, entropy: bytes = ENTROPY) -> bytes | None:
    """Protect or unprotect bytes for this Windows account, or return None."""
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


def seal_text(text: str, entropy: bytes = ENTROPY) -> str:
    """Seal *text* for this Windows account under *entropy*.

    Returns ``dpapi:<base64>`` when DPAPI is available and ``plain:<base64>``
    only as a last-resort fallback for systems without it. Callers that must
    never store plaintext (the vault key) check the prefix themselves.
    """
    raw = str(text or "").encode("utf-8")
    sealed = _dpapi(raw, protect=True, entropy=entropy)
    if sealed is None:
        return "plain:" + base64.b64encode(raw).decode("ascii")
    return "dpapi:" + base64.b64encode(sealed).decode("ascii")


def unseal_text(
    stored: str, entropy: bytes = ENTROPY, legacy: Sequence[bytes] = ()
) -> str:
    """Open a ``seal_text`` value, trying *legacy* entropies as a fallback."""
    scheme, _, payload = str(stored or "").partition(":")
    raw = base64.b64decode(payload)
    if scheme == "dpapi":
        opened = _dpapi(raw, protect=False, entropy=entropy)
        if opened is None:
            for candidate in (*legacy,):
                opened = _dpapi(raw, protect=False, entropy=candidate)
                if opened is not None:
                    break
        if opened is None:
            raise ValueError("DPAPI could not open the saved value.")
        raw = opened
    return raw.decode("utf-8", errors="replace")


def _seal(text: str) -> str:
    return seal_text(text)


def _unseal(stored: str) -> str:
    return unseal_text(stored)


def ensure_table(db: sqlite3.Connection) -> None:
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS preferences (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            encrypted BOOLEAN DEFAULT FALSE,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )


def _connect(path: Path | None = None) -> sqlite3.Connection:
    target = path or db_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(target, timeout=10.0)
    db.row_factory = sqlite3.Row
    with db:
        ensure_table(db)
    return db


def load_pinned(path: Path | None = None) -> dict[str, str]:
    """Return the saved pinned facts, or an empty dict when none are stored."""
    try:
        with _connect(path) as db:
            row = db.execute(
                "SELECT value FROM preferences WHERE key = ?", (KEY,)
            ).fetchone()
    except (sqlite3.Error, OSError):
        return {}
    if row is None:
        return {}
    try:
        loaded = json.loads(_unseal(row["value"]))
    except (TypeError, ValueError, Exception):
        return {}
    if not isinstance(loaded, dict):
        return {}
    facts: dict[str, str] = {}
    for key, value in list(loaded.items())[:MAX_FACTS]:
        if isinstance(key, str) and isinstance(value, str) and key.strip() and value.strip():
            facts[key.strip()] = value.strip()
    return facts


def _clean_key(key: Any) -> str:
    text = " ".join(str(key or "").lower().split())
    return text[:MAX_KEY_CHARS]


def _clean_value(value: Any) -> str:
    return " ".join(str(value or "").split())[:MAX_VALUE_CHARS]


def save_fact(key: Any, value: Any, path: Path | None = None) -> dict[str, str]:
    """Add or replace one pinned fact and return all facts."""
    clean_key = _clean_key(key)
    clean_value = _clean_value(value)
    if not clean_key:
        raise ValueError("Tell me the name of the fact, like name or city.")
    if not clean_value:
        raise ValueError("Tell me what to remember.")
    facts = load_pinned(path)
    if clean_key not in facts and len(facts) >= MAX_FACTS:
        raise ValueError("I already remember many facts. Replace or drop one first.")
    facts[clean_key] = clean_value
    payload = _seal(json.dumps(facts, ensure_ascii=False))
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with _connect(path) as db:
        db.execute(
            "INSERT INTO preferences (key, value, encrypted, updated_at) VALUES (?, ?, 1, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
            "encrypted = 1, updated_at = excluded.updated_at",
            (KEY, payload, now),
        )
    return facts


def delete_fact(key: Any, path: Path | None = None) -> dict[str, str]:
    """Remove one pinned fact and return the remaining facts.

    Deleting the last fact removes the whole row, so nothing stale stays in
    the sealed blob.
    """
    clean_key = _clean_key(key)
    if not clean_key:
        raise ValueError("Tell me which fact to forget, like name or city.")
    facts = load_pinned(path)
    if clean_key not in facts:
        raise ValueError(f"I do not have a fact called {key}.")
    facts.pop(clean_key)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with _connect(path) as db:
        if not facts:
            db.execute("DELETE FROM preferences WHERE key = ?", (KEY,))
        else:
            payload = _seal(json.dumps(facts, ensure_ascii=False))
            db.execute(
                "INSERT INTO preferences (key, value, encrypted, updated_at) "
                "VALUES (?, ?, 1, ?) ON CONFLICT(key) DO UPDATE SET "
                "value = excluded.value, encrypted = 1, updated_at = excluded.updated_at",
                (KEY, payload, now),
            )
    return facts


def format_block(facts: dict[str, str] | None = None) -> str:
    """Turn the pinned facts into one short system-prompt block."""
    items = facts if facts is not None else load_pinned()
    if not items:
        return ""
    parts = [f"{key}: {value}" for key, value in list(items.items())[:MAX_FACTS]]
    block = (
        "Pinned facts about the user. Keep these in every answer; they never "
        "expire and are not summarized away: " + "; ".join(parts) + "."
    )
    return block[:1200]


def with_pinned(instructions: str, facts: dict[str, str] | None = None) -> str:
    """Return *instructions* with the pinned block added at the end."""
    base = str(instructions or "").strip()
    block = format_block(facts)
    if not block:
        return base
    return f"{base}\n\n{block}" if base else block
