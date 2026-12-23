#!/usr/bin/env python3
"""
Idempotent database migration for Hippo.
Adds tables required for Phase 5+ (tools, jobs, background jobs, RAG, preferences).
Safe to run multiple times.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from hippo_env import get_env

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = Path(get_env("DATA_DIR", ROOT / "data"))
DB_PATH = DATA_DIR / "hippo.db"


def migrate() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB_PATH, timeout=10.0) as db:
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA journal_mode = WAL")

        # 1. transcript_log — full conversation history (outside LLM context window)
        db.execute("""
            CREATE TABLE IF NOT EXISTS transcript_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                turn_id TEXT NOT NULL,
                role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
                text TEXT NOT NULL,
                heard_text TEXT,                    -- For assistant: only what user heard (truncated on barge-in)
                stt_latency_ms INTEGER,
                llm_ttft_ms INTEGER,
                tts_ttfb_ms INTEGER,
                voice_to_voice_ms INTEGER,
                barge_in BOOLEAN DEFAULT FALSE,
                barge_in_type TEXT,                 -- 'stop' | 'pause' | 'false_stop'
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS idx_transcript_turn ON transcript_log(turn_id)")

        # 2. preferences — pinned facts block (survives summarization)
        db.execute("""
            CREATE TABLE IF NOT EXISTS preferences (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,                -- JSON for complex values
                encrypted BOOLEAN DEFAULT FALSE,    -- For PII fields
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # 3. applications — job application tracker
        db.execute("""
            CREATE TABLE IF NOT EXISTS applications (
                id TEXT PRIMARY KEY,                -- UUID
                source TEXT NOT NULL,               -- 'naukri' | 'indeed' | 'linkedin' | 'rss' | 'manual'
                url TEXT NOT NULL,
                title TEXT NOT NULL,
                company TEXT NOT NULL,
                location TEXT NOT NULL,
                match_score REAL,                   -- 0.0-1.0
                status TEXT NOT NULL DEFAULT 'found' CHECK (status IN ('found','shortlisted','applied','rejected')),
                notes TEXT,
                draft_message TEXT,                 -- Generated cover letter/email draft
                date_added TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_contacted TIMESTAMP
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS idx_app_status ON applications(status)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_app_company ON applications(company)")

        # 4. background_jobs — job queue persistence
        db.execute("""
            CREATE TABLE IF NOT EXISTS background_jobs (
                id TEXT PRIMARY KEY,                -- UUID
                type TEXT NOT NULL,                 -- 'web_search' | 'job_matching' | 'file_indexing'
                status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','running','completed','failed','cancelled','stale')),
                owner_turn_id TEXT,                 -- Links to transcript_log.turn_id
                input_params TEXT NOT NULL,         -- JSON
                result_summary TEXT,                -- Short for voice notification
                result_data TEXT,                   -- Full JSON (may be large)
                error_message TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                completed_at TIMESTAMP
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS idx_bg_status ON background_jobs(status)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_bg_owner ON background_jobs(owner_turn_id)")

        # 5. fts5_knowledge — local RAG (SQLite FTS5)
        db.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS fts5_knowledge USING fts5(
                source_id,      -- e.g. 'notes/project_alpha.md'
                chunk_id,       -- integer
                content,        -- ~400 token chunk
                source_path,    -- full path
                tokenize='porter unicode61'
            )
        """)

        # Auxiliary table for knowledge source metadata
        db.execute("""
            CREATE TABLE IF NOT EXISTS knowledge_sources (
                source_id TEXT PRIMARY KEY,
                source_path TEXT NOT NULL,
                file_hash TEXT NOT NULL,            -- For change detection
                last_indexed TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # 6. voice_events already exists from telemetry — ensure it has the right schema
        # (Created by hippo_telemetry.py on first run)

        # 7. chat_events_fts — local FTS5 index over chat message text (Phase 6).
        # Same schema as orchestrator/session_store.py; the NOT IN backfill makes
        # this safe to run again on a database that already has the index.
        db.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS chat_events_fts USING fts5(
                text,
                session_id UNINDEXED,
                event_id UNINDEXED,
                seq UNINDEXED,
                tokenize='porter unicode61'
            )
        """)
        has_chat_events = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chat_events'"
        ).fetchone()
        if has_chat_events:
            db.execute("""
                INSERT INTO chat_events_fts (text, session_id, event_id, seq)
                SELECT json_extract(payload, '$.text'), session_id, event_id, seq
                FROM chat_events
                WHERE type IN ('message.user', 'message.assistant', 'assistant.completed')
                  AND COALESCE(json_extract(payload, '$.intermediate'), 0) = 0
                  AND json_extract(payload, '$.text') IS NOT NULL
                  AND event_id NOT IN (SELECT event_id FROM chat_events_fts)
            """)

        print("Migration complete. Tables:")
        cursor = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        for row in cursor.fetchall():
            print(f"  - {row[0]}")


if __name__ == "__main__":
    migrate()