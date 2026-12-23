#!/usr/bin/env python3
"""Skills MCP server over stdio: list, read, save, delete and share skill packages.

A skill is a reusable workflow guide stored as ``data/skills/<name>/SKILL.md``
(override with ``HIPO_SKILLS_DIR``). Enabled skills add a short guidance block
to the workbench and voice prompts; the storage and parsing live in
``orchestrator/skills.py`` so the GUI, the workbench and this server share one
implementation.

Approval rule: saving, deleting and importing skills are approval-gated in the
tool layers (``tool_settings.MANDATORY_APPROVAL_TOOLS`` for the workbench and
the spoken registry in ``orchestrator/voice_tools.py``), because a skill's text
becomes part of the agent's instructions. ``skill_enable`` / ``skill_disable``
only flip the flag on files that already passed validation, and listing/reading
is read-only. The bundled starter skills in ``skills/`` are seeded into the
skills folder when this server starts.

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

from orchestrator import skills  # noqa: E402

logger = logging.getLogger("hippo.skills")

TOOLS: list[dict[str, Any]] = [
    {
        "name": "skill_list",
        "description": (
            "List the installed skill packages with their description, triggers and "
            "enabled state. A skill is a reusable workflow guide; the enabled ones "
            "are already part of the instructions."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "skill_get",
        "description": "Read one skill package: its front matter and the full instruction text.",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "Skill name, for example docx"}},
            "required": ["name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "skill_save",
        "description": (
            "Create or replace a skill package. The body teaches one workflow in "
            "Markdown; the user must approve the save because the text becomes part "
            "of Hippo's instructions. Tool hints must be real tool names."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Lowercase name with hyphens, for example meeting-notes"},
                "description": {"type": "string", "description": "One line about what the skill does"},
                "body": {"type": "string", "description": "The Markdown instructions for the agent"},
                "triggers": {
                    "type": "array",
                    "description": "Words that suggest this skill, for example [meeting, notes]",
                    "items": {"type": "string"},
                },
                "tools": {
                    "type": "array",
                    "description": "Tool names the skill may suggest, for example [fs_create_file]",
                    "items": {"type": "string"},
                },
                "enabled": {"type": "boolean", "description": "Whether the skill is active (default true)"},
            },
            "required": ["name", "body"],
            "additionalProperties": False,
        },
    },
    {
        "name": "skill_delete",
        "description": "Delete a skill package and its folder. The user must approve the delete.",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "Skill name"}},
            "required": ["name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "skill_import",
        "description": (
            "Save a skill from shared SKILL.md text (from skill_get on another "
            "machine). The user must approve the import."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string", "description": "The full SKILL.md text"}},
            "required": ["text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "skill_enable",
        "description": "Turn a skill on so its guidance joins new sessions. Does not need approval.",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "Skill name"}},
            "required": ["name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "skill_disable",
        "description": "Turn a skill off; its text leaves the instructions. Does not need approval.",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "Skill name"}},
            "required": ["name"],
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


def _skill_line(skill: skills.Skill) -> str:
    state = "on" if skill.enabled else "off"
    line = f"- {skill.name} ({state}): {skill.description or 'no description'}"
    if skill.triggers:
        line += f" — triggers: {', '.join(skill.triggers)}"
    if skill.tools:
        line += f" — tools: {', '.join(skill.tools)}"
    if not skill.valid:
        line += f" — PROBLEM: {skill.error}"
    return line


def _list(_args: dict[str, Any]) -> str:
    found = skills.list_skills()
    if not found:
        return "No skills installed yet. Save one with skill_save or import a SKILL.md."
    return "Installed skills:\n" + "\n".join(_skill_line(item) for item in found)


def _get(args: dict[str, Any]) -> str:
    skill = skills.get_skill(str(args.get("name") or ""))
    return skills.export_text(skill.name)


def _save(args: dict[str, Any]) -> str:
    skill = skills.save_skill(
        str(args.get("name") or ""),
        str(args.get("body") or ""),
        description=str(args.get("description") or ""),
        triggers=args.get("triggers"),
        tools=args.get("tools"),
        enabled=bool(args.get("enabled", True)),
    )
    return f"Saved the skill {skill.name} ({'on' if skill.enabled else 'off'})."


def _delete(args: dict[str, Any]) -> str:
    return skills.delete_skill(str(args.get("name") or ""))


def _import(args: dict[str, Any]) -> str:
    skill = skills.import_text(str(args.get("text") or ""))
    return f"Imported the skill {skill.name}."


def _enable(args: dict[str, Any], enabled: bool) -> str:
    skill = skills.set_enabled(str(args.get("name") or ""), enabled)
    return f"The skill {skill.name} is now {'on' if enabled else 'off'}."


def _enable_skill(args: dict[str, Any]) -> str:
    return _enable(args, True)


def _disable_skill(args: dict[str, Any]) -> str:
    return _enable(args, False)


HANDLERS: dict[str, Any] = {
    "skill_list": _list,
    "skill_get": _get,
    "skill_save": _save,
    "skill_delete": _delete,
    "skill_import": _import,
    "skill_enable": _enable_skill,
    "skill_disable": _disable_skill,
}


def call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    handler = HANDLERS.get(name)
    if handler is None:
        return _fail(f"I don't have a tool called {name!r}.")
    try:
        return _ok(handler(arguments))
    except skills.SkillError as exc:
        return _fail(str(exc))
    except Exception:  # a tool must never kill the server
        logger.exception("Skill tool %s failed", name)
        return _fail("Something went wrong with the skills. Let me try again.")


def handle_message(message: dict[str, Any]) -> dict[str, Any] | None:
    method = message.get("method")
    request_id = message.get("id")
    if method == "initialize":
        skills.ensure_starters()
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": str(
                    message.get("params", {}).get("protocolVersion") or "2024-11-05"
                ),
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "hippo-skills", "version": "1.0"},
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
