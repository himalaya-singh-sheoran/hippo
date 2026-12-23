"""Background job registry and single-worker runner.

Long jobs (web search, job matching, file indexing) must not block the voice
turn. This module keeps the queue in ``data/hippo.db`` (table
``background_jobs``) and runs jobs in one asyncio worker.

Rules from ``docs/specs/BACKGROUND_JOBS.md``:

- a job moves queued -> running -> completed | failed | cancelled;
- the queue survives a restart, and a job left in ``running`` goes back to
  ``queued`` on the next start;
- one job runs at a time unless ``max_concurrent`` is higher;
- each job has an overall timeout, then it fails with a short error;
- a finished job queues one spoken line for the next turn boundary, and that
  line is never repeated;
- job text never goes to the JSONL metrics.

Every job handler returns :class:`JobResult` and gets the job input as a dict.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from orchestrator import ext_store

ROOT = Path(__file__).resolve().parents[1]


def _default_db_path() -> Path:
    """HIPO_JOBS_DB wins, else data/hippo.db."""
    return ext_store.resolve(("JOBS_DB",))

STEP_TIMEOUT_SECONDS = 15.0
MAX_RESULT_CHARS = 64_000
STATUSES = ("queued", "running", "completed", "failed", "cancelled", "stale")
FINISHED = ("completed", "failed", "cancelled", "stale")
NOTIFICATION_TEMPLATE = (
    "Your {job_type} finished — {summary}. Say 'check my tasks' for details."
)
FAILURE_TEMPLATE = "Your {job_type} had a problem: {summary}"

logger = logging.getLogger(__name__)

JobHandler = Callable[[dict[str, Any]], Awaitable["JobResult"]]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _one_line(value: Any, limit: int = 200) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _iso(moment: str | None) -> datetime | None:
    if not moment:
        return None
    try:
        return datetime.fromisoformat(moment.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


@dataclass
class JobResult:
    """What a handler returns. A failure speaks ``error``, not a stack trace."""

    ok: bool
    summary: str = ""
    data: Any = None
    error: str | None = None


@dataclass
class BackgroundJob:
    id: str
    type: str
    status: str
    owner_turn_id: str | None
    input_params: dict[str, Any]
    result_summary: str | None = None
    result_data: Any = None
    error_message: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    completed_at: str | None = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "BackgroundJob":
        def load(raw: str | None) -> Any:
            if raw is None:
                return None
            try:
                return json.loads(raw)
            except (TypeError, ValueError):
                return raw

        return cls(
            id=row["id"],
            type=row["type"],
            status=row["status"],
            owner_turn_id=row["owner_turn_id"],
            input_params=load(row["input_params"]) or {},
            result_summary=row["result_summary"],
            result_data=load(row["result_data"]),
            error_message=row["error_message"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            completed_at=row["completed_at"],
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": self.type,
            "status": self.status,
            "owner_turn_id": self.owner_turn_id,
            "input_params": self.input_params,
            "result_summary": self.result_summary,
            "result_data": self.result_data,
            "error_message": self.error_message,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "completed_at": self.completed_at,
        }


class JobStore:
    """SQLite side of the queue. Used from worker threads, so it holds no state."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = Path(db_path) if db_path else _default_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.ensure_table()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path, timeout=10.0)
        connection.row_factory = sqlite3.Row
        return connection

    def ensure_table(self) -> None:
        with self._connect() as db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS background_jobs (
                    id TEXT PRIMARY KEY,
                    type TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    owner_turn_id TEXT,
                    input_params TEXT NOT NULL,
                    result_summary TEXT,
                    result_data TEXT,
                    error_message TEXT,
                    created_at TEXT,
                    updated_at TEXT,
                    completed_at TEXT
                )"""
            )
            # A cancel asked for from another process (the voice tools run in an
            # MCP child) is stored here, and the worker honours it within a poll.
            columns = {
                str(row["name"]) for row in db.execute("PRAGMA table_info(background_jobs)")
            }
            if "cancel_requested" not in columns:
                db.execute(
                    "ALTER TABLE background_jobs ADD COLUMN cancel_requested "
                    "INTEGER NOT NULL DEFAULT 0"
                )
            db.execute("CREATE INDEX IF NOT EXISTS idx_bg_status ON background_jobs(status)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_bg_owner ON background_jobs(owner_turn_id)")

    def insert(self, job: BackgroundJob) -> None:
        with self._connect() as db:
            db.execute(
                "INSERT INTO background_jobs (id,type,status,owner_turn_id,input_params,"
                "created_at,updated_at) VALUES (?,?,?,?,?,?,?)",
                (
                    job.id,
                    job.type,
                    job.status,
                    job.owner_turn_id,
                    json.dumps(job.input_params, ensure_ascii=False),
                    job.created_at,
                    job.updated_at,
                ),
            )

    def claim_next(self) -> BackgroundJob | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT id FROM background_jobs WHERE status='queued' "
                "ORDER BY created_at, rowid LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            changed = db.execute(
                "UPDATE background_jobs SET status='running', updated_at=? "
                "WHERE id=? AND status='queued'",
                (_utc_now(), row["id"]),
            ).rowcount
            if changed != 1:
                return None
        return self.get(row["id"])

    def get(self, job_id: str) -> BackgroundJob | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM background_jobs WHERE id=?", (job_id,)).fetchone()
        return BackgroundJob.from_row(row) if row else None

    def list(self, *, status: str | None = None, include_stale: bool = False,
             limit: int = 20) -> list[BackgroundJob]:
        query = "SELECT * FROM background_jobs"
        filters: list[str] = []
        params: list[Any] = []
        if status is not None:
            filters.append("status=?")
            params.append(status)
        elif not include_stale:
            filters.append("status<>'stale'")
        if filters:
            query += " WHERE " + " AND ".join(filters)
        query += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._connect() as db:
            return [BackgroundJob.from_row(row) for row in db.execute(query, params)]

    def finished_since(
        self, since: str | None, *, limit: int = 20
    ) -> list[BackgroundJob]:
        """Finished jobs that ended after *since* (an ISO time), oldest first.

        The voice loop reads this with a cursor, so a job that ends in another
        process still gets one spoken line. A cancelled queued job has no
        ``completed_at``, so its last update time stands in for it.
        """
        moment = "COALESCE(completed_at, updated_at)"
        query = (
            "SELECT * FROM background_jobs "
            f"WHERE status IN ('completed','failed','cancelled') AND {moment} > ? "
            f"ORDER BY {moment}, rowid LIMIT ?"
        )
        params: list[Any] = [since or "", max(1, int(limit))]
        with self._connect() as db:
            return [BackgroundJob.from_row(row) for row in db.execute(query, params)]

    def finish(self, job_id: str, *, status: str, result: JobResult) -> None:
        data = None
        if result.data is not None:
            data = json.dumps(result.data, ensure_ascii=False, default=str)
            if len(data) > MAX_RESULT_CHARS:
                data = json.dumps(
                    {"truncated": True, "preview": data[:MAX_RESULT_CHARS]}, ensure_ascii=False
                )
        now = _utc_now()
        with self._connect() as db:
            db.execute(
                "UPDATE background_jobs SET status=?, result_summary=?, result_data=?, "
                "error_message=?, updated_at=?, completed_at=? WHERE id=?",
                (status, result.summary or None, data, result.error, now, now, job_id),
            )

    def set_status(self, job_id: str, status: str) -> None:
        with self._connect() as db:
            db.execute(
                "UPDATE background_jobs SET status=?, updated_at=? WHERE id=?",
                (status, _utc_now(), job_id),
            )

    def request_cancel(self, job_id: str) -> str | None:
        """Ask for a cancel from any process. Returns the status it saw.

        A queued job is cancelled at once, because nothing holds it yet. A
        running job gets the flag that its worker checks on each poll. A job
        that already finished is left alone.
        """
        with self._connect() as db:
            row = db.execute(
                "SELECT status FROM background_jobs WHERE id=?", (job_id,)
            ).fetchone()
            if row is None:
                return None
            status = str(row["status"])
            if status in FINISHED:
                return status
            now = _utc_now()
            if status == "queued":
                db.execute(
                    "UPDATE background_jobs SET status='cancelled', updated_at=? WHERE id=?",
                    (now, job_id),
                )
            else:
                db.execute(
                    "UPDATE background_jobs SET cancel_requested=1, updated_at=? WHERE id=?",
                    (now, job_id),
                )
            return status

    def cancel_requested(self, job_id: str) -> bool:
        """True when another process asked for this job to stop."""
        with self._connect() as db:
            row = db.execute(
                "SELECT cancel_requested FROM background_jobs WHERE id=?", (job_id,)
            ).fetchone()
        return bool(row and row["cancel_requested"])

    def requeue_running(self) -> int:
        """A job left in running by an earlier process was cut off; run it again."""
        with self._connect() as db:
            return db.execute(
                "UPDATE background_jobs SET status='queued', updated_at=? WHERE status='running'",
                (_utc_now(),),
            ).rowcount

    def mark_stale(self, older_than_days: float) -> int:
        cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=older_than_days)
        changed = 0
        with self._connect() as db:
            rows = db.execute(
                "SELECT id, completed_at, updated_at FROM background_jobs "
                "WHERE status IN ('completed','failed')"
            ).fetchall()
            for row in rows:
                moment = _iso(row["completed_at"]) or _iso(row["updated_at"])
                if moment is not None and moment < cutoff:
                    db.execute(
                        "UPDATE background_jobs SET status='stale', updated_at=? WHERE id=?",
                        (_utc_now(), row["id"]),
                    )
                    changed += 1
        return changed


class BackgroundJobRunner:
    """One or more asyncio workers over the SQLite queue."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        max_concurrent: int = 1,
        default_timeout_seconds: float = 300.0,
        stale_after_days: float = 7.0,
        notify_on_completion: bool = True,
        poll_seconds: float = 0.5,
    ) -> None:
        self.store = JobStore(db_path)
        self.max_concurrent = max(1, int(max_concurrent))
        self.default_timeout_seconds = max(1.0, float(default_timeout_seconds))
        self.stale_after_days = max(0.0, float(stale_after_days))
        self.notify_on_completion = notify_on_completion
        self.poll_seconds = max(0.05, float(poll_seconds))
        self._handlers: dict[str, JobHandler] = {}
        self._workers: list[asyncio.Task[None]] = []
        self._running: dict[str, asyncio.Task[JobResult]] = {}
        self._notifications: deque[str] = deque()
        self._stopping = False

    # -- handlers ---------------------------------------------------------
    def register(self, job_type: str, handler: JobHandler) -> None:
        if not job_type:
            raise ValueError("A job type must not be empty.")
        self._handlers[job_type] = handler

    def job_types(self) -> list[str]:
        return sorted(self._handlers)

    # -- queue ------------------------------------------------------------
    def enqueue(
        self,
        job_type: str,
        input_params: dict[str, Any] | None = None,
        *,
        owner_turn_id: str | None = None,
    ) -> BackgroundJob:
        if job_type not in self._handlers:
            raise ValueError(f"Unknown job type: {job_type!r}")
        params = dict(input_params or {})
        try:
            json.dumps(params, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            raise ValueError("Job input must be JSON serializable.") from exc
        now = _utc_now()
        job = BackgroundJob(
            id=str(uuid.uuid4()),
            type=job_type,
            status="queued",
            owner_turn_id=owner_turn_id,
            input_params=params,
            created_at=now,
            updated_at=now,
        )
        self.store.insert(job)
        logger.info("Queued %s job %s", job_type, job.id)
        return job

    def get_job(self, job_id: str) -> BackgroundJob | None:
        return self.store.get(job_id)

    def list_jobs(self, *, status: str | None = None, include_stale: bool = False,
                  limit: int = 20) -> list[BackgroundJob]:
        return self.store.list(status=status, include_stale=include_stale, limit=limit)

    def cancel(self, job_id: str) -> bool:
        job = self.store.get(job_id)
        if job is None or job.status in FINISHED:
            return False
        task = self._running.get(job_id)
        if task is not None and not task.done():
            task.cancel()
            return True
        if job.status == "queued":
            self.store.set_status(job_id, "cancelled")
            return True
        return False

    def notifications_pending(self) -> int:
        return len(self._notifications)

    def pop_notification(self) -> str | None:
        """Take the next spoken line for a turn boundary. Each line is said once."""
        return self._notifications.popleft() if self._notifications else None

    # -- execution --------------------------------------------------------
    async def run_job(self, job: BackgroundJob) -> JobResult:
        handler = self._handlers.get(job.type)
        if handler is None:
            return await self._finish(
                job, JobResult(ok=False, summary="no handler", error=f"No handler for {job.type!r}.")
            )
        try:
            result = await asyncio.wait_for(
                handler(dict(job.input_params)), timeout=self.default_timeout_seconds
            )
        except asyncio.TimeoutError:
            result = JobResult(
                ok=False,
                summary="it took too long",
                error=f"Job timed out after {self.default_timeout_seconds:g} seconds.",
            )
        except asyncio.CancelledError:
            self.store.set_status(job.id, "cancelled")
            logger.info("Cancelled %s job %s", job.type, job.id)
            raise
        except Exception as exc:  # a handler must never kill the runner
            logger.exception("Job %s (%s) failed", job.id, job.type)
            result = JobResult(ok=False, summary="something went wrong", error=_one_line(exc))
        return await self._finish(job, result)

    async def _finish(self, job: BackgroundJob, result: JobResult) -> JobResult:
        status = "completed" if result.ok else "failed"
        if not result.summary:
            result.summary = "done" if result.ok else (result.error or "something went wrong")
        result.summary = _one_line(result.summary)
        if result.error:
            result.error = _one_line(result.error)
        self.store.finish(job.id, status=status, result=result)
        await self.notify_completion(job, result)
        logger.info("Job %s (%s) %s: %s", job.id, job.type, status, result.summary)
        return result

    async def notify_completion(self, job: BackgroundJob, result: JobResult) -> None:
        if not self.notify_on_completion:
            return
        label = job.type.replace("_", " ")
        text = (
            NOTIFICATION_TEMPLATE.format(job_type=label, summary=result.summary)
            if result.ok
            else FAILURE_TEMPLATE.format(job_type=label, summary=result.summary)
        )
        self._notifications.append(text)

    async def _worker(self) -> None:
        while not self._stopping:
            try:
                job = await asyncio.to_thread(self.store.claim_next)
            except Exception:
                logger.exception("Could not read the background job queue")
                await asyncio.sleep(max(1.0, self.poll_seconds))
                continue
            if job is None:
                await asyncio.sleep(self.poll_seconds)
                continue
            task = asyncio.create_task(self.run_job(job))
            self._running[job.id] = task
            try:
                await self._supervise(job.id, task)
            except asyncio.CancelledError:
                if self._stopping:
                    raise
            except Exception:
                logger.exception("Background worker could not finish job %s", job.id)
            finally:
                self._running.pop(job.id, None)

    async def _supervise(self, job_id: str, task: asyncio.Task[JobResult]) -> None:
        """Wait for one job and honour a cancel asked for by another process."""
        while not task.done():
            await asyncio.wait({task}, timeout=self.poll_seconds)
            if task.done():
                break
            try:
                asked = await asyncio.to_thread(self.store.cancel_requested, job_id)
            except Exception:
                logger.exception("Could not read the cancel flag for job %s", job_id)
                asked = False
            if asked:
                logger.info("Job %s was cancelled from another process", job_id)
                task.cancel()
                break
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def start(self) -> None:
        if self._workers:
            return
        self._stopping = False
        requeued = await asyncio.to_thread(self.store.requeue_running)
        if requeued:
            logger.info("Queued %d job(s) again after a restart", requeued)
        if self.stale_after_days:
            await asyncio.to_thread(self.store.mark_stale, self.stale_after_days)
        self._workers = [asyncio.create_task(self._worker()) for _ in range(self.max_concurrent)]

    async def stop(self) -> None:
        self._stopping = True
        for task in self._running.values():
            task.cancel()
        for worker in self._workers:
            worker.cancel()
        for worker in self._workers:
            try:
                await worker
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Background worker stopped with an error")
        if self._running:
            await asyncio.gather(*self._running.values(), return_exceptions=True)
        self._running.clear()
        self._workers.clear()

    async def mark_stale(self) -> int:
        return await asyncio.to_thread(self.store.mark_stale, self.stale_after_days)
