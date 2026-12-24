"""Direct in-process backend for the Hippo desktop GUI.

The desktop application is the primary Hippo interface, so it talks to the
orchestrator modules directly instead of requiring the browser workbench HTTP
server, an API token, or a running browser.  Everything here is synchronous so
the Qt widgets can call it from the GUI thread (long-running tool/MCP startup
and health checks are run by the window in worker threads).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import psutil
import yaml

from orchestrator import (
    integrations,
    model_connections,
    model_providers,
    pipeline_config,
    tool_settings,
)
from orchestrator.session_store import SessionStore
from orchestrator.shared_browser import SharedBrowser
from orchestrator.tool_link import ToolCatalogue, load_config
from orchestrator.workspace import set_active_workspace

logger = logging.getLogger(__name__)

_GREETING_ONLY = {
    "hi", "hello", "hey", "yo", "namaste", "good morning", "good afternoon",
    "good evening", "hi hippo", "hello hippo", "hey hippo",
}


_WAKE_PREFIX_RE = re.compile(
    r"^(?:hi|hello|hey)\s+(?:hippo|hipo|pope|poppy|po)\b[\s,.:;!\-–—]*",
    re.IGNORECASE,
)
_LEADING_FILLER_RE = re.compile(r"^(?:uh|uhh|um|umm|er|erm)\b[\s,.:;!\-–—]*", re.IGNORECASE)


def _auto_session_title(source: str, existing_titles: set[str]) -> str | None:
    cleaned = " ".join(str(source or "").split()).strip(" .,:;!?-–—\"'")
    if not cleaned:
        return None
    if cleaned.lower() in _GREETING_ONLY:
        return None  # Wait for a real topic instead of naming every tab "hello"
    # Strip optional wake prefix, including STT typos of "Hippo":
    # "Hi Po. Uh check my expenses" and "Hi Hippo, check my expenses" both
    # become clean topic titles. A bare name like "Pope Francis" is untouched.
    match = _WAKE_PREFIX_RE.match(cleaned)
    if match:
        rest = cleaned[match.end():].strip(" ,.:;!-–—")
        if rest:
            cleaned = rest
    cleaned = _LEADING_FILLER_RE.sub("", cleaned).strip(" ,.:;!-–—")
    if not cleaned:
        return None
    if re.search(r"\.[A-Za-z0-9]{1,6}$", cleaned):
        title = cleaned  # keep attachment names exactly as the file is named
    else:
        title = cleaned[0].upper() + cleaned[1:]
    if len(title) > 44:
        title = title[:43].rstrip() + "…"
    candidate = title
    counter = 2
    lowered_existing = {t.lower() for t in existing_titles}
    while candidate.lower() in lowered_existing:
        candidate = f"{title} ({counter})"
        counter += 1
    return candidate

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "configs" / "hippo.yaml"
TOOLS_ENABLED_KEY = "tools_enabled"
MODEL_META_KEY = "gui_model_meta"

VAD_FIELDS = [
    {"k": "thresh", "t": "num", "step": 0.05, "min": 0, "max": 1,
     "sub": "speech threshold - raise it to ignore room noise"},
    {"k": "min_silence_ms", "t": "int", "sub": "silence that ends your turn"},
    {"k": "min_speech_ms", "t": "int", "sub": "speech length required to count"},
    {"k": "min_speech_continuation_ms", "t": "int", "sub": "pause tolerated mid-sentence"},
    {"k": "interrupt_min_speech_ms", "t": "int", "sub": "speech needed to barge in over an answer"},
    {"k": "interrupt_min_level_dbfs", "t": "num", "step": 0.5,
     "sub": "loudness needed to barge in (dBFS)"},
    {"k": "speculative_reopen_ms", "t": "int", "sub": "reopen window after a barge-in"},
    {"k": "smart_turn", "t": "bool", "sub": "wait for the thought to finish before answering"},
    {"k": "smart_turn_max_wait_ms", "t": "int", "sub": "longest smart-turn wait"},
    {"k": "smart_turn_incomplete_delay_ms", "t": "int",
     "sub": "extra wait after incomplete speech"},
    {"k": "smart_turn_cpu_count", "t": "int", "sub": "CPUs used for smart-turn scoring"},
]

CUE_FIELDS = [
    {"k": "enabled", "t": "bool", "sub": "listen for stop / pause words while Hippo speaks"},
    {"k": "device", "t": "select", "opts": ["cuda", "cpu"],
     "sub": "keep Cue on the GPU - on CPU it blocks the mic path"},
    {"k": "model_dir", "t": "text", "sub": "where the Cue model lives"},
    {"k": "stop_p", "t": "num", "step": 0.01, "min": 0.5, "max": 0.99,
     "sub": "confidence needed to hear 'stop'"},
    {"k": "hold", "t": "int", "sub": "confirmations before a stop is real"},
    {"k": "cooldown_ms", "t": "int", "sub": "gap between Cue checks"},
    {"k": "pause_auto_resume_ms", "t": "int", "sub": "auto-resume a paused answer after this long"},
    {"k": "false_stop_ms", "t": "int", "sub": "window treated as a false stop"},
    {"k": "pause_fade_ms", "t": "int", "sub": "audio fade when pausing"},
    {"k": "pause_stt_url", "t": "text", "wide": True,
     "sub": "STT used to hear 'go on' / 'haan' while paused"},
    {"k": "pause_stt_model", "t": "text", "sub": "model for the pause STT"},
]

CUE_DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "device": "cuda",
    "model_dir": "models/cue-v5",
    "stop_p": 0.93,
    "hold": 2,
    "cooldown_ms": 1500,
    "pause_auto_resume_ms": 3000,
    "false_stop_ms": 2000,
    "pause_fade_ms": 30,
    "pause_stt_url": "",
    "pause_stt_model": "",
}

CUE_TYPES = {f["k"]: f["t"] for f in CUE_FIELDS}
VAD_TYPES = {f["k"]: f["t"] for f in VAD_FIELDS}


class BackendError(RuntimeError):
    """A user-fixable settings error."""


def _parse_bool(value: Any, name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "yes", "on", "1"}:
            return True
        if lowered in {"false", "no", "off", "0"}:
            return False
    raise BackendError(f"{name} must be true or false.")


def _parse_int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise BackendError(f"{name} must be a whole number.")
    if isinstance(value, int):
        return value
    try:
        number = float(str(value).strip())
        if not number.is_integer():
            raise ValueError
        return int(number)
    except (TypeError, ValueError):
        raise BackendError(f"{name} must be a whole number.") from None


def _parse_float(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise BackendError(f"{name} must be a number.")
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        raise BackendError(f"{name} must be a number.") from None


class LocalBackend:
    """Sessions, models, pipeline, tools, and health without a web server."""

    def __init__(self, project_root: Path | str | None = None) -> None:
        self.root = Path(project_root) if project_root else ROOT
        self.config_path = self.root / "configs" / "hippo.yaml"
        self.store = SessionStore()
        model_connections.ensure_defaults(self.store)
        self._catalogue: ToolCatalogue | None = None
        self._catalogue_lock = threading.RLock()
        self._tools_started = False
        self._tools_starting = False
        self._tools_error = ""
        self._tools_thread: threading.Thread | None = None
        self._tools_loop: asyncio.AbstractEventLoop | None = None
        self._tools_stop = threading.Event()
        self.shared_browser = SharedBrowser(self.store, self._load_config())
        self._nvidia_cache: dict[str, Any] | None = None

    # -- lifecycle --------------------------------------------------------
    def close(self) -> None:
        with self._catalogue_lock:
            thread = self._tools_thread
        # The tools thread owns the MCP event loop; closing the catalogue there
        # keeps the subprocess transports on the loop that created them.
        self._tools_stop.set()
        with self._catalogue_lock:
            loop = self._tools_loop
        if loop is not None:
            try:
                loop.call_soon_threadsafe(loop.stop)
            except RuntimeError:
                pass
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=10)
        try:
            self.store.close()
        except Exception:
            logger.debug("Could not close session store", exc_info=True)

    def _load_config(self) -> dict[str, Any]:
        try:
            data = yaml.safe_load(self.config_path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            return {}
        return data if isinstance(data, dict) else {}

    # -- settings ---------------------------------------------------------
    def get_gui_setting(self, key: str, default: Any = None) -> Any:
        raw = self.store.get_setting("gui." + key)
        if raw is None:
            return default
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            return raw

    def set_gui_setting(self, key: str, value: Any) -> None:
        self.store.set_setting("gui." + key, json.dumps(value, ensure_ascii=False))

    def filler_enabled(self) -> bool:
        """Read runtime.client.filler_enabled from hippo.yaml (default True)."""
        config = self._load_config()
        runtime = config.get("runtime") if isinstance(config.get("runtime"), dict) else {}
        client = runtime.get("client") if isinstance(runtime.get("client"), dict) else {}
        value = client.get("filler_enabled", True)
        if isinstance(value, str):
            return value.strip().lower() not in {"0", "false", "no", "off"}
        return bool(value)

    def set_filler_enabled(self, enabled: bool) -> None:
        """Persist the cue toggle and apply it live to the voice tool executor."""
        value = bool(enabled)
        self._write_updates([(["runtime", "client", "filler_enabled"], value)])
        try:
            from orchestrator import voice_tools

            setter = getattr(
                getattr(voice_tools, "execute_tool", None), "set_filler_enabled", None
            )
            if callable(setter):
                setter(value)
        except Exception:  # noqa: BLE001 - settings must save even if voice is offline
            logger.exception("Could not apply the filler toggle live")

    # -- sessions ---------------------------------------------------------
    def sessions(self) -> list[dict[str, Any]]:
        sessions = self.store.list_sessions()
        if not sessions:
            self.store.create_session("New chat")
            sessions = self.store.list_sessions()
        favorites = set(self.favorites())
        for session in sessions:
            session["favorite"] = str(session.get("id")) in favorites
        return sessions

    def favorites(self) -> list[str]:
        """Session ids the user starred, in the order they were added."""
        raw = self.get_gui_setting("favorites", [])
        if isinstance(raw, list):
            return [str(item) for item in raw]
        return []

    def toggle_favorite(self, session_id: str) -> bool:
        """Star or unstar a session; returns whether it is now a favorite."""
        sid = str(session_id)
        favorites = self.favorites()
        if sid in favorites:
            favorites.remove(sid)
            self.set_gui_setting("favorites", favorites)
            return False
        favorites.append(sid)
        self.set_gui_setting("favorites", favorites)
        return True

    def rename_session(self, session_id: str, title: str) -> dict[str, Any]:
        clean = " ".join(str(title or "").split())[:120]
        if not clean:
            raise BackendError("The chat name cannot be empty.")
        session = self.store.update_session(session_id, title=clean)
        if session is None:
            raise BackendError("That chat no longer exists.")
        return session

    def ensure_session(self) -> dict[str, Any]:
        active = self.get_gui_setting("active_session")
        if active and self.store.get_session(str(active)) is not None:
            return self.store.get_session(str(active)) or {}
        sessions = self.sessions()
        chosen = sessions[0]
        self.set_gui_setting("active_session", chosen["id"])
        return chosen

    def create_session(self, title: str = "New chat") -> dict[str, Any]:
        session = self.store.create_session(title or "New chat")
        self.set_gui_setting("active_session", session["id"])
        return session

    def delete_session(self, session_id: str) -> bool:
        sessions = self.store.list_sessions()
        if len(sessions) <= 1:
            raise BackendError("Cannot close the last session")
        deleted = self.store.delete_session(session_id)
        if deleted and self.get_gui_setting("active_session") == session_id:
            remaining = self.store.list_sessions()
            if remaining:
                self.set_gui_setting("active_session", remaining[0]["id"])
        return deleted

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        return self.store.get_session(session_id)

    def search_sessions(self, query: str, *, all_messages: bool = False) -> list[dict[str, Any]]:
        """Search chats: titles and previews by default, or every message."""
        needle = " ".join(str(query or "").split())
        if not needle:
            return []
        if all_messages:
            results = self.store.search_messages(needle)
        else:
            lowered = needle.lower()
            results = []
            for session in self.store.list_sessions():
                title = str(session.get("title") or "")
                preview = str(session.get("preview") or "")
                if lowered in title.lower():
                    item = dict(session)
                    item["match"] = "title"
                    item["snippet"] = ""
                elif lowered in preview.lower():
                    item = dict(session)
                    item["match"] = "preview"
                    item["snippet"] = preview
                else:
                    continue
                results.append(item)
        favorites = set(self.favorites())
        for item in results:
            item["favorite"] = str(item.get("id")) in favorites
        return results

    # ---- per-chat workspace ------------------------------------------
    def workspace_for(self, session_id: str) -> str:
        """Existing workspace folder for a chat, or an empty string."""
        session = self.store.get_session(session_id) or {}
        folder = str(session.get("workspace") or "").strip()
        return folder if folder and Path(folder).is_dir() else ""

    def sync_active_workspace(self, session_id: str) -> str:
        """Mirror the active chat's workspace into the file tool servers."""
        folder = self.workspace_for(session_id)
        set_active_workspace(folder or None)
        return folder

    def set_workspace(self, session_id: str, folder: str | None) -> str:
        """Set or clear the workspace folder for a chat."""
        sid = str(session_id or "")
        if not sid or self.store.get_session(sid) is None:
            raise BackendError("That chat no longer exists.")
        raw = str(folder or "").strip()
        if not raw:
            self.store.update_session(sid, workspace=None)
            if str(self.get_gui_setting("active_session") or "") == sid:
                set_active_workspace(None)
            return ""
        path = Path(os.path.expandvars(os.path.expanduser(raw))).resolve(strict=False)
        if not path.exists():
            raise BackendError("That folder does not exist.")
        if not path.is_dir():
            raise BackendError("Choose a folder, not a file.")
        if path.parent == path:
            raise BackendError("Choose a folder inside a drive, not the whole drive.")
        self.store.update_session(sid, workspace=str(path))
        if str(self.get_gui_setting("active_session") or "") == sid:
            set_active_workspace(str(path))
        return str(path)

    def record_approval_decision(
        self,
        session_id: str,
        tool_name: str,
        decision: str,
        *,
        approval_id: str = "",
        mandatory: bool = False,
    ) -> None:
        """Write one permission decision to the session event journal (no arguments)."""
        sid = str(session_id or "")
        if not sid or self.store.get_session(sid) is None:
            return
        try:
            self.store.append_event(
                sid,
                "approval.decided",
                {
                    "approval_id": str(approval_id or "")[:64],
                    "tool_name": str(tool_name or "tool")[:120],
                    "decision": str(decision or "deny")[:30],
                    "mandatory": bool(mandatory),
                },
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("Could not write the approval audit event: %s", exc)

    def workspace_entries(self, folder: str, limit: int = 200) -> list[dict[str, Any]]:
        """Top-level entries of a folder, folders first, for the context panel."""
        if not folder:
            return []
        try:
            items = sorted(
                Path(folder).iterdir(),
                key=lambda item: (not item.is_dir(), item.name.lower()),
            )
        except OSError as exc:
            raise BackendError("Could not read that folder.") from exc
        entries: list[dict[str, Any]] = []
        for item in items[: max(1, int(limit))]:
            try:
                is_dir = item.is_dir()
                size = 0 if is_dir else item.stat().st_size
            except OSError:
                continue
            entries.append({"name": item.name, "is_dir": is_dir, "size": size})
        return entries

    # ---- skills ---------------------------------------------------------
    def skills_list(self) -> list[dict[str, Any]]:
        """All skill packages; the bundled starters are seeded when missing."""
        from orchestrator import skills as skills_mod

        skills_mod.ensure_starters()
        return [item.to_dict() for item in skills_mod.list_skills()]

    def skill_text(self, name: str) -> str:
        """The raw SKILL.md text of one skill, for the editor."""
        from orchestrator import skills as skills_mod

        try:
            return skills_mod.read_text(name)
        except skills_mod.SkillError as exc:
            raise BackendError(str(exc)) from exc

    def skill_save_text(self, name: str, text: str) -> dict[str, Any]:
        """Save raw SKILL.md text; an empty name is taken from the front matter."""
        from orchestrator import skills as skills_mod

        try:
            slug = str(name or "").strip() or skills_mod.name_from_text(text)
            return skills_mod.save_skill_text(slug, text).to_dict()
        except skills_mod.SkillError as exc:
            raise BackendError(str(exc)) from exc

    def skill_delete(self, name: str) -> str:
        from orchestrator import skills as skills_mod

        try:
            return skills_mod.delete_skill(name)
        except skills_mod.SkillError as exc:
            raise BackendError(str(exc)) from exc

    def skill_set_enabled(self, name: str, enabled: bool) -> dict[str, Any]:
        from orchestrator import skills as skills_mod

        try:
            return skills_mod.set_enabled(name, bool(enabled)).to_dict()
        except skills_mod.SkillError as exc:
            raise BackendError(str(exc)) from exc

    def skill_import_text(self, text: str) -> dict[str, Any]:
        from orchestrator import skills as skills_mod

        try:
            return skills_mod.import_text(text).to_dict()
        except skills_mod.SkillError as exc:
            raise BackendError(str(exc)) from exc

    def skills_validate(self, text: str) -> dict[str, Any]:
        """Parse editor text for the Skills page: {valid, error, name, preview}."""
        from orchestrator import skills as skills_mod

        try:
            skill = skills_mod.parse_skill(text)
        except skills_mod.SkillError as exc:
            return {"valid": False, "error": str(exc), "name": "", "preview": ""}
        return {
            "valid": True,
            "error": "",
            "name": skill.name,
            "preview": skills_mod.preview_block(skill),
        }

    # ---- memory (Phase 6) -------------------------------------------------
    def memory_facts(self) -> dict[str, str]:
        """The pinned facts (DPAPI-sealed at rest, opened for this account)."""
        from orchestrator import preferences

        try:
            return preferences.load_pinned()
        except Exception as exc:  # noqa: BLE001
            raise BackendError("Could not read the pinned facts.") from exc

    def memory_save_fact(self, key: str, value: str) -> dict[str, str]:
        from orchestrator import preferences

        try:
            return preferences.save_fact(key, value)
        except ValueError as exc:
            raise BackendError(str(exc)) from exc

    def memory_delete_fact(self, key: str) -> dict[str, str]:
        from orchestrator import preferences

        try:
            return preferences.delete_fact(key)
        except ValueError as exc:
            raise BackendError(str(exc)) from exc

    def memory_notes(self) -> dict[str, Any]:
        """Recent indexed note files and the knowledge-graph build time."""
        from mcp_servers import knowledge_server

        return {
            "notes": knowledge_server.recent_notes(),
            "graph": knowledge_server.kg_summary(),
        }

    # ---- context inspector (Phase 6) ---------------------------------------
    def context_info(self, session_id: str) -> dict[str, Any]:
        """What the active chat carries: message count, token estimate,
        rolling summary, messages since the summary and last compaction."""
        from orchestrator import context_manager

        session = self.store.get_session(session_id)
        if session is None:
            raise BackendError("That chat no longer exists.")
        messages = self.messages(session_id)
        token_estimate = context_manager.estimate_messages_tokens(
            [{"content": str(item.get("text") or "")} for item in messages]
        )
        through_seq = int(session.get("summary_through_seq") or 0)
        summary = context_manager.parse_summary(
            session.get("summary"), fallback_seq=through_seq
        )
        summary_lines: list[str] = []
        if summary:
            if summary.get("goal"):
                summary_lines.append("Goal: " + str(summary["goal"]))
            for key, label in (
                ("durable_facts", "Facts"),
                ("decisions", "Decisions"),
                ("completed_actions", "Done"),
                ("open_tasks", "Open"),
                ("recent_errors", "Errors"),
            ):
                items = summary.get(key) or []
                if items:
                    summary_lines.append(label + ": " + "; ".join(str(x) for x in items))
        last_compacted_at = ""
        for event in self.store.get_events(session_id):
            if event.get("type") == "context.compacted":
                last_compacted_at = str(event.get("created_at") or "")
        try:
            from orchestrator import preferences, voice_tools

            blocks = voice_tools.instruction_blocks(
                self._load_config(), preferences.load_pinned()
            )
            _prompt, prompt_budget = context_manager.build_prompt(blocks)
            prompt_budget["source"] = "voice"
        except Exception:  # a broken config must not break the inspector
            logger.exception("Could not build the prompt budget")
            prompt_budget = {
                "source": "voice",
                "blocks": [],
                "total_chars": 0,
                "total_tokens": 0,
                "ceiling_tokens": context_manager.PROMPT_TOTAL_TOKENS,
                "over_budget": False,
                "trimmed": [],
            }
        return {
            "message_count": len(messages),
            "token_estimate": token_estimate,
            "has_summary": bool(summary_lines),
            "summary_lines": summary_lines,
            "summary_through_seq": through_seq,
            "since_summary": sum(
                1
                for item in messages
                if int(item.get("seq") or 0) > through_seq
            ),
            "last_compacted_at": last_compacted_at,
            "prompt_budget": prompt_budget,
        }

    def forget_chat(self, session_id: str) -> int:
        """"Forget this chat": empty the transcript and the stored summary.

        The session row (title, workspace) stays; one audit event records the
        action. The caller restarts the voice session so the model's context
        goes with it.
        """
        session = self.store.get_session(session_id)
        if session is None:
            raise BackendError("That chat no longer exists.")
        deleted = self.store.clear_events(session_id)
        self.store.update_session(session_id, summary=None, summary_through_seq=0)
        try:
            self.store.append_event(
                session_id, "chat.forgotten", {"deleted_events": deleted}
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("Could not write the forget audit event: %s", exc)
        return deleted

    def clear_summary(self, session_id: str) -> None:
        """Drop the rolling summary; the chat keeps its transcript."""
        session = self.store.get_session(session_id)
        if session is None:
            raise BackendError("That chat no longer exists.")
        self.store.update_session(session_id, summary=None, summary_through_seq=0)

    def export_chat(self, session_id: str, fmt: str = "markdown") -> str:
        """Build a local transcript export of one chat (no network).

        Returns the conversation as Markdown (default) or plain text; the
        caller saves it to a file the user picks. Only user and assistant
        turns are included — the chat as it reads.
        """
        session = self.store.get_session(session_id)
        if session is None:
            raise BackendError("That chat no longer exists.")
        title = " ".join(str(session.get("title") or "Chat").split()) or "Chat"
        fmt = str(fmt or "markdown").strip().lower()
        markdown = fmt != "text"
        labels = {"user": "You", "assistant": "Hippo"}
        header = [f"# {title}", ""] if markdown else [title, "=" * len(title), ""]
        body: list[str] = []
        for message in self.messages(session_id):
            role = str(message.get("role") or "")
            if role not in labels:
                continue
            text = str(message.get("text") or "").strip()
            if not text:
                continue
            prefix = f"**{labels[role]}:** " if markdown else f"{labels[role]}: "
            body.append(prefix + text)
            body.append("")
        if not body:
            body.append("_(no messages)_\n" if markdown else "(no messages)\n")
        return "\n".join(header + body).rstrip() + "\n"

    def workspace_context_info(self, session_id: str) -> dict[str, Any]:
        """Whether the chat's workspace has a HIPPO.md context file."""
        from orchestrator import workspace as workspace_mod

        folder = self.workspace_for(session_id)
        return workspace_mod.context_file_status(folder or None)

    def messages(self, session_id: str) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for event in self.store.get_events(session_id):
            kind = event.get("type") or ""
            if not kind.startswith("message."):
                continue
            payload = event.get("payload") or {}
            text = str(payload.get("text") or "")
            attachments = [
                item for item in (payload.get("attachments") or []) if isinstance(item, dict)
            ]
            role = kind.split(".", 1)[1]
            if role in {"user", "assistant", "system", "tool", "error"} and (
                text or (role == "user" and attachments)
            ):
                entry: dict[str, Any] = {
                    "role": role,
                    "text": text,
                    "created_at": event.get("created_at"),
                    "seq": event.get("seq"),
                }
                if attachments:
                    entry["attachments"] = attachments
                result.append(entry)
        return result

    def append_message(
        self,
        session_id: str,
        role: str,
        text: str,
        attachments: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        clean = str(text or "").strip()
        meta: list[dict[str, Any]] = []
        for item in attachments or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()[:200]
            if not name:
                continue
            try:
                size = max(0, int(item.get("size") or 0))
                chars = max(0, int(item.get("chars") or 0))
            except (TypeError, ValueError):
                size, chars = 0, 0
            meta.append(
                {
                    "name": name,
                    "kind": str(item.get("kind") or "text")[:20],
                    "size": size,
                    "chars": chars,
                    "ocr": bool(item.get("ocr")),
                    "error": str(item.get("error") or "")[:200],
                }
            )
        if not clean and not meta:
            return None
        session = self.store.get_session(session_id)
        if session is None:
            return None
        # Give a fresh session a useful title from its first user turn.
        if role == "user" and str(session.get("title") or "").strip().lower() in {
            "new chat", "new session", ""
        }:
            source = clean or meta[0]["name"]
            existing = {
                str(s.get("title") or "")
                for s in self.store.list_sessions()
                if str(s.get("id")) != str(session_id)
            }
            new_title = _auto_session_title(source, existing)
            if new_title:
                self.store.update_session(session_id, title=new_title)
        payload: dict[str, Any] = {"text": clean}
        if meta:
            payload["attachments"] = meta
        return self.store.append_event(session_id, f"message.{role}", payload)

    # -- models -----------------------------------------------------------
    def _model_meta(self) -> dict[str, dict[str, Any]]:
        raw = self.store.get_setting(MODEL_META_KEY)
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save_model_meta(self, meta: dict[str, dict[str, Any]]) -> None:
        self.store.set_setting(MODEL_META_KEY, json.dumps(meta, ensure_ascii=False))

    def list_models(self) -> dict[str, Any]:
        meta = self._model_meta()
        rows = []
        for row in self.store.list_model_connections():
            public = model_connections.public_connection(row)
            extra = meta.get(public["id"]) or {}
            public["type"] = str(extra.get("type") or "text-to-text")
            public["tags"] = [str(tag) for tag in (extra.get("tags") or [])]
            rows.append(public)
        return {
            "connections": rows,
            "base_model_id": self.store.get_setting(model_connections.BASE_MODEL_KEY),
        }

    def add_model(self, data: dict[str, Any]) -> dict[str, Any]:
        name = str(data.get("name") or data.get("label") or "").strip()
        if not name:
            raise BackendError("Give the model a name.")
        defaults = model_connections.local_connection_defaults()
        base_url = str(data.get("endpoint") or data.get("base_url") or "").strip()
        if not base_url:
            base_url = str(defaults.get("base_url") or "http://127.0.0.1:8080/v1")
        payload: dict[str, Any] = {
            "label": name[:80],
            "base_url": base_url,
            "model_name": str(data.get("model_name") or name)[:160],
        }
        api_key = data.get("api_key")
        if isinstance(api_key, str) and api_key.strip():
            payload["api_key"] = api_key.strip()
        try:
            row = model_connections.add_connection(self.store, payload)
        except model_connections.ConnectionError as exc:
            raise BackendError(str(exc)) from exc
        meta = self._model_meta()
        meta[row["id"]] = {
            "type": str(data.get("type") or "text-to-text"),
            "tags": [str(tag) for tag in (data.get("tags") or []) if str(tag).strip()],
        }
        self._save_model_meta(meta)
        result = model_connections.public_connection(row)
        result.update(meta[row["id"]])
        return result

    def update_model(self, connection_id: str, data: dict[str, Any]) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if "name" in data or "label" in data:
            payload["label"] = str(data.get("name") or data.get("label") or "").strip()
        if "model_name" in data and str(data.get("model_name") or "").strip():
            payload["model_name"] = str(data["model_name"]).strip()
        if "endpoint" in data or "base_url" in data:
            endpoint = str(data.get("endpoint") or data.get("base_url") or "").strip()
            if endpoint:
                payload["base_url"] = endpoint
        api_key = data.get("api_key")
        if isinstance(api_key, str) and api_key.strip():
            payload["api_key"] = api_key.strip()
        if data.get("clear_api_key"):
            payload["clear_api_key"] = True
        try:
            row = model_connections.update_connection(self.store, connection_id, payload)
        except KeyError:
            raise BackendError("Model connection not found.") from None
        except model_connections.ConnectionError as exc:
            raise BackendError(str(exc)) from exc
        if "type" in data or "tags" in data:
            meta = self._model_meta()
            current = meta.get(connection_id) or {}
            if "type" in data:
                current["type"] = str(data.get("type") or "text-to-text")
            if "tags" in data:
                current["tags"] = [
                    str(tag) for tag in (data.get("tags") or []) if str(tag).strip()
                ]
            meta[connection_id] = current
            self._save_model_meta(meta)
        result = model_connections.public_connection(row)
        extra = self._model_meta().get(connection_id) or {}
        result["type"] = str(extra.get("type") or "text-to-text")
        result["tags"] = [str(tag) for tag in (extra.get("tags") or [])]
        return result

    def delete_model(self, connection_id: str) -> None:
        try:
            model_connections.delete_connection(self.store, connection_id)
        except KeyError:
            raise BackendError("Model connection not found.") from None
        except model_connections.ConnectionError as exc:
            raise BackendError(str(exc)) from exc
        meta = self._model_meta()
        if connection_id in meta:
            meta.pop(connection_id, None)
            self._save_model_meta(meta)

    def select_base_model(self, connection_id: str) -> None:
        try:
            model_connections.select_base_model(self.store, connection_id)
        except KeyError:
            raise BackendError("Model connection not found.") from None
        except model_connections.ConnectionError as exc:
            raise BackendError(str(exc)) from exc

    def test_model(self, connection_id: str) -> dict[str, Any]:
        row = self.store.get_model_connection(connection_id)
        if row is None:
            raise BackendError("Model connection not found.")
        return asyncio.run(model_providers.test_connection(row))

    # -- tools ------------------------------------------------------------
    def catalogue(self) -> ToolCatalogue:
        with self._catalogue_lock:
            if self._catalogue is None:
                self._catalogue = ToolCatalogue(
                    self.store,
                    config=load_config(self.config_path),
                    config_path=self.config_path,
                    settings_path=tool_settings.LOCAL_PATH,
                    use_config_servers=True,
                )
            return self._catalogue

    def start_tools_async(self) -> None:
        """Start configured MCP servers once in a background thread."""
        with self._catalogue_lock:
            if self._tools_started or self._tools_starting:
                return
            self._tools_starting = True
            self._tools_error = ""
            self._tools_stop.clear()

        def worker() -> None:
            # One persistent loop owns every MCP subprocess transport, so
            # start/refresh/restart/close all run on the same loop.
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            with self._catalogue_lock:
                self._tools_loop = loop
            try:
                catalogue = self.catalogue()
                loop.run_until_complete(catalogue.start())
                with self._catalogue_lock:
                    self._tools_started = True
            except Exception as exc:  # noqa: BLE001 - a broken server must not kill the GUI
                logger.exception("Could not start MCP servers")
                with self._catalogue_lock:
                    self._tools_error = str(exc) or type(exc).__name__
            finally:
                with self._catalogue_lock:
                    self._tools_starting = False

            # Keep the loop running so Refresh, server toggles and tool calls
            # can run on it after startup. Stopping it here made every later
            # reload hang until its timeout.
            if not self._tools_stop.is_set():
                loop.run_forever()
            with self._catalogue_lock:
                catalogue = self._catalogue
            if catalogue is not None:
                try:
                    loop.run_until_complete(catalogue.close())
                except Exception:
                    logger.debug("Could not close tool catalogue", exc_info=True)
            try:
                loop.close()
            except Exception:
                pass

        self._tools_thread = threading.Thread(target=worker, name="hippo-tools", daemon=True)
        self._tools_thread.start()

    def _await_on_tools_loop(self, coro: Any, timeout: float = 180.0) -> Any:
        with self._catalogue_lock:
            loop = self._tools_loop
        if loop is None:
            raise BackendError("Tools are not running yet.")
        future = asyncio.run_coroutine_threadsafe(coro, loop)
        return future.result(timeout=timeout)

    def _wait_for_tools(self, timeout: float = 180.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.tools_ready() or self.tools_error():
                return
            time.sleep(0.2)
        if self.tools_error():
            raise BackendError(self.tools_error())
        raise BackendError("MCP servers did not start in time.")

    def tools_ready(self) -> bool:
        with self._catalogue_lock:
            return self._tools_started

    def tools_starting(self) -> bool:
        with self._catalogue_lock:
            return self._tools_starting

    def tools_error(self) -> str:
        with self._catalogue_lock:
            return self._tools_error

    def tools_snapshot(self, session_id: str | None) -> dict[str, Any]:
        if not self.tools_ready():
            return {
                "ready": False,
                "starting": self.tools_starting(),
                "error": self.tools_error(),
                "tools": [],
                "servers": [],
                "master_enabled": self.store.get_setting(TOOLS_ENABLED_KEY) != "0",
                "session_id": session_id,
            }
        catalogue = self.catalogue()
        return {
            "ready": True,
            "starting": False,
            "error": "",
            "tools": catalogue.list_effective(session_id),
            "servers": catalogue.server_statuses(),
            "master_enabled": self.store.get_setting(TOOLS_ENABLED_KEY) != "0",
            "session_id": session_id,
        }

    def refresh_tools(self) -> dict[str, Any]:
        catalogue = self.catalogue()
        if not self.tools_ready():
            self.start_tools_async()
            self._wait_for_tools()
        self._await_on_tools_loop(catalogue.refresh())
        return self.tools_snapshot(None)

    def restart_tools(self) -> dict[str, Any]:
        catalogue = self.catalogue()
        if not self.tools_ready():
            self.start_tools_async()
            self._wait_for_tools()
        self._await_on_tools_loop(catalogue.restart())
        return self.tools_snapshot(None)

    def set_tool_enabled(self, tool_name: str, enabled: bool) -> dict[str, Any]:
        catalogue = self.catalogue()
        try:
            overrides = tool_settings.set_global(
                tool_name, {"enabled": bool(enabled)}, path=catalogue.settings_path
            )
        except tool_settings.SettingsError as exc:
            raise BackendError(str(exc)) from exc
        return overrides

    def reset_tool_enabled(self, tool_name: str) -> None:
        catalogue = self.catalogue()
        tool_settings.reset_global(tool_name, path=catalogue.settings_path)

    def set_server_enabled(self, server_name: str, enabled: bool) -> None:
        catalogue = self.catalogue()
        try:
            tool_settings.set_server_enabled(
                server_name, bool(enabled), path=catalogue.settings_path
            )
        except tool_settings.SettingsError as exc:
            raise BackendError(str(exc)) from exc

    def set_tools_master(self, enabled: bool) -> None:
        self.store.set_setting(TOOLS_ENABLED_KEY, "1" if enabled else "0")

    # -- pipeline ---------------------------------------------------------
    def _cue_values(self, config: dict[str, Any]) -> dict[str, Any]:
        runtime = config.get("runtime") if isinstance(config.get("runtime"), dict) else {}
        client = runtime.get("client") if isinstance(runtime.get("client"), dict) else {}
        cue: dict[str, Any] = {}
        for field in CUE_FIELDS:
            key = "cue_" + field["k"]
            raw = client.get(key, CUE_DEFAULTS.get(field["k"]))
            kind = field["t"]
            if kind == "bool":
                cue[field["k"]] = bool(raw)
            elif kind == "int":
                try:
                    cue[field["k"]] = int(raw)
                except (TypeError, ValueError):
                    cue[field["k"]] = CUE_DEFAULTS.get(field["k"], 0)
            elif kind == "num":
                try:
                    cue[field["k"]] = float(raw)
                except (TypeError, ValueError):
                    cue[field["k"]] = CUE_DEFAULTS.get(field["k"], 0.0)
            else:
                cue[field["k"]] = str(raw if raw is not None else "")
        return cue

    def pipeline_state(self) -> dict[str, Any]:
        try:
            base = pipeline_config.load_pipeline(self.config_path)
        except Exception as exc:  # noqa: BLE001
            raise BackendError(f"Could not read the pipeline config: {exc}") from exc
        config = self._load_config()
        blocks = config.get("blocks") if isinstance(config.get("blocks"), dict) else {}
        llm = ((blocks.get("llm") or {}).get("settings") or {})
        stages = base["stages"]
        stp = stages["stt"]["settings"]
        llm_st = stages["llm"]["settings"]
        tts = stages["tts"]["settings"]
        vad = {field["k"]: stages["vad"]["settings"].get(field["k"]) for field in VAD_FIELDS}
        state = {
            "stages": stages,
            "stt_model": str(stp.get("openai_stt_model") or ""),
            "llm_model": str(llm_st.get("model_name") or ""),
            "tts_model": str(tts.get("openai_tts_model") or ""),
            "endpoints": {
                "stt": str(stp.get("openai_stt_base_url") or ""),
                "llm": str(llm_st.get("responses_api_base_url") or ""),
                "tts": str(tts.get("openai_tts_base_url") or ""),
            },
            "stream": bool(llm.get("responses_api_stream", True)),
            "vad": vad,
            "cue": self._cue_values(config),
            "config_file": "hippo.yaml",
        }
        state["raw"] = self.pipeline_text(state)
        return state

    def pipeline_text(self, state: dict[str, Any]) -> str:
        fmt = pipeline_config._format_scalar

        def value_text(value: Any) -> str:
            if value is None:
                return '""'
            return fmt(value)

        lines = [
            "# Hippo pipeline configuration - real keys in configs/hippo.yaml",
            "blocks.stt.settings.openai_stt_model: " + value_text(state["stt_model"]),
            "blocks.stt.settings.openai_stt_base_url: " + value_text(state["endpoints"]["stt"]),
            "blocks.llm.settings.model_name: " + value_text(state["llm_model"]),
            "blocks.llm.settings.responses_api_base_url: "
            + value_text(state["endpoints"]["llm"]),
            "blocks.llm.settings.responses_api_stream: " + value_text(bool(state["stream"])),
            "blocks.tts.settings.openai_tts_model: " + value_text(state["tts_model"]),
            "blocks.tts.settings.openai_tts_base_url: " + value_text(state["endpoints"]["tts"]),
            "",
            "# VAD - when speech starts, ends and may interrupt",
        ]
        for field in VAD_FIELDS:
            lines.append(
                "blocks.vad.settings." + field["k"] + ": "
                + value_text(state["vad"].get(field["k"]))
            )
        lines.extend(["", "# Cue - stop / hold detection while Hippo speaks"])
        for field in CUE_FIELDS:
            lines.append(
                "runtime.client.cue_" + field["k"] + ": "
                + value_text(state["cue"].get(field["k"]))
            )
        return "\n".join(lines)

    def validate_pipeline_state(self, state: dict[str, Any]) -> list[str]:
        errors: list[str] = []
        if not str(state.get("stt_model") or "").strip():
            errors.append("STT model cannot be empty")
        if not str(state.get("llm_model") or "").strip():
            errors.append("LLM model cannot be empty")
        if not str(state.get("tts_model") or "").strip():
            errors.append("TTS model cannot be empty")
        for stage in ("stt", "llm", "tts"):
            url = str((state.get("endpoints") or {}).get(stage) or "").strip()
            if not (url.startswith("http://") or url.startswith("https://")):
                errors.append(f"{stage} endpoint must start with http:// or https://")
        for field in VAD_FIELDS:
            key = field["k"]
            value = (state.get("vad") or {}).get(key)
            if field["t"] == "bool":
                if not isinstance(value, bool):
                    errors.append(f"vad.{key} must be true or false")
            elif field["t"] == "int":
                try:
                    int(value)
                except (TypeError, ValueError):
                    errors.append(f"vad.{key} must be a whole number")
            elif field["t"] == "num":
                try:
                    number = float(value)
                    if "min" in field and number < field["min"]:
                        errors.append(f"vad.{key} must be at least {field['min']}")
                    if "max" in field and number > field["max"]:
                        errors.append(f"vad.{key} must be at most {field['max']}")
                except (TypeError, ValueError):
                    errors.append(f"vad.{key} must be a number")
        for field in CUE_FIELDS:
            key = field["k"]
            value = (state.get("cue") or {}).get(key)
            kind = field["t"]
            if kind == "bool":
                if not isinstance(value, bool):
                    errors.append(f"cue.{key} must be true or false")
            elif kind == "select":
                if str(value) not in field.get("opts", []):
                    errors.append(f"cue.{key} must be one of: {', '.join(field['opts'])}")
            elif kind == "int":
                try:
                    int(value)
                except (TypeError, ValueError):
                    errors.append(f"cue.{key} must be a whole number")
            elif kind == "num":
                try:
                    number = float(value)
                    if "min" in field and number < field["min"]:
                        errors.append(f"cue.{key} must be at least {field['min']}")
                    if "max" in field and number > field["max"]:
                        errors.append(f"cue.{key} must be at most {field['max']}")
                except (TypeError, ValueError):
                    errors.append(f"cue.{key} must be a number")
            else:
                if value is None:
                    errors.append(f"cue.{key} cannot be empty")
        return errors

    def _updates_from_state(self, state: dict[str, Any]) -> list[tuple[list[str], Any]]:
        updates: list[tuple[list[str], Any]] = [
            (["blocks", "stt", "settings", "openai_stt_model"], str(state["stt_model"]).strip()),
            (["blocks", "stt", "settings", "openai_stt_base_url"],
             str(state["endpoints"]["stt"]).strip()),
            (["blocks", "llm", "settings", "model_name"], str(state["llm_model"]).strip()),
            (["blocks", "llm", "settings", "responses_api_base_url"],
             str(state["endpoints"]["llm"]).strip()),
            (["blocks", "llm", "settings", "responses_api_stream"], bool(state["stream"])),
            (["blocks", "tts", "settings", "openai_tts_model"], str(state["tts_model"]).strip()),
            (["blocks", "tts", "settings", "openai_tts_base_url"],
             str(state["endpoints"]["tts"]).strip()),
        ]
        for field in VAD_FIELDS:
            key = field["k"]
            value = (state.get("vad") or {}).get(key)
            kind = field["t"]
            if kind == "bool":
                converted = bool(value)
            elif kind == "int":
                converted = _parse_int(value, f"vad.{key}")
            elif kind == "num":
                converted = _parse_float(value, f"vad.{key}")
            else:
                converted = str(value)
            updates.append((["blocks", "vad", "settings", key], converted))
        for field in CUE_FIELDS:
            key = field["k"]
            value = (state.get("cue") or {}).get(key)
            kind = field["t"]
            if kind == "bool":
                converted = _parse_bool(value, f"cue.{key}")
            elif kind == "int":
                converted = _parse_int(value, f"cue.{key}")
            elif kind == "num":
                converted = _parse_float(value, f"cue.{key}")
            else:
                converted = str(value if value is not None else "").strip()
            updates.append((["runtime", "client", "cue_" + key], converted))
        return updates

    def _write_updates(self, updates: list[tuple[list[str], Any]]) -> dict[str, Any]:
        try:
            text = pipeline_config._read_text(self.config_path)
        except OSError as exc:
            raise BackendError(f"Could not read hippo.yaml: {exc}") from exc
        try:
            new_text = pipeline_config._update_yaml_text(text, updates)
            pipeline_config._write_atomic(self.config_path, new_text)
        except pipeline_config.PipelineError as exc:
            raise BackendError(str(exc)) from exc
        except OSError as exc:
            raise BackendError(f"Could not save hippo.yaml: {exc}") from exc
        return self.pipeline_state()

    def save_pipeline_fields(self, data: dict[str, Any]) -> dict[str, Any]:
        state = self.pipeline_state()
        if "stt_model" in data:
            state["stt_model"] = str(data["stt_model"])
        if "llm_model" in data:
            state["llm_model"] = str(data["llm_model"])
        if "tts_model" in data:
            state["tts_model"] = str(data["tts_model"])
        endpoints = data.get("endpoints")
        if isinstance(endpoints, dict):
            for key in ("stt", "llm", "tts"):
                if key in endpoints:
                    state["endpoints"][key] = str(endpoints[key])
        if "stream" in data:
            state["stream"] = bool(data["stream"])
        vad = data.get("vad")
        if isinstance(vad, dict):
            for field in VAD_FIELDS:
                key = field["k"]
                if key in vad:
                    value = vad[key]
                    if field["t"] == "bool":
                        state["vad"][key] = _parse_bool(value, f"vad.{key}")
                    elif field["t"] == "int":
                        state["vad"][key] = _parse_int(value, f"vad.{key}")
                    elif field["t"] == "num":
                        state["vad"][key] = _parse_float(value, f"vad.{key}")
                    else:
                        state["vad"][key] = str(value)
        cue = data.get("cue")
        if isinstance(cue, dict):
            for field in CUE_FIELDS:
                key = field["k"]
                if key in cue:
                    value = cue[key]
                    if field["t"] == "bool":
                        state["cue"][key] = _parse_bool(value, f"cue.{key}")
                    elif field["t"] == "int":
                        state["cue"][key] = _parse_int(value, f"cue.{key}")
                    elif field["t"] == "num":
                        state["cue"][key] = _parse_float(value, f"cue.{key}")
                    else:
                        state["cue"][key] = str(value)
        errors = self.validate_pipeline_state(state)
        if errors:
            raise BackendError(errors[0])
        return self._write_updates(self._updates_from_state(state))

    def _allowed_paths(self) -> dict[tuple[str, ...], tuple[str, Any]]:
        allowed: dict[tuple[str, ...], tuple[str, Any]] = {}
        for stage, spec in pipeline_config.STAGE_FIELDS.items():
            allowed[("blocks", stage, "backend")] = ("str", spec["backend"]["choices"])
            for key, kind in spec["settings"].items():
                allowed[("blocks", stage, "settings", key)] = (kind, None)
        allowed[("blocks", "llm", "settings", "responses_api_stream")] = ("bool", None)
        for field in VAD_FIELDS:
            path = ("blocks", "vad", "settings", field["k"])
            kind = {"num": "float", "int": "int", "bool": "bool"}.get(field["t"], "str")
            # VAD settings can carry zero (e.g. speculative_reopen_ms), so only
            # reject empty strings for boolean/number fields.
            allowed[path] = (kind, None)
        for field in CUE_FIELDS:
            path = ("runtime", "client", "cue_" + field["k"])
            if field["t"] == "select":
                allowed[path] = ("select", field["opts"])
            elif field["t"] == "num":
                allowed[path] = ("float", None)
            else:
                allowed[path] = ({"int": "int", "bool": "bool"}.get(field["t"], "str"), None)
        return allowed

    def _coerce_path_value(
        self, path: tuple[str, ...], raw: str, rule: tuple[str, Any]
    ) -> Any:
        kind, extra = rule
        name = ".".join(path)
        text = raw.strip()
        try:
            parsed = yaml.safe_load(text) if text != "" else ""
        except yaml.YAMLError:
            parsed = text
        if kind == "bool":
            return _parse_bool(parsed, name)
        if kind == "int":
            return _parse_int(parsed, name)
        if kind == "float":
            return _parse_float(parsed, name)
        if kind == "select":
            value = str(parsed).strip()
            if value not in (extra or []):
                raise BackendError(f"{name} must be one of: {', '.join(extra or [])}.")
            return value
        value = str(parsed if parsed is not None else "").strip()
        if path[-1] == "backend":
            if value not in (extra or []):
                raise BackendError(f"{name} must be one of: {', '.join(extra or [])}.")
        elif path[-1].endswith("_base_url"):
            if not (value.startswith("http://") or value.startswith("https://")):
                raise BackendError(f"{name} must start with http:// or https://.")
        elif kind == "str" and not value:
            raise BackendError(f"{name} cannot be empty.")
        return value

    def _text_updates(self, text: str) -> tuple[list[tuple[list[str], Any]], list[str]]:
        allowed = self._allowed_paths()
        updates: list[tuple[list[str], Any]] = []
        errors: list[str] = []
        for number, line in enumerate(str(text or "").splitlines(), start=1):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if ":" not in stripped:
                errors.append(f"Line {number}: expected 'key: value'")
                continue
            key, value = stripped.split(":", 1)
            path = tuple(part.strip() for part in key.strip().split(".") if part.strip())
            if path not in allowed:
                errors.append(f"Line {number}: unknown key {key.strip()}")
                continue
            try:
                converted = self._coerce_path_value(path, value, allowed[path])
            except BackendError as exc:
                errors.append(f"Line {number}: {exc}")
                continue
            # Range checks for known numeric fields.
            field = None
            for group in (CUE_FIELDS, VAD_FIELDS):
                for candidate in group:
                    if path[-1] == candidate["k"]:
                        # Match the group by path prefix so identically named
                        # keys cannot pick the wrong field definition.
                        if path[0] == "blocks" and group is VAD_FIELDS:
                            field = candidate
                        elif path[0] == "runtime" and group is CUE_FIELDS:
                            field = candidate
                        break
                if field is not None:
                    break
            if field and isinstance(converted, (int, float)) and not isinstance(converted, bool):
                if "min" in field and converted < field["min"]:
                    errors.append(f"Line {number}: {path[-1]} must be at least {field['min']}")
                    continue
                if "max" in field and converted > field["max"]:
                    errors.append(f"Line {number}: {path[-1]} must be at most {field['max']}")
                    continue
            updates.append((list(path), converted))
        return updates, errors

    def state_from_pipeline_text(self, text: str) -> dict[str, Any]:
        """Validate raw pipeline text and merge it over the current config.

        Nothing is written to disk; the Pipeline pane uses this to validate
        while the user types and to stage edits before Apply & Restart.
        """
        updates, errors = self._text_updates(text)
        if errors:
            raise BackendError(errors[0])
        state = self.pipeline_state()
        for path, value in updates:
            if path[:3] == ["blocks", "stt", "settings"]:
                key = path[3]
                if key == "openai_stt_model":
                    state["stt_model"] = str(value)
                elif key == "openai_stt_base_url":
                    state["endpoints"]["stt"] = str(value)
            elif path[:3] == ["blocks", "llm", "settings"]:
                key = path[3]
                if key == "model_name":
                    state["llm_model"] = str(value)
                elif key == "responses_api_base_url":
                    state["endpoints"]["llm"] = str(value)
                elif key == "responses_api_stream":
                    state["stream"] = bool(value)
            elif path[:3] == ["blocks", "tts", "settings"]:
                key = path[3]
                if key == "openai_tts_model":
                    state["tts_model"] = str(value)
                elif key == "openai_tts_base_url":
                    state["endpoints"]["tts"] = str(value)
            elif path[:2] == ["blocks", "vad"]:
                key = path[3]
                if key in state["vad"]:
                    state["vad"][key] = value
            elif path[:2] == ["runtime", "client"] and path[2].startswith("cue_"):
                key = path[2][4:]
                if key in state["cue"]:
                    state["cue"][key] = value
        errors = self.validate_pipeline_state(state)
        if errors:
            raise BackendError(errors[0])
        state["raw"] = self.pipeline_text(state)
        return state

    def apply_pipeline_text(self, text: str) -> dict[str, Any]:
        updates, errors = self._text_updates(text)
        if errors:
            raise BackendError(errors[0])
        if not updates:
            raise BackendError("Nothing to update.")
        # Run the cross-field checks before touching the YAML file.
        self.state_from_pipeline_text(text)
        return self._write_updates(updates)

    # -- system prompt ----------------------------------------------------
    def system_prompt_info(self) -> dict[str, Any]:
        """The workbench and voice prompts, matching GET /api/system-prompt."""
        from orchestrator.agent_runtime import DEFAULT_SYSTEM_PROMPT, SYSTEM_PROMPT_KEY

        custom = (self.store.get_setting(SYSTEM_PROMPT_KEY) or "").strip()
        try:
            voice = pipeline_config.load_voice_prompt(self.config_path)
        except Exception:  # noqa: BLE001 - a broken config must not break the page
            logger.exception("Could not read the voice prompt")
            voice = ""
        return {
            "workbench": {
                "text": custom or DEFAULT_SYSTEM_PROMPT,
                "default": DEFAULT_SYSTEM_PROMPT,
                "custom": bool(custom),
            },
            "voice": {"text": voice, "config_file": "hippo.yaml"},
        }

    def save_system_prompt(self, *, workbench: str | None = None) -> dict[str, Any]:
        """Save the workbench prompt; an empty string restores the default."""
        from orchestrator.agent_runtime import SYSTEM_PROMPT_KEY

        if workbench is not None:
            self.store.set_setting(SYSTEM_PROMPT_KEY, str(workbench).strip())
        return self.system_prompt_info()

    def save_voice_prompt(self, text: str) -> dict[str, Any]:
        """Save the voice prompt to configs/hippo.yaml (comments are kept)."""
        try:
            pipeline_config.set_voice_prompt(self.config_path, text)
        except pipeline_config.PipelineError as exc:
            raise BackendError(str(exc)) from exc
        except OSError as exc:
            raise BackendError(f"Could not save the voice prompt: {exc}") from exc
        return self.system_prompt_info()

    # -- integrations / health -------------------------------------------
    def test_integration(self, integration_id: str) -> dict[str, Any]:
        try:
            return asyncio.run(
                integrations.test_integration(
                    integration_id,
                    self.store,
                    self.catalogue(),
                    self.shared_browser,
                    config_path=self.config_path,
                )
            )
        except KeyError as exc:
            raise BackendError("Integration not found.") from exc

    def integrations_snapshot(self) -> list[dict[str, Any]]:
        return asyncio.run(
            integrations.build_snapshot(
                self.store,
                self.catalogue(),
                self.shared_browser,
                config_path=self.config_path,
            )
        )

    def _service_health(self, base_url: str) -> bool:
        base = str(base_url or "").strip().rstrip("/")
        if not base:
            return False
        if base.endswith("/v1"):
            base = base[:-3]
        try:
            with httpx.Client(timeout=httpx.Timeout(0.6), follow_redirects=False) as client:
                response = client.get(base + "/health")
            return response.status_code < 400
        except Exception:
            return False

    def _gpu_info(self) -> dict[str, Any]:
        try:
            kwargs: dict[str, Any] = {}
            if os.name == "nt":
                kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
            result = subprocess.run(
                [
                    "nvidia-smi",
                    "--query-gpu=name,memory.used,memory.total",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                timeout=1.5,
                **kwargs,
            )
            if result.returncode == 0:
                line = (result.stdout or "").strip().splitlines()[0]
                parts = [part.strip() for part in line.split(",")]
                if len(parts) >= 3:
                    used = float(parts[1])
                    total = float(parts[2])
                    return {
                        "available": True,
                        "name": parts[0],
                        "used_mb": used,
                        "total_mb": total,
                        "percent": (used / total * 100.0) if total else 0.0,
                    }
        except Exception:
            pass
        return {"available": False, "name": "", "used_mb": 0.0, "total_mb": 0.0, "percent": 0.0}

    def health_snapshot(self) -> dict[str, Any]:
        state = self.pipeline_state()
        config = self._load_config()
        runtime = config.get("runtime") if isinstance(config.get("runtime"), dict) else {}
        threads = runtime.get("torch_num_threads") or 4
        cpu = psutil.cpu_percent(interval=None)
        memory = psutil.virtual_memory()
        try:
            process = psutil.Process()
            process_mb = process.memory_info().rss / (1024 * 1024)
        except Exception:
            process_mb = 0.0
        gpu = self._gpu_info()
        llm_ok = self._service_health(state["endpoints"]["llm"])
        stt_ok = self._service_health(state["endpoints"]["stt"])
        tts_ok = self._service_health(state["endpoints"]["tts"])
        cue = state["cue"]
        components = [
            {
                "name": "VAD",
                "sub": "silero - on-device",
                "ok": True,
                "val": "listening",
            },
            {
                "name": "STT",
                "sub": f"{state['stt_model']} - {state['endpoints']['stt']}",
                "ok": stt_ok,
                "val": "ready" if stt_ok else "offline",
            },
            {
                "name": "LLM",
                "sub": f"{state['llm_model']} - {state['endpoints']['llm']}",
                "ok": llm_ok,
                "val": "ready" if llm_ok else "offline",
            },
            {
                "name": "TTS",
                "sub": f"{state['tts_model']} - {state['endpoints']['tts']}",
                "ok": tts_ok,
                "val": "ready" if tts_ok else "offline",
            },
            {
                "name": "Cue gate",
                "sub": (
                    f"{cue.get('device')} - {cue.get('model_dir')}"
                    if cue.get("enabled") else "disabled"
                ),
                "ok": bool(cue.get("enabled")),
                "val": "armed" if cue.get("enabled") else "off",
            },
        ]
        return {
            "cpu_percent": cpu,
            "threads": threads,
            "memory_percent": memory.percent,
            "memory_used_gb": memory.used / (1024 ** 3),
            "memory_total_gb": memory.total / (1024 ** 3),
            "process_mb": process_mb,
            "gpu": gpu,
            "components": components,
            "services": {"llm": llm_ok, "stt": stt_ok, "tts": tts_ok},
            "pipeline": state,
        }
