"""Assistant profile and proactive suggestions (PENDING 2.9 and 2.10).

Two small, local features that share one prompt surface:

- **Personalization.** Explicit style preferences (tone, detail level,
  language, how to address the user, interests, briefing time, whether
  suggestions are on) live in the ``assistant_profile`` table of
  ``data/hippo.db``. :func:`format_block` turns the saved fields into one
  compact prompt block (≤ 700 chars) that both the workbench system prompt
  and the voice session instructions add. No fine-tuning, no memory
  framework, no inference: only values the user set, with their provenance.
  Pinned personal facts stay in ``preferences`` (DPAPI-sealed) and are never
  moved here.
- **Proactive suggestions.** Deterministic SQL candidates over the local
  database — failed background jobs, stale job applications, stuck jobs and
  an expense-gap hint — ranked by fixed priority, limited to
  ``tools.assistant.max_suggestions`` (default 3), dismissible, and never
  spoken unprompted: the prompt block tells the model to mention at most one,
  only when relevant. ``suggestions_enabled: false`` in the profile stops
  the block entirely.

Everything is local SQLite; no model call and no network is involved.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from orchestrator import ext_store

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ext_store.config_path()
MAX_BLOCK_CHARS = 700
DEFAULT_MAX_SUGGESTIONS = 3

logger = logging.getLogger("hippo.assistant")


class AssistantError(ValueError):
    """A refusal the user can hear as one short sentence."""


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def _settings() -> dict[str, Any]:
    defaults: dict[str, Any] = {"max_suggestions": DEFAULT_MAX_SUGGESTIONS}
    try:
        config = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        config = {}
    section = ((config.get("tools") or {}).get("assistant") or {}) if isinstance(config, dict) else {}
    if isinstance(section, dict) and section.get("max_suggestions"):
        try:
            defaults["max_suggestions"] = max(0, min(10, int(section["max_suggestions"])))
        except (TypeError, ValueError):
            pass
    return defaults


# ---------------------------------------------------------------------------
# Profile
# ---------------------------------------------------------------------------

TONE_VALUES = ("warm", "concise", "detailed", "formal")
DETAIL_VALUES = ("short", "balanced", "long")
LANGUAGE_VALUES = ("english", "hinglish")
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

# field -> (validator, help)
FIELD_HELP = {
    "tone": "warm, concise, detailed or formal",
    "detail_level": "short, balanced or long",
    "language": "english or hinglish",
    "address_as": "a short name or title, up to 40 characters",
    "interests": "a comma-separated list, up to 200 characters",
    "briefing_time": "a 24-hour time like 07:30",
    "suggestions_enabled": "true or false",
}
FIELDS = tuple(FIELD_HELP)


def _validate(field: str, value: Any) -> str:
    text = " ".join(str(value if value is not None else "").split())
    if field == "tone":
        if text.lower() not in TONE_VALUES:
            raise AssistantError(f"Use one of these tones: {', '.join(TONE_VALUES)}.")
        return text.lower()
    if field == "detail_level":
        if text.lower() not in DETAIL_VALUES:
            raise AssistantError(f"Use one of these detail levels: {', '.join(DETAIL_VALUES)}.")
        return text.lower()
    if field == "language":
        if text.lower() not in LANGUAGE_VALUES:
            raise AssistantError("Language is english or hinglish.")
        return text.lower()
    if field == "address_as":
        if not text:
            raise AssistantError("Tell me what to call you.")
        if len(text) > 40:
            raise AssistantError("That name is too long; keep it under 40 characters.")
        return text
    if field == "interests":
        if not text:
            raise AssistantError("Tell me what you are interested in.")
        if len(text) > 200:
            raise AssistantError("Keep the interests list under 200 characters.")
        return text
    if field == "briefing_time":
        if not TIME_RE.fullmatch(text):
            raise AssistantError("Use a 24-hour time like 07:30.")
        return text
    if field == "suggestions_enabled":
        lowered = text.lower()
        if lowered in {"true", "yes", "on", "1"}:
            return "true"
        if lowered in {"false", "no", "off", "0"}:
            return "false"
        raise AssistantError("Suggestions are on or off.")
    raise AssistantError(f"I do not know the profile field {field!r}.")


def _connect() -> sqlite3.Connection:
    path = ext_store.db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=15.0)
    db.row_factory = sqlite3.Row
    with db:
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS assistant_profile (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
    return db


def set_field(field: str, value: Any) -> dict[str, str]:
    """Validate and store one profile field; returns the whole profile."""
    key = str(field or "").strip().lower()
    if key not in FIELDS:
        known = ", ".join(FIELDS)
        raise AssistantError(f"I do not know the profile field {field!r}. I know: {known}.")
    clean = _validate(key, value)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with _connect() as db:
        db.execute(
            "INSERT INTO assistant_profile (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
            "updated_at = excluded.updated_at",
            (key, clean, now),
        )
    return get_profile()


def get_profile() -> dict[str, str]:
    try:
        with _connect() as db:
            rows = db.execute("SELECT key, value FROM assistant_profile").fetchall()
    except (sqlite3.Error, OSError):
        logger.exception("Could not read the assistant profile")
        return {}
    return {str(row["key"]): str(row["value"]) for row in rows if row["key"] in FIELDS}


def suggestions_enabled(profile: dict[str, str] | None = None) -> bool:
    data = profile if profile is not None else get_profile()
    return str(data.get("suggestions_enabled", "true")).lower() != "false"


def format_block(profile: dict[str, str] | None = None) -> str:
    """One compact prompt block, or empty when nothing is saved."""
    data = profile if profile is not None else get_profile()
    if not data:
        return ""
    parts: list[str] = []
    if "tone" in data:
        parts.append(f"speak with a {data['tone']} tone")
    if "detail_level" in data:
        parts.append(f"keep detail level {data['detail_level']}")
    if "language" in data:
        if data["language"] == "hinglish":
            parts.append(
                "the user likes simple Hindi words mixed into mostly English answers; "
                "never force Hindi"
            )
        else:
            parts.append("answer in English")
    if "address_as" in data:
        parts.append(f"address the user as {data['address_as']}")
    if "interests" in data:
        parts.append(f"the user is interested in {data['interests']}")
    if "briefing_time" in data:
        parts.append(f"a daily briefing time of {data['briefing_time']} if one is asked for")
    if not parts:
        return ""
    block = (
        "Assistant profile set by the user. Follow these in every answer: "
        + "; ".join(parts)
        + "."
    )
    return block[:MAX_BLOCK_CHARS]


# ---------------------------------------------------------------------------
# Suggestions
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Suggestion:
    id: str
    kind: str
    text: str
    priority: int


def _one_line(value: Any, limit: int = 120) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _job_candidates(db: sqlite3.Connection) -> list[Suggestion]:
    out: list[Suggestion] = []
    try:
        # datetime() normalises both the ISO "T" stamps the job runner writes
        # and the space-separated CURRENT_TIMESTAMP defaults; invalid values
        # become NULL and simply do not match.
        failed = db.execute(
            "SELECT id, type, error_message, result_summary FROM background_jobs "
            "WHERE status = 'failed' AND datetime(updated_at) >= datetime('now', '-7 days') "
            "ORDER BY datetime(updated_at) DESC LIMIT 3",
        ).fetchall()
    except sqlite3.Error:
        failed = []
    for row in failed:
        detail = _one_line(row["error_message"] or row["result_summary"] or "the job failed")
        label = " ".join(str(row["type"] or "job").replace("_", " ").split()) or "job"
        out.append(
            Suggestion(
                id=f"failed-job:{row['id']}",
                kind="failed_job",
                text=f"Your {label} background job failed: {detail}",
                priority=0,
            )
        )
    try:
        stuck = db.execute(
            "SELECT id, type FROM background_jobs "
            "WHERE status IN ('queued', 'running') "
            "AND datetime(updated_at) <= datetime('now', '-10 minutes') "
            "ORDER BY datetime(updated_at) LIMIT 2",
        ).fetchall()
    except sqlite3.Error:
        stuck = []
    for row in stuck:
        label = " ".join(str(row["type"] or "job").replace("_", " ").split()) or "job"
        out.append(
            Suggestion(
                id=f"stuck-job:{row['id']}",
                kind="stuck_job",
                text=f"A {label} background job is still waiting or stuck.",
                priority=2,
            )
        )
    return out


def _application_candidates(db: sqlite3.Connection) -> list[Suggestion]:
    try:
        rows = db.execute(
            "SELECT id, title, company, status FROM applications "
            "WHERE status IN ('shortlisted', 'applied') "
            "AND (datetime(last_contacted) IS NULL "
            "     AND datetime(date_added) <= datetime('now', '-7 days') "
            "     OR datetime(last_contacted) <= datetime('now', '-7 days')) "
            "ORDER BY COALESCE(datetime(last_contacted), datetime(date_added)) LIMIT 3",
        ).fetchall()
    except sqlite3.Error:
        return []
    out: list[Suggestion] = []
    for row in rows:
        title = _one_line(row["title"] or "a role", 60)
        company = _one_line(row["company"] or "", 40)
        where = f" at {company}" if company else ""
        out.append(
            Suggestion(
                id=f"stale-application:{row['id']}",
                kind="stale_application",
                text=f"Follow up on the {row['status']} {title}{where}.",
                priority=1,
            )
        )
    return out


def _expense_candidates(db: sqlite3.Connection) -> list[Suggestion]:
    now = datetime.now(timezone.utc)
    this_month = now.strftime("%Y-%m")
    year, month = int(now.year), int(now.month)
    prev_year, prev_month = (year - 1, 12) if month == 1 else (year, month - 1)
    prev_month = f"{prev_year:04d}-{prev_month:02d}"
    try:
        counts = {
            row["month"]: int(row["n"])
            for row in db.execute(
                "SELECT substr(spent_on, 1, 7) AS month, COUNT(*) AS n FROM expenses "
                "GROUP BY substr(spent_on, 1, 7)",
            ).fetchall()
        }
    except sqlite3.Error:
        return []
    if counts.get(this_month, 0) == 0 and counts.get(prev_month, 0) > 0:
        return [
            Suggestion(
                id=f"expense-gap:{this_month}",
                kind="expense_gap",
                text=(
                    f"No expenses logged for {this_month} yet; "
                    f"{prev_month} had {counts[prev_month]}."
                ),
                priority=3,
            )
        ]
    return []


def _dismissed_ids(db: sqlite3.Connection) -> set[str]:
    try:
        rows = db.execute(
            "SELECT suggestion_id FROM suggestion_feedback WHERE action = 'dismissed'"
        ).fetchall()
    except sqlite3.Error:
        return set()
    return {str(row["suggestion_id"]) for row in rows}


def _ensure_feedback_table(db: sqlite3.Connection) -> None:
    with db:
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS suggestion_feedback (
                suggestion_id TEXT NOT NULL,
                action TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (suggestion_id, action)
            )
            """
        )


def candidates(limit: int | None = None) -> list[Suggestion]:
    """Active suggestions, highest priority first, dismissed ones removed."""
    if limit is None:
        limit = _settings()["max_suggestions"]
    limit = max(0, min(10, int(limit)))
    if limit == 0 or not suggestions_enabled():
        return []
    path = ext_store.db_path()
    try:
        with sqlite3.connect(path, timeout=15.0) as db:
            db.row_factory = sqlite3.Row
            found: list[Suggestion] = []
            found.extend(_job_candidates(db))
            found.extend(_application_candidates(db))
            found.extend(_expense_candidates(db))
            dismissed = _dismissed_ids(db)
    except (sqlite3.Error, OSError):
        logger.exception("Could not read the suggestion candidates")
        return []
    seen: set[str] = set()
    unique = []
    for item in sorted(found, key=lambda item: (item.priority, item.id)):
        if item.id in dismissed or item.id in seen:
            continue
        seen.add(item.id)
        unique.append(item)
    return unique[:limit]


def dismiss(suggestion_id: str) -> bool:
    """Mark one suggestion dismissed. False when the id is not a known hint."""
    wanted = str(suggestion_id or "").strip()
    if not wanted:
        raise AssistantError("Tell me which hint to hide.")
    known = {item.id for item in candidates(limit=10)}
    if wanted not in known:
        # Also allow dismissing a hint that is already filtered out, so a
        # repeated dismiss never resurrects it.
        path = ext_store.db_path()
        try:
            with sqlite3.connect(path, timeout=15.0) as db:
                row = db.execute(
                    "SELECT 1 FROM suggestion_feedback WHERE suggestion_id = ?", (wanted,)
                ).fetchone()
        except (sqlite3.Error, OSError):
            row = None
        if row is None:
            return False
        return True
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with _connect() as db:
        _ensure_feedback_table(db)
        db.execute(
            "INSERT INTO suggestion_feedback (suggestion_id, action, created_at) "
            "VALUES (?, 'dismissed', ?) ON CONFLICT(suggestion_id, action) DO NOTHING",
            (wanted, now),
        )
    return True


def suggestions_block(limit: int | None = None) -> str:
    """The prompt block for active suggestions, or empty when there are none."""
    items = candidates(limit)
    if not items:
        return ""
    listed = " | ".join(f"[{item.id}] {item.text}" for item in items)
    block = (
        "Proactive hints from the user's local data. Mention at most one of these, "
        "only when it is relevant to what the user just said, and never bring one "
        "up unprompted: " + listed
    )
    return block[:MAX_BLOCK_CHARS]


def profile_and_suggestions_blocks() -> tuple[str, str]:
    """(profile block, suggestions block) for the system prompts."""
    profile = get_profile()
    return format_block(profile), suggestions_block()
