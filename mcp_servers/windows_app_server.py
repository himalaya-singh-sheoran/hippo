#!/usr/bin/env python3
"""Windows Apps MCP server over stdio.

Tools from ``docs/specs/TOOL_REGISTRY.md``: ``app_launch``, ``app_list_running``
and ``app_close``. Only apps in the allowlist are touched; nothing types on the
keyboard or moves the pointer, and a process outside the allowlist is never
closed.

An allowlisted name that has no fixed program is looked up in the Start menu,
so an installed app such as Copilot or Microsoft Store launches by name without
a code change. The lookup is cached for the life of the server process.

Allowlist and known apps are in ``configs/hippo.yaml`` under
``tools.windows_apps.allowlist``. ``HIPO_APPS_ALLOWLIST`` overrides the list.

For checks and demos on a machine that must not open windows, set
``HIPO_APPS_DRY_RUN=1``. Then launch and close only change an in-memory list, and
``HIPO_APPS_FAKE_RUNNING`` (comma-separated names) fills that list at startup.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from orchestrator import ext_store  # noqa: E402

CONFIG_PATH = ROOT / "configs" / "hippo.yaml"
DEFAULT_ALLOWLIST = ("chrome", "notepad", "explorer", "excel", "whatsapp")

# Spoken aliases -> the name used by the allowlist and programs table.
ALIASES = {
    "store": "microsoft store",
    "ms store": "microsoft store",
    "microsoft store app": "microsoft store",
}

# Spoken name -> program. A UWP app starts through its AUMID.
PROGRAMS: dict[str, str] = {
    "chrome": "chrome.exe",
    "notepad": "notepad.exe",
    "explorer": "explorer.exe",
    "excel": "excel.exe",
    "whatsapp": "5319275A.WhatsAppDesktop_cv1g1gvanyj59!App",
    "microsoft store": "Microsoft.WindowsStore_8wekyb3d8bbwe!App",
}
IMAGE_NAMES: dict[str, str] = {
    "chrome": "chrome.exe",
    "notepad": "notepad.exe",
    "explorer": "explorer.exe",
    "excel": "excel.exe",
    "whatsapp": "whatsapp.exe",
    "copilot": "copilotapp.exe",
    "microsoft store": "winstore.app.exe",
}

DRY_RUN = ext_store.get_env("APPS_DRY_RUN", "").strip().lower() in {"1", "true", "yes"}
WINDOWS = sys.platform == "win32"

# The Start menu is the source for installed apps that have no fixed program
# above (for example Copilot). Looked up once per server process.
_START_APPS: dict[str, str] | None = None


class AppError(Exception):
    """A refusal the user can hear as one short sentence."""


def load_allowlist() -> tuple[str, ...]:
    allow = list(DEFAULT_ALLOWLIST)
    try:
        config = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        config = {}
    if isinstance(config, dict):
        apps = (config.get("tools") or {}).get("windows_apps") or {}
        if isinstance(apps.get("allowlist"), list) and apps["allowlist"]:
            allow = [str(item).lower() for item in apps["allowlist"]]
    override = ext_store.get_env("APPS_ALLOWLIST")
    if override:
        allow = [item.strip().lower() for item in override.split(",") if item.strip()]
    return tuple(dict.fromkeys(allow))


ALLOWLIST = load_allowlist()
_DRY_STATE: set[str] = {
    item.strip().lower()
    for item in ext_store.get_env("APPS_FAKE_RUNNING", "").split(",")
    if item.strip()
}


def _checked_name(raw: Any) -> str:
    name = str(raw or "").strip().lower()
    name = ALIASES.get(name, name)
    if not name:
        raise AppError("I need an app name.")
    if name not in ALLOWLIST:
        raise AppError(f"I'm not allowed to open or close {name}.")
    return name


def _start_apps() -> dict[str, str]:
    """Spoken-name -> Start-menu AppID, or ``{}`` when it cannot be read."""
    global _START_APPS
    if _START_APPS is not None:
        return _START_APPS
    if not WINDOWS:
        _START_APPS = {}
        return _START_APPS
    command = (
        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
        "Get-StartApps | Select-Object Name,AppID | ConvertTo-Json -Compress"
    )
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    try:
        rows = json.loads(result.stdout or "[]")
    except json.JSONDecodeError:
        return {}
    if isinstance(rows, dict):
        rows = [rows]
    apps: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        title = str(row.get("Name") or "").strip().lower()
        app_id = str(row.get("AppID") or "").strip()
        if title and app_id:
            apps.setdefault(title, app_id)
    _START_APPS = apps
    return apps


def _resolve_app(name: str) -> tuple[str, bool] | None:
    """Return ``(program, use_shell)`` for an allowlisted app name.

    A name with a fixed program launches that program. Any other allowlisted
    name is matched against the Start menu, so a newly installed app works
    without a code change once it is in the allowlist.
    """
    program = PROGRAMS.get(name)
    if program:
        return program, "!" in program
    apps = _start_apps()
    app_id = apps.get(name)
    if app_id is None:
        title = min((title for title in apps if name in title), key=len, default=None)
        if title is None:
            return None
        app_id = apps[title]
    return app_id, True


def _running_ids() -> dict[str, list[str]]:
    """Allowlisted app name -> process IDs."""
    if DRY_RUN:
        return {name: ["dry"] for name in sorted(_DRY_STATE)}
    if not WINDOWS:
        raise AppError("App control works on Windows only.")
    found: dict[str, list[str]] = {}
    for line in _tasklist_with_pids():
        image, pid = line
        for app, wanted in IMAGE_NAMES.items():
            if image == wanted and app in ALLOWLIST:
                found.setdefault(app, []).append(pid)
    return found


def _tasklist_with_pids() -> list[tuple[str, str]]:
    try:
        result = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise AppError("I couldn't read the running apps.") from exc
    rows: list[tuple[str, str]] = []
    for line in result.stdout.splitlines():
        if not line.startswith('"'):
            continue
        parts = [part.strip('"') for part in line.split('","')]
        if len(parts) >= 2:
            rows.append((parts[0].lower(), parts[1]))
    return rows


def launch(args: dict[str, Any]) -> str:
    name = _checked_name(args.get("name"))
    if DRY_RUN:
        _DRY_STATE.add(name)
        return f"Opened {name}."
    if not WINDOWS:
        raise AppError("Launching apps works on Windows only.")
    resolved = _resolve_app(name)
    if resolved is None:
        raise AppError(f"I couldn't find {name} in the Start menu.")
    program, use_shell = resolved
    try:
        if use_shell:
            subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{program}"])
        else:
            subprocess.Popen([program], close_fds=True)
    except OSError as exc:
        raise AppError(f"I couldn't start {name}. Is it installed?") from exc
    return f"Opened {name}."


def list_running(args: dict[str, Any]) -> str:
    del args
    running = _running_ids()
    if not running:
        return "None of your allowed apps are running."
    names = ", ".join(sorted(running))
    return f"Running: {names}."


def close_app(args: dict[str, Any]) -> str:
    name = _checked_name(args.get("name"))
    if DRY_RUN:
        if name not in _DRY_STATE:
            return f"{name} is not running."
        _DRY_STATE.discard(name)
        return f"Closed {name}."
    if not WINDOWS:
        raise AppError("App control works on Windows only.")
    pids = _running_ids().get(name) or []
    if not pids:
        return f"{name} is not running."
    closed = 0
    for pid in pids[:5]:
        try:
            result = subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                text=True,
                timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if result.returncode == 0:
            closed += 1
    if not closed:
        raise AppError(f"I couldn't close {name}.")
    return f"Closed {name}."


HANDLERS = {
    "app_launch": launch,
    "app_list_running": list_running,
    "app_close": close_app,
}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "app_launch",
        "description": (
            "Launch an allowlisted Windows app by name, including installed Store apps. "
            "Names include chrome, notepad, explorer, excel, whatsapp, copilot, microsoft store."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": (
                        "App name from the allowlist, e.g. chrome, notepad, explorer, "
                        "excel, whatsapp, copilot, microsoft store"
                    ),
                }
            },
            "required": ["name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "app_list_running",
        "description": "List currently running applications.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "app_close",
        "description": "Close a running application by name.",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "App name to close"}},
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


def call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    handler = HANDLERS.get(name)
    if handler is None:
        return _fail(f"I don't have a tool called {name!r}.")
    try:
        return _ok(handler(arguments))
    except AppError as exc:
        return _fail(str(exc))
    except Exception:
        return _fail("Something went wrong. Let me try again.")


def handle_message(message: dict[str, Any]) -> dict[str, Any] | None:
    method = message.get("method")
    request_id = message.get("id")
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": str(message.get("params", {}).get("protocolVersion")
                                        or "2024-11-05"),
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "hippo-windows-apps", "version": "1.0"},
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
            return {"jsonrpc": "2.0", "id": request_id, "error": {
                "code": -32602, "message": "arguments must be an object"}}
        return {"jsonrpc": "2.0", "id": request_id, "result": call_tool(name, arguments)}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if request_id is None:
        return None
    return {"jsonrpc": "2.0", "id": request_id, "error": {
        "code": -32601, "message": f"Unknown method {method}"}}


def main() -> None:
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
