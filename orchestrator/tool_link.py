"""Live MCP tool catalogue and the ``tool-link`` meta-tool.

The model sees only one function schema, ``tool-link``. It discovers enabled
tools with ``list``/``search``/``describe`` and executes them with ``call``.
Every call goes through the same guards as the voice registry: schema check,
mandatory approvals, effective timeout, result screening, and size limit.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from orchestrator import hinglish, macros, subagent, tool_settings
from orchestrator.guardrails import screen_tool_output
from orchestrator.mcp_client import McpClientManager, McpError
from orchestrator.session_store import SessionStore
from orchestrator.tool_registry import validate_arguments

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "configs" / "hippo.yaml"

INTERNAL_TOOLS = {
    "email_get_draft",
    "email_contact_status",
    "email_preview_events",
    "background_jobs_updates",
    "job_search_run",
    "job_draft_get",
}

MACRO_RUN = "macro_run"
MACRO_RUN_DESCRIPTION = (
    "Run a saved macro: play its tool steps in order and report each one. "
    "Macros can only contain tools that need no spoken approval; the runner "
    "refuses a macro whose steps have become approval-gated. Use macro_list "
    "first when unsure of the name."
)
MACRO_RUN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"name": {"type": "string", "description": "Macro name"}},
    "required": ["name"],
    "additionalProperties": False,
}

SERVER_CATEGORIES = {
    "filesystem": "filesystem",
    "web_search": "web",
    "browser": "browser",
    "windows_apps": "desktop",
    "email": "email",
    "jobs": "jobs",
    "job_hunt": "jobs",
    "knowledge": "knowledge",
    "expenses": "expenses",
    "assistant": "assistant",
    "documents": "documents",
    "clipboard": "clipboard",
    "git": "git",
    "sandbox": "sandbox",
    "vault": "vault",
    "macros": "macros",
}

TOOL_LINK_DESCRIPTION = (
    "List, find, inspect, or call an enabled Hippo tool. Search before calling "
    "an unfamiliar tool. Use action 'call' with the exact tool name and its "
    "arguments object."
)

TOOL_LINK_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["list", "search", "describe", "call"]},
        "query": {"type": "string", "description": "Capability needed for search"},
        "names": {"type": "array", "items": {"type": "string"}},
        "name": {"type": "string"},
        "arguments": {"type": "object"},
        "cursor": {"type": "string"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 5},
    },
    "required": ["action"],
    "additionalProperties": False,
}

logger = logging.getLogger(__name__)

# Small curated synonyms so a natural capability word finds the right tools.
# Keys are lower-case query words; values are tool names, servers or categories.
SEARCH_SYNONYMS: dict[str, tuple[str, ...]] = {
    "document": ("doc_build", "doc_extract", "documents"),
    "doc": ("doc_build", "doc_extract", "documents"),
    "file": (
        "fs_list_directory",
        "fs_read_file",
        "fs_search_files",
        "fs_open_file",
        "fs_create_file",
        "fs_append_file",
        "filesystem",
    ),
    "folder": ("fs_list_directory", "fs_search_files", "filesystem"),
    "directory": ("fs_list_directory", "filesystem"),
    "mail": ("send_email", "email_draft", "email"),
    "message": ("send_email", "email_draft", "email"),
    "screen": ("screen_ocr", "browser_screenshot"),
    "ocr": ("screen_ocr",),
    "spend": ("expense_add", "expense_list", "expense_summary", "expenses"),
    "spending": ("expense_add", "expense_list", "expense_summary", "expenses"),
    "expense": ("expenses",),
    "note": ("kb_search", "kg_build", "knowledge"),
    "notes": ("kb_search", "kg_build", "knowledge"),
    "spreadsheet": ("job_export_excel", "doc_build"),
    "resume": ("job_resume_load", "job_profile_read"),
}


def _record_search_miss(query: str) -> None:
    """Append one zero-result search line to the metrics file (no transcript)."""
    try:
        path = Path(
            os.environ.get("HIPO_METRICS_PATH")
            or (Path(os.environ.get("HIPO_LOG_DIR") or ROOT / "logs") / "hippo_metrics.jsonl")
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        line = {
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "stage": "tool_search",
            "latency_ms": 0.0,
            "text_chars": len(query),
            "results": 0,
            "query": query[:120],
        }
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(line, ensure_ascii=False, separators=(",", ":")) + "\n")
    except Exception:  # metrics must never break a search
        logger.debug("Could not record a tool search miss", exc_info=True)


def load_config(path: Path = CONFIG_PATH) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        logger.exception("Could not read %s", path)
        return {}
    return data if isinstance(data, dict) else {}


def _one_line(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _category_for(server: str, name: str) -> str:
    if server in SERVER_CATEGORIES:
        return SERVER_CATEGORIES[server]
    if name.startswith("fs_"):
        return "filesystem"
    if name.startswith("app_"):
        return "desktop"
    if name.startswith("browser_"):
        return "browser"
    if name.startswith("email_") or name == "send_email":
        return "email"
    if name.startswith("web_"):
        return "web"
    if name.startswith("job_") or name.startswith("background_jobs_"):
        return "jobs"
    if name.startswith("expense_"):
        return "expenses"
    if name.startswith("kg_") or name.startswith("kb_") or name.startswith("preference_"):
        return "knowledge"
    if (
        name.startswith("personalize_")
        or name.startswith("suggestion_")
        or name.startswith("hinglish_")
    ):
        return "assistant"
    if name in {"doc_extract", "media_transcribe", "screen_ocr"}:
        return "documents"
    if name.startswith("clipboard_"):
        return "clipboard"
    if name.startswith("git_"):
        return "git"
    if name.startswith("sandbox_"):
        return "sandbox"
    if name.startswith("vault_"):
        return "vault"
    return "general"


def _example_arguments(schema: dict[str, Any]) -> dict[str, Any]:
    properties = schema.get("properties") or {}
    example: dict[str, Any] = {}
    for key in schema.get("required") or []:
        rule = properties.get(key)
        if not isinstance(rule, dict):
            continue
        if "enum" in rule and isinstance(rule["enum"], list) and rule["enum"]:
            example[key] = rule["enum"][0]
        else:
            kind = rule.get("type")
            if kind == "integer":
                example[key] = 1
            elif kind == "number":
                example[key] = 1
            elif kind == "boolean":
                example[key] = True
            elif kind == "array":
                example[key] = []
            elif kind == "object":
                example[key] = {}
            else:
                example[key] = "value"
    return example


class ToolCatalogue:
    """Live tools from the MCP servers plus effective per-session settings."""

    def __init__(
        self,
        store: SessionStore,
        *,
        manager: McpClientManager | None = None,
        config: dict[str, Any] | None = None,
        config_path: Path | str | None = None,
        settings_path: Path | str | None = None,
        use_config_servers: bool = True,
    ) -> None:
        self.store = store
        self.config_path = Path(config_path) if config_path else CONFIG_PATH
        self.settings_path = Path(settings_path) if settings_path else tool_settings.LOCAL_PATH
        self.config = config if config is not None else load_config(self.config_path)
        self._provided_manager = manager is not None
        self.use_config_servers = use_config_servers
        self.manager = manager or McpClientManager()
        self._tools: dict[str, dict[str, Any]] = {}
        self._server_status: dict[str, str] = {}

    # -- servers ----------------------------------------------------------
    def _configured_servers(self) -> list[tuple[str, str, list[str]]]:
        entries = self.config.get("mcp_servers") or {}
        if not isinstance(entries, dict):
            return []
        servers: list[tuple[str, str, list[str]]] = []
        for name, settings in entries.items():
            if not isinstance(settings, dict) or not settings.get("enabled", True):
                continue
            if not tool_settings.server_enabled(str(name), path=self.settings_path):
                continue
            command = str(settings.get("command") or sys.executable)
            if command in {"python", "python3"}:
                command = sys.executable
            args = [str(item) for item in settings.get("args") or []]
            servers.append((str(name), command, args))
        return servers

    def _add_configured_servers(self) -> None:
        existing = {server.name for server in self.manager.servers()}
        for name, command, args in self._configured_servers():
            if name in existing:
                continue
            try:
                self.manager.add_server(name, command, args, request_timeout=20.0)
            except ValueError:
                logger.warning("MCP server %s was already configured", name)

    async def start(self) -> dict[str, str]:
        if not self._provided_manager and self.use_config_servers:
            self._add_configured_servers()
        try:
            status = await self.manager.start()
        except Exception as exc:  # a broken server must not stop the UI
            logger.exception("Could not start MCP servers: %s", exc)
            status = {}
        self._server_status = dict(status)
        await self.refresh()
        return status

    async def restart(self) -> dict[str, str]:
        try:
            await self.manager.close()
        except Exception:
            logger.exception("Could not close MCP servers")
        self.manager = McpClientManager()
        self._provided_manager = False
        self._server_status = {}
        return await self.start()

    async def close(self) -> None:
        try:
            await self.manager.close()
        except Exception:
            logger.exception("Could not close MCP servers")

    async def refresh(self) -> list[dict[str, Any]]:
        try:
            listed = await self.manager.list_tools()
        except Exception as exc:
            logger.warning("Could not list MCP tools: %s", exc)
            listed = []
        tools: dict[str, dict[str, Any]] = {}
        for item in listed:
            name = str(getattr(item, "name", "") or "").strip()
            if not name or name in INTERNAL_TOOLS or name == "tool-link":
                continue
            server = str(getattr(item, "server", "") or "")
            if name in tools:
                logger.warning("Two MCP servers offer %s; %s wins", name, server)
            tools[name] = {
                "name": name,
                "server": server,
                "category": _category_for(server, name),
                "description": str(getattr(item, "description", "") or ""),
                "input_schema": dict(
                    getattr(item, "input_schema", None)
                    or {"type": "object", "properties": {}}
                ),
            }
        tools[subagent.SUBAGENT_TOOL_NAME] = subagent.catalogue_entry()
        tools[MACRO_RUN] = {
            "name": MACRO_RUN,
            "server": "macros",
            "category": "macros",
            "description": MACRO_RUN_DESCRIPTION,
            "input_schema": MACRO_RUN_SCHEMA,
        }
        self._tools = tools
        return list(tools.values())

    def names(self) -> list[str]:
        return sorted(self._tools)

    def get(self, tool_name: str) -> dict[str, Any] | None:
        return self._tools.get(tool_name)

    def server_statuses(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        tool_counts: dict[str, int] = {}
        for entry in self._tools.values():
            tool_counts[entry["server"]] = tool_counts.get(entry["server"], 0) + 1
        configured_names = {name for name, _cmd, _args in self._configured_servers()}
        for server in self.manager.servers():
            running = bool(getattr(server, "running", False))
            configured_state = self._server_status.get(server.name, "ok" if running else "stopped")
            stderr_tail = ""
            try:
                tail = str(server.stderr_tail() or "").strip().splitlines()
                stderr_tail = tail[-1][:300] if tail else ""
            except Exception:
                pass
            rows.append(
                {
                    "name": server.name,
                    "running": running,
                    "status": "ok" if running else str(configured_state),
                    "tool_count": tool_counts.get(server.name, 0),
                    "enabled": server.name in configured_names,
                    # Healthy servers show a clean status line — raw stderr,
                    # timestamps and local paths stay out of the detail column.
                    # Actionable error text only for failed/stopped servers.
                    "detail": "" if running else stderr_tail,
                }
            )
        configured_names = {name for name, _cmd, _args in self._configured_servers()}
        existing = {row["name"] for row in rows}
        # Configured but disabled servers are listed as disabled.
        entries = self.config.get("mcp_servers") or {}
        if isinstance(entries, dict):
            for name in entries:
                if str(name) in existing or str(name) in configured_names:
                    continue
                rows.append(
                    {
                        "name": str(name),
                        "running": False,
                        "status": "disabled",
                        "tool_count": 0,
                        "enabled": False,
                        "detail": "",
                    }
                )
        rows.sort(key=lambda row: row["name"])
        return rows

    # -- effective settings ----------------------------------------------
    def _entry_with_settings(
        self, entry: dict[str, Any], session_id: str | None
    ) -> dict[str, Any]:
        name = entry["name"]
        global_override = tool_settings.get_global(name, path=self.settings_path)
        session_override = (
            tool_settings.get_session(self.store, session_id, name) if session_id else {}
        )
        merged = {
            "enabled": True,
            "description": None,
            "keywords": "",
            "timeout_seconds": tool_settings.DEFAULT_TIMEOUT,
            "max_result_chars": tool_settings.DEFAULT_RESULT_CHARS,
            "approval_policy": "default",
        }
        merged.update(global_override)
        merged.update(session_override)
        mandatory = name in tool_settings.MANDATORY_APPROVAL_TOOLS
        description = str(merged.get("description") or entry["description"] or "")
        keywords = str(merged.get("keywords") or "")
        data = {
            "name": name,
            "server": entry["server"],
            "category": entry["category"],
            "description": description,
            "base_description": entry["description"],
            "keywords": keywords,
            "input_schema": entry["input_schema"],
            "enabled": bool(merged["enabled"]),
            "timeout_seconds": float(merged["timeout_seconds"]),
            "max_result_chars": int(merged["max_result_chars"]),
            "approval_policy": str(merged["approval_policy"]),
            "mandatory_approval": mandatory,
            "requires_approval": mandatory or merged["approval_policy"] == "always",
            "overrides": {"global": global_override, "session": session_override},
        }
        return data

    def effective_for(self, session_id: str | None, tool_name: str) -> dict[str, Any]:
        entry = self._tools.get(tool_name)
        if entry is None:
            return {
                "name": tool_name,
                "enabled": False,
                "requires_approval": False,
                "timeout_seconds": tool_settings.DEFAULT_TIMEOUT,
                "max_result_chars": tool_settings.DEFAULT_RESULT_CHARS,
                "approval_policy": "default",
                "mandatory_approval": False,
            }
        return self._entry_with_settings(entry, session_id)

    def list_effective(self, session_id: str | None) -> list[dict[str, Any]]:
        rows = [
            self._entry_with_settings(entry, session_id)
            for entry in self._tools.values()
        ]
        rows.sort(key=lambda item: (item["category"], item["name"]))
        return rows

    def enabled_tool_count(self, session_id: str | None) -> int:
        return sum(
            1
            for entry in self._tools.values()
            if self._entry_with_settings(entry, session_id)["enabled"]
        )

    # -- discovery --------------------------------------------------------
    def _enabled_entries(self, session_id: str | None) -> list[dict[str, Any]]:
        return [
            item
            for item in self.list_effective(session_id)
            if item["enabled"]
        ]

    def _summary(self, item: dict[str, Any]) -> dict[str, Any]:
        return {
            "name": item["name"],
            "category": item["category"],
            "description": _one_line(item["description"], 180),
            "server": item["server"],
        }

    def search(self, query: str, session_id: str | None, limit: Any = None) -> dict[str, Any]:
        # Hinglish first: "kharcha dikhao" must find the expense tools. The
        # normalizer never rewrites plain English (see orchestrator/hinglish.py).
        try:
            text = " ".join(hinglish.normalize_text(str(query or "")).lower().split())
        except Exception:  # a lexicon problem must never break search
            logger.exception("Hinglish normalization failed in tool search")
            text = " ".join(str(query or "").lower().split())
        if not text:
            return {"ok": False, "error": "Tell me what capability to search for."}
        try:
            top = int(limit or 3)
        except (TypeError, ValueError):
            top = 3
        top = max(1, min(5, top))
        tokens = [token for token in text.split() if len(token) > 1]
        synonym_targets: list[str] = []
        for token in tokens or [text]:
            for target in SEARCH_SYNONYMS.get(token, ()):
                if target not in synonym_targets:
                    synonym_targets.append(target)
        scored: list[tuple[int, dict[str, Any]]] = []
        for entry in self._enabled_entries(session_id):
            name = entry["name"].lower()
            desc = entry["description"].lower()
            keywords = entry["keywords"].lower()
            category = entry["category"].lower()
            score = 0
            if name == text or name.replace("_", " ") == text:
                score += 100
            if text in name:
                score += 30
            if name.startswith(text):
                score += 15
            for token in tokens or [text]:
                if token in name:
                    score += 20
                if token in keywords:
                    score += 8
                if token in desc:
                    score += 4
                if token in category:
                    score += 3
            for target in synonym_targets:
                if target == name:
                    score += 28
                elif target in name:
                    score += 16
                elif target in category or target == entry["server"] or target in keywords:
                    score += 6
            if score > 0:
                scored.append((score, entry))
        scored.sort(key=lambda pair: (-pair[0], pair[1]["name"]))
        results = [
            {**self._summary(entry), "call_schema": {"name": entry["name"], "parameters": entry["input_schema"]}}
            for _score, entry in scored[:top]
        ]
        payload: dict[str, Any] = {"ok": True, "query": text, "results": results}
        if not results:
            payload["message"] = "No enabled tool matched. Try action 'list' to see all tools."
            _record_search_miss(text)
        return payload

    def list_page(
        self, session_id: str | None, cursor: Any = None, limit: Any = None
    ) -> dict[str, Any]:
        try:
            offset = max(0, int(str(cursor or "0")))
        except (TypeError, ValueError):
            offset = 0
        try:
            size = int(limit or 5)
        except (TypeError, ValueError):
            size = 5
        size = max(1, min(5, size))
        entries = self._enabled_entries(session_id)
        entries.sort(key=lambda item: item["name"])
        page = entries[offset : offset + size]
        next_cursor = str(offset + size) if offset + size < len(entries) else None
        return {
            "ok": True,
            "items": [self._summary(item) for item in page],
            "next_cursor": next_cursor,
            "total": len(entries),
        }

    def describe(self, names: Any, session_id: str | None) -> dict[str, Any]:
        if isinstance(names, str):
            names = [names]
        wanted: list[str] = []
        if isinstance(names, list):
            for name in names:
                text = str(name or "").strip()
                if text and text not in wanted:
                    wanted.append(text)
        if not wanted:
            return {"ok": False, "error": "Pass one to three tool names in 'names'."}
        if len(wanted) > 3:
            return {"ok": False, "error": "Describe at most three tools at a time."}
        tools: list[dict[str, Any]] = []
        missing: list[str] = []
        by_name = {item["name"]: item for item in self._enabled_entries(session_id)}
        for name in wanted:
            entry = by_name.get(name)
            if entry is None:
                missing.append(name)
                continue
            tools.append(
                {
                    "name": entry["name"],
                    "category": entry["category"],
                    "server": entry["server"],
                    "description": entry["description"],
                    "input_schema": entry["input_schema"],
                    "example": {
                        "action": "call",
                        "name": entry["name"],
                        "arguments": _example_arguments(entry["input_schema"]),
                    },
                    "timeout_seconds": entry["timeout_seconds"],
                    "requires_approval": entry["requires_approval"],
                    "mandatory_approval": entry["mandatory_approval"],
                }
            )
        payload: dict[str, Any] = {"ok": bool(tools), "tools": tools}
        if missing:
            payload["missing"] = missing
            if not tools:
                payload["error"] = "No enabled tool with that name."
        return payload

    def approval_prompt(self, tool_name: str, arguments: dict[str, Any]) -> str:
        template = tool_settings.APPROVAL_PROMPTS.get(tool_name) or "Run {name}?"
        if tool_name not in tool_settings.APPROVAL_PROMPTS:
            return f"Run the tool {tool_name}?"
        try:
            return template.format(**(arguments or {}))
        except (KeyError, IndexError, ValueError):
            return template

    # -- execution --------------------------------------------------------
    async def execute(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None,
        session_id: str | None,
        *,
        approved: bool = False,
    ) -> dict[str, Any]:
        if tool_name == "tool-link" or tool_name in INTERNAL_TOOLS:
            return {"ok": False, "result": None, "error": "I can't call that tool."}
        entry = self._tools.get(tool_name)
        if entry is None:
            return {"ok": False, "result": None, "error": f"I don't have a tool called {tool_name!r}."}
        args = dict(arguments or {})
        effective = self._entry_with_settings(entry, session_id)
        if not effective["enabled"]:
            return {
                "ok": False,
                "result": None,
                "error": f"The tool {tool_name} is disabled.",
            }
        invalid = validate_arguments(entry["input_schema"], args)
        if invalid:
            return {"ok": False, "result": None, "error": invalid}
        if tool_name == MACRO_RUN:
            return await self._run_macro(args, session_id)
        timeout = float(effective["timeout_seconds"])
        limit = int(effective["max_result_chars"])
        if effective["requires_approval"] and not approved:
            return {
                "ok": False,
                "result": None,
                "error": self.approval_prompt(tool_name, args),
                "approval_required": True,
            }
        try:
            reply = await asyncio.wait_for(
                self.manager.call(tool_name, args, timeout=timeout),
                timeout=timeout + 5.0,
            )
        except asyncio.TimeoutError:
            return {"ok": False, "result": None, "error": "That tool took too long to answer."}
        except Exception:
            logger.exception("Tool %s failed in the catalogue", tool_name)
            return {"ok": False, "result": None, "error": "The tool hit an unexpected error."}
        if not reply.get("ok"):
            return {
                "ok": False,
                "result": None,
                "error": _one_line(reply.get("error") or "The tool failed.", 400),
            }
        raw = str(reply.get("result") or "")
        inner_error = None
        if raw.lstrip().startswith("{"):
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict) and parsed.get("ok") is False:
                inner_error = str(parsed.get("error") or "The tool reported an error.")
        if inner_error:
            return {"ok": False, "result": None, "error": _one_line(inner_error, 400)}
        screened = screen_tool_output(raw, limit)
        return {
            "ok": True,
            "result": screened,
            "error": None,
            "truncated": len(raw) > limit,
        }

    async def _run_macro(
        self, arguments: dict[str, Any], session_id: str | None
    ) -> dict[str, Any]:
        """Play one saved macro through this catalogue, with the same sandbox."""
        try:
            record = macros.load(str(arguments.get("name") or ""))
        except macros.MacroError as exc:
            return {"ok": False, "result": None, "error": str(exc)}
        steps = record.get("steps") if isinstance(record, dict) else None
        if not isinstance(steps, list) or not steps:
            return {"ok": False, "result": None, "error": "That macro has no steps."}
        for index, step in enumerate(steps, start=1):
            tool_name = str((step or {}).get("tool") or "") if isinstance(step, dict) else ""
            if not tool_name:
                return {"ok": False, "result": None, "error": f"Step {index} has no tool name."}
            if tool_name in macros.BLOCKED_TOOLS or tool_name == MACRO_RUN:
                return {
                    "ok": False,
                    "result": None,
                    "error": (
                        f"Step {index} of {record['name']} uses {tool_name}, which needs "
                        "approval. Nothing ran."
                    ),
                }
            if self.get(tool_name) is None:
                return {
                    "ok": False,
                    "result": None,
                    "error": (
                        f"Step {index} of {record['name']} uses {tool_name!r}, which I no "
                        "longer have. Nothing ran."
                    ),
                }
            effective = self.effective_for(session_id, tool_name)
            if not effective.get("enabled"):
                return {
                    "ok": False,
                    "result": None,
                    "error": (
                        f"Step {index} of {record['name']} uses {tool_name}, which is "
                        "disabled for this session. Nothing ran."
                    ),
                }
            if effective.get("requires_approval"):
                return {
                    "ok": False,
                    "result": None,
                    "error": (
                        f"Step {index} of {record['name']} ({tool_name}) needs your "
                        "approval, so I stopped before it. Nothing ran."
                    ),
                }
        done: list[str] = []
        for index, step in enumerate(steps, start=1):
            tool_name = str(step.get("tool") or "")
            result = await self.execute(
                tool_name, dict(step.get("args") or {}), session_id, approved=False
            )
            if not result.get("ok"):
                detail = _one_line(result.get("error") or "it failed", 140)
                return {
                    "ok": False,
                    "result": None,
                    "error": (
                        f"The macro {record['name'].replace('-', ' ')} stopped at step "
                        f"{index} ({tool_name}): {detail}"
                    ),
                }
            done.append(f"{index}. {tool_name} ok")
        label = record["name"].replace("-", " ")
        return {
            "ok": True,
            "result": f"Macro {label} finished: all {len(done)} step(s) ran.\n"
            + "\n".join(done),
            "error": None,
        }

    def tool_link_chat_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": "tool-link",
                "description": TOOL_LINK_DESCRIPTION,
                "parameters": TOOL_LINK_PARAMETERS,
            },
        }
