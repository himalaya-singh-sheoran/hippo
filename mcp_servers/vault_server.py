#!/usr/bin/env python3
"""Local vault MCP server over stdio: passwords and notes, encrypted at rest.

Tools:

- ``vault_list(category?)``      names and categories only, never secrets
- ``vault_get(name, field?)``    reveal one item (approval gated)
- ``vault_add(...)``             store one item (approval gated)
- ``vault_delete(name)``         remove one item (approval gated)
- ``vault_import(path, format?)`` import KeePass CSV or Bitwarden JSON
  exports (approval gated)

**Storage (docs/PENDING.md §2.8).** One random Fernet key is generated on
first use and wrapped with Windows DPAPI for the current account (default
scope, never LOCAL_MACHINE) under the entropy ``b"hippo-vault"``; the wrapped
key lives in ``vault_meta``. Every item is stored as one Fernet token of the
JSON record ``{id, name, category, username, password, url, notes}`` — names,
usernames and URLs are encrypted too. Only an opaque UUID and ``updated_at``
are plaintext. The row UUID is repeated inside the payload and verified after
decryption, so a ciphertext copied between rows is refused.

**Recovery caveat (keep this visible).** DPAPI protects the key for the
logged-in Windows account, but it does not protect against malware running as
that user, and Microsoft warns the data can become unrecoverable after an
administrator password reset, profile deletion or re-imaging. The key wrapping
is deliberately isolated so a master-passphrase wrapper (Argon2id) and a
portable encrypted backup can be added later without changing any record.
This vault does not replace BitLocker, device encryption or OS account
security, and the crypto here is unaudited application code: it sticks to the
high-level Fernet/DPAPI APIs.

**Importers.** KeePass CSV (header mapping for Title/Account/Name,
Username/Login, Password, URL/Web Site, Notes/Comment; UTF-8 BOM and quoted
multiline notes handled) and Bitwarden unencrypted JSON (login items only;
card/identity items are reported as skipped, never silently dropped; an
encrypted export is refused). Exports on disk are plaintext — the importer
says so. Files must sit under the filesystem roots, capped at
``tools.vault.max_import_mb`` (5 MB). Nothing shells out to ``bw``.

**Never logged.** Secrets never go to events, logs, errors or API responses.
A revealed password can still be spoken aloud — the tool description warns
the user to use headphones if others are near.

Only JSON-RPC replies go to stdout; stdout is the MCP channel.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import sqlite3
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import yaml
from cryptography.fernet import Fernet, InvalidToken

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from orchestrator import ext_store, preferences  # noqa: E402

CONFIG_PATH = ext_store.config_path()
VAULT_ENTROPY = b"hippo-vault"

MAX_NAME_CHARS = 200
MAX_CATEGORY_CHARS = 50
MAX_USERNAME_CHARS = 200
MAX_PASSWORD_CHARS = 2000
MAX_URL_CHARS = 500
MAX_NOTES_CHARS = 2000
MAX_RESULT_CHARS = 1500
DEFAULT_CATEGORY = "general"

# KeePass CSV header spellings, lowercased.
TITLE_KEYS = {"title", "account", "name"}
USER_KEYS = {"username", "login", "user"}
PASSWORD_KEYS = {"password"}
URL_KEYS = {"url", "web site", "website"}
NOTE_KEYS = {"notes", "comment", "comments"}
GROUP_KEYS = {"group", "group path"}

logger = logging.getLogger("hippo.vault")


class VaultError(Exception):
    """A refusal the user can hear as one short sentence."""


def _settings() -> dict[str, Any]:
    defaults: dict[str, Any] = {"max_import_mb": 5}
    try:
        config = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        config = {}
    section = ((config.get("tools") or {}).get("vault") or {}) if isinstance(config, dict) else {}
    if isinstance(section, dict) and section.get("max_import_mb"):
        try:
            defaults["max_import_mb"] = max(1, min(50, int(section["max_import_mb"])))
        except (TypeError, ValueError):
            pass
    return defaults


# ---------------------------------------------------------------------------
# Storage and the wrapped key
# ---------------------------------------------------------------------------

def _connect() -> sqlite3.Connection:
    path = ext_store.db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=15.0)
    db.row_factory = sqlite3.Row
    with db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS vault_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS vault_items (
                id TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
    return db


def _wrap_key(key: bytes) -> str:
    sealed = preferences.seal_text(key.decode("ascii"), VAULT_ENTROPY)
    if sealed.startswith("plain:"):
        raise VaultError(
            "The vault needs Windows DPAPI to protect its key, and this machine "
            "does not provide it."
        )
    return sealed


def _unwrap_key(stored: str) -> bytes:
    if str(stored or "").startswith("plain:"):
        raise VaultError("The vault key is not DPAPI-wrapped; refusing to use it.")
    try:
        return preferences.unseal_text(stored, VAULT_ENTROPY).encode("ascii")
    except Exception:
        raise VaultError(
            "The vault key could not be opened for this Windows account."
        ) from None


def _fernet(db: sqlite3.Connection) -> Fernet:
    row = db.execute(
        "SELECT value FROM vault_meta WHERE key = 'wrapped_key'"
    ).fetchone()
    if row is None:
        key = Fernet.generate_key()
        with db:
            db.execute(
                "INSERT INTO vault_meta (key, value) VALUES ('wrapped_key', ?)",
                (_wrap_key(key),),
            )
        return Fernet(key)
    return Fernet(_unwrap_key(str(row["value"])))


def _encode_record(fernet: Fernet, record: dict[str, str]) -> str:
    payload = json.dumps(record, ensure_ascii=False).encode("utf-8")
    return fernet.encrypt(payload).decode("ascii")


def _decode_record(fernet: Fernet, row: sqlite3.Row) -> dict[str, str]:
    try:
        raw = fernet.decrypt(str(row["payload"]).encode("ascii"))
    except InvalidToken:
        raise VaultError("A saved record could not be decrypted.") from None
    try:
        record = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise VaultError("A saved record is damaged.") from None
    if not isinstance(record, dict) or str(record.get("id")) != str(row["id"]):
        # The ciphertext does not belong to this row: refuse instead of
        # serving another record's secrets.
        raise VaultError("A saved record failed its integrity check.")
    return {key: str(value or "") for key, value in record.items()}


def _clean_one_line(value: Any, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------

def _load_items(db: sqlite3.Connection, fernet: Fernet) -> list[tuple[sqlite3.Row, dict[str, str]]]:
    items = []
    for row in db.execute(
        "SELECT id, payload, updated_at FROM vault_items ORDER BY updated_at, id"
    ).fetchall():
        items.append((row, _decode_record(fernet, row)))
    return items


def _find_by_name(
    items: list[tuple[sqlite3.Row, dict[str, str]]], name: str
) -> tuple[sqlite3.Row, dict[str, str]] | None:
    wanted = " ".join(str(name or "").lower().split())
    for row, record in items:
        if " ".join(str(record.get("name") or "").lower().split()) == wanted:
            return row, record
    return None


def vault_list(args: dict[str, Any]) -> str:
    category = _clean_one_line(args.get("category"), MAX_CATEGORY_CHARS).lower()
    with _connect() as db:
        fernet = _fernet(db)
        items = _load_items(db, fernet)
    if category:
        items = [
            (row, record)
            for row, record in items
            if str(record.get("category") or "").lower() == category
        ]
    if not items:
        scope = f" in {category}" if category else ""
        return f"The vault has no items{scope}."
    lines = [
        f"#{index}. {record.get('name')} ({record.get('category') or DEFAULT_CATEGORY})"
        for index, (_row, record) in enumerate(items, start=1)
    ]
    head = f"{len(items)} item(s) in the vault" + (f" in {category}" if category else "") + ":"
    text = head + "\n" + "\n".join(lines)
    return text if len(text) <= MAX_RESULT_CHARS else text[: MAX_RESULT_CHARS - 1].rstrip() + "…"


def vault_get(args: dict[str, Any]) -> str:
    name = _clean_one_line(args.get("name"), MAX_NAME_CHARS)
    field = _clean_one_line(args.get("field"), 20).lower() or "all"
    if field not in {"all", "password", "username", "url", "notes"}:
        raise VaultError(
            "Ask for the password, username, url, notes, or all of them."
        )
    with _connect() as db:
        fernet = _fernet(db)
        found = _find_by_name(_load_items(db, fernet), name)
    if found is None:
        raise VaultError(f"I have no vault item called {name!r}.")
    _row, record = found
    if field == "password":
        return f"The password for {record.get('name')} is: {record.get('password') or '(none)'}"
    if field == "username":
        return f"The username for {record.get('name')} is: {record.get('username') or '(none)'}"
    if field == "url":
        return f"The url for {record.get('name')} is: {record.get('url') or '(none)'}"
    if field == "notes":
        return f"The notes for {record.get('name')} are: {record.get('notes') or '(none)'}"
    parts = [
        f"name: {record.get('name') or '(none)'}",
        f"username: {record.get('username') or '(none)'}",
        f"password: {record.get('password') or '(none)'}",
        f"url: {record.get('url') or '(none)'}",
        f"notes: {record.get('notes') or '(none)'}",
    ]
    return "; ".join(parts)


def vault_add(args: dict[str, Any]) -> str:
    name = _clean_one_line(args.get("name"), MAX_NAME_CHARS)
    if not name:
        raise VaultError("Tell me what to call the vault item.")
    record = {
        "name": name,
        "category": _clean_one_line(args.get("category"), MAX_CATEGORY_CHARS).lower()
        or DEFAULT_CATEGORY,
        "username": _clean_one_line(args.get("username"), MAX_USERNAME_CHARS),
        "password": str(args.get("password") or "")[:MAX_PASSWORD_CHARS],
        "url": _clean_one_line(args.get("url"), MAX_URL_CHARS),
        "notes": str(args.get("notes") or "")[:MAX_NOTES_CHARS],
    }
    now = _utc_now()
    with _connect() as db:
        fernet = _fernet(db)
        existing = _find_by_name(_load_items(db, fernet), name)
        if existing is not None:
            row, _ = existing
            record["id"] = str(row["id"])
            with db:
                db.execute(
                    "UPDATE vault_items SET payload = ?, updated_at = ? WHERE id = ?",
                    (_encode_record(fernet, record), now, row["id"]),
                )
            return f"Updated the vault item {name}."
        record["id"] = uuid.uuid4().hex
        with db:
            db.execute(
                "INSERT INTO vault_items (id, payload, updated_at) VALUES (?, ?, ?)",
                (record["id"], _encode_record(fernet, record), now),
            )
    return f"Saved {name} in the vault."


def vault_delete(args: dict[str, Any]) -> str:
    name = _clean_one_line(args.get("name"), MAX_NAME_CHARS)
    if not name:
        raise VaultError("Tell me which vault item to delete.")
    with _connect() as db:
        fernet = _fernet(db)
        found = _find_by_name(_load_items(db, fernet), name)
        if found is None:
            raise VaultError(f"I have no vault item called {name!r}.")
        row, _ = found
        with db:
            db.execute("DELETE FROM vault_items WHERE id = ?", (row["id"],))
    return f"Deleted the vault item {name}."


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Importers
# ---------------------------------------------------------------------------

def _resolve_path(raw: Any) -> Path:
    from mcp_servers.filesystem_server import AccessError, resolve_path

    try:
        return resolve_path(raw)
    except AccessError as exc:
        raise VaultError(str(exc)) from exc


def _read_import_file(path: Path) -> str:
    settings = _settings()
    max_bytes = int(settings["max_import_mb"]) * 1024 * 1024
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise VaultError("I couldn't read that file.") from exc
    if size > max_bytes:
        raise VaultError(
            f"That export is {size // (1024 * 1024)} MB; the limit is "
            f"{settings['max_import_mb']} MB."
        )
    try:
        return path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        raise VaultError("I couldn't read that file.") from exc


def _pick(row: dict[str, str], keys: set[str]) -> str:
    for header, value in row.items():
        if str(header or "").strip().lower() in keys:
            return str(value or "")
    return ""


def _import_keepass_csv(text: str) -> tuple[list[dict[str, str]], int]:
    records: list[dict[str, str]] = []
    skipped = 0
    reader = csv.DictReader(io.StringIO(text))
    for row in reader:
        if not isinstance(row, dict):
            skipped += 1
            continue
        title = _pick(row, TITLE_KEYS).strip()
        if not title:
            skipped += 1
            continue
        group = _pick(row, GROUP_KEYS).strip()
        notes = _pick(row, NOTE_KEYS).strip()
        if group and group.lower() not in notes.lower():
            notes = f"{notes}\nGroup: {group}".strip() if notes else f"Group: {group}"
        records.append(
            {
                "name": title,
                "username": _pick(row, USER_KEYS).strip(),
                "password": _pick(row, PASSWORD_KEYS),
                "url": _pick(row, URL_KEYS).strip(),
                "notes": notes,
            }
        )
    if not records:
        raise VaultError("That CSV has no importable rows.")
    return records, skipped


def _import_bitwarden_json(text: str) -> tuple[list[dict[str, str]], int]:
    try:
        data = json.loads(text)
    except ValueError:
        raise VaultError("That is not valid Bitwarden JSON.") from None
    if not isinstance(data, dict):
        raise VaultError("That Bitwarden export is not in the expected shape.")
    if data.get("encrypted"):
        raise VaultError(
            "That Bitwarden export is encrypted. Export it unencrypted first "
            "(the export tool offers that choice)."
        )
    items = data.get("items")
    if not isinstance(items, list):
        raise VaultError("That Bitwarden export has no items list.")
    records: list[dict[str, str]] = []
    skipped = 0
    for item in items:
        if not isinstance(item, dict):
            skipped += 1
            continue
        login = item.get("login")
        if not isinstance(login, dict):
            # Cards, identities, secure notes without a login: reported, never
            # silently dropped.
            skipped += 1
            continue
        uris = login.get("uris")
        url = ""
        if isinstance(uris, list) and uris:
            first = uris[0]
            if isinstance(first, dict):
                url = str(first.get("uri") or "")
        folder = item.get("folder")
        records.append(
            {
                "name": str(item.get("name") or "").strip(),
                "category": "login",
                "username": str(login.get("username") or ""),
                "password": str(login.get("password") or ""),
                "url": url.strip(),
                "notes": str(item.get("notes") or ""),
            }
        )
        if isinstance(folder, str) and folder.strip():
            records[-1]["notes"] = (
                records[-1]["notes"] + f"\nFolder: {folder.strip()}"
            ).strip()
    if not records:
        raise VaultError(
            f"That Bitwarden export has no login items ({skipped} skipped)."
        )
    return records, skipped


def _store_records(records: list[dict[str, str]]) -> tuple[int, int]:
    """Upsert records by name. Returns (stored, updated)."""
    stored = 0
    updated = 0
    now = _utc_now()
    with _connect() as db:
        fernet = _fernet(db)
        existing_names = {
            " ".join(str(record.get("name") or "").lower().split())
            for _row, record in _load_items(db, fernet)
        }
        for raw in records:
            name = _clean_one_line(raw.get("name"), MAX_NAME_CHARS)
            if not name:
                continue
            record = {
                "name": name,
                "category": _clean_one_line(raw.get("category"), MAX_CATEGORY_CHARS).lower()
                or DEFAULT_CATEGORY,
                "username": _clean_one_line(raw.get("username"), MAX_USERNAME_CHARS),
                "password": str(raw.get("password") or "")[:MAX_PASSWORD_CHARS],
                "url": _clean_one_line(raw.get("url"), MAX_URL_CHARS),
                "notes": str(raw.get("notes") or "")[:MAX_NOTES_CHARS],
            }
            key = " ".join(name.lower().split())
            if key in existing_names:
                found = _find_by_name(_load_items(db, fernet), name)
                if found is not None:
                    row, _ = found
                    record["id"] = str(row["id"])
                    with db:
                        db.execute(
                            "UPDATE vault_items SET payload = ?, updated_at = ? WHERE id = ?",
                            (_encode_record(fernet, record), now, row["id"]),
                        )
                    updated += 1
                    continue
            record["id"] = uuid.uuid4().hex
            existing_names.add(key)
            with db:
                db.execute(
                    "INSERT INTO vault_items (id, payload, updated_at) VALUES (?, ?, ?)",
                    (record["id"], _encode_record(fernet, record), now),
                )
            stored += 1
    return stored, updated


def vault_import(args: dict[str, Any]) -> str:
    path = _resolve_path(args.get("path"))
    if not path.is_file():
        raise VaultError("That is a folder, not a file.")
    text = _read_import_file(path)
    fmt = _clean_one_line(args.get("format"), 20).lower()
    if fmt not in {"", "auto", "keepass", "bitwarden"}:
        raise VaultError("The format is keepass or bitwarden.")
    suffix = path.suffix.lower()
    if fmt == "keepass" or (fmt == "" and suffix == ".csv"):
        records, skipped = _import_keepass_csv(text)
        source = "KeePass CSV"
    elif fmt == "bitwarden" or (fmt == "" and suffix == ".json"):
        records, skipped = _import_bitwarden_json(text)
        source = "Bitwarden JSON"
    else:
        # Auto-detect by content.
        stripped = text.lstrip()
        if stripped.startswith("{"):
            records, skipped = _import_bitwarden_json(text)
            source = "Bitwarden JSON"
        elif stripped:
            records, skipped = _import_keepass_csv(text)
            source = "KeePass CSV"
        else:
            raise VaultError("That file is empty.")
    stored, updated = _store_records(records)
    # Never echo any secret; counts and the file name only. Skipped items
    # (for example Bitwarden cards) are reported, never dropped silently.
    skip_note = f" {skipped} item(s) skipped." if skipped else ""
    return (
        f"Imported {stored} new and updated {updated} item(s) from {source} "
        f"({path.name}).{skip_note} Remember: export files are plaintext on disk."
    )


HANDLERS: dict[str, Callable[[dict[str, Any]], str]] = {
    "vault_list": vault_list,
    "vault_get": vault_get,
    "vault_add": vault_add,
    "vault_delete": vault_delete,
    "vault_import": vault_import,
}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "vault_list",
        "description": (
            "List the names and categories saved in the local vault. Never "
            "returns passwords, usernames or notes."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "category": {"type": "string", "description": "Only this category"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "vault_get",
        "description": (
            "Reveal one saved vault item: its password, username, url, notes or "
            "all of them. The user confirms out loud first. The value may be "
            "spoken aloud, so warn the user to use headphones if others are near."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "The vault item name"},
                "field": {
                    "type": "string",
                    "description": "password, username, url, notes, or all (default)",
                },
            },
            "required": ["name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "vault_add",
        "description": (
            "Save a password or secure note in the local vault under a name, "
            "with optional username, url, notes and category. The user confirms "
            "out loud first. An existing name is updated."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "What to call the item"},
                "username": {"type": "string", "description": "Optional username"},
                "password": {"type": "string", "description": "Optional password"},
                "url": {"type": "string", "description": "Optional website"},
                "notes": {"type": "string", "description": "Optional notes"},
                "category": {"type": "string", "description": "Optional category"},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "vault_delete",
        "description": "Delete one saved vault item by name. The user confirms out loud first.",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "The vault item name"}},
            "required": ["name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "vault_import",
        "description": (
            "Import a KeePass CSV or unencrypted Bitwarden JSON export from a "
            "local file into the vault. The user confirms out loud first, and "
            "should be told the export file is plaintext on disk. Card and "
            "identity items are reported as skipped."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Full path of the export file"},
                "format": {
                    "type": "string",
                    "description": "keepass, bitwarden, or auto (default)",
                },
            },
            "required": ["path"],
            "additionalProperties": False,
        },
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
    except VaultError as exc:
        return _fail(str(exc))
    except Exception:  # a tool must never kill the server
        logger.exception("Vault tool %s failed", name)
        return _fail("Something went wrong with the vault. Let me try again.")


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
                "serverInfo": {"name": "hippo-vault", "version": "1.0"},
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
