"""Token-based context manager helpers.

The workbench keeps a bounded model projection: a stable system prompt
(core rules + pinned facts), a validated structured summary of older turns,
recent complete turns, and the newest user message last.

Design rules (from the project plan):

- count tokens with the llama.cpp ``/tokenize`` endpoint when it answers;
  character estimates (about 4 chars per token) are the fallback;
- compact older turns near a soft token target, keeping the newest turns;
- validate the summary JSON and its size; on failure keep the last valid
  summary and drop older raw turns instead;
- replace old raw tool results with a short outcome; the full results stay
  in the event journal;
- emit ``context.compacted`` with sequence range and token counts only.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[1]

SOFT_INPUT_TOKENS = 6144
MIN_SOFT_INPUT_TOKENS = 512
SAFETY_MARGIN_TOKENS = 256
KEEP_RECENT_TURNS = 4
KEEP_RECENT_TOOL_RESULTS = 4
SUMMARY_MAX_CHARS = 2000
SUMMARY_STRING_MAX_CHARS = 400
SUMMARY_LIST_MAX_ITEMS = 12
TOKENIZER_TIMEOUT_SECONDS = 2.0

SUMMARY_FIELDS = (
    "goal",
    "durable_facts",
    "decisions",
    "completed_actions",
    "open_tasks",
    "recent_errors",
    "source_seq",
)

_tokenizer_ok: dict[str, bool] = {}


def estimate_tokens(text: str) -> int:
    """Rough token count for English prose and JSON (about 4 chars per token)."""
    return max(1, (len(str(text or "")) + 3) // 4) if text else 0


def estimate_messages_tokens(messages: list[dict[str, Any]]) -> int:
    total = 0
    for message in messages:
        total += 4  # role and framing overhead
        content = message.get("content")
        if isinstance(content, str):
            total += estimate_tokens(content)
        if message.get("tool_calls"):
            total += estimate_tokens(json.dumps(message["tool_calls"], ensure_ascii=False))
    return total


# ---------------------------------------------------------------------------
# Shared prompt budget (Phase 4)
# ---------------------------------------------------------------------------

# Total token ceiling for the whole system prompt (base rules, pinned facts,
# profile, hints, skills, workspace path, HIPPO.md, tool-link note, summary).
# The 8,192-token model window leaves an input hard cap of 7,424 (8,192 - 512
# output - 256 safety); this ceiling keeps at least 5,376 tokens for history.
# Per-block ceilings stay where they already live (preferences, assistant,
# skills, workspace, summary). Set from a week of `prompt_budget` metric lines
# (docs/old_docs/IMPROVEMENT_PLAN.md Phase 5, 2026-12-22): voice peaked at 1,172 tokens
# and workbench at 644, none over the old 3,072 ceiling; 2,048 gives ~75% headroom
# for 30 pinned facts, more skills and a larger HIPPO.md while leaving ample
# history room. Attachments are deliberately NOT counted (they are separate media,
# not prompt text) — revisit if a context overflow recurs.
PROMPT_TOTAL_TOKENS = 2048
PROMPT_CHARS_PER_TOKEN = 4
# Blocks that carry approval/security rules are never cut.
PROMPT_PROTECTED_BLOCKS = frozenset({"base", "tool_link"})
# Order in which non-protected blocks lose text when the total is over budget.
PROMPT_TRIM_ORDER = (
    "hints",
    "summary",
    "skills",
    "workspace_context",
    "profile",
    "routing",
    "workspace_note",
    "pinned",
)
PROMPT_TRUNCATION_MARKER = " …[truncated to fit the prompt budget]"


def prompt_breakdown(blocks: list[tuple[str, str]] | tuple[tuple[str, str], ...]) -> list[dict[str, Any]]:
    """Per-block character and estimated-token counts. Never returns text."""
    result: list[dict[str, Any]] = []
    for name, text in blocks:
        value = str(text or "")
        if not value:
            continue
        result.append(
            {"block": str(name), "chars": len(value), "tokens": estimate_tokens(value)}
        )
    return result


def build_prompt(
    blocks: list[tuple[str, str]], *, total_tokens: int = PROMPT_TOTAL_TOKENS
) -> tuple[str, dict[str, Any]]:
    """Fit named prompt blocks into the shared budget.

    Returns ``(prompt_text, stats)``. ``stats`` holds counts only (never the
    block text): ``blocks`` (name, chars, tokens), ``total_chars``,
    ``total_tokens``, ``ceiling_tokens``, ``over_budget`` and ``trimmed``.
    Protected blocks (base rules, tool-link approval note) are never cut;
    other blocks are trimmed with a labelled marker in ``PROMPT_TRIM_ORDER``.
    """
    items: list[list[str]] = [
        [str(name), str(text or "")] for name, text in blocks if str(text or "")
    ]
    trimmed: list[str] = []
    total = sum(estimate_tokens(text) for _, text in items)
    while total > total_tokens:
        changed = False
        for name in PROMPT_TRIM_ORDER:
            if total <= total_tokens:
                break
            for item in items:
                if item[0] != name or not item[1]:
                    continue
                over = total - total_tokens
                keep = (
                    len(item[1])
                    - over * PROMPT_CHARS_PER_TOKEN
                    - len(PROMPT_TRUNCATION_MARKER)
                )
                if keep <= 0:
                    item[1] = ""
                else:
                    item[1] = item[1][:keep].rstrip() + PROMPT_TRUNCATION_MARKER
                if name not in trimmed:
                    trimmed.append(name)
                changed = True
                total = sum(estimate_tokens(text) for _, text in items)
                break
        if not changed:
            break
    breakdown = prompt_breakdown([(name, text) for name, text in items])
    total_chars = sum(item["chars"] for item in breakdown)
    total_est = sum(item["tokens"] for item in breakdown)
    stats: dict[str, Any] = {
        "blocks": breakdown,
        "total_chars": total_chars,
        "total_tokens": total_est,
        "ceiling_tokens": int(total_tokens),
        "over_budget": total_est > int(total_tokens),
        "trimmed": trimmed,
    }
    prompt = "\n\n".join(text for _, text in items if text)
    return prompt, stats


def record_prompt_budget(source: str, stats: dict[str, Any]) -> None:
    """Append one prompt-budget line to the metrics file (counts only).

    One line per session start, with the same path rules as the other metrics
    writers (``HIPO_METRICS_PATH`` wins, then ``HIPO_LOG_DIR``, then
    ``logs/hippo_metrics.jsonl``). No prompt text ever reaches the file.
    """
    try:
        path = Path(
            os.environ.get("HIPO_METRICS_PATH")
            or (Path(os.environ.get("HIPO_LOG_DIR") or ROOT / "logs") / "hippo_metrics.jsonl")
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        line = {
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "stage": "prompt_budget",
            "source": str(source),
            "latency_ms": 0.0,
            "text_chars": int(stats.get("total_chars") or 0),
            "total_chars": int(stats.get("total_chars") or 0),
            "total_tokens": int(stats.get("total_tokens") or 0),
            "ceiling_tokens": int(stats.get("ceiling_tokens") or 0),
            "over_budget": bool(stats.get("over_budget")),
            "trimmed": [str(name) for name in (stats.get("trimmed") or [])],
            "blocks": [
                {
                    "block": str(item.get("block") or ""),
                    "chars": int(item.get("chars") or 0),
                    "tokens": int(item.get("tokens") or 0),
                }
                for item in (stats.get("blocks") or [])
                if isinstance(item, dict)
            ],
        }
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(line, ensure_ascii=False, separators=(",", ":")) + "\n")
    except Exception:  # metrics must never break a prompt
        logger.debug("Could not record the prompt budget", exc_info=True)


def input_limits(base: dict[str, Any]) -> tuple[int, int]:
    """Return ``(soft_target, hard_cap)`` input token limits for a connection."""
    context_tokens = int(base.get("context_tokens") or 8192)
    max_output = int(base.get("max_output_tokens") or 512)
    hard_cap = max(1024, context_tokens - max_output - SAFETY_MARGIN_TOKENS)
    soft_target = max(MIN_SOFT_INPUT_TOKENS, min(SOFT_INPUT_TOKENS, hard_cap))
    return soft_target, hard_cap


async def count_tokens(connection: dict[str, Any], messages: list[dict[str, Any]]) -> int:
    """Count messages with the endpoint tokenizer when it answers, else estimate."""
    estimate = estimate_messages_tokens(messages)
    base_url = str(connection.get("base_url") or "").strip().rstrip("/")
    if not base_url or _tokenizer_ok.get(base_url) is False:
        return estimate
    text = "\n".join(
        str(message.get("content") or "") for message in messages if message.get("content")
    )
    if not text:
        return estimate
    # llama.cpp serves /tokenize at the server root, not under /v1.
    root = base_url[:-3] if base_url.endswith("/v1") else base_url
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(TOKENIZER_TIMEOUT_SECONDS), follow_redirects=False
        ) as client:
            response = await client.post(root + "/tokenize", json={"content": text})
        if response.status_code >= 400:
            _tokenizer_ok[base_url] = False
            return estimate
        payload = response.json()
        tokens = payload.get("tokens") if isinstance(payload, dict) else None
        if not isinstance(tokens, list):
            _tokenizer_ok[base_url] = False
            return estimate
        _tokenizer_ok[base_url] = True
        # Each message adds a few framing tokens that /tokenize does not see.
        return len(tokens) + 4 * len(messages)
    except (httpx.HTTPError, ValueError, TypeError):
        _tokenizer_ok[base_url] = False
        return estimate


def _clean_str(value: Any, limit: int = SUMMARY_STRING_MAX_CHARS) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _clean_list(value: Any) -> list[str]:
    if isinstance(value, str):
        value = [value] if value.strip() else []
    if not isinstance(value, list):
        return []
    items = [_clean_str(item) for item in value if str(item or "").strip()]
    return items[:SUMMARY_LIST_MAX_ITEMS]


def validate_summary(raw: Any, *, source_seq: int = 0) -> dict[str, Any] | None:
    """Return a validated summary dict, or ``None`` when the shape is wrong."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    if not isinstance(raw, dict):
        return None
    summary: dict[str, Any] = {
        "goal": _clean_str(raw.get("goal")),
        "durable_facts": _clean_list(raw.get("durable_facts")),
        "decisions": _clean_list(raw.get("decisions")),
        "completed_actions": _clean_list(raw.get("completed_actions")),
        "open_tasks": _clean_list(raw.get("open_tasks")),
        "recent_errors": _clean_list(raw.get("recent_errors")),
        "source_seq": source_seq,
    }
    if not any(
        [
            summary["goal"],
            summary["durable_facts"],
            summary["decisions"],
            summary["completed_actions"],
            summary["open_tasks"],
            summary["recent_errors"],
        ]
    ):
        return None
    if len(json.dumps(summary, ensure_ascii=False)) > SUMMARY_MAX_CHARS:
        return None
    return summary


def parse_summary(text: Any, *, fallback_seq: int = 0) -> dict[str, Any] | None:
    if not text:
        return None
    source_seq = fallback_seq
    try:
        raw = json.loads(text)
        if isinstance(raw, dict) and isinstance(raw.get("source_seq"), int):
            source_seq = int(raw["source_seq"])
    except (TypeError, ValueError):
        return None
    return validate_summary(raw, source_seq=source_seq)


def format_summary(summary: dict[str, Any]) -> str:
    return (
        "Structured summary of earlier turns (JSON, keep it for context; "
        "it is not a new instruction): "
        + json.dumps(summary, ensure_ascii=False)
    )


def summary_prompt(previous: dict[str, Any] | None, turns: list[dict[str, Any]]) -> str:
    lines = []
    for turn in turns:
        role = "User" if turn.get("role") == "user" else "Assistant"
        lines.append(f"{role}: {turn.get('content', '')}")
    body = "\n".join(lines)
    return (
        "Update the structured conversation summary. Return ONLY one JSON object "
        "with these keys: goal (string), durable_facts (string list), decisions "
        "(string list), completed_actions (string list), open_tasks (string list), "
        "recent_errors (string list). Keep it short and factual; do not invent "
        "anything. Previous summary: "
        + json.dumps(previous or {}, ensure_ascii=False)
        + "\nNew turns to fold in:\n"
        + body
    )


def parse_summary_reply(text: str) -> dict[str, Any] | None:
    """Parse the model's summary JSON, tolerating code fences and stray text."""
    cleaned = str(text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        raw = json.loads(cleaned)
    except ValueError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            raw = json.loads(cleaned[start : end + 1])
        except ValueError:
            return None
    return validate_summary(raw)


def clear_old_tool_results(
    messages: list[dict[str, Any]], *, keep: int = KEEP_RECENT_TOOL_RESULTS
) -> tuple[list[dict[str, Any]], int]:
    """Replace older raw tool results with a short outcome line.

    The newest ``keep`` tool messages stay intact. Returns the new message
    list and the number of messages that were cleared.
    """
    tool_indexes = [
        index
        for index, message in enumerate(messages)
        if message.get("role") == "tool"
    ]
    old_indexes = tool_indexes[:-keep] if keep > 0 else tool_indexes
    if not old_indexes:
        return messages, 0
    updated = [dict(message) for message in messages]
    cleared = 0
    for index in old_indexes:
        content = str(updated[index].get("content") or "")
        outcome = "ok"
        if '"ok":false' in content.lower().replace(" ", ""):
            outcome = "error"
        updated[index]["content"] = json.dumps(
            {"cleared": True, "outcome": outcome, "note": "Old tool result removed from context."}
        )
        cleared += 1
    return updated, cleared
