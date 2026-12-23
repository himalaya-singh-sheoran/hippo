"""Checks for the Windows apps MCP server without opening any window."""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["HIPO_APPS_ALLOWLIST"] = "chrome,notepad,copilot,microsoft store"
os.environ["HIPO_APPS_DRY_RUN"] = "1"

from mcp_servers import windows_app_server as server  # noqa: E402


def test_allowlist() -> None:
    assert server.ALLOWLIST == ("chrome", "notepad", "copilot", "microsoft store")


def test_aliases() -> None:
    assert server._checked_name("Store") == "microsoft store"
    assert server._checked_name("MS Store") == "microsoft store"
    assert server._checked_name("Copilot") == "copilot"


def test_fixed_programs() -> None:
    assert server._resolve_app("chrome") == ("chrome.exe", False)
    assert server._resolve_app("microsoft store") == (
        "Microsoft.WindowsStore_8wekyb3d8bbwe!App",
        True,
    )


def test_start_menu_lookup() -> None:
    server._START_APPS = {
        "copilot": "Contoso.Copilot_123!App",
        "contoso note": "Contoso.Note_456!App",
    }
    assert server._resolve_app("copilot") == ("Contoso.Copilot_123!App", True)
    # A short spoken name may match a longer Start-menu title.
    assert server._resolve_app("contoso") == ("Contoso.Note_456!App", True)
    assert server._resolve_app("discord") is None


def test_non_allowlisted_refused() -> None:
    reply = server.call_tool("app_launch", {"name": "discord"})
    assert not reply["ok"] and "not allowed" in reply["error"]


def test_dry_run_launch_list_close() -> None:
    server._DRY_STATE.clear()
    assert server.call_tool("app_launch", {"name": "Copilot"})["result"] == "Opened copilot."
    assert server.call_tool("app_list_running", {})["result"] == "Running: copilot."
    assert server.call_tool("app_close", {"name": "copilot"})["result"] == "Closed copilot."
    assert "None" in server.call_tool("app_list_running", {})["result"]


if __name__ == "__main__":
    test_allowlist()
    test_aliases()
    test_fixed_programs()
    test_start_menu_lookup()
    test_non_allowlisted_refused()
    test_dry_run_launch_list_close()
    print("windows app checks passed")
