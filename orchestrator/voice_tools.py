"""Tool module for the live voice loop: registry + stdio MCP servers.

The local ``speech-to-speech`` client loads a module named by
``runtime.client.tool_module``. It expects ``TOOLS`` (the flat Responses API
function schemas), a callable ``execute_tool`` and optional ``CREATE_RESPONSE``.
This module supplies those from :mod:`orchestrator.tool_registry` and the MCP
servers in ``configs/hippo.yaml``.

The catalogue is the read-only filesystem tools, the web tools, the allowlisted
Windows app tools and the email draft/send pair. ``web_fetch`` and ``send_email``
are approval-gated, and the approval has to be spoken. The registry refuses the
call until the user says yes; the executor watches the user's next transcript and
only then retries with ``approved=True``. A draft already asks "say send it or
cancel", so a clear "send it" in the current turn approves the send directly
instead of asking the same question twice.

MCP child processes belong to the voice client's event loop. They start once
per session, in the background, and are closed when the audio session ends.
``TOOLS`` stays static so the client can validate the schemas before it connects.
"""

from __future__ import annotations

import asyncio
import difflib
import inspect
import json
import logging
import re
import sqlite3
import sys
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from orchestrator import (
    assistant,
    context_manager,
    ext_store,
    filler_audio,
    macros,
    preferences,
    skills,
    sub_agents,
    tool_search,
    tool_settings,
    workspace,
)
from orchestrator.mcp_client import McpClientManager
from orchestrator.tool_registry import Tool, ToolFailure, ToolRegistry

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "configs" / "hippo.yaml"
REQUEST_TIMEOUT_SECONDS = 15.0
APPROVAL_TTL_SECONDS = 120.0
# Tool results that mean "the user (or the clock) said no". The desktop GUI
# matches on these to label a trace row as denied. The vendored voice server
# keeps its own copy (a fork cannot import the orchestrator), so change both
# together.
GUI_APPROVAL_DENIED = "The user denied approval."
GUI_APPROVAL_EXPIRED = "The approval request expired before the user answered."
DENIED_APPROVAL_RESULTS = (GUI_APPROVAL_DENIED, GUI_APPROVAL_EXPIRED)
APPROVAL_MAX_TURNS = 3
WEB_FETCH = "web_fetch"
EMAIL_SEND = "send_email"
FS_CREATE = "fs_create_file"
FS_APPEND = "fs_append_file"
JOB_APPLY_DRAFT = "job_apply_draft"
JOB_APPLY_CONFIRM = "job_apply_confirm"
MACRO_RUN = "macro_run"
# The single meta-tool the language model sees. Every real tool is reached
# through it (search / list / describe / execute) so the request stays small.
MCP_LINK = "mcplink"
BROWSER_CLICK = "browser_click"
BROWSER_TYPE = "browser_type"
SCREEN_OCR = "screen_ocr"
CLIPBOARD_SET = "clipboard_set"
GIT_STAGE = "git_stage"
GIT_COMMIT = "git_commit"
GIT_BRANCH_CREATE = "git_branch_create"
SANDBOX_RUN = "sandbox_run"
VAULT_GET = "vault_get"
VAULT_ADD = "vault_add"
VAULT_DELETE = "vault_delete"
VAULT_IMPORT = "vault_import"
SKILL_SAVE = "skill_save"
SKILL_DELETE = "skill_delete"
SKILL_IMPORT = "skill_import"
DOC_BUILD = "doc_build"
# Approval-gated tools that accept a clear spoken yes in the previous user
# turn as the approval — the model often asks the question out loud *before*
# calling the tool (it reads "[asks approval]" in the tool description), and
# the yes must then approve the call that follows. Same pattern as the email
# draft's "send it". Measured 2026-12-20: without this the user said "Yes."
# to the question, the tool call arrived with no recorded consent, and the
# gate asked again in a loop.
PREAPPROVE_TOOLS = frozenset({SKILL_SAVE, SKILL_DELETE, SKILL_IMPORT, DOC_BUILD})
# Server-side helpers the voice layer calls itself, never the language model.
INTERNAL_TOOLS = {
    "email_get_draft",
    "email_contact_status",
    "email_preview_events",
    "background_jobs_updates",
    "job_search_run",
    "job_draft_get",
}
# How often the loop looks for a browser Send or a finished job.
PREVIEW_POLL_SECONDS = 3.0
# After a notice is spoken, wait this long before the next one. One response at
# a time is all the Realtime server accepts.
NOTICE_TIMEOUT_SECONDS = 20.0
# A spoken notice waits until the answer has been quiet for this long, so Hippo
# gives the status first and then goes on with the conversation.
IDLE_QUIET_SECONDS = 1.5
# A background job may wait on one search or page fetch. A wide job search
# reads five boards and three board searches, so it gets longer.
JOB_HANDLER_TIMEOUT_SECONDS = 60.0
JOB_SEARCH_TIMEOUT_SECONDS = 480.0
DRAFT_ID = re.compile(r"Message ID: ([0-9a-zA-Z]+)")

logger = logging.getLogger(__name__)


def _one_line(value: Any, limit: int = 200) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _job_note(job: dict[str, Any]) -> str | None:
    """One short spoken line about a finished background job."""
    label = " ".join(str(job.get("type") or "job").replace("_", " ").split()) or "job"
    status = str(job.get("status") or "")
    summary = _one_line(job.get("summary") or "", 160).rstrip(" .")
    if status == "completed":
        return f"Your {label} job finished: {summary}." if summary else f"Your {label} job finished."
    if status == "failed":
        return f"Your {label} job failed: {summary}." if summary else f"Your {label} job failed."
    if status == "cancelled":
        return f"Your {label} job was cancelled."
    return None


# ---------------------------------------------------------------------------
# Static tool catalogue
# ---------------------------------------------------------------------------

def _flat_tool(spec: dict[str, Any]) -> dict[str, Any]:
    """Turn an MCP ``tools/list`` entry into the flat Responses API tool shape."""
    parameters = spec.get("inputSchema") or spec.get("parameters")
    if not isinstance(parameters, dict):
        parameters = {"type": "object", "properties": {}}
    return {
        "type": "function",
        "name": str(spec["name"]),
        "description": str(spec.get("description") or ""),
        "parameters": parameters,
    }


TOOL_SERVERS: dict[str, str] = {}


def _catalogue() -> list[dict[str, Any]]:
    """Read the schemas from the server implementations so they cannot drift."""
    from mcp_servers.assistant_server import TOOLS as ASSISTANT_TOOLS
    from mcp_servers.clipboard_server import TOOLS as CLIPBOARD_TOOLS
    from mcp_servers.documents_server import TOOLS as DOCUMENTS_TOOLS
    from mcp_servers.email_server import TOOLS as EMAIL_TOOLS
    from mcp_servers.expenses_server import TOOLS as EXPENSES_TOOLS
    from mcp_servers.git_server import TOOLS as GIT_TOOLS
    from mcp_servers.filesystem_server import TOOLS as FILESYSTEM_TOOLS
    from mcp_servers.job_hunt_server import TOOLS as JOB_HUNT_TOOLS
    from mcp_servers.jobs_server import TOOLS as JOBS_TOOLS
    from mcp_servers.knowledge_server import TOOLS as KNOWLEDGE_TOOLS
    from mcp_servers.sandbox_server import TOOLS as SANDBOX_TOOLS
    from mcp_servers.skills_server import TOOLS as SKILLS_TOOLS
    from mcp_servers.macros_server import TOOLS as MACROS_TOOLS
    from mcp_servers.vault_server import TOOLS as VAULT_TOOLS
    from mcp_servers.web_search_server import TOOLS as WEB_TOOLS
    from mcp_servers.browser_server import TOOLS as BROWSER_TOOLS
    from mcp_servers.windows_app_server import TOOLS as APP_TOOLS

    servers = (
        ("filesystem", FILESYSTEM_TOOLS),
        ("web_search", WEB_TOOLS),
        ("browser", BROWSER_TOOLS),
        ("windows_apps", APP_TOOLS),
        ("jobs", JOBS_TOOLS),
        ("email", EMAIL_TOOLS),
        ("job_hunt", JOB_HUNT_TOOLS),
        ("knowledge", KNOWLEDGE_TOOLS),
        ("expenses", EXPENSES_TOOLS),
        ("assistant", ASSISTANT_TOOLS),
        ("documents", DOCUMENTS_TOOLS),
        ("clipboard", CLIPBOARD_TOOLS),
        ("git", GIT_TOOLS),
        ("sandbox", SANDBOX_TOOLS),
        ("vault", VAULT_TOOLS),
        ("skills", SKILLS_TOOLS),
        ("macros", MACROS_TOOLS),
    )
    tools: list[dict[str, Any]] = []
    for server, specs in servers:
        for spec in specs:
            name = str(spec.get("name") or "")
            if not name or name in INTERNAL_TOOLS:
                continue
            tools.append(_flat_tool(spec))
            TOOL_SERVERS[name] = server
    tools.append(MACRO_RUN_SCHEMA)
    TOOL_SERVERS[MACRO_RUN] = "macros"
    return tools


MACRO_RUN_SCHEMA: dict[str, Any] = {
    "type": "function",
    "name": MACRO_RUN,
    "description": (
        "Run a saved voice macro: play its tool steps in order and report each one. "
        "Macros can only contain tools that need no spoken approval; the runner "
        "refuses a macro whose steps have become approval-gated. Use macro_list "
        "first when unsure of the name."
    ),
    "parameters": {
        "type": "object",
        "properties": {"name": {"type": "string", "description": "Macro name"}},
        "required": ["name"],
        "additionalProperties": False,
    },
}


MCP_LINK_SCHEMA: dict[str, Any] = {
    "type": "function",
    "name": MCP_LINK,
    "description": (
        "Gateway to every Hippo tool. Actions: 'search' finds a tool, 'describe' "
        "shows its exact arguments, 'list' lists all tools, and 'execute' runs a "
        "tool with its name and arguments. If a request likely needs a tool, "
        "search first and execute a useful match. A tool that needs approval asks "
        "the user to confirm out loud; wait for the answer, then execute it again "
        "with the same arguments."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["search", "list", "describe", "execute"],
                "description": "What to do: search, list, describe or execute.",
            },
            "query": {
                "type": "string",
                "description": (
                    "For 'search': a keyword or tool name to fuzzy-match, for example "
                    "'email', 'weather', 'send a message'."
                ),
            },
            "name": {
                "type": "string",
                "description": "For 'describe' and 'execute': the exact tool name.",
            },
            "arguments": {
                "type": "object",
                "description": "For 'execute': the tool's arguments as a JSON object.",
                "additionalProperties": True,
            },
        },
        "required": ["action"],
        "additionalProperties": False,
    },
}

MCP_LINK_INSTRUCTIONS = (
    "Use the mcplink tool to reach every Hippo tool. Actions: 'search' finds a "
    "tool, 'describe' shows its arguments, and 'execute' runs it with an exact "
    "name and arguments. When a request likely needs a tool (fresh facts, web "
    "search, files, email, jobs, notes, apps, or any action), search mcplink "
    "first, then immediately execute the best matching tool with its arguments; "
    "do not search repeatedly. Use 'describe' only when an argument is unclear. "
    "Quick routes: web search -> web_search; files -> fs_*; email -> email_*; "
    "notes -> kg_*/kb_*; jobs -> job_*; expenses -> expense_*. Never invent a "
    "tool name. Do not say you cannot search or lack a tool before you check "
    "mcplink. A tool that needs approval asks the user to confirm out loud; if "
    "the question came back as a tool result, speak it and stop — once the user "
    "agrees the call runs by itself. If you asked before calling, call again "
    "with the same arguments when the user agrees. Never claim a tool ran "
    "unless its result says so."
)

# The full catalogue stays internal: the registry, spoken approvals and MCP
# routing are all built from ALL_TOOLS. Only the small mcplink gateway is
# advertised to the model (TOOLS), so a turn stays far below the local model's
# context window instead of carrying every tool schema.
ALL_TOOLS: list[dict[str, Any]] = _catalogue()
TOOLS: list[dict[str, Any]] = [MCP_LINK_SCHEMA]
CREATE_RESPONSE = True


# ---------------------------------------------------------------------------
# Spoken approval
# ---------------------------------------------------------------------------

_CONSENT_WORDS = {
    "yes",
    "yeah",
    "yep",
    "yup",
    "sure",
    "ok",
    "okay",
    "haan",
    "han",
    "haanji",
    "bilkul",
    "theek",
    "hai",
    "please",
    "go",
    "ahead",
    "do",
    "it",
    "fetch",
    "that",
    "one",
    "page",
    "url",
    "proceed",
    "confirm",
    "confirmed",
    "right",
    "correct",
    # Action verbs echoing the question ("uh yes, please save it" — measured
    # 2026-12-20, "save" alone broke the all-word match and the approval was
    # lost). An echo of the full question still fails: it carries the tool's
    # own nouns, paths and "say yes or no", which are not consent words.
    "save",
    "create",
    "make",
    "build",
    "write",
    "add",
    # Function words and document vocabulary in natural approvals ("please
    # create the document", "save it now"). Echoes fail on "at", "say", "or",
    # paths and denial words.
    "the",
    "a",
    "an",
    "this",
    "my",
    "your",
    "now",
    "document",
    "file",
    "word",
}
_STRONG_CONSENT = {
    "yes",
    "yeah",
    "yep",
    "yup",
    "sure",
    "ok",
    "okay",
    "haan",
    "han",
    "haanji",
    "bilkul",
    "theek",
    "fetch",
    "ahead",
    "proceed",
    "confirm",
    "confirmed",
    # Directive assent: "please create the document", "save it now", "do it".
    # The all-word whitelist still decides — these only satisfy the
    # "must contain a yes-ish word" gate (measured 2026-12-20: imperative
    # approvals were rejected and the pending call died).
    "please",
    "do",
    "go",
    "save",
    "create",
    "make",
    "build",
    "write",
    "add",
}
_FILLERS = {"um", "uh", "er", "ah", "so", "well", "actually", "just", "and"}
_DENIAL_PHRASES = {
    "no",
    "nope",
    "nah",
    "na",
    "cancel",
    "stop",
    "dont",
    "do not",
    "not now",
    "never mind",
    "no thanks",
    "no thank you",
    "cancel that",
    "leave it",
}
_DENIAL_WORDS = {
    "no",
    "nope",
    "nah",
    "na",
    "cancel",
    "stop",
    "dont",
    "cant",
    "wont",
    "shouldnt",
    "never",
}


def _words(text: str) -> list[str]:
    # Drop apostrophes first so "don't" becomes "dont" and matches the denial
    # set instead of splitting into "don" and "t".
    cleaned = "".join(
        ch.lower() if ch.isalnum() else (" " if ch not in {"'", "’"} else "")
        for ch in text
    )
    return cleaned.split()


def is_consent(text: str) -> bool:
    """True only when the utterance is a short, clear yes.

    Whole-utterance matching matters: an echo of the assistant's own question
    ("say yes or no") must not count as consent, and a question is not an
    answer ("have you created it?"). The whitelist carries the function words
    and document vocabulary a natural approval uses ("please create the
    document", measured 2026-12-20) — question echoes still fail because they
    carry paths, "at", "say", "or" or a denial word.
    """
    raw = str(text or "")
    if "?" in raw:  # a question is not a yes
        return False
    words = _words(raw)
    if not words or len(words) > 9:
        return False
    if any(word in _DENIAL_WORDS for word in words):
        return False
    if not any(word in _STRONG_CONSENT for word in words):
        return False
    return all(word in _CONSENT_WORDS or word in _FILLERS for word in words)


def is_denial(text: str) -> bool:
    """True for a short, clear no or cancellation."""
    words = _words(text)
    if not words:
        return False
    phrase = " ".join(words)
    if phrase in _DENIAL_PHRASES:
        return True
    return len(words) <= 4 and any(word in _DENIAL_WORDS for word in words)


# "send it" is the confirmation the draft summary asks for. Keep it narrow so
# "send me the weather" does not approve an email.
_SEND_CONSENT_WORDS = {
    "send",
    "it",
    "now",
    "this",
    "that",
    "the",
    "email",
    "mail",
    "message",
    "draft",
    "yes",
    "yeah",
    "yep",
    "ok",
    "okay",
    "please",
    "do",
    "go",
    "ahead",
}


def is_send_consent(text: str) -> bool:
    """True for a short, clear approval to send the draft just read out."""
    words = _words(text)
    if not words or len(words) > 6:
        return False
    if any(word in _DENIAL_WORDS for word in words):
        return False
    if "send" not in words:
        return False
    return all(word in _SEND_CONSENT_WORDS or word in _FILLERS for word in words)


# "apply to this one" is the confirmation the draft summary asks for. Keep it
# narrow so "apply to the third one" starts a new draft instead of approving.
_APPLY_CONSENT_WORDS = {
    "apply",
    "to",
    "this",
    "that",
    "it",
    "one",
    "job",
    "yes",
    "yeah",
    "yep",
    "ok",
    "okay",
    "please",
    "do",
    "go",
    "ahead",
    "confirm",
    "for",
}


def is_send_anyway_consent(text: str) -> bool:
    """True for the extra approval needed for a recipient not in the contacts."""
    words = _words(text)
    if not words or len(words) > 7:
        return False
    if any(word in _DENIAL_WORDS for word in words):
        return False
    if "send" not in words or "anyway" not in words:
        return False
    return all(
        word in _SEND_CONSENT_WORDS or word in _FILLERS or word == "anyway"
        for word in words
    )


def is_apply_consent(text: str) -> bool:
    """True for a short, clear approval of the application draft just read out."""
    words = _words(text)
    if not words or len(words) > 6:
        return False
    if any(word in _DENIAL_WORDS for word in words):
        return False
    if "apply" not in words:
        return False
    return all(word in _APPLY_CONSENT_WORDS or word in _FILLERS for word in words)


@dataclass
class _PendingApproval:
    name: str
    key: tuple[Any, ...]
    prompt: str
    turn: int
    created_at: float
    approved: bool = False
    # A send to an address that is not a saved contact needs "send anyway".
    send_anyway: bool = False
    # The exact arguments the user approved, so a spoken yes can run the call
    # without waiting for the model to repeat it.
    arguments: dict[str, Any] = field(default_factory=dict)
    # True after one spoken repeat for an unclear answer (no second repeat).
    reasked: bool = False


def request_key(name: str, arguments: dict[str, Any]) -> tuple[Any, ...]:
    """A comparison key so a repeated URL still matches after normalisation."""
    if name == WEB_FETCH:
        parsed = urlsplit(str(arguments.get("url") or "").strip())
        return (
            name,
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            parsed.path.rstrip("/"),
            parsed.query,
        )
    return (name, json.dumps(arguments, sort_keys=True, default=str))


# ---------------------------------------------------------------------------
# Registry construction
# ---------------------------------------------------------------------------

def _tools_master_enabled() -> bool:
    """Read gui/runtime master switch read-only without creating a DB during tests."""
    db_path = ext_store.db_path()
    if not db_path.is_file():
        return True
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=1.0)
        try:
            row = conn.execute(
                "SELECT value FROM app_settings WHERE key = 'tools_enabled'"
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return True
    return True if row is None else str(row[0]) != "0"


def _tool_override(name: str) -> dict[str, Any]:
    try:
        return tool_settings.get_global(name)
    except Exception:  # noqa: BLE001
        return {}


def _is_tool_enabled(name: str) -> bool:
    if not _tools_master_enabled():
        return False
    server = TOOL_SERVERS.get(name)
    if server and not tool_settings.server_enabled(server):
        return False
    override = _tool_override(name)
    return bool(override.get("enabled", True))


def tools_available(config: dict[str, Any] | None) -> bool:
    """True when at least one configured MCP server can give the model tools."""
    if not _tools_master_enabled():
        return False
    entries = config.get("mcp_servers") if isinstance(config, dict) else None
    if not isinstance(entries, dict):
        # A synthetic config without servers (tests) still gets the tool block.
        return True
    for name, settings in entries.items():
        if not isinstance(settings, dict) or not settings.get("enabled", True):
            continue
        if tool_settings.server_enabled(str(name)):
            return True
    return False


def _tool_timeout(name: str) -> float | None:
    """The per-tool timeout the user set in the Tools panel, or ``None``.

    The desktop GUI writes per-tool timeouts as **global** overrides in
    ``configs/tools.local.yaml`` (``tool_settings.set_global``); the voice path
    has no per-session overrides, so the global value is the one the user set.
    Read at call time so a change applies to the next call; a call already
    running keeps the timeout it started with. ``None`` means "use the flat
    default" (``REQUEST_TIMEOUT_SECONDS``).
    """
    try:
        override = tool_settings.get_global(name)
    except Exception:  # noqa: BLE001 - a settings hiccup must not break a call
        logger.debug("Could not read tool settings for %s", name, exc_info=True)
        return None
    value = override.get("timeout_seconds")
    if value is None:
        return None
    try:
        return max(0.1, float(value))
    except (TypeError, ValueError):
        return None


def _mcp_handler(manager: McpClientManager, name: str):
    async def handler(arguments: dict[str, Any]) -> Any:
        result = await manager.call(
            name, arguments, timeout=_tool_timeout(name) or REQUEST_TIMEOUT_SECONDS
        )
        if result.get("ok"):
            return result.get("result") or ""
        raise ToolFailure(str(result.get("error") or "I couldn't do that."))

    return handler


def _email_approval_prompt(manager: McpClientManager):
    """Read the draft back so the question names who it goes to and what it says.

    An empty message ID is passed through: the server resolves it to the most
    recent draft, which is the one the user just heard about.
    """

    async def prompt(arguments: dict[str, Any]) -> str:
        result = await manager.call(
            "email_get_draft",
            {"message_id": str(arguments.get("message_id") or "").strip()},
            timeout=_tool_timeout("email_get_draft") or REQUEST_TIMEOUT_SECONDS,
        )
        message_id = str(arguments.get("message_id") or "").strip()
        status = await manager.call(
            "email_contact_status",
            {"message_id": message_id},
            timeout=_tool_timeout("email_contact_status") or REQUEST_TIMEOUT_SECONDS,
        )
        unknown = bool(
            status.get("ok") and str(status.get("result") or "").strip().lower().startswith("unknown")
        )
        if result.get("ok"):
            summary = str(result.get("result") or "").strip()
            if summary:
                if unknown:
                    return (
                        f"{summary} That address is not in your contacts. "
                        "Say 'send anyway' or cancel."
                    )
                return f"{summary} Say 'send it' or cancel."
        else:
            error = str(result.get("error") or "").strip()
            if error:
                return error
        if unknown:
            return "That address is not in your contacts. Say 'send anyway' or cancel."
        return "Send that email? Say 'send it' or cancel."

    return prompt


def _job_apply_approval_prompt(manager: McpClientManager):
    """Read the saved application draft back so the question names the job and subject."""

    async def prompt(arguments: dict[str, Any]) -> str:
        result = await manager.call(
            "job_draft_get",
            {"job_number": arguments.get("job_number")},
            timeout=_tool_timeout("job_draft_get") or REQUEST_TIMEOUT_SECONDS,
        )
        if result.get("ok"):
            summary = str(result.get("result") or "").strip()
            if summary:
                return f"{summary} Say 'apply to this one' or cancel."
        else:
            error = str(result.get("error") or "").strip()
            if error:
                return error
        return "Save that application draft? Say 'apply to this one' or cancel."

    return prompt


class MacroRunner:
    """Plays a macro's steps back through the registry, one tool call at a time.

    The sandbox rule is checked twice: at save time (``orchestrator.macros``
    refuses blocked tools) and here at run time, in case a tool became
    approval-gated after the macro was saved. A step whose tool needs a spoken
    yes stops the macro before it runs. The registry's own per-call approval
    would still fire as a backstop.
    """

    def __init__(self) -> None:
        self.executor: "HippoToolExecutor | None" = None

    async def __call__(self, arguments: dict[str, Any]) -> Any:
        name = str(arguments.get("name") or "").strip()
        try:
            record = macros.load(name)
        except macros.MacroError as exc:
            raise ToolFailure(str(exc)) from None
        executor = self.executor
        if executor is None:
            raise ToolFailure("The macros are not ready yet. Try again in a moment.")
        registry = executor.registry
        steps = record.get("steps") or []
        for index, step in enumerate(steps, start=1):
            tool_name = str(step.get("tool") or "")
            tool = registry.get(tool_name)
            if tool is None:
                raise ToolFailure(
                    f"Step {index} of {record['name']} uses {tool_name!r}, "
                    "which I no longer have. Nothing ran."
                )
            if tool.requires_approval:
                raise ToolFailure(
                    f"Step {index} of {record['name']} ({tool_name}) needs your "
                    "spoken approval, so I stopped before it. Nothing ran."
                )
        done: list[str] = []
        for index, step in enumerate(steps, start=1):
            tool_name = str(step.get("tool") or "")
            result = await registry.dispatch(tool_name, dict(step.get("args") or {}))
            if not result.get("ok"):
                detail = _one_line(result.get("error") or "it failed", 140)
                raise ToolFailure(
                    f"The macro {record['name'].replace('-', ' ')} stopped at step "
                    f"{index} ({tool_name}): {detail}"
                )
            done.append(f"{index}. {tool_name} ok")
        label = record["name"].replace("-", " ")
        return f"Macro {label} finished: all {len(done)} step(s) ran.\n" + "\n".join(done)


# The registry is built before the executor, so the runner is a module
# singleton the executor points at itself in __init__.
MACRO_RUNNER = MacroRunner()


def _doc_build_approval_prompt(arguments: dict[str, Any]) -> str:
    """Name the resolved landing path in the doc_build question.

    ``doc_build`` accepts a bare filename and resolves it against the active
    chat workspace; the approval must show where the file will really land,
    not the relative string the model passed.
    """
    fmt = str(arguments.get("format") or "").strip().lower() or "file"
    raw = str(arguments.get("path") or "").strip()
    target = raw
    if raw and not Path(raw).is_absolute():
        active = workspace.active_workspace()
        if active is not None:
            target = str(active / raw)
    if target:
        return f"Create that {fmt} file at {target}? Say yes or no."
    return f"Create that {fmt} file? Say yes or no."


def build_tool_registry(manager: McpClientManager) -> ToolRegistry:
    """Register the voice tools that route through *manager*."""
    registry = ToolRegistry()
    for spec in ALL_TOOLS:
        name = str(spec["name"])
        if name == MACRO_RUN:
            registry.register(
                Tool(
                    name=MACRO_RUN,
                    description=str(spec.get("description") or ""),
                    parameters=dict(spec["parameters"]),
                    handler=MACRO_RUNNER,
                    requires_approval=False,
                    category="macros",
                )
            )
            continue
        needs_approval = name in {
            WEB_FETCH,
            EMAIL_SEND,
            JOB_APPLY_CONFIRM,
            FS_CREATE,
            FS_APPEND,
            BROWSER_CLICK,
            BROWSER_TYPE,
            SCREEN_OCR,
            CLIPBOARD_SET,
            GIT_STAGE,
            GIT_COMMIT,
            GIT_BRANCH_CREATE,
            SANDBOX_RUN,
            VAULT_GET,
            VAULT_ADD,
            VAULT_DELETE,
            VAULT_IMPORT,
            SKILL_SAVE,
            SKILL_DELETE,
            SKILL_IMPORT,
            DOC_BUILD,
        }
        approval_prompt: str | None = None
        approval_prompt_fn = None
        preapprove = name in PREAPPROVE_TOOLS
        if name == WEB_FETCH:
            approval_prompt = "Fetch {url}? Say yes or no."
        elif name == EMAIL_SEND:
            approval_prompt = "Send that email? Say 'send it' or cancel."
            approval_prompt_fn = _email_approval_prompt(manager)
            # The draft summary already asked for "send it", so a clear spoken
            # yes in this turn approves the call without asking twice.
            preapprove = True
        elif name == JOB_APPLY_CONFIRM:
            approval_prompt = "Save that application draft? Say 'apply to this one' or cancel."
            approval_prompt_fn = _job_apply_approval_prompt(manager)
            preapprove = True
        elif name == FS_CREATE:
            approval_prompt = "Create {path}? Say yes or no."
        elif name == FS_APPEND:
            approval_prompt = "Add to {path}? Say yes or no."
        elif name == BROWSER_CLICK:
            approval_prompt = "Click {selector} on the page? Say yes or no."
        elif name == BROWSER_TYPE:
            approval_prompt = "Type into {selector}? Say yes or no."
        elif name == SCREEN_OCR:
            approval_prompt = "Read the screen and extract its text? Say yes or no."
        elif name == CLIPBOARD_SET:
            approval_prompt = "Replace the clipboard text? Say yes or no."
        elif name == GIT_STAGE:
            approval_prompt = "Stage those files? Say yes or no."
        elif name == GIT_COMMIT:
            approval_prompt = "Commit with that message? Say yes or no."
        elif name == GIT_BRANCH_CREATE:
            approval_prompt = "Create that branch? Say yes or no."
        elif name == SANDBOX_RUN:
            approval_prompt = "Run this code in the sandbox? Say yes or no."
        elif name == VAULT_GET:
            approval_prompt = "Reveal a saved secret from the vault? Say yes or no."
        elif name == VAULT_ADD:
            approval_prompt = "Save that secret in the vault? Say yes or no."
        elif name == VAULT_DELETE:
            approval_prompt = "Delete that vault item? Say yes or no."
        elif name == VAULT_IMPORT:
            approval_prompt = "Import those saved items into the vault? Say yes or no."
        elif name == SKILL_SAVE:
            approval_prompt = (
                "Save that skill? Its text joins my instructions. Say yes or no."
            )
        elif name == SKILL_DELETE:
            approval_prompt = "Delete that skill? Say yes or no."
        elif name == SKILL_IMPORT:
            approval_prompt = (
                "Import that skill? Its text joins my instructions. Say yes or no."
            )
        elif name == DOC_BUILD:
            approval_prompt = "Create that {format} file at {path}? Say yes or no."
            approval_prompt_fn = _doc_build_approval_prompt
        if name.startswith("fs_"):
            category = "filesystem"
        elif name.startswith("app_"):
            category = "desktop"
        elif name.startswith("email_") or name == EMAIL_SEND:
            category = "email"
        elif name.startswith("job_") or name.startswith("background_jobs_"):
            category = "jobs"
        elif name.startswith("browser_"):
            category = "browser"
        elif name.startswith("expense_"):
            category = "expenses"
        elif name.startswith("kg_") or name.startswith("kb_") or name.startswith("preference_"):
            category = "knowledge"
        elif (
            name.startswith("personalize_")
            or name.startswith("suggestion_")
            or name.startswith("hinglish_")
        ):
            category = "assistant"
        elif name in {"doc_extract", "doc_build", "media_transcribe", "screen_ocr"}:
            category = "documents"
        elif name.startswith("clipboard_"):
            category = "clipboard"
        elif name.startswith("git_"):
            category = "git"
        elif name.startswith("sandbox_"):
            category = "sandbox"
        elif name.startswith("vault_"):
            category = "vault"
        elif name.startswith("skill_"):
            category = "skills"
        elif name.startswith("macro_"):
            category = "macros"
        else:
            category = "web"
        registry.register(
            Tool(
                name=name,
                description=str(spec.get("description") or ""),
                parameters=dict(spec["parameters"]),
                handler=_mcp_handler(manager, name),
                requires_approval=needs_approval,
                approval_prompt=approval_prompt,
                approval_prompt_fn=approval_prompt_fn,
                preapprove_with_consent=preapprove,
                category=category,
                # Resolved at dispatch time so a Tools-panel timeout change
                # applies to the next call without restarting the voice server.
                timeout_seconds=lambda name=name: _tool_timeout(name),
            )
        )
    return registry


def _load_config(path: Path = CONFIG_PATH) -> dict[str, Any]:
    try:
        config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        logger.exception("Could not read the Hippo config at %s", path)
        return {}
    return config if isinstance(config, dict) else {}


def configured_servers(config: dict[str, Any]) -> list[tuple[str, str, list[str]]]:
    """Return the enabled MCP servers, using this interpreter for ``python``."""
    entries = config.get("mcp_servers") or {}
    if not isinstance(entries, dict):
        return []
    servers: list[tuple[str, str, list[str]]] = []
    for name, settings in entries.items():
        if not isinstance(settings, dict) or not settings.get("enabled", True):
            continue
        if not tool_settings.server_enabled(str(name)):
            continue
        command = str(settings.get("command") or sys.executable)
        if command in {"python", "python3"}:
            command = sys.executable
        args = [str(item) for item in settings.get("args") or []]
        servers.append((str(name), command, args))
    return servers


# ---------------------------------------------------------------------------
# Voice executor
# ---------------------------------------------------------------------------

def instruction_blocks(
    config: dict[str, Any] | None, facts: dict[str, str] | None = None
) -> list[tuple[str, str]]:
    """Every named prompt block for the voice session (shared with the GUI).

    Pinned facts are added only when *facts* is given. Each block is passed to
    :func:`context_manager.build_prompt`, which reports counts per block and
    keeps the total inside the shared budget. Add-ons never stop a session.
    """
    blocks_cfg = config.get("blocks") if isinstance(config, dict) else None
    llm = (blocks_cfg or {}).get("llm") if isinstance(blocks_cfg, dict) else None
    settings = (llm or {}).get("settings") if isinstance(llm, dict) else None
    prompt = settings.get("init_chat_prompt") if isinstance(settings, dict) else ""
    base = str(prompt or "").strip()
    blocks: list[tuple[str, str]] = []
    if base:
        blocks.append(("base", base))
        try:
            routing = sub_agents.routing_block()
        except Exception:  # a prompt add-on must never stop the session
            logger.exception("Could not build the sub-agent routing block")
            routing = ""
        if routing:
            blocks.append(("routing", routing))
    if tools_available(config):
        blocks.append(("tool_link", MCP_LINK_INSTRUCTIONS))
    try:
        profile_block, hints = assistant.profile_and_suggestions_blocks()
    except Exception:  # a prompt add-on must never stop the session
        logger.exception("Could not build the assistant blocks")
        profile_block, hints = "", ""
    if profile_block:
        blocks.append(("profile", profile_block))
    try:
        skill_block = skills.injection_block()
    except Exception:  # a prompt add-on must never stop the session
        logger.exception("Could not build the skills block")
        skill_block = ""
    if skill_block:
        blocks.append(("skills", skill_block))
    # Dynamic blocks come after the static rules so trimming removes them first.
    if hints:
        blocks.append(("hints", hints))
    try:
        active_ws = workspace.active_workspace()
    except Exception:  # a prompt add-on must never stop the session
        logger.exception("Could not read the active workspace")
        active_ws = None
    if active_ws is not None:
        # Without this the model guesses folders (measured 2026-12-20: it
        # invented C:\Users\You\... and claimed a file in Documents).
        # The GUI syncs the workspace file before every chat switch, and
        # switch_session restarts the voice session, so this stays fresh.
        blocks.append(
            (
                "workspace_note",
                f"The active chat workspace is {active_ws}. Unless the user "
                "names a different location, save new files there; doc_build "
                "accepts a bare filename and creates it in this workspace.",
            )
        )
        try:
            context = workspace.context_block(active_ws)
        except Exception:  # a prompt add-on must never stop the session
            logger.exception("Could not read the workspace context file")
            context = ""
        if context:
            blocks.append(("workspace_context", context))
    if facts:
        try:
            pinned = preferences.format_block(facts)
        except Exception:  # a prompt add-on must never stop the session
            logger.exception("Could not build the pinned facts block")
            pinned = ""
        if pinned:
            blocks.append(("pinned", pinned))
    return blocks


class HippoToolExecutor:
    """Callable ``tool_executor`` used by the Realtime audio client."""

    def __init__(
        self,
        *,
        registry: ToolRegistry | None = None,
        manager: McpClientManager | None = None,
        config: dict[str, Any] | None = None,
        auto_start: bool = True,
    ) -> None:
        self.config = config if config is not None else _load_config()
        self.manager = manager or McpClientManager()
        self.registry = registry or build_tool_registry(self.manager)
        MACRO_RUNNER.executor = self
        self.auto_start = auto_start
        self._start_lock = asyncio.Lock()
        self._started = False
        self._user_turns = 0
        self._pending: _PendingApproval | None = None
        self._last_transcript = ""
        self._last_transcript_at = 0.0
        self._last_draft_id: str | None = None
        self._last_draft_job: int | None = None
        self._event_cursor = 0
        self._jobs_cursor = ""
        self._jobs_seen: deque[str] = deque(maxlen=200)
        self._last_activity = time.monotonic()
        self._notice_busy_until = 0.0
        self._runner: Any = None
        self._event_task: asyncio.Task[None] | None = None
        # Notes the user has not heard yet, said at the next quiet moment.
        self._notices: list[str] = []
        # The live Realtime link, so a notice can make Hippo speak now.
        self._connection: Any = None
        # Desktop permission cards: events go to the GUI only for typed turns.
        self._event_sink: Any = None
        self._turn_origin = "voice"
        self._approval_waiters: dict[str, asyncio.Future[str]] = {}
        # Tool names with a permission card already waiting on screen, so a
        # repeated call cannot stack a second card for the same tool.
        self._pending_cards: dict[str, str] = {}
        # Keys of calls that already ran on a spoken yes, with their outcome,
        # so a model repeat is answered with the result instead of asking for
        # the same approval twice.
        self._recently_done: dict[tuple[Any, ...], tuple[float, str]] = {}
        # Tool calls running or blocked on an approval card. A notice may not
        # fire while one is in flight: the server rejects a response.create
        # with function_call_output_pending until the call's output arrives.
        self._inflight_tools = 0
        self._session_allowed: set[str] = set()
        # The prompt-budget breakdown is logged once per voice session start.
        self._prompt_budget_logged = False
        # Track the workspace HIPPO.md mtime so a mid-session edit is picked up
        # on the next tool call without a full session restart (P5 task 5).
        self._hippo_path: Path | None = None
        self._last_hippo_mtime: float | None = None
        # Spoken filler cues and turn timing, owned by this executor because
        # the audio client process holds the playback device and events.
        self._filler = filler_audio.FillerController(
            filler_audio.FillerSettings.from_config(self.config)
        )
        if manager is None:
            self._add_configured_servers()

    def _add_configured_servers(self) -> None:
        existing = {server.name for server in self.manager.servers()}
        for name, command, args in configured_servers(self.config):
            if name in existing:
                continue
            try:
                self.manager.add_server(
                    name,
                    command,
                    args,
                    # Server-level fallback for calls that pass no timeout.
                    # User tool calls override this per tool (_tool_timeout);
                    # internal status polling keeps the flat default.
                    request_timeout=REQUEST_TIMEOUT_SECONDS,
                )
            except ValueError:
                logger.warning("MCP server %s was already configured", name)

    # -- lifecycle --------------------------------------------------------
    async def start(self) -> dict[str, str]:
        """Start the MCP servers once. Safe to call from several tool calls."""
        if not self.auto_start:
            return {}
        async with self._start_lock:
            if self._started:
                return {}
            status = await self.manager.start()
            self._started = True
            failed = {name: state for name, state in status.items() if state != "ok"}
            if failed:
                logger.warning("Some MCP servers did not start: %s", failed)
            return status

    async def on_session_start(self) -> None:
        """Warm the servers, run the job queue and watch for new status."""
        self._pending = None
        self._pending_cards.clear()
        self._recently_done.clear()
        self._session_allowed.clear()
        self._prompt_budget_logged = False
        self._turn_origin = "voice"
        try:
            self._filler.on_session_start(self.config)
        except Exception:  # noqa: BLE001 - filler must never stop a session
            logger.exception("Could not start filler cues")
        try:
            await self.start()
            # Skip events from an earlier session: the browser page is gone and
            # a job that ended yesterday is not news.
            await self._sync_preview_events(prime=True)
            await self._sync_job_events(prime=True)
            await self._apply_pinned_instructions()
            await self._start_job_runner()
            self._start_event_poller()
        except Exception:
            logger.exception("Could not start the MCP tool servers")

    async def aclose(self) -> None:
        """Stop the child processes. A later reconnect can start them again."""
        task, self._event_task = self._event_task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        runner, self._runner = self._runner, None
        if runner is not None:
            try:
                await runner.stop()
            except Exception:
                logger.exception("Could not stop the background job runner")
        try:
            self._filler.on_session_end()
        except Exception:  # noqa: BLE001
            logger.exception("Could not stop filler cues")
        self._connection = None
        async with self._start_lock:
            self._started = False
            try:
                await self.manager.close()
            except Exception:
                logger.exception("Could not close the MCP tool servers")

    # -- status notices ---------------------------------------------------
    def on_connection(self, connection: Any) -> None:
        """Keep the live Realtime link so a status notice can be spoken."""
        self._connection = connection

    # -- spoken filler cues / timing --------------------------------------
    def set_playback(self, playback: Any) -> None:
        """Vendor hook: share the playback buffer (or worker commands)."""
        self._filler.set_playback(playback)

    def on_client_event(self, kind: str, **payload: Any) -> None:
        """Vendor hook: observe Realtime/playback/tool events for cues + timing."""
        self._filler.handle_event(str(kind or ""), payload)

    def on_muted(self, muted: bool) -> None:
        """Vendor hook: mic mute/pause must silence cues immediately."""
        self._filler.set_muted(bool(muted))

    def set_filler_enabled(self, enabled: bool) -> None:
        """Instant live toggle from Settings; config is persisted separately."""
        self._filler.set_enabled(bool(enabled))

    def filler_enabled(self) -> bool:
        return self._filler.enabled

    def reload_filler_config(self, config: dict[str, Any] | None = None) -> None:
        """Re-read filler settings (e.g. after a voice/TTS config change)."""
        self.config = config if isinstance(config, dict) else _load_config()
        self._filler.apply_config(self.config)

    # -- desktop permission cards -----------------------------------------
    def set_event_sink(self, sink: Any) -> None:
        """Give the executor a way to send tool events to the desktop GUI."""
        self._event_sink = sink

    def set_turn_origin(self, origin: str) -> None:
        """Mark the next turn as typed (GUI cards) or voice (spoken approvals)."""
        self._turn_origin = "typed" if str(origin or "").strip().lower() == "typed" else "voice"

    @staticmethod
    def _sink_wants_kwargs(sink: Any) -> bool:
        """True if *sink* follows the vendor ``emit(kind, **payload)`` contract.

        The realtime client installs its emitter (``emit(kind, **payload)``,
        which rebuilds ``{"type": kind, **payload}``) as the executor's event
        sink; a plain dict sink (``sink(event)``, e.g. a test's ``list.append``)
        takes the whole event. Detecting the form stops the event being wrapped
        twice into ``{"type": {...}}`` (issue #33).
        """
        try:
            parameters = inspect.signature(sink).parameters.values()
        except (TypeError, ValueError):
            return False
        return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters)

    def _emit_event(self, event: dict[str, Any]) -> None:
        sink = self._event_sink
        if not callable(sink):
            return
        event = dict(event)
        try:
            if self._sink_wants_kwargs(sink):
                # Vendor contract: emit(kind, **payload).
                kind = event.pop("type", None)
                sink(kind, **event)
            else:
                # Dict-style sink: sink(event).
                sink(event)
        except Exception:
            logger.exception("Could not send a tool event to the desktop GUI")

    @staticmethod
    def _safe_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
        """Key arguments for the card, with secret-looking values masked."""
        secret_key = re.compile(
            r"(pass(word|wd)?|secret|token|api[_-]?key|credential|authorization)",
            re.IGNORECASE,
        )
        safe: dict[str, Any] = {}
        for key, value in (arguments or {}).items():
            name = str(key)
            if secret_key.search(name):
                safe[name] = "••••"
            elif isinstance(value, str):
                safe[name] = _one_line(value, 300)
            elif value is None or isinstance(value, (bool, int, float)):
                safe[name] = value
            else:
                try:
                    safe[name] = _one_line(json.dumps(value, ensure_ascii=False, default=str), 300)
                except (TypeError, ValueError):
                    safe[name] = _one_line(str(value), 300)
        return safe

    async def _gui_approval_question(
        self, name: str, arguments: dict[str, Any]
    ) -> str:
        try:
            prompt = await self.registry.approval_question(name, arguments)
        except Exception:
            logger.exception("Could not build the approval question for %s", name)
            prompt = None
        text = str(prompt or f"Allow {name.replace('_', ' ')}?").strip()
        text = re.sub(
            r"\s+Say (?:yes or no|'[^']*' or cancel)\.?\s*$",
            "",
            text,
            flags=re.IGNORECASE,
        ).strip()
        return text or "Allow this tool to run?"

    @staticmethod
    def _wait_for_card_message(name: str) -> str:
        label = name.replace("_", " ")
        return (
            f"I already asked the user about {label}. Wait for their answer — "
            "do not call this tool again right now. Repeat the question and stop."
        )

    async def _ask_gui_approval(
        self, name: str, arguments: dict[str, Any], prompt: str, *, mandatory: bool
    ) -> str:
        approval_id = uuid.uuid4().hex
        loop = asyncio.get_running_loop()
        future: asyncio.Future[str] = loop.create_future()
        self._approval_waiters[approval_id] = future
        self._pending_cards[name] = approval_id
        self._filler.set_awaiting_approval(True)
        self._emit_event(
            {
                "type": "approval_requested",
                "approval_id": approval_id,
                "tool_name": name,
                "prompt": prompt,
                "arguments": self._safe_arguments(arguments),
                "mandatory": bool(mandatory),
                "ttl_seconds": int(APPROVAL_TTL_SECONDS),
            }
        )
        try:
            decision = await asyncio.wait_for(future, timeout=APPROVAL_TTL_SECONDS)
        except asyncio.TimeoutError:
            decision = "expired"
        except asyncio.CancelledError:
            self._emit_event(
                {
                    "type": "approval_resolved",
                    "approval_id": approval_id,
                    "tool_name": name,
                    "decision": "cancelled",
                    "mandatory": bool(mandatory),
                }
            )
            raise
        finally:
            self._approval_waiters.pop(approval_id, None)
            if self._pending_cards.get(name) == approval_id:
                self._pending_cards.pop(name, None)
            self._filler.set_awaiting_approval(False)
        # resolve_gui_approval already normalizes the decision; a timeout gives "expired".
        choice = decision
        if choice == "allow_session" and mandatory:
            # "Always" never weakens a mandatory gate.
            choice = "allow_once"
        self._emit_event(
            {
                "type": "approval_resolved",
                "approval_id": approval_id,
                "tool_name": name,
                "decision": choice,
                "mandatory": bool(mandatory),
            }
        )
        return choice

    def resolve_gui_approval(self, approval_id: str, decision: str) -> bool:
        """Answer one pending desktop permission card."""
        key = str(approval_id or "")
        future = self._approval_waiters.get(key)
        if future is None or future.done():
            return False
        choice = str(decision or "deny").strip().lower()
        if choice == "approve":
            choice = "allow_once"
        if choice not in {"allow_once", "allow_session", "deny", "expired"}:
            choice = "deny"
        future.set_result(choice)
        return True

    def on_response_started(self) -> None:
        """Hippo started to answer, so a notice must wait."""
        self._last_activity = time.monotonic()

    def on_response_done(self) -> None:
        """The answer ended; the next quiet poll may speak a notice."""
        self._last_activity = time.monotonic()
        self._notice_busy_until = 0.0

    def _idle(self) -> bool:
        now = time.monotonic()
        if now < self._notice_busy_until:
            return False
        return now - self._last_activity >= IDLE_QUIET_SECONDS

    # -- pinned preferences ------------------------------------------------
    def _instruction_blocks(self, facts: dict[str, str] | None = None) -> list[tuple[str, str]]:
        """Every named prompt block for the voice session, pinned facts excluded by default."""
        return instruction_blocks(self.config, facts)

    def _base_instructions(self) -> str:
        """The system prompt from configs/hippo.yaml, without the pinned block."""
        prompt, _stats = context_manager.build_prompt(self._instruction_blocks())
        return prompt

    def _hippo_path_now(self) -> Path | None:
        """The workspace HIPPO.md path, re-resolved each call (workspace may switch)."""
        try:
            active_ws = workspace.active_workspace()
        except Exception:  # a workspace read must never block a tool call
            return None
        if active_ws is None:
            return None
        try:
            return workspace.context_file(active_ws)
        except Exception:  # pragma: no cover - defensive
            return None

    async def _maybe_refresh_instructions(self) -> None:
        """Re-send session instructions if the workspace HIPPO.md changed since
        the last check, so a mid-session edit is picked up without restarting
        the voice session (P5 task 5). A missing or unchanged file is a no-op."""
        try:
            path = self._hippo_path_now()
        except Exception:  # pragma: no cover - defensive
            path = None
        mtime: float | None = None
        if path is not None:
            try:
                mtime = path.stat().st_mtime
            except OSError:
                mtime = None
        if path == self._hippo_path and mtime == self._last_hippo_mtime:
            return  # unchanged (including both absent)
        self._hippo_path = path
        self._last_hippo_mtime = mtime
        await self._apply_pinned_instructions()

    async def _apply_pinned_instructions(self) -> None:
        """Add the pinned facts to the session instructions, so compaction keeps them."""
        connection = self._connection
        if connection is None:
            return
        try:
            facts = preferences.load_pinned()
        except Exception:  # a broken preferences row must not stop the session
            logger.exception("Could not read the pinned facts")
            facts = {}
        instructions, stats = context_manager.build_prompt(self._instruction_blocks(facts))
        if not instructions.strip():
            return
        if not self._prompt_budget_logged:
            context_manager.record_prompt_budget("voice", stats)
            self._prompt_budget_logged = True
        try:
            await connection.send(
                {
                    "type": "session.update",
                    "session": {"type": "realtime", "instructions": instructions},
                }
            )
        except Exception:  # noqa: BLE001 - a closed link must not stop the loop
            logger.exception("Could not send the pinned facts to the session")

    def _tool_busy(self) -> bool:
        """True while a tool call is running or blocked on an approval card."""
        return self._inflight_tools > 0

    async def _announce(self, note: str) -> None:
        """Say a status line now if Hippo is quiet, else hold it for later."""
        if (
            self._connection is not None
            and self._idle()
            and not self._tool_busy()
            and await self._speak_notice(note)
        ):
            return
        self._notices.append(note)

    async def _flush_notices(self) -> None:
        """Say every held notice in one short line once Hippo is quiet again."""
        if (
            not self._notices
            or self._connection is None
            or not self._idle()
            or self._tool_busy()
        ):
            return
        note = " ".join(self._notices)
        self._notices.clear()
        if not await self._speak_notice(note):
            self._notices.insert(0, note)

    async def _speak_notice(self, note: str) -> bool:
        """Make Hippo say *note* now, instead of waiting for a tool call.

        The local model rejects a turn that has no user message, so the note
        goes in as a marked user item plus one ``response.create``. The answer
        starts without a spoken turn.
        Returns False when there is no live link, and the caller then holds the
        note for the next tool reply.
        """
        connection = self._connection
        if connection is None:
            return False
        try:
            await connection.send(
                {
                    "type": "conversation.item.create",
                    "item": {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {
                                "type": "input_text",
                                "text": f"[Automatic status notice, not from the user] {note}",
                            }
                        ],
                    },
                }
            )
            await connection.send(
                {
                    "type": "response.create",
                    "response": {
                        "instructions": (
                            "The last message is an automatic status notice. "
                            f"Tell the user this in one short sentence, then stop: {note} "
                            "Do not greet, do not ask a question, do not call a tool."
                        )
                    },
                }
            )
        except Exception:  # noqa: BLE001 - a closed link must not stop the loop
            logger.exception("Could not speak the status notice")
            return False
        # Hold further notices until this answer ends, or the server answers
        # ``conversation_already_has_active_response``.
        self._notice_busy_until = time.monotonic() + NOTICE_TIMEOUT_SECONDS
        self._last_activity = time.monotonic()
        logger.info("Spoke the status notice: %s", note)
        return True

    def _start_event_poller(self) -> None:
        if self._event_task is not None and not self._event_task.done():
            return
        self._event_task = asyncio.create_task(
            self._poll_status_events(), name="hippo-status-events"
        )

    async def _poll_status_events(self) -> None:
        """Notice a browser Send, an edit, or a finished background job."""
        while True:
            await asyncio.sleep(PREVIEW_POLL_SECONDS)
            try:
                await self._sync_preview_events()
                await self._sync_job_events()
                await self._flush_notices()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - a hiccup must not stop the loop
                logger.debug("The status poll failed", exc_info=True)

    async def _sync_preview_events(self, *, prime: bool = False) -> None:
        # Internal status polling, not a user-facing tool: keep the flat
        # default rather than a per-tool override.
        result = await self.manager.call(
            "email_preview_events",
            {"after_id": int(self._event_cursor)},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        if not result.get("ok"):
            return
        try:
            payload = json.loads(str(result.get("result") or ""))
        except (TypeError, ValueError):
            return
        if not isinstance(payload, dict):
            return
        try:
            self._event_cursor = max(self._event_cursor, int(payload.get("last_id") or 0))
        except (TypeError, ValueError):
            return
        if prime:
            return
        for event in payload.get("events") or []:
            if not isinstance(event, dict):
                continue
            kind = str(event.get("kind") or "")
            if str(event.get("source") or "") != "browser":
                continue
            recipient = str(event.get("recipient") or "the recipient")
            if kind == "sent":
                note = f"The user pressed Send on the browser page. The email to {recipient} is sent."
            elif kind == "edited":
                note = f"The user edited the draft in the browser. It now goes to {recipient}."
            else:
                continue
            logger.info("Email preview event: %s", note)
            await self._announce(note)

    async def _sync_job_events(self, *, prime: bool = False) -> None:
        """Speak one line for each background job that finished since the cursor."""
        # Internal status polling, not a user-facing tool: keep the flat
        # default rather than a per-tool override.
        result = await self.manager.call(
            "background_jobs_updates",
            {"since": self._jobs_cursor},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        if not result.get("ok"):
            return
        try:
            payload = json.loads(str(result.get("result") or ""))
        except (TypeError, ValueError):
            return
        if not isinstance(payload, dict):
            return
        cursor = str(payload.get("last_at") or "")
        if cursor > self._jobs_cursor:
            self._jobs_cursor = cursor
        if prime:
            for job in payload.get("jobs") or []:
                if isinstance(job, dict):
                    self._jobs_seen.append(str(job.get("id") or ""))
            return
        for job in payload.get("jobs") or []:
            if not isinstance(job, dict):
                continue
            job_id = str(job.get("id") or "")
            if job_id and job_id in self._jobs_seen:
                continue
            if job_id:
                self._jobs_seen.append(job_id)
            note = _job_note(job)
            if note is None:
                continue
            self._log_job_delay(job_id, job)
            logger.info("Job event: %s", note)
            await self._announce(note)

    @staticmethod
    def _log_job_delay(job_id: str, job: dict[str, Any]) -> None:
        """Log completion-to-notice delay, so issue #14 can be measured."""
        completed_at = str(job.get("completed_at") or "")
        if not completed_at:
            return
        try:
            done = datetime.fromisoformat(completed_at.replace("Z", "+00:00"))
            if done.tzinfo is None:
                done = done.replace(tzinfo=timezone.utc)
            delay_ms = max(0.0, (datetime.now(timezone.utc) - done).total_seconds() * 1000.0)
        except ValueError:
            return
        logger.info("Job notice delay_ms=%.0f job=%s", delay_ms, job_id)

    async def _start_job_runner(self) -> None:
        """Run the job queue in this process, so a queued search really runs."""
        if self._runner is not None:
            return
        from orchestrator.background_jobs import BackgroundJobRunner
        from orchestrator.job_handlers import register_default_handlers

        runner = BackgroundJobRunner(notify_on_completion=False, default_timeout_seconds=540)

        async def call_tool(name: str, args: dict[str, Any], timeout: float) -> dict[str, Any]:
            return await self.manager.call(name, args, timeout=timeout)

        register_default_handlers(runner, call_tool)
        self._runner = runner
        try:
            await runner.start()
        except Exception:
            logger.exception("Could not start the background job runner")

    def _with_notices(self, text: str) -> str:
        """Add a held status line to the next tool reply so the model can say it."""
        if not self._notices:
            return text
        note = " ".join(self._notices)
        self._notices.clear()
        return f"{text}\n\n{note} Tell the user this in one short sentence."

    # -- spoken approval --------------------------------------------------
    @staticmethod
    def _consent_for(name: str, text: str) -> bool:
        if name == EMAIL_SEND:
            return is_consent(text) or is_send_consent(text)
        if name == JOB_APPLY_CONFIRM:
            return is_consent(text) or is_apply_consent(text)
        return is_consent(text)

    def on_user_transcript(self, text: str) -> None:
        """Feed each final user transcript to the approval gate.

        Only the next one or two user turns may approve a pending call. A clear
        "no" cancels it; unrelated speech leaves it pending but does not approve.
        The transcript is also kept briefly so a draft's "send it" can approve
        the send in the same turn without asking the user a second time.
        """
        self._user_turns += 1
        self._turn_origin = "voice"
        self._last_transcript = text or ""
        self._last_transcript_at = time.monotonic()
        pending = self._pending
        if pending is None:
            self._filler.set_awaiting_approval(False)
            return
        if (
            self._user_turns - pending.turn > APPROVAL_MAX_TURNS
            or time.monotonic() - pending.created_at > APPROVAL_TTL_SECONDS
        ):
            logger.info("approval_expired tool=%s", pending.name)
            self._pending = None
            self._filler.set_awaiting_approval(False)
            return
        if is_denial(text):
            logger.info("approval_answered tool=%s outcome=denied", pending.name)
            logger.info("A pending tool approval was refused out loud")
            self._pending = None
            self._filler.set_awaiting_approval(False)
        elif pending.send_anyway:
            if is_send_anyway_consent(text):
                logger.info("approval_answered tool=%s outcome=approved", pending.name)
                logger.info("A pending send-anyway approval was spoken")
                pending.approved = True
                self._filler.set_awaiting_approval(False)
                self._schedule_auto_run(pending)
            else:
                self._reask_unclear(pending)
        elif self._consent_for(pending.name, text):
            logger.info("approval_answered tool=%s outcome=approved", pending.name)
            logger.info("A pending tool approval was spoken")
            pending.approved = True
            self._filler.set_awaiting_approval(False)
            self._schedule_auto_run(pending)
        else:
            self._reask_unclear(pending)

    def _reask_unclear(self, pending: "_PendingApproval") -> None:
        """Repeat a pending question once when the spoken answer is unclear."""
        if pending.reasked:
            return
        pending.reasked = True
        logger.info("approval_reasked tool=%s", pending.name)
        if self._connection is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if loop.is_closed():
            return
        loop.create_task(self._announce(pending.prompt))

    def _schedule_auto_run(self, pending: "_PendingApproval") -> None:
        """Run a consented call without waiting for the model to repeat it.

        A small model often answers the user's yes with text instead of
        re-calling the tool (measured 2026-12-20: doc_build never ran and the
        model claimed success). The user approved this exact call, so run it
        here and announce the outcome; a repeat call is answered from the
        recently-done guard instead of asking again.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # no running loop (tests): nothing to schedule
        if loop.is_closed():
            return
        loop.create_task(self._auto_run(pending))

    async def _auto_run(self, pending: "_PendingApproval") -> None:
        """Execute one consented pending call and announce the outcome."""
        if self._pending is not pending:
            return  # superseded or expired while the task was queued
        self._pending = None
        self._filler.set_awaiting_approval(False)
        # A spoken yes approves one call only.
        self._last_transcript = ""
        self._last_transcript_at = 0.0
        logger.info("Running the consented %s call automatically", pending.name)
        # Mark the call as running first: a model repeat while the call is
        # still executing must not re-ask (a slow tool and a fast model reply
        # can overlap, and re-asking could run the call twice).
        self._recently_done[pending.key] = (time.monotonic(), "")
        try:
            result = await self.registry.dispatch(
                pending.name, pending.arguments, approved=True
            )
        except Exception:  # noqa: BLE001 - a broken handler must not kill the task
            logger.exception("The consented %s call failed", pending.name)
            result = {"ok": False, "error": "Something went wrong."}
        self._recently_done[pending.key] = (
            time.monotonic(),
            _one_line(str(result.get("result") or result.get("error") or ""), 300),
        )
        if result.get("ok"):
            value = str(result.get("result") or "").strip()
            label = pending.name.replace("_", " ")
            note = f"Done: {_one_line(value, 160)}" if value else f"Done: {label}."
        else:
            note = (
                "I could not finish that: "
                f"{_one_line(str(result.get('error') or ''), 160)}"
            )
        await self._announce(note)

    def _recent_consent(self, name: str) -> bool:
        """True when the last user turn clearly approved *name*."""
        if not self._last_transcript:
            return False
        if time.monotonic() - self._last_transcript_at > APPROVAL_TTL_SECONDS:
            return False
        if name == EMAIL_SEND:
            return is_send_consent(self._last_transcript) or is_send_anyway_consent(
                self._last_transcript
            )
        if name == JOB_APPLY_CONFIRM:
            return is_apply_consent(self._last_transcript) or is_consent(self._last_transcript)
        if name in PREAPPROVE_TOOLS:
            return is_consent(self._last_transcript)
        return False

    def _matching_pending(self, name: str, arguments: dict[str, Any]) -> _PendingApproval | None:
        pending = self._pending
        if pending is None:
            return None
        if pending.name == name and pending.key == request_key(name, arguments):
            return pending
        return None

    async def _spoken_approval(
        self, name: str, arguments: dict[str, Any], *, recipient_unknown: bool = False
    ) -> tuple[bool, str | None]:
        """Voice path: wait for a spoken yes. Typed turns never use this."""
        approved = False
        # A call that already ran on a spoken yes is not approved twice: the
        # model repeating it gets the stored result instead of a second
        # question or a second run.
        key = request_key(name, arguments)
        done = self._recently_done.get(key)
        if done is not None:
            if time.monotonic() - done[0] > 60.0:
                self._recently_done.pop(key, None)
            else:
                logger.info("Refusing a repeat of the already-run %s call", name)
                if done[1]:
                    return False, (
                        "That call is already done — do not run it again. "
                        f"Its result was: {done[1]}. Tell the user this."
                    )
                return False, (
                    "That call is already running — do not run it again. "
                    "Wait for the result notice."
                )
        pending = self._pending
        if pending is not None and time.monotonic() - pending.created_at > APPROVAL_TTL_SECONDS:
            logger.info("approval_expired tool=%s", pending.name)
            self._pending = None
            pending = None
        if pending is not None and pending.name == name:
            if pending.approved and self._matching_pending(name, arguments) is not None:
                # The user answered yes for this exact call; run it now.
                approved = True
                self._pending = None
                # A spoken yes approves one call only: drop the transcript so
                # the same "yes" cannot pre-approve a later call in the TTL.
                self._last_transcript = ""
                self._last_transcript_at = 0.0
            elif not pending.approved:
                if self._matching_pending(name, arguments) is not None:
                    # The model repeated the exact call before the user answered.
                    logger.info("Holding the %s repeat; the user has not answered", name)
                    return False, pending.prompt
                # Same tool, new arguments, and the user has not answered yet.
                # Do not dispatch and do not replace the pending question: a
                # retry storm burned the whole model context on 2026-12-20.
                # Hold the original call and tell the model to wait.
                logger.info("Holding the %s call; the user has not answered", name)
                return False, self._wait_for_card_message(name)
            # An approved pending with different arguments is a genuinely new
            # call and needs its own approval: fall through to the dispatch.

        if not approved:
            tool = self.registry.get(name)
            if tool is not None and tool.preapprove_with_consent and self._recent_consent(name):
                # A "send it" approves the draft the user just heard about. An
                # older or unknown message ID falls back to the full question,
                # so a stale draft cannot ride in on an older yes.
                if name == EMAIL_SEND:
                    message_id = str(arguments.get("message_id") or "").strip()
                    if not message_id or message_id == self._last_draft_id:
                        if recipient_unknown and not is_send_anyway_consent(
                            self._last_transcript
                        ):
                            logger.info(
                                "Send approval held back: recipient of %s is not in the contacts",
                                message_id or self._last_draft_id,
                            )
                        else:
                            approved = True
                            # A spoken yes approves one call only.
                            self._last_transcript = ""
                            self._last_transcript_at = 0.0
                    else:
                        logger.info(
                            "Send approval held back: %s is not the latest draft %s",
                            message_id,
                            self._last_draft_id,
                        )
                elif name == JOB_APPLY_CONFIRM:
                    try:
                        number = int(arguments.get("job_number") or 0)
                    except (TypeError, ValueError):
                        number = 0
                    if number > 0 and number == self._last_draft_job:
                        approved = True
                        self._last_transcript = ""
                        self._last_transcript_at = 0.0
                    else:
                        logger.info(
                            "Apply approval held back: job %s is not the latest draft job %s",
                            arguments.get("job_number"),
                            self._last_draft_job,
                        )
                elif name in PREAPPROVE_TOOLS:
                    # The model asked the question out loud and the user
                    # answered with a clear yes in this turn; this call is the
                    # confirmation (the email draft's "send it" pattern).
                    approved = True
                    # A spoken yes approves one call only.
                    self._last_transcript = ""
                    self._last_transcript_at = 0.0
        if approved:
            self._filler.set_awaiting_approval(False)
        return approved, None

    # -- mcplink gateway ----------------------------------------------------
    @staticmethod
    def _compact_args(parameters: dict[str, Any]) -> str:
        props = parameters.get("properties") or {}
        if not props:
            return "none"
        required = set(parameters.get("required") or ())
        parts: list[str] = []
        for prop_name, rule in props.items():
            rule = rule if isinstance(rule, dict) else {}
            ptype = str(rule.get("type") or "any")
            star = "*" if prop_name in required else ""
            enum_vals = rule.get("enum")
            if isinstance(enum_vals, list) and enum_vals and len(enum_vals) <= 6:
                ptype = "|".join(str(v) for v in enum_vals)
            parts.append(f"{prop_name}{star}:{ptype}")
        return ", ".join(parts)

    def _enabled_tool_entries(self) -> list[dict[str, Any]]:
        if not _tools_master_enabled():
            return []
        try:
            disabled_servers = {
                str(name)
                for name, override in tool_settings.server_overrides().items()
                if override.get("enabled") is False
            }
        except Exception:  # noqa: BLE001 - a settings hiccup must not break search
            disabled_servers = set()
        entries: list[dict[str, Any]] = []
        for tool_name in self.registry.names():
            tool = self.registry.get(tool_name)
            if tool is None:
                continue
            server = TOOL_SERVERS.get(tool_name)
            if server and server in disabled_servers:
                continue
            override = _tool_override(tool_name)
            if override.get("enabled") is False:
                continue
            entries.append({
                "name": tool_name,
                "category": tool.category or "general",
                "server": tool.category or "general",
                "description": str(override.get("description") or tool.description or ""),
                "keywords": str(override.get("keywords") or ""),
                "parameters": tool.parameters or {},
                "requires_approval": tool.requires_approval or override.get("approval_policy") == "always",
            })
        return entries

    async def _execute_mcplink(self, arguments: dict[str, Any]) -> str:
        """Dispatch the single mcplink meta-tool the model is shown.

        ``search``/``list``/``describe`` read the internal registry; ``execute``
        hands the real tool back to :meth:`execute` so spoken approvals, prompts,
        notices and MCP routing behave exactly as they did before mcplink.
        """
        raw_action = str(arguments.get("action") or "").strip().lower()
        action_aliases = {
            "call": "execute", "run": "execute", "invoke": "execute",
            "find": "search", "lookup": "search",
            "schema": "describe", "info": "describe", "inspect": "describe",
            "all": "list", "ls": "list",
        }
        action = action_aliases.get(raw_action, raw_action)
        if action == "search":
            query = str(
                arguments.get("query")
                or arguments.get("keyword")
                or arguments.get("q")
                or ""
            )
            return self._mcplink_search(query)
        if action == "list":
            return self._mcplink_list()
        if action == "describe":
            name = str(
                arguments.get("name")
                or arguments.get("tool")
                or arguments.get("tool_name")
                or ""
            )
            return self._mcplink_describe(name)
        if action == "execute":
            tool_name = str(
                arguments.get("name")
                or arguments.get("tool")
                or arguments.get("tool_name")
                or ""
            ).strip()
            if not tool_name:
                return "Which tool should I run? Search for it with action 'search' first."
            if tool_name == MCP_LINK:
                return "mcplink is the gateway itself; name a real tool to execute."
            if not _is_tool_enabled(tool_name):
                return f"The tool '{tool_name}' is turned off in Settings."
            if self.registry.get(tool_name) is None:
                return (
                    f"I don't have a tool named '{tool_name}'.\n"
                    + self._mcplink_search(tool_name.replace("_", " "))
                )
            raw_args = arguments.get("arguments")
            if raw_args is None:
                raw_args = arguments.get("args")
            if raw_args is None:
                raw_args = arguments.get("parameters")
            if isinstance(raw_args, str):
                try:
                    raw_args = json.loads(raw_args)
                except ValueError:
                    return (
                        "Tool arguments must be valid JSON object. "
                        f"Call describe on '{tool_name}' to check its arguments."
                    )
            tool_args = raw_args if isinstance(raw_args, dict) else {}
            return await self.execute(tool_name, tool_args)
        return (
            "Unknown mcplink action. Use 'search' to find a tool, 'list' to see them "
            "all, 'describe' for one tool's arguments, or 'execute' to run a tool."
        )

    def _mcplink_search(self, query: str) -> str:
        if not _tools_master_enabled():
            return "All tools are currently turned off in Settings -> Tools."
        text, scored = tool_search.rank_tools(query, self._enabled_tool_entries())
        if not text:
            return self._mcplink_list()
        top = scored[:6]
        if not top:
            return (
                f"No enabled tools match '{query}'. Try broader words or use action 'list' "
                "to see every category."
            )
        lines = [f"Tools matching '{query}' (* = required arg):"]
        for _score, entry in top:
            approval = " [asks approval]" if entry["requires_approval"] else ""
            description = _one_line(entry["description"], 120)
            args_line = self._compact_args(entry["parameters"])
            lines.append(
                f"- {entry['name']} ({entry['category']}){approval}: {description} | args: {args_line}"
            )
        lines.append(
            "Next: call mcplink with action 'execute', exact 'name', and "
            "matching 'arguments' now. Use 'describe' only if an argument is "
            "unclear. Do not repeat the search."
        )
        return "\n".join(lines)

    def _mcplink_list(self) -> str:
        if not _tools_master_enabled():
            return "All tools are currently turned off in Settings -> Tools."
        entries = self._enabled_tool_entries()
        if not entries:
            return "No tools are enabled right now."
        by_category: dict[str, list[str]] = {}
        for entry in entries:
            by_category.setdefault(entry["category"], []).append(entry["name"])
        lines = [f"{len(entries)} enabled tools:"]
        for category in sorted(by_category):
            lines.append(f"[{category}] " + ", ".join(sorted(by_category[category])))
        lines.append("Use action 'search' or 'describe' for argument details, then 'execute'.")
        return "\n".join(lines)

    def _mcplink_describe(self, name: str) -> str:
        name = name.strip()
        if not name:
            return self._mcplink_list()
        tool = self.registry.get(name)
        if tool is None:
            close = difflib.get_close_matches(name, self.registry.names(), n=3)
            if close:
                return f"I don't have a tool named '{name}'. Did you mean: {', '.join(close)}?"
            return (
                f"I don't have a tool named '{name}'. Use action 'search' or 'list' "
                "to find the right one."
            )
        parameters = tool.parameters or {}
        properties = parameters.get("properties") or {}
        required = set(parameters.get("required") or ())
        arg_lines: list[str] = []
        for prop_name, rule in properties.items():
            rule = rule if isinstance(rule, dict) else {}
            prop_type = str(rule.get("type") or "string")
            prop_desc = str(rule.get("description") or "").strip()
            need = "required" if prop_name in required else "optional"
            suffix = f": {prop_desc}" if prop_desc else ""
            arg_lines.append(f"  - {prop_name} ({prop_type}, {need}){suffix}")
        lines = [
            f"Tool: {name}",
            f"What it does: {_one_line(tool.description or '', 300)}",
            "Arguments:",
        ]
        lines.extend(arg_lines if arg_lines else ["  (no arguments)"])
        if tool.requires_approval:
            lines.append("This tool asks the user to confirm out loud before it runs.")
        lines.append(f"Run it with action 'execute', name '{name}', and those arguments.")
        return "\n".join(lines)

    # -- execution --------------------------------------------------------
    async def execute(self, name: str, arguments: dict[str, Any] | None = None) -> str:
        arguments = dict(arguments or {})
        if name == MCP_LINK:
            return await self._execute_mcplink(arguments)
        await self.start()
        if not _is_tool_enabled(name):
            return f"The tool '{name}' is disabled in Settings."
        override = _tool_override(name)
        force_approval = override.get("approval_policy") == "always"

        # A send to an address that is not a saved contact asks for "send anyway".
        recipient_unknown = False
        if name == EMAIL_SEND:
            status = await self.manager.call(
                "email_contact_status",
                {"message_id": str(arguments.get("message_id") or "").strip()},
                timeout=_tool_timeout("email_contact_status") or REQUEST_TIMEOUT_SECONDS,
            )
            recipient_unknown = bool(
                status.get("ok")
                and str(status.get("result") or "").strip().lower().startswith("unknown")
            )

        approved = False
        tool = self.registry.get(name)
        gui_turn = self._turn_origin == "typed" and callable(self._event_sink)
        if gui_turn and tool is not None and (tool.requires_approval or force_approval):
            if name in self._session_allowed:
                approved = True
            elif name in self._pending_cards:
                # A permission card for this tool is already on screen. The
                # model repeated the call before the user answered; stacking a
                # second card would flash the chat and burn context.
                return self._wait_for_card_message(name)
            else:
                question = await self._gui_approval_question(name, arguments)
                mandatory = name in tool_settings.MANDATORY_APPROVAL_TOOLS
                decision = await self._ask_gui_approval(
                    name, arguments, question, mandatory=mandatory
                )
                if decision == "deny":
                    logger.info("Tool %s denied in the desktop permission card", name)
                    return GUI_APPROVAL_DENIED
                if decision == "expired":
                    logger.info("Tool %s approval expired in the desktop permission card", name)
                    return GUI_APPROVAL_EXPIRED
                approved = True
                if decision == "allow_session" and not mandatory:
                    self._session_allowed.add(name)
        elif not gui_turn:
            # Voice turns keep the spoken approval path.
            approved, pending_reply = await self._spoken_approval(
                name, arguments, recipient_unknown=recipient_unknown
            )
            if pending_reply is not None:
                return pending_reply

        result = await self.registry.dispatch(name, arguments, approved=approved)
        if name == "preference_save" and result.get("ok"):
            # Make the new fact active for the rest of this session at once.
            await self._apply_pinned_instructions()
        if name == "personalize_set" and result.get("ok"):
            # The profile block is part of the session instructions now.
            await self._apply_pinned_instructions()
        if name == "email_draft" and result.get("ok"):
            match = DRAFT_ID.search(str(result.get("result") or ""))
            if match:
                self._last_draft_id = match.group(1)
        if name == JOB_APPLY_DRAFT and result.get("ok"):
            try:
                number = int(arguments.get("job_number") or 0)
            except (TypeError, ValueError):
                number = 0
            if number > 0:
                self._last_draft_job = number
        if not result.get("ok"):
            logger.info("Tool %s failed: %s", name, str(result.get("error") or "")[:120])
        else:
            logger.info("Tool %s ok: %s", name, str(result.get("result") or "")[:120])
        if result.get("approval_required"):
            prompt = str(result.get("error") or "I need your approval first.")
            self._pending = _PendingApproval(
                name=name,
                key=request_key(name, arguments),
                prompt=prompt,
                turn=self._user_turns,
                created_at=time.monotonic(),
                send_anyway=(name == EMAIL_SEND and recipient_unknown),
                arguments=dict(arguments),
            )
            self._filler.set_awaiting_approval(True)
            logger.info("approval_asked tool=%s", name)
            return prompt
        if result.get("ok"):
            value = result.get("result")
            return self._with_notices("" if value is None else str(value))
        return self._with_notices(
            str(result.get("error") or "Something went wrong. Let me try again.")
        )

    async def __call__(self, name: str, arguments: dict[str, Any]) -> str:
        # Pick up a mid-session HIPPO.md edit on the next tool call without a
        # full session restart (P5 task 5). A stat() per tool call is cheap;
        # instructions are only re-sent when the mtime actually changed.
        await self._maybe_refresh_instructions()
        # Count the call while it runs (the audio client invokes the executor
        # as a callable). Measured 2026-12-20: a poller notice fired a
        # response.create while a GUI approval card was blocking the call and
        # the server rejected it with function_call_output_pending.
        self._inflight_tools += 1
        try:
            return await self.execute(name, arguments)
        finally:
            self._inflight_tools -= 1


# The audio client calls this object and also uses its optional lifecycle hooks.
execute_tool = HippoToolExecutor()
