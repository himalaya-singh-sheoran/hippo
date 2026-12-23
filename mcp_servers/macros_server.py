#!/usr/bin/env python3
"""Voice macros MCP server over stdio: save, list, edit and share macros.

A macro is a named list of tool steps stored as one JSON file under
``data/macros`` (override with ``HIPO_MACROS_DIR``). ``macro_run`` lives in the
voice layer, not here, because playing the steps back needs the tool registry
and its approval gates. This server only manages the files, so storage stays
shared between processes and safe to inspect.

Sandbox rule: ``orchestrator.macros.BLOCKED_TOOLS`` lists the tools a macro may
never contain — the ones that need spoken approval, the internal helpers and
``macro_run`` itself. ``macro_create`` and ``macro_edit`` refuse them, so a
macro can only chain tools that run without a spoken yes.

Only JSON-RPC replies go to stdout; stdout is the MCP channel.
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from orchestrator import macros  # noqa: E402

logger = logging.getLogger("hippo.macros")

TOOLS: list[dict[str, Any]] = [
    {
        "name": "macro_create",
        "description": (
            "Save a voice macro: a short name, one-line description and 1-12 steps. "
            "Each step is {\"tool\": name, \"args\": {…}} and must be a tool that needs "
            "no spoken approval — sending mail, fetching pages and applying to jobs are refused."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Spoken name, for example morning routine"},
                "description": {"type": "string", "description": "One line about what it does"},
                "steps": {
                    "type": "array",
                    "description": "Tool calls in order, each {\"tool\": name, \"args\": {…}}",
                    "items": {
                        "type": "object",
                        "properties": {
                            "tool": {"type": "string"},
                            "args": {"type": "object"},
                        },
                        "required": ["tool"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["name", "steps"],
            "additionalProperties": False,
        },
    },
    {
        "name": "macro_list",
        "description": "List the saved voice macros with their step counts.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "macro_get",
        "description": "Read one macro back: its description and the full step list.",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "Macro name"}},
            "required": ["name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "macro_edit",
        "description": "Replace the steps (or description) of a saved macro with a new list.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Macro name"},
                "description": {"type": "string", "description": "New one-line description"},
                "steps": {
                    "type": "array",
                    "description": "New tool calls in order",
                    "items": {
                        "type": "object",
                        "properties": {
                            "tool": {"type": "string"},
                            "args": {"type": "object"},
                        },
                        "required": ["tool"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["name", "steps"],
            "additionalProperties": False,
        },
    },
    {
        "name": "macro_delete",
        "description": "Delete a saved macro.",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "Macro name"}},
            "required": ["name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "macro_export",
        "description": "Return one macro as shareable JSON text.",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "Macro name"}},
            "required": ["name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "macro_import",
        "description": "Save a macro from shared JSON text (from macro_export on another machine).",
        "inputSchema": {
            "type": "object",
            "properties": {"json_text": {"type": "string", "description": "The macro JSON"}},
            "required": ["json_text"],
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


def _steps_text(steps: list[dict[str, Any]]) -> str:
    lines = []
    for index, step in enumerate(steps, start=1):
        args = step.get("args") or {}
        detail = ", ".join(f"{key}={value}" for key, value in args.items()) if args else ""
        lines.append(f"{index}. {step.get('tool')}" + (f" ({detail})" if detail else ""))
    return "\n".join(lines)


def _create(args: dict[str, Any]) -> str:
    record = macros.save(args.get("name"), args.get("steps"), str(args.get("description") or ""))
    return (
        f"Saved the macro {record['name'].replace('-', ' ')} with "
        f"{len(record['steps'])} step(s):\n{_steps_text(record['steps'])}"
    )


def _list(args: dict[str, Any]) -> str:
    found = macros.summaries()
    if not found:
        return "No macros saved yet. Define one with macro_create."
    lines = [
        f"- {item['name'].replace('-', ' ')}: {item['steps']} step(s)"
        + (f" — {item['description']}" if item["description"] else "")
        for item in found
    ]
    return "Saved macros:\n" + "\n".join(lines)


def _get(args: dict[str, Any]) -> str:
    record = macros.load(str(args.get("name") or ""))
    head = f"{record['name'].replace('-', ' ')}"
    if record.get("description"):
        head += f" — {record['description']}"
    return head + "\n" + _steps_text(record["steps"])


def _delete(args: dict[str, Any]) -> str:
    return macros.delete(str(args.get("name") or ""))


def _export(args: dict[str, Any]) -> str:
    return macros.export_text(str(args.get("name") or ""))


def _import(args: dict[str, Any]) -> str:
    record = macros.import_text(str(args.get("json_text") or ""))
    return (
        f"Imported the macro {record['name'].replace('-', ' ')} with "
        f"{len(record['steps'])} step(s)."
    )


HANDLERS: dict[str, Any] = {
    "macro_create": _create,
    "macro_list": _list,
    "macro_get": _get,
    "macro_edit": _create,
    "macro_delete": _delete,
    "macro_export": _export,
    "macro_import": _import,
}


def call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    handler = HANDLERS.get(name)
    if handler is None:
        return _fail(f"I don't have a tool called {name!r}.")
    try:
        return _ok(handler(arguments))
    except macros.MacroError as exc:
        return _fail(str(exc))
    except Exception:  # a tool must never kill the server
        logger.exception("Macro tool %s failed", name)
        return _fail("Something went wrong with the macros. Let me try again.")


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
                "serverInfo": {"name": "hippo-macros", "version": "1.0"},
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
