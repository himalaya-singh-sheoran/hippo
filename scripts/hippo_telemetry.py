"""Fail-open local transcript and timing recorder for Hippo's STT/TTS adapters.

Events are queued in memory and written by one background thread. The voice
request path never waits for SQLite or a file write; only the STT/TTS servers
consume this module.
"""

from __future__ import annotations

import atexit
import json
import logging
import queue
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from hippo_env import get_env
from orchestrator.power_state import cached_power_state, power_label

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = Path(get_env("DATA_DIR", ROOT / "data"))
LOG_DIR = Path(get_env("LOG_DIR", ROOT / "logs"))
DB_PATH = DATA_DIR / "hippo.db"
METRICS_PATH = LOG_DIR / "hippo_metrics.jsonl"
logger = logging.getLogger(__name__)
_worker_lock = threading.Lock()
_worker_thread: threading.Thread | None = None
_worker_ready = threading.Event()
_queue: "queue.Queue[dict[str, Any] | None]" = queue.Queue(maxsize=10000)
_BATCH_SIZE = 50


def _writer_loop() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    db: sqlite3.Connection | None = None
    try:
        db = sqlite3.connect(DB_PATH, timeout=5.0)
        db.execute(
            """CREATE TABLE IF NOT EXISTS voice_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                stage TEXT NOT NULL,
                transcript TEXT NOT NULL,
                latency_ms REAL NOT NULL,
                audio_duration_ms REAL,
                audio_bytes INTEGER,
                details_json TEXT NOT NULL
            )"""
        )
        db.commit()
    except Exception:
        logger.exception("Could not open the Hippo telemetry database")
        db = None
    _worker_ready.set()

    def write_batch(batch: list[dict[str, Any]]) -> sqlite3.Connection | None:
        nonlocal db
        try:
            with METRICS_PATH.open("a", encoding="utf-8") as metrics_file:
                for item in batch:
                    metrics_file.write(item["metric_line"] + "\n")
        except Exception:
            logger.exception("Could not write Hippo telemetry metrics")
        try:
            if db is None:
                db = sqlite3.connect(DB_PATH, timeout=5.0)
                db.execute(
                    """CREATE TABLE IF NOT EXISTS voice_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        timestamp TEXT NOT NULL,
                        stage TEXT NOT NULL,
                        transcript TEXT NOT NULL,
                        latency_ms REAL NOT NULL,
                        audio_duration_ms REAL,
                        audio_bytes INTEGER,
                        details_json TEXT NOT NULL
                    )"""
                )
            db.executemany(
                "INSERT INTO voice_events "
                "(timestamp,stage,transcript,latency_ms,audio_duration_ms,audio_bytes,details_json) "
                "VALUES (?,?,?,?,?,?,?)",
                [item["row"] for item in batch],
            )
            db.commit()
        except Exception:
            logger.exception("Could not persist local Hippo telemetry")
            if db is not None:
                try:
                    db.close()
                except Exception:
                    pass
                db = None
        return db

    while True:
        item = _queue.get()
        if item is None:
            break
        batch = [item]
        stopping = False
        while len(batch) < _BATCH_SIZE:
            try:
                extra = _queue.get_nowait()
            except queue.Empty:
                break
            if extra is None:
                stopping = True
                break
            batch.append(extra)
        if batch:
            db = write_batch(batch)
        if stopping:
            break
    if db is not None:
        try:
            db.close()
        except Exception:
            pass


def _ensure_worker() -> None:
    global _worker_thread
    if _worker_thread is not None and _worker_thread.is_alive():
        return
    with _worker_lock:
        if _worker_thread is None or not _worker_thread.is_alive():
            _worker_ready.clear()
            _worker_thread = threading.Thread(
                target=_writer_loop, name="hippo-telemetry", daemon=True
            )
            _worker_thread.start()
    _worker_ready.wait(timeout=1.0)


def _shutdown() -> None:
    if _worker_thread is None or not _worker_thread.is_alive():
        return
    try:
        _queue.put_nowait(None)
    except queue.Full:
        return
    _worker_thread.join(timeout=2.0)


atexit.register(_shutdown)


def record_event(
    stage: str,
    text: str,
    latency_ms: float,
    *,
    audio_duration_ms: float | None = None,
    audio_bytes: int | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    """Queue one event: exact text for SQLite, timing fields for JSONL."""
    timestamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    details_json = json.dumps(details or {}, ensure_ascii=False, separators=(",", ":"))
    rounded_latency = round(max(0.0, latency_ms), 2)
    metric = {
        "timestamp": timestamp,
        "stage": stage,
        "latency_ms": rounded_latency,
        "text_chars": len(text),
    }
    if audio_duration_ms is not None:
        metric["audio_duration_ms"] = round(max(0.0, audio_duration_ms), 2)
    if audio_bytes is not None:
        metric["audio_bytes"] = audio_bytes
    if details:
        metric["details"] = details
    try:
        state = cached_power_state()
        if state.get("source") in {"ac", "battery"}:
            metric["power_state"] = power_label(state)
    except Exception:  # noqa: BLE001 - a power query must never break telemetry
        pass

    try:
        _ensure_worker()
        _queue.put_nowait(
            {
                "row": (
                    timestamp,
                    stage,
                    text,
                    rounded_latency,
                    audio_duration_ms,
                    audio_bytes,
                    details_json,
                ),
                "metric_line": json.dumps(metric, ensure_ascii=False, separators=(",", ":")),
            }
        )
    except Exception:
        # Telemetry must never break an otherwise valid voice request.
        logger.exception("Could not queue local Hippo telemetry")
