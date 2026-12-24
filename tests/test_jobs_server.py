#!/usr/bin/env python3
"""Checks for the background job MCP server and a cancel from another process."""

from __future__ import annotations

import asyncio
import gc
import json
import os
import shutil
import sys
import tempfile
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TEMP_DIR = Path(tempfile.mkdtemp(prefix="hippo-jobs-"))
DB_FILE = TEMP_DIR / "hippo.db"
os.environ["HIPO_JOBS_DB"] = str(DB_FILE)

from mcp_servers import jobs_server as server  # noqa: E402
from orchestrator.background_jobs import (  # noqa: E402
    BackgroundJob,
    BackgroundJobRunner,
    JobResult,
    JobStore,
)

STORE = JobStore(DB_FILE)


def add_job(
    job_type: str = "web_search",
    *,
    status: str = "queued",
    summary: str | None = None,
    error: str | None = None,
    completed_at: str | None = None,
) -> str:
    job = BackgroundJob(
        id=f"job-{uuid.uuid4().hex[:12]}",
        type=job_type,
        status=status,
        owner_turn_id=None,
        input_params={"query": "hyderabad data science"},
        created_at="2026-12-14T09:00:00+00:00",
        updated_at="2026-12-14T09:05:00+00:00",
    )
    STORE.insert(job)
    if status != "queued":
        STORE.finish(
            job.id,
            status=status,
            result=JobResult(ok=status == "completed", summary=summary or "", error=error),
        )
    if completed_at:
        import sqlite3

        with sqlite3.connect(DB_FILE) as db:
            db.execute(
                "UPDATE background_jobs SET completed_at=?, status=? WHERE id=?",
                (completed_at, status, job.id),
            )
    return job.id


def test_tools() -> None:
    names = [tool["name"] for tool in server.TOOLS]
    assert names == [
        "background_jobs_list",
        "background_jobs_status",
        "background_jobs_cancel",
        "background_jobs_updates",
    ], names
    for tool in server.TOOLS:
        assert tool["inputSchema"]["type"] == "object"
        assert "background job" in tool["description"].lower()
    assert set(server.HANDLERS) == set(names)


def test_empty_list() -> None:
    result = server.call_tool("background_jobs_list", {})
    assert result["ok"], result
    assert result["result"] == "You have no background jobs."


def test_list_shows_status_and_summary() -> None:
    add_job("web_search", status="queued")
    add_job("job_matching", status="completed", summary="6 matches found")
    add_job("file_indexing", status="failed", error="Permission denied")

    result = server.call_tool("background_jobs_list", {})
    assert result["ok"], result
    text = result["result"]
    assert "web search (queued)" in text, text
    assert "job matching (completed — 6 matches found)" in text, text
    assert "file indexing (failed — Permission denied)" in text, text
    assert "You have 3 jobs" in text, text


def test_list_can_filter_by_status() -> None:
    result = server.call_tool("background_jobs_list", {"status": "completed"})
    assert result["ok"], result
    assert "job matching" in result["result"]
    assert "web search" not in result["result"]

    bad = server.call_tool("background_jobs_list", {"status": "sleeping"})
    assert not bad["ok"]
    assert "don't know that job status" in bad["error"]


def test_list_mentions_stale_jobs() -> None:
    add_job("web_search", status="completed", summary="old result", completed_at="2026-12-01T09:00:00+00:00")
    with __import__("sqlite3").connect(DB_FILE) as db:
        row = db.execute(
            "SELECT id FROM background_jobs WHERE result_summary='old result'"
        ).fetchone()
        db.execute("UPDATE background_jobs SET status='stale' WHERE id=?", (row[0],))

    result = server.call_tool("background_jobs_list", {})
    assert result["ok"], result
    assert "stale" in result["result"].lower(), result["result"]


def test_status_detail_and_unknown_id() -> None:
    job_id = add_job("job_matching", status="completed", summary="Found 6 matches")

    result = server.call_tool("background_jobs_status", {"job_id": job_id})
    assert result["ok"], result
    text = result["result"]
    assert "job matching job is completed" in text, text
    assert "Found 6 matches" in text, text
    # STORE.finish records the time of the test run, so read it from the job.
    finished = STORE.get(job_id).completed_at[:16].replace("T", " ")
    assert f"Found 6 matches. It finished at {finished}" in text, text

    missing = server.call_tool("background_jobs_status", {"job_id": "no-such-id"})
    assert not missing["ok"]
    assert "couldn't find that job" in missing["error"]

    empty = server.call_tool("background_jobs_status", {})
    assert not empty["ok"]
    assert "need a job ID" in empty["error"]


def test_cancel_a_queued_job() -> None:
    job_id = add_job("web_search", status="queued")

    result = server.call_tool("background_jobs_cancel", {"job_id": job_id})
    assert result["ok"], result
    assert result["result"] == "Cancelled the web search job."
    assert STORE.get(job_id).status == "cancelled"

    again = server.call_tool("background_jobs_cancel", {"job_id": job_id})
    assert again["ok"]
    assert "already finished" in again["result"]


def test_cancel_refuses_a_finished_or_unknown_job() -> None:
    job_id = add_job("file_indexing", status="completed", summary="indexed 120 files")

    finished = server.call_tool("background_jobs_cancel", {"job_id": job_id})
    assert finished["ok"]
    assert finished["result"] == "That file indexing job already finished."
    assert STORE.get(job_id).status == "completed"

    unknown = server.call_tool("background_jobs_cancel", {"job_id": "missing"})
    assert not unknown["ok"]
    assert "couldn't find that job" in unknown["error"]


def test_cancel_reaches_a_running_job_in_another_process() -> None:
    async def run() -> None:
        started = asyncio.Event()
        never = asyncio.Event()

        async def slow(params: dict) -> JobResult:
            started.set()
            await never.wait()
            return JobResult(ok=True, summary="should not finish")

        # Earlier checks leave a queued job behind; this runner must pick ours.
        for leftover in STORE.list(status="queued"):
            STORE.request_cancel(leftover.id)

        runner = BackgroundJobRunner(DB_FILE, poll_seconds=0.05)
        runner.register("web_search", slow)
        await runner.start()
        try:
            job = runner.enqueue("web_search", {"query": "slow one"})
            await asyncio.wait_for(started.wait(), timeout=5)
            assert STORE.get(job.id).status == "running"

            result = server.call_tool("background_jobs_cancel", {"job_id": job.id})
            assert result["ok"], result
            assert result["result"] == "Cancelling the web search job."

            for _ in range(100):
                await asyncio.sleep(0.05)
                if STORE.get(job.id).status == "cancelled":
                    break
            assert STORE.get(job.id).status == "cancelled"
        finally:
            await runner.stop()

    asyncio.run(run())


def test_a_normal_job_still_completes_and_queues_a_line() -> None:
    async def run() -> None:
        async def quick(params: dict) -> JobResult:
            return JobResult(ok=True, summary="3 matches found", data={"count": 3})

        runner = BackgroundJobRunner(DB_FILE, poll_seconds=0.05)
        runner.register("job_matching", quick)
        await runner.start()
        try:
            job = runner.enqueue("job_matching", {"query": "data science"})
            for _ in range(100):
                await asyncio.sleep(0.05)
                if STORE.get(job.id).status == "completed":
                    break
            stored = STORE.get(job.id)
            assert stored.status == "completed", stored
            assert stored.result_summary == "3 matches found"
            assert stored.result_data == {"count": 3}
            assert runner.pop_notification() == (
                "Your job matching finished — 3 matches found. Say 'check my tasks' for details."
            )
        finally:
            await runner.stop()

    asyncio.run(run())


def test_updates_read_finished_jobs_after_a_cursor() -> None:
    old = add_job("file_indexing", status="completed", summary="indexed 3 files",
                  completed_at="2026-12-14T09:10:00+00:00")
    new = add_job("web_search", status="completed", summary="2 matches found",
                  completed_at="2026-12-14T11:10:00+00:00")
    failed = add_job("job_matching", status="failed", error="site was slow",
                     completed_at="2026-12-14T11:12:00+00:00")

    payload = json.loads(
        server.call_tool(
            "background_jobs_updates", {"since": "2026-12-14T10:00:00+00:00"}
        )["result"]
    )
    # Earlier checks may have finished a job after 11:12, so only check that
    # the cursor is at or past the newest job below and that old jobs stay out.
    assert payload["last_at"] >= "2026-12-14T11:12:00+00:00"
    ids = [job["id"] for job in payload["jobs"]]
    assert old not in ids
    assert ids.index(new) < ids.index(failed), ids
    assert payload["jobs"][ids.index(new)] == {
        "id": new,
        "type": "web_search",
        "status": "completed",
        "completed_at": "2026-12-14T11:10:00+00:00",
        "summary": "2 matches found",
    }
    assert payload["jobs"][ids.index(failed)]["summary"] == "site was slow"


def main() -> None:
    test_tools()
    test_empty_list()
    test_list_shows_status_and_summary()
    test_list_can_filter_by_status()
    test_list_mentions_stale_jobs()
    test_status_detail_and_unknown_id()
    test_cancel_a_queued_job()
    test_cancel_refuses_a_finished_or_unknown_job()
    test_cancel_reaches_a_running_job_in_another_process()
    test_updates_read_finished_jobs_after_a_cursor()
    test_a_normal_job_still_completes_and_queues_a_line()
    gc.collect()
    shutil.rmtree(TEMP_DIR, ignore_errors=True)
    print("job server checks passed")


if __name__ == "__main__":
    main()
