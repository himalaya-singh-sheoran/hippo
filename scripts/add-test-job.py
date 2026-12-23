#!/usr/bin/env python3
"""Add one finished and one failed test job, to try the spoken status notice.

Run this while Hippo is idle. Hippo reads new finished jobs every 3 seconds, so
Hippo should say both lines on its own, with no tool call.
"""

from __future__ import annotations

import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from orchestrator.background_jobs import BackgroundJob, JobResult, JobStore  # noqa: E402
from hippo_env import resolve


def main() -> None:
    db_path = resolve(("JOBS_DB",))
    store = JobStore(db_path)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    jobs = (
        ("web_search", True, "3 jobs found in Hyderabad"),
        ("job_matching", False, "the site was slow"),
    )
    for job_type, ok, text in jobs:
        job = BackgroundJob(
            id=str(uuid.uuid4()),
            type=job_type,
            status="queued",
            owner_turn_id=None,
            input_params={"query": "test"},
            created_at=now,
            updated_at=now,
        )
        store.insert(job)
        store.finish(
            job.id,
            status="completed" if ok else "failed",
            result=JobResult(ok=ok, summary=text, error=None if ok else text),
        )
    print(f"Added 2 test jobs to {db_path}. Hippo should speak them within 3 seconds.")


if __name__ == "__main__":
    main()
