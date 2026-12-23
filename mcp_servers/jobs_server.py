#!/usr/bin/env python3
"""Background job MCP server over stdio.

The voice model asks "check my tasks", "what is my job search doing" or
"cancel that search" and this server answers from the same SQLite queue that
``orchestrator/background_jobs.py`` writes, so the tools follow
``docs/specs/BACKGROUND_JOBS.md``:

- ``background_jobs_list`` gives one spoken line about the recent jobs;
- ``background_jobs_status`` gives the detail of one job;
- ``background_jobs_cancel`` asks the worker to stop a job, even when it runs
  in another process. A queued job is dropped at once, and a running job gets
  the ``cancel_requested`` flag that the worker checks on each poll.

Nothing is written to stdout except the JSON-RPC replies, because stdout is the
MCP channel. Job text never goes to the metrics log.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from orchestrator.background_jobs import STATUSES as JOB_STATUSES  # noqa: E402
from orchestrator.background_jobs import JobStore  # noqa: E402
from orchestrator import ext_store  # noqa: E402

MAX_SPOKEN_JOBS = 10
FINISHED = ("completed", "failed", "cancelled", "stale")

logger = logging.getLogger("hippo.jobs")


class JobToolError(Exception):
    """A refusal the user can hear as one short sentence."""


def _db_path() -> Path:
    return ext_store.resolve(("JOBS_DB",))


STORE = JobStore(_db_path())


def _one_line(value: Any, limit: int = 300) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _sentence(text: str) -> str:
    """End a spoken line with a full stop, so two sentences do not run together."""
    text = _one_line(text, 200).rstrip()
    return text if text.endswith(('.', '!', '?')) else text + "."


def _label(job_type: str) -> str:
    return " ".join(str(job_type or "job").replace("_", " ").split()) or "job"


def _status_phrase(job: Any) -> str:
    status = str(job.status)
    if status == "completed":
        return f"completed — {_one_line(job.result_summary or 'done', 120)}"
    if status == "failed":
        return f"failed — {_one_line(job.error_message or job.result_summary or 'no reason given', 120)}"
    if status == "running":
        return "running now"
    return status


def list_jobs(args: dict[str, Any]) -> str:
    wanted = str(args.get("status") or "").strip().lower() or None
    if wanted is not None and wanted not in JOB_STATUSES:
        raise JobToolError("I don't know that job status.")
    jobs = STORE.list(status=wanted, include_stale=True, limit=50)
    stale = [job for job in jobs if job.status == "stale"]
    visible = [job for job in jobs if job.status != "stale"][:MAX_SPOKEN_JOBS]
    if not visible and not stale:
        return "You have no background jobs."
    parts = [f"{_label(job.type)} ({_status_phrase(job)})" for job in visible]
    count = len(visible)
    text = f"You have {count} job{'s' if count != 1 else ''}"
    text += f": {'; '.join(parts)}." if parts else "."
    if len(jobs) > len(visible) + len(stale):
        text += f" There are {len(jobs) - len(visible) - len(stale)} more."
    if stale:
        text += f" {len(stale)} stale job{'s' if len(stale) != 1 else ''} from last week."
    return _one_line(text, 900)


def job_status(args: dict[str, Any]) -> str:
    job_id = str(args.get("job_id") or "").strip()
    if not job_id:
        raise JobToolError("I need a job ID.")
    job = STORE.get(job_id)
    if job is None:
        raise JobToolError("I couldn't find that job.")
    text = f"The {_label(job.type)} job is {job.status}"
    if job.status == "completed":
        text += ". " + _sentence(job.result_summary or "It finished.")
    elif job.status == "failed":
        text += ". " + _sentence(job.error_message or job.result_summary or "It failed.")
    elif job.status == "running":
        text += " now."
    else:
        text += "."
    if job.status in FINISHED and job.completed_at:
        text += f" It finished at {job.completed_at[:16].replace('T', ' ')}."
    return _one_line(text, 400)


def cancel_job(args: dict[str, Any]) -> str:
    job_id = str(args.get("job_id") or "").strip()
    if not job_id:
        raise JobToolError("I need a job ID.")
    job = STORE.get(job_id)
    if job is None:
        raise JobToolError("I couldn't find that job.")
    if job.status in FINISHED:
        return f"That {_label(job.type)} job already finished."
    seen = STORE.request_cancel(job_id)
    if seen is None:
        raise JobToolError("I couldn't find that job.")
    if seen in FINISHED:
        return f"That {_label(job.type)} job already finished."
    logger.info("Cancel requested for job %s (%s)", job_id, job.type)
    if seen == "queued":
        return f"Cancelled the {_label(job.type)} job."
    return f"Cancelling the {_label(job.type)} job."


def job_updates(args: dict[str, Any]) -> str:
    """Finished jobs after a cursor, for the voice loop to read out.

    The language model never calls this. The voice loop polls it every few
    seconds and speaks one short line for each new job.
    """
    since = str(args.get("since") or "").strip() or None
    try:
        limit = int(args.get("limit") or 20)
    except (TypeError, ValueError):
        limit = 20
    jobs = STORE.finished_since(since, limit=limit)
    last_at = since or ""
    rows: list[dict[str, Any]] = []
    for job in jobs:
        moment = job.completed_at or job.updated_at or ""
        last_at = max(last_at, moment)
        rows.append(
            {
                "id": job.id,
                "type": job.type,
                "status": job.status,
                "completed_at": job.completed_at or job.updated_at or "",
                "summary": _one_line(
                    job.error_message if job.status == "failed" else job.result_summary,
                    160,
                ),
            }
        )
    return json.dumps({"last_at": last_at, "jobs": rows}, ensure_ascii=False)


HANDLERS: dict[str, Callable[[dict[str, Any]], str]] = {
    "background_jobs_list": list_jobs,
    "background_jobs_status": job_status,
    "background_jobs_cancel": cancel_job,
    "background_jobs_updates": job_updates,
}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "background_jobs_list",
        "description": "List your pending and completed background jobs with short summaries.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "description": "Optional filter: queued, running, completed, failed, cancelled or stale",
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "background_jobs_status",
        "description": "Get detailed status for a specific background job.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "Job ID from background_jobs_list"}
            },
            "required": ["job_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "background_jobs_cancel",
        "description": "Cancel a running background job.",
        "inputSchema": {
            "type": "object",
            "properties": {"job_id": {"type": "string", "description": "Job ID to cancel"}},
            "required": ["job_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "background_jobs_updates",
        "description": "Internal: finished background jobs after a time cursor, for the spoken notice.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "since": {"type": "string", "description": "ISO time of the last notice read"},
                "limit": {"type": "integer", "description": "Most jobs to return"},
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
    except JobToolError as exc:
        return _fail(str(exc))
    except Exception:  # a tool must never kill the server
        logger.exception("Job tool %s failed", name)
        return _fail("Something went wrong with the job list. Let me try again.")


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
                "serverInfo": {"name": "hippo-jobs", "version": "1.0"},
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
