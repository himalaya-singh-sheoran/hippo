"""SQLite store for the browser UI: sessions, events, runs, settings, approvals.

The event journal is the source of truth for the UI. Every write goes through
this module so ``(session_id, seq)`` stays gap-free and ordered.

All methods are synchronous and safe to call from the FastAPI event loop: the
SQLite calls are short, local, and guarded by one re-entrant lock per store.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from orchestrator import ext_store

ROOT = Path(__file__).resolve().parents[1]

SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_sessions (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT 'New chat',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_seq INTEGER NOT NULL DEFAULT 0,
    voice_enabled INTEGER NOT NULL DEFAULT 0,
    summary TEXT,
    summary_through_seq INTEGER NOT NULL DEFAULT 0,
    context_version INTEGER NOT NULL DEFAULT 1,
    model_connection_id TEXT,
    shared_tab_id TEXT,
    workspace TEXT
);

CREATE TABLE IF NOT EXISTS chat_events (
    event_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    run_id TEXT,
    type TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(session_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_chat_events_session_seq ON chat_events(session_id, seq);

CREATE VIRTUAL TABLE IF NOT EXISTS chat_events_fts USING fts5(
    text,
    session_id UNINDEXED,
    event_id UNINDEXED,
    seq UNINDEXED,
    tokenize='porter unicode61'
);

CREATE TABLE IF NOT EXISTS chat_runs (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
    status TEXT NOT NULL,
    stop_reason TEXT,
    model_connection_id TEXT,
    model_name TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_chat_runs_session ON chat_runs(session_id);

CREATE TABLE IF NOT EXISTS tool_settings (
    scope TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    enabled INTEGER,
    description TEXT,
    keywords TEXT,
    timeout_seconds REAL,
    max_result_chars INTEGER,
    approval_policy TEXT,
    revision INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(scope, tool_name)
);

CREATE TABLE IF NOT EXISTS model_connections (
    id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    base_url TEXT NOT NULL,
    model_name TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    allow_subagent INTEGER NOT NULL DEFAULT 0,
    require_approval INTEGER NOT NULL DEFAULT 1,
    context_tokens INTEGER,
    max_output_tokens INTEGER,
    api_key_ref TEXT,
    role TEXT NOT NULL DEFAULT 'general',
    builtin INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    run_id TEXT,
    call_id TEXT,
    tool_name TEXT NOT NULL,
    arguments TEXT NOT NULL,
    prompt TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    resolved_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_approvals_run ON approvals(run_id);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def new_id() -> str:
    return uuid.uuid4().hex


class SessionStore:
    def __init__(self, db_path: Path | str | None = None) -> None:
        # Resolved lazily so importing this module never touches the real
        # database: HIPO_DB_PATH wins, else data/hippo.db.
        self.db_path = Path(db_path) if db_path else ext_store.resolve(("DB_PATH",))
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._local = threading.local()
        self._connections: list[sqlite3.Connection] = []
        self.ensure_schema()

    def _conn(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(
                self.db_path, timeout=10.0, isolation_level=None, check_same_thread=False
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA journal_mode = WAL")
            self._local.conn = conn
            with self._lock:
                self._connections.append(conn)
        return conn

    def close(self) -> None:
        """Close every SQLite connection opened by this store (idempotent)."""
        with self._lock:
            connections, self._connections = self._connections, []
            for conn in connections:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
        self._local.conn = None

    def ensure_schema(self) -> None:
        with self._lock:
            conn = self._conn()
            conn.executescript(SCHEMA)
            columns = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(model_connections)").fetchall()
            }
            if "role" not in columns:
                conn.execute(
                    "ALTER TABLE model_connections ADD COLUMN role TEXT NOT NULL DEFAULT 'general'"
                )
            session_columns = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(chat_sessions)").fetchall()
            }
            if "workspace" not in session_columns:
                conn.execute("ALTER TABLE chat_sessions ADD COLUMN workspace TEXT")
            # Backfill the message index once for rows written before FTS5; the
            # NOT IN check makes every later start a no-op.
            conn.execute(
                """
                INSERT INTO chat_events_fts (text, session_id, event_id, seq)
                SELECT json_extract(payload, '$.text'), session_id, event_id, seq
                FROM chat_events
                WHERE type IN ('message.user', 'message.assistant', 'assistant.completed')
                  AND COALESCE(json_extract(payload, '$.intermediate'), 0) = 0
                  AND json_extract(payload, '$.text') IS NOT NULL
                  AND event_id NOT IN (SELECT event_id FROM chat_events_fts)
                """
            )

    # -- sessions ---------------------------------------------------------
    @staticmethod
    def _session_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        data = dict(row)
        data["voice_enabled"] = bool(data.get("voice_enabled"))
        return data

    def create_session(self, title: str = "New chat") -> dict[str, Any]:
        now = utc_now()
        session_id = new_id()
        clean_title = " ".join(str(title or "").split())[:120] or "New chat"
        with self._lock:
            conn = self._conn()
            conn.execute(
                "INSERT INTO chat_sessions (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
                (session_id, clean_title, now, now),
            )
            return self.get_session(session_id) or {}

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn().execute(
                "SELECT * FROM chat_sessions WHERE id = ?", (session_id,)
            ).fetchone()
            return self._session_dict(row)

    def list_sessions(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn().execute(
                """
                SELECT s.*,
                    (SELECT json_extract(e.payload, '$.text') FROM chat_events e
                     WHERE e.session_id = s.id AND e.type IN ('message.user', 'message.assistant')
                     ORDER BY e.seq DESC LIMIT 1) AS preview
                FROM chat_sessions s
                ORDER BY s.updated_at DESC, s.created_at DESC
                """
            ).fetchall()
            result = []
            for row in rows:
                data = self._session_dict(row) or {}
                preview = data.get("preview")
                data["preview"] = " ".join(str(preview).split())[:140] if preview else ""
                result.append(data)
            return result

    _SESSION_FIELDS = {
        "title",
        "voice_enabled",
        "summary",
        "summary_through_seq",
        "context_version",
        "model_connection_id",
        "shared_tab_id",
        "workspace",
    }

    def update_session(self, session_id: str, **fields: Any) -> dict[str, Any] | None:
        clean = {key: value for key, value in fields.items() if key in self._SESSION_FIELDS}
        if not clean:
            return self.get_session(session_id)
        if "voice_enabled" in clean:
            clean["voice_enabled"] = 1 if clean["voice_enabled"] else 0
        if "title" in clean:
            clean["title"] = " ".join(str(clean["title"] or "").split())[:120] or "New chat"
        if "shared_tab_id" in clean and not clean["shared_tab_id"]:
            clean["shared_tab_id"] = None
        if "workspace" in clean:
            clean["workspace"] = str(clean["workspace"] or "").strip() or None
        clean["updated_at"] = utc_now()
        assignments = ", ".join(f"{key} = ?" for key in clean)
        values = list(clean.values()) + [session_id]
        with self._lock:
            conn = self._conn()
            conn.execute(f"UPDATE chat_sessions SET {assignments} WHERE id = ?", values)
            return self.get_session(session_id)

    def delete_session(self, session_id: str) -> bool:
        """Delete a session and its events/FTS rows in one transaction.

        The FTS delete and the session delete (which cascades to ``chat_events``
        and ``chat_runs``) share a ``BEGIN IMMEDIATE`` transaction, so a crash
        between them cannot orphan FTS rows (issue #6). Same pattern as
        ``clear_events``.
        """
        with self._lock:
            conn = self._conn()
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("DELETE FROM chat_events_fts WHERE session_id = ?", (session_id,))
                cursor = conn.execute("DELETE FROM chat_sessions WHERE id = ?", (session_id,))
                deleted = cursor.rowcount > 0
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            return deleted

    def search_messages(self, query: str, *, limit: int = 20) -> list[dict[str, Any]]:
        """Find sessions whose chat messages contain every word of *query*.

        Local FTS5 search over user and assistant message text.
        Returns one row per session with a short snippet around the match,
        ordered by best relevance. Empty or punctuation-only queries return [].
        """
        tokens = re.findall(r"[^\W_]+", str(query or ""), flags=re.UNICODE)[:8]
        if not tokens:
            return []
        match = " AND ".join(f'"{token}"*' for token in tokens)
        limit = max(1, min(int(limit or 20), 50))
        with self._lock:
            rows = self._conn().execute(
                """
                SELECT session_id,
                       snippet(chat_events_fts, 0, '', '', '…', 12) AS snippet,
                       seq
                FROM chat_events_fts
                WHERE chat_events_fts MATCH ?
                ORDER BY bm25(chat_events_fts)
                LIMIT ?
                """,
                (match, limit * 8),
            ).fetchall()
            results: list[dict[str, Any]] = []
            seen: set[str] = set()
            for row in rows:
                session_id = str(row["session_id"])
                if session_id in seen:
                    continue
                seen.add(session_id)
                session = self.get_session(session_id)
                if session is None:
                    continue
                session["snippet"] = " ".join(str(row["snippet"] or "").split())[:200]
                session["match"] = "message"
                session["preview"] = session["snippet"]
                results.append(session)
                if len(results) >= limit:
                    break
            return results

    def clear_events(self, session_id: str) -> int:
        """Delete every event of a session and reset its sequence (Phase 6).

        "Forget this chat" empties the transcript but keeps the session row
        (title, workspace, connection). Returns the number of deleted events.
        """
        with self._lock:
            conn = self._conn()
            conn.execute("BEGIN IMMEDIATE")
            try:
                cursor = conn.execute(
                    "DELETE FROM chat_events WHERE session_id = ?", (session_id,)
                )
                deleted = cursor.rowcount
                conn.execute("DELETE FROM chat_events_fts WHERE session_id = ?", (session_id,))
                conn.execute(
                    "UPDATE chat_sessions SET last_seq = 0, updated_at = ? WHERE id = ?",
                    (utc_now(), session_id),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            return int(deleted)

    # -- events -----------------------------------------------------------
    @staticmethod
    def _event_dict(row: sqlite3.Row) -> dict[str, Any]:
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            payload = {}
        return {
            "event_id": row["event_id"],
            "session_id": row["session_id"],
            "seq": row["seq"],
            "run_id": row["run_id"],
            "type": row["type"],
            "created_at": row["created_at"],
            "payload": payload,
        }

    def append_event(
        self,
        session_id: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
        *,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now()
        event_id = new_id()
        body = json.dumps(payload or {}, ensure_ascii=False, default=str)
        indexed_text = ""
        if event_type in ("message.user", "message.assistant", "assistant.completed") and not (
            payload or {}
        ).get("intermediate"):
            indexed_text = str((payload or {}).get("text") or "").strip()
        with self._lock:
            conn = self._conn()
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT last_seq FROM chat_sessions WHERE id = ?", (session_id,)
                ).fetchone()
                if row is None:
                    raise KeyError(session_id)
                seq = int(row["last_seq"]) + 1
                conn.execute(
                    """
                    INSERT INTO chat_events
                        (event_id, session_id, seq, run_id, type, payload, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (event_id, session_id, seq, run_id, event_type, body, now),
                )
                if indexed_text:
                    conn.execute(
                        "INSERT INTO chat_events_fts (text, session_id, event_id, seq) "
                        "VALUES (?, ?, ?, ?)",
                        (indexed_text, session_id, event_id, seq),
                    )
                conn.execute(
                    "UPDATE chat_sessions SET last_seq = ?, updated_at = ? WHERE id = ?",
                    (seq, now, session_id),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return {
            "event_id": event_id,
            "session_id": session_id,
            "seq": seq,
            "run_id": run_id,
            "type": event_type,
            "created_at": now,
            "payload": payload or {},
        }

    def get_events(self, session_id: str, after_seq: int = 0) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn().execute(
                """
                SELECT * FROM chat_events
                WHERE session_id = ? AND seq > ?
                ORDER BY seq ASC
                """,
                (session_id, int(after_seq or 0)),
            ).fetchall()
            return [self._event_dict(row) for row in rows]

    # -- runs -------------------------------------------------------------
    def create_run(
        self,
        session_id: str,
        *,
        model_connection_id: str | None = None,
        model_name: str | None = None,
    ) -> dict[str, Any]:
        run_id = new_id()
        now = utc_now()
        with self._lock:
            self._conn().execute(
                """
                INSERT INTO chat_runs
                    (id, session_id, status, model_connection_id, model_name, created_at, updated_at)
                VALUES (?, ?, 'queued', ?, ?, ?, ?)
                """,
                (run_id, session_id, model_connection_id, model_name, now, now),
            )
        return self.get_run(run_id) or {}

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn().execute(
                "SELECT * FROM chat_runs WHERE id = ?", (run_id,)
            ).fetchone()
            return dict(row) if row else None

    _RUN_FIELDS = {
        "status",
        "stop_reason",
        "model_connection_id",
        "model_name",
        "input_tokens",
        "output_tokens",
        "finished_at",
    }

    def update_run(self, run_id: str, **fields: Any) -> None:
        clean = {key: value for key, value in fields.items() if key in self._RUN_FIELDS}
        if not clean:
            return
        clean["updated_at"] = utc_now()
        assignments = ", ".join(f"{key} = ?" for key in clean)
        values = list(clean.values()) + [run_id]
        with self._lock:
            self._conn().execute(f"UPDATE chat_runs SET {assignments} WHERE id = ?", values)

    # -- tool settings ----------------------------------------------------
    def get_tool_settings(self, scope: str, tool_name: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._conn()
            if tool_name is None:
                rows = conn.execute(
                    "SELECT * FROM tool_settings WHERE scope = ? ORDER BY tool_name",
                    (scope,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM tool_settings WHERE scope = ? AND tool_name = ?",
                    (scope, tool_name),
                ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            if item.get("enabled") is not None:
                item["enabled"] = bool(item["enabled"])
            result.append(item)
        return result

    _TOOL_FIELDS = {
        "enabled",
        "description",
        "keywords",
        "timeout_seconds",
        "max_result_chars",
        "approval_policy",
    }

    def upsert_tool_setting(self, scope: str, tool_name: str, patch: dict[str, Any]) -> dict[str, Any]:
        clean = {key: value for key, value in patch.items() if key in self._TOOL_FIELDS}
        if "enabled" in clean and clean["enabled"] is not None:
            clean["enabled"] = 1 if clean["enabled"] else 0
        now = utc_now()
        with self._lock:
            conn = self._conn()
            existing = conn.execute(
                "SELECT * FROM tool_settings WHERE scope = ? AND tool_name = ?",
                (scope, tool_name),
            ).fetchone()
            if existing is None:
                payload = {
                    "enabled": None,
                    "description": None,
                    "keywords": None,
                    "timeout_seconds": None,
                    "max_result_chars": None,
                    "approval_policy": None,
                }
                payload.update(clean)
                conn.execute(
                    """
                    INSERT INTO tool_settings
                        (scope, tool_name, enabled, description, keywords,
                         timeout_seconds, max_result_chars, approval_policy, revision, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                    """,
                    (
                        scope,
                        tool_name,
                        payload["enabled"],
                        payload["description"],
                        payload["keywords"],
                        payload["timeout_seconds"],
                        payload["max_result_chars"],
                        payload["approval_policy"],
                        now,
                    ),
                )
            else:
                payload = {key: existing[key] for key in existing.keys()}
                payload.update(clean)
                conn.execute(
                    """
                    UPDATE tool_settings SET
                        enabled = ?, description = ?, keywords = ?,
                        timeout_seconds = ?, max_result_chars = ?, approval_policy = ?,
                        revision = revision + 1, updated_at = ?
                    WHERE scope = ? AND tool_name = ?
                    """,
                    (
                        payload["enabled"],
                        payload["description"],
                        payload["keywords"],
                        payload["timeout_seconds"],
                        payload["max_result_chars"],
                        payload["approval_policy"],
                        now,
                        scope,
                        tool_name,
                    ),
                )
        items = self.get_tool_settings(scope, tool_name)
        return items[0] if items else {}

    def delete_tool_setting(self, scope: str, tool_name: str) -> bool:
        with self._lock:
            cursor = self._conn().execute(
                "DELETE FROM tool_settings WHERE scope = ? AND tool_name = ?",
                (scope, tool_name),
            )
            return cursor.rowcount > 0

    # -- model connections ------------------------------------------------
    _MODEL_FIELDS = {
        "label",
        "base_url",
        "model_name",
        "enabled",
        "allow_subagent",
        "require_approval",
        "context_tokens",
        "max_output_tokens",
        "api_key_ref",
        "role",
        "builtin",
    }

    @staticmethod
    def _model_dict(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        for key in ("enabled", "allow_subagent", "require_approval", "builtin"):
            data[key] = bool(data.get(key))
        data["role"] = str(data.get("role") or "general")
        return data

    def list_model_connections(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn().execute(
                "SELECT * FROM model_connections ORDER BY builtin DESC, created_at ASC"
            ).fetchall()
            return [self._model_dict(row) for row in rows]

    def get_model_connection(self, connection_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn().execute(
                "SELECT * FROM model_connections WHERE id = ?", (connection_id,)
            ).fetchone()
            return self._model_dict(row) if row else None

    def insert_model_connection(self, data: dict[str, Any]) -> dict[str, Any]:
        connection_id = str(data.get("id") or new_id())
        now = utc_now()
        values = {
            "id": connection_id,
            "label": str(data.get("label") or "Model"),
            "base_url": str(data.get("base_url") or ""),
            "model_name": str(data.get("model_name") or ""),
            "enabled": 1 if data.get("enabled", True) else 0,
            "allow_subagent": 1 if data.get("allow_subagent") else 0,
            "require_approval": 1 if data.get("require_approval", True) else 0,
            "context_tokens": data.get("context_tokens"),
            "max_output_tokens": data.get("max_output_tokens"),
            "api_key_ref": data.get("api_key_ref"),
            "role": str(data.get("role") or "general"),
            "builtin": 1 if data.get("builtin") else 0,
            "created_at": now,
            "updated_at": now,
        }
        columns = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        with self._lock:
            self._conn().execute(
                f"INSERT INTO model_connections ({columns}) VALUES ({marks})",
                list(values.values()),
            )
        return self.get_model_connection(connection_id) or {}

    def update_model_connection(self, connection_id: str, **fields: Any) -> dict[str, Any] | None:
        clean = {key: value for key, value in fields.items() if key in self._MODEL_FIELDS}
        if not clean:
            return self.get_model_connection(connection_id)
        for key in ("enabled", "allow_subagent", "require_approval", "builtin"):
            if key in clean:
                clean[key] = 1 if clean[key] else 0
        clean["updated_at"] = utc_now()
        assignments = ", ".join(f"{key} = ?" for key in clean)
        values = list(clean.values()) + [connection_id]
        with self._lock:
            self._conn().execute(
                f"UPDATE model_connections SET {assignments} WHERE id = ?", values
            )
        return self.get_model_connection(connection_id)

    def delete_model_connection(self, connection_id: str) -> bool:
        with self._lock:
            cursor = self._conn().execute(
                "DELETE FROM model_connections WHERE id = ?", (connection_id,)
            )
            return cursor.rowcount > 0

    # -- app settings -----------------------------------------------------
    def get_setting(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self._conn().execute(
                "SELECT value FROM app_settings WHERE key = ?", (key,)
            ).fetchone()
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self._lock:
            self._conn().execute(
                """
                INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, str(value), utc_now()),
            )

    # -- approvals --------------------------------------------------------
    def create_approval(
        self,
        *,
        session_id: str,
        run_id: str | None,
        call_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        prompt: str,
    ) -> dict[str, Any]:
        approval_id = new_id()
        now = utc_now()
        with self._lock:
            self._conn().execute(
                """
                INSERT INTO approvals
                    (id, session_id, run_id, call_id, tool_name, arguments, prompt, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    approval_id,
                    session_id,
                    run_id,
                    call_id,
                    tool_name,
                    json.dumps(arguments or {}, ensure_ascii=False, default=str),
                    prompt,
                    now,
                ),
            )
        return self.get_approval(approval_id) or {}

    def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn().execute(
                "SELECT * FROM approvals WHERE id = ?", (approval_id,)
            ).fetchone()
        if row is None:
            return None
        data = dict(row)
        try:
            data["arguments"] = json.loads(data.get("arguments") or "{}")
        except (TypeError, ValueError):
            data["arguments"] = {}
        return data

    def update_approval(self, approval_id: str, status: str) -> None:
        with self._lock:
            self._conn().execute(
                "UPDATE approvals SET status = ?, resolved_at = ? WHERE id = ?",
                (status, utc_now(), approval_id),
            )

    def expire_pending_approvals(self) -> int:
        with self._lock:
            cursor = self._conn().execute(
                "UPDATE approvals SET status = 'expired', resolved_at = ? WHERE status = 'pending'",
                (utc_now(),),
            )
            return cursor.rowcount

    def expire_run_approvals(self, run_id: str, status: str = "expired") -> None:
        with self._lock:
            self._conn().execute(
                "UPDATE approvals SET status = ?, resolved_at = ? "
                "WHERE run_id = ? AND status = 'pending'",
                (status, utc_now(), run_id),
            )
