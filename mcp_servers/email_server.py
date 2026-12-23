#!/usr/bin/env python3
"""Email draft and send MCP server over stdio.

Tools from ``docs/specs/TOOL_REGISTRY.md``: ``email_draft`` and ``send_email``.
A draft is local SQLite state; nothing leaves the machine until the tool
registry's spoken approval gate lets ``send_email`` run.

Rules from ``docs/specs/GUARDRAILS.md``:

- draft first, send only after an explicit "send it";
- the approval question names the recipient, subject and first line;
- the SMTP password comes from Windows Credential Manager (service
  ``hippo-email``), never from the repository or the YAML.

``email_get_draft`` is an internal tool used by the voice layer to build that
approval question. It is not exposed to the language model. ``send_email`` and
``email_get_draft`` fall back to the most recent draft when no message ID is
given, which keeps the voice flow simple for a small model.

Spoken email addresses are normalised before validation: "at the rate" becomes
``@``, "dot" becomes ``.``, "underscore"/"dash"/"hyphen" become their symbols,
"double s" becomes "ss", and spaces between dictated letters are removed.

A new draft also opens an editable page in the browser (127.0.0.1 only) with
Save and Send buttons, so the user can fix the wording and send with a click.
The page and the voice agent share one SQLite row, and every send, from either
side, is written to ``email_events``. ``email_preview_events`` lets the voice
loop notice a browser send and tell the user about it.

Set ``HIPO_EMAIL_DB`` to use another SQLite file (tests do). SMTP settings can
be overridden with ``HIPO_SMTP_HOST``, ``HIPO_SMTP_PORT``, ``HIPO_SMTP_SSL``,
``HIPO_SMTP_STARTTLS``, ``HIPO_SMTP_LOGIN``, ``HIPO_SMTP_USER`` and
``HIPO_SMTP_PASSWORD``; the environment is a test path, Credential Manager is
the normal one. A connection-level failure on the configured transport is
retried once on the other transport (587 + STARTTLS or 465 + SSL), so one
blocked or flaky port does not stop every send.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import smtplib
import socket
import sqlite3
import ssl
import sys
import threading
import urllib.error
import urllib.request
import uuid
import webbrowser
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import parseaddr
from pathlib import Path
from typing import Any

import yaml

from mcp_servers.email_preview import PreviewServer

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from orchestrator import ext_store  # noqa: E402

CONFIG_PATH = ROOT / "configs" / "hippo.yaml"
DB_PATH = ext_store.resolve(("EMAIL_DB",))
SMTP_TIMEOUT_SECONDS = 6.0
MAX_SUBJECT_CHARS = 200
MAX_BODY_CHARS = 20_000
ADDRESS = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+$")

logger = logging.getLogger("hippo.email")


class EmailError(Exception):
    """A refusal or mail problem the user can hear as one sentence."""


class EmailConfigError(EmailError):
    """The Google Cloud project is not set up for sending. SMTP cannot fix it."""


GMAIL_API_SEND_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
GMAIL_API_PROFILE_URL = "https://gmail.googleapis.com/gmail/v1/users/me/profile"
GMAIL_SEND_SCOPE = "https://www.googleapis.com/auth/gmail.send"


def load_email_settings() -> dict[str, Any]:
    settings: dict[str, Any] = {
        "transport": "auto",
        "smtp_host": "smtp.gmail.com",
        "smtp_port": 587,
        "smtp_ssl": False,
        "smtp_starttls": True,
        "smtp_login": True,
        "credential_service": "hippo-email",
        "gmail_credential_service": "hippo-email-gmail",
        "preview_enabled": True,
        "preview_port": 8765,
        "preview_open": True,
    }
    try:
        config = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        config = {}
    email = ((config.get("tools") or {}).get("email") or {}) if isinstance(config, dict) else {}

    transport = email.get("transport")
    if isinstance(transport, str) and transport.strip().lower() in {"auto", "smtp", "gmail_api"}:
        settings["transport"] = transport.strip().lower()
    host = email.get("smtp_host")
    if isinstance(host, str) and host.strip():
        settings["smtp_host"] = host.strip()
    port = email.get("smtp_port")
    if isinstance(port, int) and 0 < port < 65536:
        settings["smtp_port"] = port
    for key in ("smtp_ssl", "smtp_starttls", "smtp_login"):
        if isinstance(email.get(key), bool):
            settings[key] = email[key]
    service = email.get("credential_service")
    if isinstance(service, str) and service.strip():
        settings["credential_service"] = service.strip()
    gmail_service = email.get("gmail_credential_service")
    if isinstance(gmail_service, str) and gmail_service.strip():
        settings["gmail_credential_service"] = gmail_service.strip()
    preview = email.get("preview")
    if isinstance(preview, dict):
        for key in ("enabled", "open"):
            if isinstance(preview.get(key), bool):
                settings[f"preview_{key}"] = preview[key]
        preview_port = preview.get("port")
        if isinstance(preview_port, int) and 0 < preview_port < 65536:
            settings["preview_port"] = preview_port

    host = ext_store.get_env("SMTP_HOST", "").strip()
    if host:
        settings["smtp_host"] = host
    port = ext_store.get_env("SMTP_PORT", "").strip()
    if port.isdigit() and 0 < int(port) < 65536:
        settings["smtp_port"] = int(port)

    def _flag(name: str, key: str) -> None:
        value = os.environ.get(name)
        if value is not None:
            settings[key] = value.strip().lower() not in {"0", "false", "no", "off"}

    _flag("HIPO_SMTP_SSL", "smtp_ssl")
    _flag("HIPO_SMTP_STARTTLS", "smtp_starttls")
    _flag("HIPO_SMTP_LOGIN", "smtp_login")
    _flag("HIPO_EMAIL_PREVIEW", "preview_enabled")
    _flag("HIPO_EMAIL_PREVIEW_OPEN", "preview_open")
    preview_port = ext_store.get_env("EMAIL_PREVIEW_PORT", "").strip()
    if preview_port.isdigit() and 0 < int(preview_port) < 65536:
        settings["preview_port"] = int(preview_port)
    return settings


SETTINGS = load_email_settings()


def _utc_now() -> str:
    # Microsecond precision keeps "latest draft" ordering correct when several
    # drafts are created in the same second.
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


_schema_ready = False


def _create_table(connection: sqlite3.Connection) -> None:
    connection.execute(
        """CREATE TABLE IF NOT EXISTS email_drafts (
            id TEXT PRIMARY KEY,
            recipient TEXT NOT NULL,
            subject TEXT NOT NULL,
            body TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'draft',
            last_error TEXT,
            created_at TEXT NOT NULL,
            sent_at TEXT
        )"""
    )
    connection.execute("CREATE INDEX IF NOT EXISTS idx_email_status ON email_drafts(status)")
    # One row per change made from the browser or by the voice agent.
    connection.execute(
        """CREATE TABLE IF NOT EXISTS email_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            draft_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            detail TEXT,
            created_at TEXT NOT NULL
        )"""
    )


def _connect() -> sqlite3.Connection:
    """Open the shared database, creating the draft table the first time."""
    global _schema_ready
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DB_PATH, timeout=10.0)
    connection.row_factory = sqlite3.Row
    if not _schema_ready:
        _create_table(connection)
        connection.commit()
        _schema_ready = True
    return connection


def ensure_table() -> None:
    with _connect():
        pass


def _one_line(value: Any, limit: int) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _required_text(value: Any, label: str, limit: int) -> str:
    text = str(value or "").strip()
    if not text:
        raise EmailError(f"I need the {label}.")
    if len(text) > limit:
        raise EmailError(f"The {label} is too long.")
    return text


def _known_contacts() -> set[str]:
    """Addresses saved as default recipients or already sent mail to."""
    known: set[str] = set()
    with _connect() as db:
        try:
            row = db.execute(
                "SELECT value FROM preferences WHERE key='default_recipients'"
            ).fetchone()
        except sqlite3.Error:
            row = None
        if row is not None:
            try:
                mapping = json.loads(row["value"])
            except (TypeError, ValueError):
                mapping = None
            if isinstance(mapping, dict):
                for value in mapping.values():
                    _, address = parseaddr(str(value))
                    if ADDRESS.match(address or ""):
                        known.add(address.lower())
        try:
            for sent in db.execute(
                "SELECT DISTINCT recipient FROM email_drafts WHERE status='sent'"
            ):
                address = str(sent["recipient"] or "").strip().lower()
                if ADDRESS.match(address):
                    known.add(address)
        except sqlite3.Error:
            pass
    return known


def _contact_address(name: str) -> str | None:
    """Look up a spoken name in the local ``default_recipients`` preference."""
    try:
        with _connect() as db:
            row = db.execute(
                "SELECT value FROM preferences WHERE key='default_recipients'"
            ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    try:
        mapping = json.loads(row["value"])
    except (TypeError, ValueError):
        return None
    if not isinstance(mapping, dict):
        return None
    wanted = name.strip().lower()
    for key, value in mapping.items():
        if str(key).strip().lower() != wanted:
            continue
        _, address = parseaddr(str(value))
        if ADDRESS.match(address):
            return address
    return None


_SPOKEN_SYMBOLS = (
    # Speech-to-text writes "at the rate" several ways; all mean "@".
    ("at the rate of", "@"),
    ("at the rate", "@"),
    ("at rate of", "@"),
    ("at rate", "@"),
    ("at therate", "@"),
    ("at therete", "@"),
    ("at the red", "@"),
    ("at the read", "@"),
    ("at the rat", "@"),
    ("at d rate", "@"),
    ("at da rate", "@"),
    ("add the rate", "@"),
    ("attherate", "@"),
    ("underscore", "_"),
    ("hyphen", "-"),
    ("dash", "-"),
    ("dot", "."),
)
# When a model glued the spoken words into the address anyway, for example
# "alice7@therateexample.com", strip them before refusing.
_LEFTOVER_SYMBOL_WORDS = ("attherate", "therate", "the rate", "at rate")
_REPEAT_WORDS = {"double": 2, "dabla": 2, "duble": 2, "dobal": 2, "triple": 3}
_REPEAT_PATTERN = re.compile(
    r"\b(" + "|".join(_REPEAT_WORDS) + r")\s+([a-z0-9])\b"
)


def normalize_spoken_address(text: str) -> str:
    """Turn a dictated address into its written form.

    "H S S H E O R A N 26 at the rate gmail dot com" becomes
    "alice7@example.com". Anything that still is not an address is left for
    the caller to refuse.
    """
    lowered = f" {text.lower()} "
    for spoken, symbol in _SPOKEN_SYMBOLS:
        lowered = lowered.replace(f" {spoken} ", symbol)
    lowered = _REPEAT_PATTERN.sub(
        lambda match: match.group(2) * _REPEAT_WORDS[match.group(1)], lowered
    )
    return re.sub(r"\s+", "", lowered)


_PROVIDER_AFTER_GLUE = re.compile(
    r"@(?:attherate|therate)(?=(?:gmail|googlemail|hotmail|yahoo|outlook|rediff|icloud)\.)"
)
_LEFTOVER_SYMBOL_WORDS = ("attherate", "therate", "the rate", "at rate")


def _looks_glued(address: str) -> bool:
    """True for "user@therategmail.com" — spoken words glued after the @."""
    return bool(_PROVIDER_AFTER_GLUE.search(address.lower()))


def _strip_leftover_symbol_words(address: str) -> str:
    """Remove spoken-symbol words a model glued inside an address.

    "alice7@therate@example.com" becomes "alice7@example.com" and
    "alice7attherateexample.com" becomes "alice7@example.com". Only tried
    when the plain normalisation did not give a valid address, so a real
    domain that happens to contain these letters is never touched.
    """
    cleaned = address.lower()
    cleaned = cleaned.replace("attherate", "@")
    if cleaned.count("@") != 1:
        for word in _LEFTOVER_SYMBOL_WORDS:
            if word != "attherate":
                cleaned = cleaned.replace(word, "")
    cleaned = _PROVIDER_AFTER_GLUE.sub("@", cleaned)
    cleaned = cleaned.replace("@@", "@").replace("..", ".")
    return cleaned.strip("@.")


def resolve_recipient(raw: Any) -> str:
    text = " ".join(str(raw or "").split())
    if not text:
        raise EmailError("I need a recipient.")
    _, address = parseaddr(text)
    if address and ADDRESS.match(address):
        if _looks_glued(address):
            fixed = _strip_leftover_symbol_words(address)
            if ADDRESS.match(fixed):
                return fixed
        return address
    normalized = normalize_spoken_address(text)
    if ADDRESS.match(normalized):
        if _looks_glued(normalized):
            fixed = _strip_leftover_symbol_words(normalized)
            if ADDRESS.match(fixed):
                return fixed
        return normalized
    cleaned = _strip_leftover_symbol_words(normalized)
    if ADDRESS.match(cleaned):
        return cleaned
    address = _contact_address(text)
    if address:
        return address
    raise EmailError(f"I need a full email address for {text}.")


def _first_line(body: str) -> str:
    for line in str(body).splitlines():
        if line.strip():
            return _one_line(line, 120)
    return ""


def _sentence(text: str) -> str:
    text = text.strip()
    if not text:
        return ""
    return text if text[-1] in ".!?" else text + "."


def _summary(row: sqlite3.Row) -> str:
    return (
        f"To: {row['recipient']}. Subject: {_one_line(row['subject'], 80)}. "
        f"First line: {_sentence(_first_line(row['body']))}"
    )


def _get_draft(message_id: str) -> sqlite3.Row | None:
    with _connect() as db:
        return db.execute(
            "SELECT * FROM email_drafts WHERE id=?", (message_id,)
        ).fetchone()


def _record_event(draft_id: str, kind: str, detail: dict[str, Any] | None = None) -> None:
    with _connect() as db:
        db.execute(
            "INSERT INTO email_events (draft_id,kind,detail,created_at) VALUES (?,?,?,?)",
            (draft_id, kind, json.dumps(detail or {}, ensure_ascii=False), _utc_now()),
        )


def preview_events(args: dict[str, Any]) -> str:
    """Internal tool: the draft changes since ``after_id``, as JSON.

    The voice loop polls this so a browser click can reach the agent. The
    caller keeps its own cursor; nothing is marked as read here.
    """
    try:
        after_id = int(args.get("after_id") or 0)
    except (TypeError, ValueError):
        after_id = 0
    with _connect() as db:
        rows = db.execute(
            "SELECT id,draft_id,kind,detail,created_at FROM email_events "
            "WHERE id>? ORDER BY id LIMIT 50",
            (after_id,),
        ).fetchall()
        newest = db.execute(
            "SELECT COALESCE(MAX(id),0) AS last FROM email_events"
        ).fetchone()
    last_id = max(after_id, int(newest["last"] or 0)) if newest is not None else after_id
    events: list[dict[str, Any]] = []
    for row in rows:
        event: dict[str, Any] = {
            "id": int(row["id"]),
            "draft_id": row["draft_id"],
            "kind": row["kind"],
            "at": row["created_at"],
        }
        try:
            detail = json.loads(row["detail"] or "{}")
        except (TypeError, ValueError):
            detail = {}
        if isinstance(detail, dict):
            for key in ("source", "recipient", "subject"):
                if key in detail:
                    event[key] = detail[key]
        events.append(event)
    return json.dumps({"last_id": last_id, "events": events}, ensure_ascii=False)


def _pick_draft(message_id: str) -> sqlite3.Row:
    """The named draft, else the newest unsent one, else the newest row."""
    message_id = str(message_id or "").strip()
    if message_id:
        row = _get_draft(message_id)
        if row is None:
            raise EmailError("I couldn't find that draft.")
        return row
    with _connect() as db:
        row = db.execute(
            # rowid breaks a same-second tie in insertion order.
            "SELECT * FROM email_drafts WHERE status='draft' "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1"
        ).fetchone()
        if row is None:
            row = db.execute(
                "SELECT * FROM email_drafts ORDER BY created_at DESC, rowid DESC LIMIT 1"
            ).fetchone()
    if row is None:
        raise EmailError("I don't have a draft yet. Tell me what to write first.")
    return row


def draft(args: dict[str, Any]) -> str:
    recipient = resolve_recipient(args.get("to"))
    subject = _one_line(_required_text(args.get("subject"), "subject", MAX_SUBJECT_CHARS), MAX_SUBJECT_CHARS)
    body = _required_text(args.get("body"), "body", MAX_BODY_CHARS)
    message_id = uuid.uuid4().hex[:10]
    with _connect() as db:
        db.execute(
            "INSERT INTO email_drafts (id,recipient,subject,body,status,created_at) "
            "VALUES (?,?,?,?,'draft',?)",
            (message_id, recipient, subject, body, _utc_now()),
        )
    row = _get_draft(message_id)
    assert row is not None
    url = open_preview(message_id)
    note = f" Preview: {url}" if url else ""
    return f"{_summary(row)} Message ID: {message_id}.{note} Say 'send it' or cancel."


def get_draft(args: dict[str, Any]) -> str:
    row = _pick_draft(args.get("message_id"))
    if row["status"] == "sent":
        return f"That draft was already sent to {row['recipient']}."
    return _summary(row)


# ---------------------------------------------------------------------------
# Browser preview
# ---------------------------------------------------------------------------

_preview_lock = threading.Lock()
_preview: PreviewServer | None = None


def _preview_server() -> PreviewServer:
    global _preview
    with _preview_lock:
        if _preview is None or not _preview.running:
            _preview = PreviewServer(
                get_draft=_preview_draft,
                save_draft=_preview_save,
                send_draft=_preview_send,
                port=int(SETTINGS["preview_port"]),
            )
        return _preview


def open_preview(message_id: str) -> str:
    """Start the local preview and open it in the browser; the URL, or ""."""
    if not SETTINGS["preview_enabled"]:
        return ""
    try:
        url = _preview_server().url(message_id)
    except OSError as exc:
        logger.warning("The email preview did not start: %s", exc)
        return ""
    if SETTINGS["preview_open"]:
        try:
            if not webbrowser.open(url):
                logger.info("No browser answered for the email preview at %s", url)
        except Exception:  # noqa: BLE001 - an absent browser must not stop the draft
            logger.warning("Could not open a browser for the email preview")
    return url


def _sent_source(message_id: str) -> str | None:
    with _connect() as db:
        row = db.execute(
            "SELECT detail FROM email_events WHERE draft_id=? AND kind='sent' "
            "ORDER BY id DESC LIMIT 1",
            (message_id,),
        ).fetchone()
    if row is None:
        return None
    try:
        detail = json.loads(row["detail"] or "{}")
    except (TypeError, ValueError):
        return None
    return str(detail.get("source")) if isinstance(detail, dict) and detail.get("source") else None


def _preview_draft(message_id: str) -> dict[str, Any] | None:
    row = _get_draft(message_id)
    if row is None:
        return None
    return {
        "id": row["id"],
        "to": row["recipient"],
        "subject": row["subject"],
        "body": row["body"],
        "status": row["status"],
        "sent_at": row["sent_at"],
        "sent_by": _sent_source(str(row["id"])) if row["status"] == "sent" else None,
        "last_error": row["last_error"],
    }


def _preview_save(message_id: str, to: str, subject: str, body: str) -> dict[str, Any]:
    """Browser save. A bad address or an empty field becomes a ValueError."""
    try:
        return _preview_save_fields(message_id, to, subject, body)
    except EmailError as exc:
        raise ValueError(str(exc)) from exc


def _preview_save_fields(message_id: str, to: str, subject: str, body: str) -> dict[str, Any]:
    row = _get_draft(message_id)
    if row is None:
        raise ValueError("I couldn't find that draft.")
    if row["status"] != "draft":
        raise ValueError("That draft was already sent.")
    recipient = resolve_recipient(to)
    clean_subject = _one_line(
        _required_text(subject, "subject", MAX_SUBJECT_CHARS), MAX_SUBJECT_CHARS
    )
    clean_body = _required_text(body, "body", MAX_BODY_CHARS)
    with _connect() as db:
        db.execute(
            "UPDATE email_drafts SET recipient=?, subject=?, body=? WHERE id=?",
            (recipient, clean_subject, clean_body, message_id),
        )
    _record_event(
        message_id,
        "edited",
        {"source": "browser", "recipient": recipient, "subject": clean_subject},
    )
    draft_row = _preview_draft(message_id)
    assert draft_row is not None
    return draft_row


def _preview_send(message_id: str) -> dict[str, Any]:
    try:
        return {"ok": True, "message": send_draft(message_id, source="browser")}
    except EmailError as exc:
        return {"ok": False, "message": str(exc)}


def preview(args: dict[str, Any]) -> str:
    """Model tool: open the editable page for a draft."""
    row = _pick_draft(args.get("message_id"))
    if row["status"] == "sent":
        return f"That draft was already sent to {row['recipient']}."
    url = open_preview(str(row["id"]))
    if not url:
        return "The browser preview is turned off in the configuration."
    return f"I opened the draft preview in your browser. Edit it and press Send, or say 'send it'."


def _ssl_context() -> ssl.SSLContext | None:
    """Use certifi's bundle; Windows and some security tools hide the roots."""
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except (ImportError, OSError, ssl.SSLError):
        return None


def _get_credential(keyring: Any, setting_key: str) -> Any:
    """Read a stored credential from the configured keyring service."""
    try:
        return keyring.get_credential(str(SETTINGS[setting_key]), None)
    except Exception:  # noqa: BLE001 - a missing keyring entry is normal
        return None


def _smtp_credentials() -> tuple[str, str]:
    user = ext_store.get_env("SMTP_USER", "").strip()
    password = ext_store.get_env("SMTP_PASSWORD", "")
    if user and password:
        return user, password
    try:
        import keyring

        credential = _get_credential(keyring, "credential_service")
    except Exception:
        credential = None
    if credential is not None:
        return (credential.username or user).strip(), credential.password or password
    return user, password


_gmail_token_cache: tuple[str, Any] | None = None


def _store_gmail_token(account: str, token_json: str) -> None:
    """Keep a refreshed token so the next send does not refresh again."""
    if not account or not token_json:
        return
    try:
        import keyring

        keyring.set_password(str(SETTINGS["gmail_credential_service"]), account, token_json)
    except Exception:  # noqa: BLE001 - a failed write must not stop the send
        logger.debug("Could not save the refreshed Gmail token", exc_info=True)


def _gmail_token() -> tuple[str, str] | None:
    """The stored Gmail API token: (account email, authorized-user JSON)."""
    token_json = ext_store.get_env("GMAIL_TOKEN_JSON", "").strip()
    account = ext_store.get_env("GMAIL_ACCOUNT", "").strip()
    if token_json:
        return account, token_json
    try:
        import keyring

        credential = _get_credential(keyring, "gmail_credential_service")
    except Exception:
        credential = None
    if credential is None or not credential.password:
        return None
    return (credential.username or "").strip(), credential.password


def _gmail_credentials(token_json: str) -> Any:
    from google.oauth2.credentials import Credentials

    return Credentials.from_authorized_user_info(
        json.loads(token_json), scopes=[GMAIL_SEND_SCOPE]
    )


def _https_json(url: str, payload: dict[str, Any] | None, token: str) -> tuple[int, dict[str, Any]]:
    """One authenticated HTTPS call. Returns (status, parsed JSON body)."""
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8") if payload is not None else None,
        method="POST" if payload is not None else "GET",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=SMTP_TIMEOUT_SECONDS) as response:
        body = response.read().decode("utf-8")
    return 200, json.loads(body) if body else {}


def _looks_like_email(value: str) -> bool:
    """True for a real address, false for the client ID used as a fallback."""
    return "@" in value and not value.lower().endswith(".apps.googleusercontent.com")


def _api_enable_link(detail: str) -> str:
    """The console link Google puts in its error, or a plain instruction."""
    found = re.search(r"https://console\.developers\.google\.com/apis/api/[^\s\"']+", detail)
    if found:
        return found.group(0).replace("\\u0026", "&")
    return "Google Cloud console: APIs and Services, then Library, then Gmail API"


def _gmail_http_error(status: int, detail: str) -> EmailError:
    """Name the real reason behind a Gmail API refusal."""
    text = detail.lower()
    api_off = (
        "has not been used in project" in text
        or "it is disabled" in text
        or "accessnotconfigured" in text
    )
    if api_off:
        logger.warning("Turn on the Gmail API here: %s", _api_enable_link(detail))
        return EmailConfigError(
            "The Gmail API is turned off in your Google Cloud project. "
            "Turn it on under APIs and Services, then Library, then Gmail API, "
            "and wait one minute."
        )
    if "insufficient" in text:
        return EmailError(
            "The Gmail sign-in does not allow sending. Run scripts\\set-gmail-oauth.ps1 again."
        )
    if status == 401:
        return EmailError(
            "The email account needs to be signed in again. Run scripts\\set-gmail-oauth.ps1."
        )
    if status == 400:
        return EmailError("The mail service refused that recipient address.")
    return EmailError("The mail service refused to send right now.")


def _send_via_gmail_api(account: str, token_json: str, recipient: str, subject: str, body: str) -> None:
    """Send over HTTPS (port 443) through the Gmail API.

    SMTP ports are sometimes reset by a network middlebox; HTTPS to Google
    keeps working, and Google is phasing out app passwords anyway.
    """
    global _gmail_token_cache
    from google.auth.transport.requests import Request

    cached = _gmail_token_cache
    if cached is not None and cached[0] == token_json:
        credentials = cached[1]
    else:
        credentials = _gmail_credentials(token_json)
    if not credentials.valid:
        credentials.refresh(Request())
        if credentials.token:
            refreshed = credentials.to_json()
            _gmail_token_cache = (refreshed, credentials)
            _store_gmail_token(account, refreshed)
        else:
            _gmail_token_cache = (token_json, credentials)
    else:
        _gmail_token_cache = (token_json, credentials)

    message = EmailMessage()
    if _looks_like_email(account):
        # Gmail fills From in from the token when it is left out. The stored
        # client ID is not an address and must not go in the header.
        message["From"] = account
    message["To"] = recipient
    message["Subject"] = subject
    message.set_content(body)
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode("ascii")
    logger.info(
        "Send attempt to %s via the Gmail API (https, account %s)",
        recipient,
        account or "stored token",
    )
    try:
        _https_json(GMAIL_API_SEND_URL, {"raw": raw}, credentials.token)
    except urllib.error.HTTPError as exc:
        detail = exc.read(600).decode("utf-8", errors="replace")
        logger.warning("Gmail API send to %s failed: HTTP %s %s", recipient, exc.code, detail)
        raise _gmail_http_error(exc.code, detail) from exc
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        logger.warning("Gmail API send to %s failed: %s: %s", recipient, type(exc).__name__, exc)
        raise EmailError(_spoken_connection_error(exc)) from exc


def _deliver(host: str, port: int, use_ssl: bool, message: EmailMessage, user: str, password: str) -> None:
    context = _ssl_context()
    if use_ssl:
        with smtplib.SMTP_SSL(host, port, timeout=SMTP_TIMEOUT_SECONDS, context=context) as client:
            client.ehlo()
            if SETTINGS["smtp_login"]:
                client.login(user, password)
            client.send_message(message)
    else:
        with smtplib.SMTP(host, port, timeout=SMTP_TIMEOUT_SECONDS) as client:
            client.ehlo()
            if SETTINGS["smtp_starttls"]:
                client.starttls(context=context)
                client.ehlo()
            if SETTINGS["smtp_login"]:
                client.login(user, password)
            client.send_message(message)


def _spoken_connection_error(exc: Exception | None) -> str:
    """One short sentence that names what actually went wrong."""
    if isinstance(exc, socket.gaierror):
        return "I couldn't find the mail server. Check the internet connection."
    if isinstance(exc, TimeoutError):
        return "The mail server didn't answer in time."
    if isinstance(exc, ConnectionRefusedError):
        return "The mail server refused the connection."
    if isinstance(exc, ssl.SSLError):
        return "The secure connection to the mail server failed."
    return "I couldn't reach the mail server just now."


def _send_message(recipient: str, subject: str, body: str) -> None:
    transport = str(SETTINGS["transport"])
    if transport in {"auto", "gmail_api"}:
        stored = _gmail_token()
        if stored is not None:
            account, token_json = stored
            try:
                _send_via_gmail_api(account, token_json, recipient, subject, body)
                return
            except EmailConfigError:
                # A project setting or a refused address: SMTP cannot help.
                raise
            except EmailError as exc:
                if transport == "gmail_api":
                    raise
                logger.warning(
                    "Gmail API send failed (%s); falling back to SMTP", str(exc)[:80]
                )
        elif transport == "gmail_api":
            raise EmailError(
                "I don't have your Gmail sign-in yet. Run scripts\\set-gmail-oauth.ps1 first."
            )

    user, password = _smtp_credentials()
    if not user:
        raise EmailError(
            "I don't have your email account yet. Run scripts\\set-email-password.ps1 first."
        )
    if SETTINGS["smtp_login"] and not password:
        raise EmailError(
            "I don't have your email password. Run scripts\\set-email-password.ps1 first."
        )
    message = EmailMessage()
    message["From"] = user
    message["To"] = recipient
    message["Subject"] = subject
    message.set_content(body)

    host = str(SETTINGS["smtp_host"])
    primary = (host, int(SETTINGS["smtp_port"]), bool(SETTINGS["smtp_ssl"]))
    # The alternate transport: 587 + STARTTLS or 465 + implicit SSL. Gmail
    # offers both, and one port is sometimes blocked or flaky.
    alternate = (host, 465 if primary[1] != 465 else 587, primary[1] != 465)
    logger.info(
        "Send attempt to %s via %s", recipient,
        " or ".join(f"{h}:{p} ({'ssl' if s else 'starttls'})" for h, p, s in (primary, alternate)),
    )
    last_error: Exception | None = None
    for index, (smtp_host, smtp_port, use_ssl) in enumerate((primary, alternate)):
        try:
            _deliver(smtp_host, smtp_port, use_ssl, message, user, password)
            if index:
                logger.warning("Send used the fallback transport %s:%s", smtp_host, smtp_port)
            return
        except smtplib.SMTPAuthenticationError as exc:
            logger.warning("Send to %s failed authentication: %s", recipient, exc)
            raise EmailError(
                "The mail server refused the password. "
                "Check the app password in Credential Manager."
            ) from exc
        except smtplib.SMTPRecipientsRefused as exc:
            logger.warning("Send to %s was refused: %s", recipient, exc)
            raise EmailError(
                "The mail server refused that recipient address."
            ) from exc
        except (smtplib.SMTPConnectError, smtplib.SMTPServerDisconnected, OSError, TimeoutError) as exc:
            last_error = exc
            logger.warning(
                "Send to %s failed on %s:%s (%s): %s",
                recipient,
                smtp_host,
                smtp_port,
                type(exc).__name__,
                exc,
            )
        except smtplib.SMTPException as exc:
            last_error = exc
            logger.warning("Send to %s failed: %s: %s", recipient, type(exc).__name__, exc)
            break
    spoken = _spoken_connection_error(last_error)
    if transport == "auto" and _gmail_token() is None:
        # SMTP is being reset by the network; suggest the HTTPS path.
        spoken += " For a more reliable way, set up the Gmail app: run scripts\\set-gmail-oauth.ps1."
    raise EmailError(spoken) from last_error


def send_draft(message_id: str, *, source: str = "agent") -> str:
    """Send one draft. Used by the model tool and by the browser Send button."""
    row = _get_draft(message_id)
    if row is None:
        raise EmailError("I couldn't find that draft.")
    if row["status"] == "sent":
        return f"That draft was already sent to {row['recipient']}."
    if row["status"] != "draft":
        raise EmailError("That draft can't be sent now.")
    try:
        _send_message(str(row["recipient"]), str(row["subject"]), str(row["body"]))
    except EmailError as exc:
        # Start every failure with "The send failed" so the model cannot
        # mistake an error for a confirmation.
        spoken = str(exc)
        if not spoken.startswith("The send failed"):
            spoken = f"The send failed — {spoken}"
        with _connect() as db:
            db.execute(
                "UPDATE email_drafts SET last_error=? WHERE id=?",
                (_one_line(spoken, 300), message_id),
            )
        _record_event(message_id, "failed", {"source": source, "error": _one_line(spoken, 300)})
        raise EmailError(spoken) from exc
    with _connect() as db:
        db.execute(
            "UPDATE email_drafts SET status='sent', sent_at=?, last_error=NULL WHERE id=?",
            (_utc_now(), message_id),
        )
    _record_event(
        message_id,
        "sent",
        {
            "source": source,
            "recipient": str(row["recipient"]),
            "subject": str(row["subject"]),
        },
    )
    return f"Sent to {row['recipient']}."


def send(args: dict[str, Any]) -> str:
    row = _pick_draft(args.get("message_id"))
    return send_draft(str(row["id"]), source="agent")


def contact_status(args: dict[str, Any]) -> str:
    """Internal: tell the voice gate whether a draft goes to a known contact."""
    row = _pick_draft(args.get("message_id"))
    recipient = str(row["recipient"] or "").strip().lower()
    return "known" if recipient in _known_contacts() else "unknown"


HANDLERS = {
    "email_draft": draft,
    "send_email": send,
    "email_get_draft": get_draft,
    "email_contact_status": contact_status,
    "email_preview": preview,
    "email_preview_events": preview_events,
}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "email_draft",
        "description": (
            "Create a local email draft. Hippo reads the recipient, subject and first "
            "line for approval before anything is sent. Build the address yourself "
            "and call this tool right away: join dictated letters with no spaces, "
            "\"at the rate\" or \"therate\" means @, and \"dot\" means . — so "
            "\"h s s h e o r a n 26 at the rate gmail dot com\" is alice7@example.com. "
            "Never write the words \"at\", \"the\" or \"rate\" inside the address. "
            "The draft reply already reads the address back for the user to correct; "
            "do not ask about it first."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "to": {"type": "string", "description": "Recipient email address"},
                "subject": {"type": "string", "description": "Email subject line"},
                "body": {"type": "string", "description": "Email body text"},
            },
            "required": ["to", "subject", "body"],
            "additionalProperties": False,
        },
    },
    {
        "name": "send_email",
        "description": (
            "Send the approved email draft. Without a message ID the most recent "
            "draft is sent. Call it only after the user says \"send it\". Say an "
            "email was sent only when the tool reply starts with \"Sent to\"."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "message_id": {
                    "type": "string",
                    "description": "Draft message ID from email_draft; optional, defaults to the latest draft",
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "email_preview",
        "description": (
            "Open the draft in a browser page where the user can edit the address, "
            "subject and text and press Send. Use it when the user asks to see or "
            "edit the email."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "message_id": {
                    "type": "string",
                    "description": "Draft message ID; optional, defaults to the latest draft",
                }
            },
            "additionalProperties": False,
        },
    },
    {
        # Polled by the voice loop so a browser Send reaches the agent; never
        # offered to the language model by orchestrator/voice_tools.py.
        "name": "email_preview_events",
        "description": "Read the draft changes made in the browser preview.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "after_id": {
                    "type": "integer",
                    "description": "Return only events after this event ID",
                }
            },
            "additionalProperties": False,
        },
    },
    {
        # Used only to build the spoken approval question; never offered to the
        # language model by orchestrator/voice_tools.py.
        "name": "email_get_draft",
        "description": "Read a local email draft summary for the approval question.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "message_id": {
                    "type": "string",
                    "description": "Draft message ID; optional, defaults to the latest draft",
                }
            },
            "additionalProperties": False,
        },
    },
    {
        # Used by the voice gate to add an extra "send anyway" question for a
        # recipient that is not in the saved contacts; never offered to the model.
        "name": "email_contact_status",
        "description": "Tell whether a draft recipient is a known contact.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "message_id": {
                    "type": "string",
                    "description": "Draft message ID; optional, defaults to the latest draft",
                }
            },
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
    except EmailError as exc:
        return _fail(str(exc))
    except Exception:
        return _fail("Something went wrong. Let me try again.")


def handle_message(message: dict[str, Any]) -> dict[str, Any] | None:
    method = message.get("method")
    request_id = message.get("id")
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": str(message.get("params", {}).get("protocolVersion")
                                        or "2024-11-05"),
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "hippo-email", "version": "1.0"},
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
            return {"jsonrpc": "2.0", "id": request_id, "error": {
                "code": -32602, "message": "arguments must be an object"}}
        return {"jsonrpc": "2.0", "id": request_id, "result": call_tool(name, arguments)}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if request_id is None:
        return None
    return {"jsonrpc": "2.0", "id": request_id, "error": {
        "code": -32601, "message": f"Unknown method {method}"}}


def _setup_logging() -> None:
    """Diagnostics on stderr (the MCP client surfaces it) and in a log file.

    The file keeps the exact SMTP exception after a live session is over, when
    the console output is gone.
    """
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    log_file = ROOT / "logs" / "email-server.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(log_file, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    logger.info(
        "Email server ready: host=%s port=%s ssl=%s starttls=%s db=%s",
        SETTINGS["smtp_host"],
        SETTINGS["smtp_port"],
        SETTINGS["smtp_ssl"],
        SETTINGS["smtp_starttls"],
        DB_PATH,
    )


def main() -> None:
    _setup_logging()
    ensure_table()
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
