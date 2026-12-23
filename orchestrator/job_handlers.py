"""Shared background job handlers for the voice client and the workbench.

Both the native voice process and the workbench server run a
:class:`~orchestrator.background_jobs.BackgroundJobRunner` over the same
``data/hippo.db`` queue. ``JobStore.claim_next`` is an atomic update, so only
one runner claims each queued job. The handlers call tools through whichever
MCP manager the host owns.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable

from orchestrator.background_jobs import BackgroundJobRunner, JobResult

JOB_HANDLER_TIMEOUT_SECONDS = 60.0
JOB_SEARCH_TIMEOUT_SECONDS = 480.0

CallTool = Callable[[str, dict[str, Any], float], Awaitable[dict[str, Any]]]


def _one_line(value: Any, limit: int = 160) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def register_default_handlers(runner: BackgroundJobRunner, call_tool: CallTool) -> None:
    """Register the job types both hosts can run: web_search and job_matching."""

    async def run_web_search(params: dict[str, Any]) -> JobResult:
        query = str(params.get("query") or "").strip()
        if not query:
            return JobResult(ok=False, summary="no search phrase", error="I need a search phrase.")
        reply = await call_tool(
            "web_search", {"query": query}, JOB_HANDLER_TIMEOUT_SECONDS
        )
        if reply.get("ok"):
            text = str(reply.get("result") or "")
            return JobResult(ok=True, summary=_one_line(text), data=text)
        return JobResult(
            ok=False,
            summary="the search failed",
            error=str(reply.get("error") or "the search failed"),
        )

    async def run_job_search(params: dict[str, Any]) -> JobResult:
        reply = await call_tool("job_search_run", params, JOB_SEARCH_TIMEOUT_SECONDS)
        if not reply.get("ok"):
            return JobResult(
                ok=False,
                summary="the job search failed",
                error=str(reply.get("error") or "the job search failed"),
            )
        import json

        try:
            payload = json.loads(str(reply.get("result") or ""))
        except (TypeError, ValueError):
            return JobResult(ok=False, summary="the job search failed", error="the reply was unclear")
        if not isinstance(payload, dict):
            return JobResult(ok=False, summary="the job search failed", error="the reply was unclear")
        summary = _one_line(payload.get("summary") or "done")
        if not payload.get("ok"):
            return JobResult(ok=False, summary=summary, error=summary)
        return JobResult(ok=True, summary=summary, data=payload)

    runner.register("web_search", run_web_search)
    runner.register("job_matching", run_job_search)
