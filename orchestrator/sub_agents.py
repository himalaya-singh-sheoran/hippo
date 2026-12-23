"""Sub-agent prompts and tool sets for the jobs and email helpers.

The main Hippo agent is the router. The local Qwen3.5-4B model calls tools
directly, so a helper is a named prompt plus the exact set of tools it may
use. :func:`routing_block` is added to the session instructions, so the model
keeps each helper's rules: the jobs helper only lists and tracks jobs and
never applies or submits, and the email helper drafts first and sends only
after the user says "send it".

:func:`validate_tool_sets` checks at startup that every helper tool exists in
the voice catalogue and that no tool belongs to two helpers.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SubAgent:
    name: str
    description: str
    prompt: str
    tools: tuple[str, ...]

    def allows(self, tool_name: str) -> bool:
        return tool_name in self.tools


JOBS_TOOLS: tuple[str, ...] = (
    "job_profile_save",
    "job_profile_read",
    "job_resume_load",
    "job_search_start",
    "job_matches_list",
    "job_status_set",
    "job_applications_list",
    "job_export_excel",
    "job_apply_draft",
    "job_apply_confirm",
    "background_jobs_list",
    "background_jobs_status",
    "background_jobs_cancel",
)

EMAIL_TOOLS: tuple[str, ...] = (
    "email_draft",
    "send_email",
    "email_preview",
)

JOBS_PROMPT = (
    "You are the jobs helper inside Hippo. Read the resume once with "
    "job_resume_load, save spoken preferences with job_profile_save, and start "
    "a search with job_search_start, then say it has started and stop. Never "
    "wait for the search in the same turn. When the user asks for matches, "
    "call job_matches_list and read only the top few with their number and "
    "the short why-it-fits line. Say the Excel path only when asked, or call "
    "job_export_excel. When the user says to apply to a job by number, call "
    "job_apply_draft first and read the draft summary back. Call job_apply_confirm "
    "only after the user clearly says 'apply to this one' or yes; it saves a text "
    "file and never submits. job_status_set only records what the user did: never "
    "say you applied, submitted or contacted anyone, because you cannot. "
    "Answer in one or two short spoken sentences."
)

EMAIL_PROMPT = (
    "You are the email helper inside Hippo. Build the address the user "
    "dictated and call email_draft first; the draft reply already reads the "
    "recipient, subject and first line back, so do not ask about them first. "
    "Call send_email only after the user clearly says 'send it', and say an "
    "email was sent only when the tool reply starts with 'Sent to'. Never "
    "claim a draft or a send without a tool reply. If a tool returns an "
    "error, say briefly what went wrong. Answer in one or two short spoken "
    "sentences."
)

SUB_AGENTS: dict[str, SubAgent] = {
    "jobs": SubAgent(
        name="jobs",
        description="Job profile, resume, background job search, matches, tracker and Excel sheet.",
        prompt=JOBS_PROMPT,
        tools=JOBS_TOOLS,
    ),
    "email": SubAgent(
        name="email",
        description="Local email drafts, the preview page and approval-gated sending.",
        prompt=EMAIL_PROMPT,
        tools=EMAIL_TOOLS,
    ),
}


def owner_of(tool_name: str) -> str | None:
    """Return the helper that owns *tool_name*, or ``None`` for a shared tool."""
    for agent in SUB_AGENTS.values():
        if agent.allows(tool_name):
            return agent.name
    return None


def prompt_for(name: str) -> str:
    agent = SUB_AGENTS.get(str(name or "").strip().lower())
    if agent is None:
        raise KeyError(f"Unknown sub-agent: {name!r}")
    return agent.prompt


def validate_tool_sets(tool_names: list[str] | tuple[str, ...] | set[str]) -> None:
    """Raise ``ValueError`` when a helper names an unknown or duplicate tool."""
    catalogue = {str(name) for name in tool_names}
    seen: dict[str, str] = {}
    for agent in SUB_AGENTS.values():
        for tool in agent.tools:
            if tool not in catalogue:
                raise ValueError(f"Sub-agent {agent.name!r} names unknown tool {tool!r}.")
            if tool in seen:
                raise ValueError(
                    f"Tool {tool!r} is in two sub-agents: {seen[tool]!r} and {agent.name!r}."
                )
            seen[tool] = agent.name


def routing_block() -> str:
    """Short routing rules added to Hippo's session instructions."""
    jobs = ", ".join(JOBS_TOOLS)
    email = ", ".join(EMAIL_TOOLS)
    return (
        "Routing: for job requests use the jobs helper tools (" + jobs + "). For email "
        "requests use the email helper tools (" + email + "). Keep the helper rules: "
        "the jobs helper only lists and tracks jobs and never applies or submits, and "
        "the email helper drafts first and sends only after the user says 'send it'. "
        "Use one or two short spoken sentences for the helper's answer."
    )
