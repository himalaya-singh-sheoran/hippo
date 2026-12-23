"""Shared browser tab: let the user attach a real Chrome tab to a session.

Reuses the CDP helpers in ``mcp_servers.browser_server`` and the debug-enabled
Chrome from ``scripts/start-browser.ps1``. The user starts the share; the
agent's page tools then default to that tab id. Approval rules and result
screening stay in the tool catalogue.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit

from mcp_servers import browser_server as bs
from orchestrator.session_store import SessionStore

ROOT = Path(__file__).resolve().parents[1]
PAGE_TOOLS = {"browser_read", "browser_click", "browser_type", "browser_screenshot"}
DEFAULT_SHARE_URL = "https://www.google.com/"

logger = logging.getLogger(__name__)


class SharedBrowserError(Exception):
    """A shared-tab problem phrased for the UI."""


def ui_url(raw: Any) -> str:
    """Validate a user-entered URL for the shared tab.

    The user types this URL directly, so loopback and LAN development pages
    are allowed here. The model's ``browser_open`` keeps its public-only rule.
    """
    text = str(raw or "").strip().strip('"')
    if not text:
        raise SharedBrowserError("Enter a URL to share.")
    if "://" not in text:
        text = "https://" + text
    parts = urlsplit(text)
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
        raise SharedBrowserError("URL must start with http:// or https:// and include a host.")
    if parts.username or parts.password:
        raise SharedBrowserError("Do not put a login inside the URL.")
    return urlunsplit(parts)


def inject_shared_tab(
    tool_name: str, arguments: dict[str, Any] | None, shared_tab_id: str | None
) -> tuple[dict[str, Any], bool]:
    """Add the session's shared tab id to a page tool when tab_id is missing."""
    args = dict(arguments or {})
    if not shared_tab_id or tool_name not in PAGE_TOOLS:
        return args, False
    if str(args.get("tab_id") or "").strip():
        return args, False
    args["tab_id"] = str(shared_tab_id)
    return args, True


def _tab_summary(tab: dict[str, Any]) -> dict[str, Any]:
    return {
        "tab_id": str(tab.get("id") or ""),
        "title": str(tab.get("title") or ""),
        "url": str(tab.get("url") or ""),
    }


class SharedBrowser:
    def __init__(self, store: SessionStore, config: dict[str, Any] | None = None) -> None:
        self.store = store
        self.config = config or {}

    def cdp_ok(self) -> bool:
        try:
            bs.load_browser_settings()
        except Exception:
            pass
        try:
            return isinstance(bs._cdp_http("/json/version"), (dict, str))
        except Exception:
            return False

    def list_tabs(self) -> list[dict[str, Any]]:
        if not self.cdp_ok():
            return []
        try:
            return [_tab_summary(tab) for tab in bs._tabs()]
        except Exception as exc:
            logger.info("Could not list browser tabs: %s", exc)
            return []

    def status(self, session_id: str) -> dict[str, Any]:
        session = self.store.get_session(session_id)
        if session is None:
            raise KeyError(session_id)
        tab_id = session.get("shared_tab_id")
        if not self.cdp_ok():
            return {
                "cdp_ok": False,
                "shared_tab_id": tab_id,
                "tab": None,
                "message": "Chrome's debug port is not running. Start it to share a tab.",
            }
        try:
            tabs = bs._tabs()
        except Exception:
            return {
                "cdp_ok": False,
                "shared_tab_id": tab_id,
                "tab": None,
                "message": "Chrome's debug port is not answering.",
            }
        if tab_id:
            for tab in tabs:
                if str(tab.get("id") or "") == str(tab_id):
                    return {
                        "cdp_ok": True,
                        "shared_tab_id": tab_id,
                        "tab": _tab_summary(tab),
                        "message": "Shared tab is attached.",
                    }
            self.store.update_session(session_id, shared_tab_id=None)
            return {
                "cdp_ok": True,
                "shared_tab_id": None,
                "tab": None,
                "stale": True,
                "message": "The shared tab is no longer open. Share another tab.",
            }
        return {
            "cdp_ok": True,
            "shared_tab_id": None,
            "tab": None,
            "message": "Choose an existing tab or open a URL to share.",
        }

    def _open_new_tab(self, url: str) -> dict[str, Any]:
        """Open a new Chrome tab for a user-entered URL (loopback allowed)."""
        raw = None
        last_error: Exception | None = None
        for method in ("PUT", "GET"):
            try:
                raw = bs._cdp_http(
                    "/json/new?%s" % urlencode({"url": url}), method=method
                )
                break
            except Exception as exc:
                last_error = exc
        if raw is None:
            raise SharedBrowserError(
                f"Could not open a new tab: {last_error or 'the browser refused'}"
            )
        if isinstance(raw, dict) and raw.get("error"):
            raise SharedBrowserError(str(raw["error"]))
        new_id = raw.get("id") if isinstance(raw, dict) else str(raw)
        if not new_id:
            raise SharedBrowserError("The browser did not return a tab id.")
        try:
            with bs._TabContext(new_id) as cdp:
                # Chrome 159 opens /json/new as about:blank and ignores the URL
                # query, so navigate the new target over CDP.
                if url and cdp.current_url() != url:
                    bs._navigate_tab(cdp, url)
                return {
                    "tab_id": str(new_id),
                    "url": cdp.current_url(),
                    "title": bs._clip(cdp.title(), 200),
                }
        except Exception as exc:
            raise SharedBrowserError(f"Opened the tab, but it did not load: {exc}") from exc

    def share_new(self, session_id: str, url: Any = None) -> dict[str, Any]:
        if self.store.get_session(session_id) is None:
            raise KeyError(session_id)
        target = ui_url(url or DEFAULT_SHARE_URL)
        if not self.cdp_ok():
            raise SharedBrowserError("Chrome's debug port is not running. Start Chrome first.")
        with bs._TAB_LOCK:
            info = self._open_new_tab(target)
        self.store.update_session(session_id, shared_tab_id=info["tab_id"])
        return info

    def attach(self, session_id: str, tab_id: Any) -> dict[str, Any]:
        if self.store.get_session(session_id) is None:
            raise KeyError(session_id)
        wanted = str(tab_id or "").strip()
        if not wanted:
            raise SharedBrowserError("Choose a tab to share.")
        if not self.cdp_ok():
            raise SharedBrowserError("Chrome's debug port is not running. Start Chrome first.")
        for tab in bs._tabs():
            if str(tab.get("id") or "") == wanted:
                self.store.update_session(session_id, shared_tab_id=wanted)
                return _tab_summary(tab)
        raise SharedBrowserError("That tab is no longer open.")

    def navigate(self, session_id: str, url: Any) -> dict[str, Any]:
        session = self.store.get_session(session_id)
        if session is None:
            raise KeyError(session_id)
        tab_id = session.get("shared_tab_id")
        if not tab_id:
            raise SharedBrowserError("Share a tab first.")
        target = ui_url(url)
        with bs._TAB_LOCK:
            try:
                with bs._TabContext(str(tab_id)) as cdp:
                    cdp.command("Page.navigate", {"url": target})
                    cdp.wait_ready()
                    return {
                        "tab_id": str(tab_id),
                        "url": cdp.current_url(),
                        "title": bs._clip(cdp.title(), 200),
                    }
            except bs.BrowserError as exc:
                raise SharedBrowserError(str(exc)) from exc
            except Exception as exc:
                raise SharedBrowserError(f"Could not navigate the shared tab: {exc}") from exc

    def screenshot(self, session_id: str) -> bytes:
        session = self.store.get_session(session_id)
        if session is None:
            raise KeyError(session_id)
        tab_id = session.get("shared_tab_id")
        if not tab_id:
            raise SharedBrowserError("Share a tab first.")
        with bs._TAB_LOCK:
            try:
                with bs._TabContext(str(tab_id)) as cdp:
                    result = cdp.command(
                        "Page.captureScreenshot",
                        {"format": "png", "captureBeyondViewport": False},
                    )
            except bs.BrowserError as exc:
                raise SharedBrowserError(str(exc)) from exc
            except Exception as exc:
                raise SharedBrowserError(f"Could not take a screenshot: {exc}") from exc
        data = result.get("data")
        if not data:
            raise SharedBrowserError("The browser returned no picture.")
        return base64.b64decode(data)

    def release(self, session_id: str) -> bool:
        session = self.store.get_session(session_id)
        if session is None:
            raise KeyError(session_id)
        had_tab = bool(session.get("shared_tab_id"))
        self.store.update_session(session_id, shared_tab_id=None)
        return had_tab

    async def launch(self) -> dict[str, Any]:
        """Start the debug-enabled Chrome once, through the project script."""
        if self.cdp_ok():
            return {"ok": True, "message": "Chrome's debug port is already running."}
        if os.name != "nt":
            return {
                "ok": False,
                "error": (
                    "Automatic Chrome launch is only wired for Windows. Start Chrome "
                    "with --remote-debugging-port=9222 and a separate profile."
                ),
            }
        script = ROOT / "scripts" / "start-browser.ps1"
        if not script.is_file():
            return {"ok": False, "error": "scripts/start-browser.ps1 is missing."}
        try:
            process = await asyncio.create_subprocess_exec(
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script),
                "-NoBrowse",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                _stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=35)
            except asyncio.TimeoutError:
                process.kill()
                return {"ok": False, "error": "Chrome did not start within 35 seconds."}
        except OSError as exc:
            return {"ok": False, "error": f"Could not run the start script: {exc}"}
        if self.cdp_ok():
            return {"ok": True, "message": "Chrome started with the debug port."}
        tail = " ".join((stderr or b"").decode("utf-8", errors="replace").split())[:240]
        return {"ok": False, "error": tail or "Chrome did not open the debug port."}
