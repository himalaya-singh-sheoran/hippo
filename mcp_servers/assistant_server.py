#!/usr/bin/env python3
"""Assistant MCP server over stdio: personalization, suggestions, Hinglish.

- ``personalize_set`` / ``personalize_get`` store the explicit style
  preferences (tone, detail level, language, address, interests, briefing
  time, suggestions on/off) in the ``assistant_profile`` table of
  ``data/hippo.db``. The workbench and voice prompts add a compact block from
  these values; see :mod:`orchestrator.assistant`.
- ``suggestion_list`` / ``suggestion_dismiss`` show and hide the deterministic
  local hints (failed jobs, stale applications, stuck jobs, expense gaps).
  Hippo never brings a hint up unprompted; the prompt block allows at most
  one mention, only when relevant.
- ``hinglish_normalize`` is a transparent view of the romanized-Hindi
  normalizer that tool search uses, so "kharcha dikhao" can find the expense
  tools. It changes nothing by itself.

Everything is local; no approval gate, no network.
Only JSON-RPC replies go to stdout; stdout is the MCP channel.
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from orchestrator import assistant, hinglish  # noqa: E402

logger = logging.getLogger("hippo.assistant_server")


class AssistantToolError(Exception):
    """A refusal the user can hear as one short sentence."""


def personalize_set(args: dict[str, Any]) -> str:
    field = str(args.get("field") or "").strip()
    if not field:
        raise AssistantToolError(
            "Tell me which preference to set: tone, detail_level, language, "
            "address_as, interests, briefing_time or suggestions_enabled."
        )
    try:
        profile = assistant.set_field(field, args.get("value"))
    except assistant.AssistantError as exc:
        raise AssistantToolError(str(exc)) from exc
    key = field.strip().lower()
    value = profile.get(key, "")
    if key == "suggestions_enabled":
        return f"Suggestions are now {'on' if value == 'true' else 'off'}."
    return f"Saved. Your {key} is now {value}."


def personalize_get(args: dict[str, Any]) -> str:
    del args
    profile = assistant.get_profile()
    if not profile:
        return (
            "I don't have an assistant profile yet. You can set tone, "
            "detail_level, language, address_as, interests, briefing_time or "
            "suggestions_enabled."
        )
    parts = [f"{key}: {value}" for key, value in sorted(profile.items())]
    return "Your assistant profile — " + "; ".join(parts) + "."


def suggestion_list(args: dict[str, Any]) -> str:
    try:
        limit = int(args.get("limit") or 3)
    except (TypeError, ValueError):
        limit = 3
    limit = max(1, min(10, limit))
    if not assistant.suggestions_enabled():
        return "Suggestions are turned off in your assistant profile."
    items = assistant.candidates(limit)
    if not items:
        return "No hints right now. Your local data is up to date."
    listed = " | ".join(f"[{item.id}] {item.text}" for item in items)
    return f"Active hints: {listed}"


def suggestion_dismiss(args: dict[str, Any]) -> str:
    wanted = str(args.get("id") or "").strip()
    if not wanted:
        raise AssistantToolError("Tell me which hint to hide, as shown by suggestion_list.")
    try:
        removed = assistant.dismiss(wanted)
    except assistant.AssistantError as exc:
        raise AssistantToolError(str(exc)) from exc
    if not removed:
        return f"I don't have a hint with the id {wanted}."
    return "Hidden that hint. I will not mention it again."


def hinglish_normalize(args: dict[str, Any]) -> str:
    text = str(args.get("text") or "")
    if not text.strip():
        raise AssistantToolError("Tell me the words to normalize.")
    result = hinglish.normalize(text)
    return json.dumps(result.to_dict(), ensure_ascii=False)


HANDLERS: dict[str, Callable[[dict[str, Any]], str]] = {
    "personalize_set": personalize_set,
    "personalize_get": personalize_get,
    "suggestion_list": suggestion_list,
    "suggestion_dismiss": suggestion_dismiss,
    "hinglish_normalize": hinglish_normalize,
}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "personalize_set",
        "description": (
            "Set one explicit assistant preference: tone (warm, concise, detailed, "
            "formal), detail_level (short, balanced, long), language (english or "
            "hinglish), address_as (what to call the user), interests (comma list), "
            "briefing_time (24-hour like 07:30) or suggestions_enabled (true/false). "
            "Use it when the user states how they like answers."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "field": {"type": "string", "description": "The preference field"},
                "value": {"type": "string", "description": "The value for that field"},
            },
            "required": ["field", "value"],
            "additionalProperties": False,
        },
    },
    {
        "name": "personalize_get",
        "description": "Read back the saved assistant profile (style preferences only).",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "suggestion_list",
        "description": (
            "List the active proactive hints from local data (failed jobs, stale "
            "applications, stuck jobs, expense gaps) with their ids. Mention at most "
            "one, only when relevant, and never unprompted."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"limit": {"type": "integer", "description": "How many hints, 1-10"}},
            "additionalProperties": False,
        },
    },
    {
        "name": "suggestion_dismiss",
        "description": "Hide one hint by its id from suggestion_list so it is not shown again.",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string", "description": "The hint id"}},
            "required": ["id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "hinglish_normalize",
        "description": (
            "Show how romanized Hindi mixed with English (Hinglish) maps to plain "
            "English words, for example 'kharcha dikhao' to 'expense show'. Tool "
            "search already uses this mapping; call it only to explain or check it."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string", "description": "The words to normalize"}},
            "required": ["text"],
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
    except AssistantToolError as exc:
        return _fail(str(exc))
    except Exception:  # a tool must never kill the server
        logger.exception("Assistant tool %s failed", name)
        return _fail("Something went wrong with the assistant settings. Let me try again.")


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
                "serverInfo": {"name": "hippo-assistant", "version": "1.0"},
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
