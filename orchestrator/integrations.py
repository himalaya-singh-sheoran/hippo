"""Integration health and configuration snapshot for the Integrations panel.

Only typed, non-secret fields leave this module. API keys reduce to a boolean
``has_key``. Every check is one bounded local request.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

import httpx
import yaml

from orchestrator import tool_settings
from orchestrator.shared_browser import SharedBrowser
from orchestrator.tool_link import ToolCatalogue

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "configs" / "hippo.yaml"
HEALTH_TIMEOUT = 2.0


def _load_config(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return {}
    return data if isinstance(data, dict) else {}


def _health_url(base_url: str) -> str:
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        return ""
    if base.endswith("/v1"):
        base = base[:-3]
    return base + "/health"


async def _is_healthy(url: str) -> bool:
    if not url:
        return False
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(HEALTH_TIMEOUT), follow_redirects=False
        ) as client:
            response = await client.get(url)
        return response.status_code < 400
    except Exception:
        return False


def _service_card(
    *,
    service_id: str,
    name: str,
    url: str,
    healthy: bool,
    ok_detail: str,
    hint: str,
    kind: str = "service",
) -> dict[str, Any]:
    return {
        "id": service_id,
        "name": name,
        "kind": kind,
        "status": "ready" if healthy else "offline",
        "detail": ok_detail if healthy else f"Not answering at {url}" if url else "Not configured",
        "hint": "" if healthy else hint,
        "testable": True,
    }


async def build_snapshot(
    store: Any,
    catalogue: ToolCatalogue,
    shared_browser: SharedBrowser,
    *,
    config_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    path = Path(config_path) if config_path else CONFIG_PATH
    config = _load_config(path)
    blocks = config.get("blocks") if isinstance(config.get("blocks"), dict) else {}
    llm_settings = ((blocks.get("llm") or {}).get("settings") or {})
    stt_settings = ((blocks.get("stt") or {}).get("settings") or {})
    tts_settings = ((blocks.get("tts") or {}).get("settings") or {})
    tools_cfg = config.get("tools") if isinstance(config.get("tools"), dict) else {}

    llm_base = str(llm_settings.get("responses_api_base_url") or "http://127.0.0.1:8080/v1")
    stt_base = str(stt_settings.get("openai_stt_base_url") or "http://127.0.0.1:8090/v1")
    tts_base = str(tts_settings.get("openai_tts_base_url") or "http://127.0.0.1:8091/v1")
    browser_url = "http://127.0.0.1:9222"

    llm_ok, stt_ok, tts_ok, cdp_ok = await asyncio.gather(
        _is_healthy(_health_url(llm_base)),
        _is_healthy(_health_url(stt_base)),
        _is_healthy(_health_url(tts_base)),
        asyncio.to_thread(shared_browser.cdp_ok),
    )

    cards: list[dict[str, Any]] = [
        _service_card(
            service_id="llm",
            name="LLM endpoint (OpenAI-compatible)",
            url=str(_health_url(llm_base)),
            healthy=llm_ok,
            ok_detail=f"{llm_settings.get('model_name') or 'model'} at {llm_base}",
            # Hippo does not manage the LLM server; the user starts their own
            # endpoint (llama.cpp, Ollama, vLLM, cloud) and points the config at it.
            hint="Start your OpenAI-compatible server, or fix blocks.llm.settings in configs\\hippo.yaml.",
        ),
        _service_card(
            service_id="stt",
            name="Parakeet STT",
            url=_health_url(stt_base),
            healthy=stt_ok,
            ok_detail=f"{stt_settings.get('openai_stt_model') or 'speech to text'} at {stt_base}",
            hint="Run scripts\\start-stt.ps1.",
        ),
        _service_card(
            service_id="tts",
            name="goonj TTS",
            url=_health_url(tts_base),
            healthy=tts_ok,
            ok_detail=f"{tts_settings.get('openai_tts_model') or 'text to speech'} at {tts_base}",
            hint="Run scripts\\start-tts.ps1.",
        ),
        {
            "id": "browser",
            "name": "Chrome shared tab (CDP)",
            "kind": "service",
            "status": "ready" if cdp_ok else "offline",
            "detail": (
                "Debug port on 127.0.0.1:9222 is ready for a shared tab."
                if cdp_ok
                else "Chrome's debug port is not running."
            ),
            "hint": "" if cdp_ok else "Use Start Chrome for sharing in the Shared tab panel, or run scripts\\start-browser.ps1.",
            "testable": True,
        },
    ]

    # MCP servers
    server_status = {row["name"]: row for row in catalogue.server_statuses()}
    entries = config.get("mcp_servers") if isinstance(config.get("mcp_servers"), dict) else {}
    for name, settings in entries.items():
        if not isinstance(settings, dict):
            continue
        config_enabled = bool(settings.get("enabled", True))
        override_enabled = tool_settings.server_enabled(str(name), path=catalogue.settings_path)
        enabled = config_enabled and override_enabled
        status_row = server_status.get(str(name), {})
        running = bool(status_row.get("running"))
        if not enabled:
            state = "disabled"
            detail = "Turned off for the UI."
        elif running:
            state = "ready"
            count = int(status_row.get("tool_count") or 0)
            detail = f"{count} tool(s) available."
        else:
            state = "offline"
            detail = str(status_row.get("detail") or status_row.get("status") or "Not running.")
        cards.append(
            {
                "id": f"mcp:{name}",
                "name": f"MCP · {name}",
                "kind": "mcp_server",
                "server_name": str(name),
                "status": state,
                "detail": detail,
                "hint": "Use Restart MCP servers after changing server settings in configs\\hippo.yaml.",
                "enabled": enabled,
                "testable": False,
            }
        )

    # Feature integration cards
    email_cfg = (tools_cfg.get("email") or {}) if isinstance(tools_cfg.get("email"), dict) else {}
    email_enabled = bool((entries.get("email") or {}).get("enabled", True))
    cards.append(
        {
            "id": "email",
            "name": "Email (Gmail / SMTP)",
            "kind": "feature",
            "status": "configured" if email_enabled else "disabled",
            "detail": (
                f"Drafts open a local preview page (port {((email_cfg.get('preview') or {}).get('port') or 8765)}); "
                f"transport: {email_cfg.get('transport') or 'auto'}."
            ),
            "hint": "Run scripts\\set-gmail-oauth.ps1 for the Gmail API, or scripts\\set-email-password.ps1 for SMTP. Sending always asks for approval.",
            "testable": False,
        }
    )

    job_cfg = (tools_cfg.get("job_hunt") or {}) if isinstance(tools_cfg.get("job_hunt"), dict) else {}
    resume_path = str(job_cfg.get("resume_path") or "")
    resume_exists = bool(resume_path) and Path(resume_path).expanduser().is_file()
    cards.append(
        {
            "id": "job_hunt",
            "name": "Job hunt",
            "kind": "feature",
            "status": "configured" if resume_path else "attention",
            "detail": (
                f"Resume: {'found' if resume_exists else 'set but not found'}. "
                f"Workbook path: {job_cfg.get('excel_path') or 'not set'}. "
                f"JSearch key: {'saved' if job_cfg.get('jsearch_api_key') else 'not set'}."
            ),
            "hint": "Set tools.job_hunt.resume_path and excel_path in configs\\hippo.yaml.",
            "testable": False,
        }
    )

    knowledge_cfg = (tools_cfg.get("knowledge") or {}) if isinstance(tools_cfg.get("knowledge"), dict) else {}
    roots = knowledge_cfg.get("roots") or []
    cards.append(
        {
            "id": "knowledge",
            "name": "Knowledge (local notes)",
            "kind": "feature",
            "status": "configured" if roots else "attention",
            "detail": (
                f"Roots: {', '.join(str(root) for root in roots) or 'none'}. "
                f"Types: {', '.join(str(ext) for ext in (knowledge_cfg.get('extensions') or [])) or 'default'}."
            ),
            "hint": "Set tools.knowledge.roots in configs\\hippo.yaml.",
            "testable": False,
        }
    )

    macros_dir = ROOT / "data" / "macros"
    macro_count = len(list(macros_dir.glob("*.json"))) if macros_dir.is_dir() else 0
    cards.append(
        {
            "id": "macros",
            "name": "Voice macros",
            "kind": "feature",
            "status": "configured" if macro_count else "ready",
            "detail": f"{macro_count} saved macro(s) under data\\macros.",
            "hint": "Macros run through the voice client; blocked approval tools are refused at save time.",
            "testable": False,
        }
    )

    try:
        from orchestrator import skills as skills_mod

        skill_items = skills_mod.list_skills()
        skill_count = len(skill_items)
        skill_on = sum(1 for item in skill_items if item.enabled and item.valid)
        skill_detail = f"{skill_count} skill package(s), {skill_on} on, under data\\skills."
    except Exception:  # a broken skills folder must not break the panel
        logger.exception("Could not read the skills folder")
        skill_detail = "Skill packages could not be read."
    cards.append(
        {
            "id": "skills",
            "name": "Skills",
            "kind": "feature",
            "status": "configured" if skill_count else "ready",
            "detail": skill_detail,
            "hint": "Enabled skills add guidance to new chats; saving or deleting a skill from chat asks for approval.",
            "testable": False,
        }
    )
    return cards


async def test_integration(
    integration_id: str,
    store: Any,
    catalogue: ToolCatalogue,
    shared_browser: SharedBrowser,
    *,
    config_path: Path | str | None = None,
) -> dict[str, Any]:
    cards = await build_snapshot(
        store, catalogue, shared_browser, config_path=config_path
    )
    for card in cards:
        if card["id"] == integration_id:
            return {
                "ok": card["status"] == "ready",
                "status": card["status"],
                "detail": card["detail"],
                "hint": card.get("hint", ""),
            }
    raise KeyError(integration_id)
