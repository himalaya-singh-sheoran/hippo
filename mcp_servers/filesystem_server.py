#!/usr/bin/env python3
"""Filesystem MCP server over stdio.

Read-only access to the folders in ``configs/hippo.yaml``
(``tools.filesystem.roots``). The server speaks JSON-RPC 2.0, one JSON object per
line, and offers the four tools from ``docs/specs/TOOL_REGISTRY.md``.

Safety rules from ``docs/specs/GUARDRAILS.md``:

- every input path is expanded and resolved with ``Path.resolve`` (realpath), so
  a symlink or junction that points outside a root is refused;
- ``..`` in the input is refused before any file access;
- an absolute path must sit under a whitelisted root, compared without case;
- only text is read, and the text is cut to 2,000 characters.

Two write tools, ``fs_create_file`` and ``fs_append_file``, work only when
``tools.filesystem.read_only`` is false in the config; the voice layer asks for
a spoken yes before each call. They write plain UTF-8 text only (20,000
characters at most) inside the whitelisted roots, never overwrite a file, and
never create folders.

Set ``HIPO_FILESYSTEM_ROOTS`` (``os.pathsep``-separated) to override the config,
which the checks and the launcher use.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Callable

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from orchestrator import ext_store  # noqa: E402

CONFIG_PATH = ROOT / "configs" / "hippo.yaml"
DEFAULT_ROOTS = ("~/Documents", "~/Desktop", "~/Downloads", "~/Projects")
DEFAULT_MAX_RESULT_CHARS = 2000
MAX_WRITE_CHARS = 20_000
MAX_READ_BYTES = 256 * 1024
MAX_DIR_ENTRIES = 200
MAX_SEARCH_RESULTS = 100

ACCESS_DENIED = "I don't have access to that folder."
ACCESS_DENIED_HINT = (
    "I don't have access to that folder. It is outside the allowed folders — "
    "add it in Settings, or pick a folder inside one of them."
)
FULL_PATH_HINT = (
    "I need a full path, starting with the drive. "
    "Pick a workspace folder for this chat, or give the full path."
)


class AccessError(Exception):
    """A refusal the user can hear as one short sentence."""


def load_settings() -> dict[str, Any]:
    settings: dict[str, Any] = {
        "roots": list(DEFAULT_ROOTS),
        "max_result_chars": DEFAULT_MAX_RESULT_CHARS,
        "read_only": True,
    }
    try:
        config = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        config = {}
    filesystem = ((config.get("tools") or {}).get("filesystem") or {}) if isinstance(config, dict) else {}
    roots = filesystem.get("roots")
    if isinstance(roots, list) and roots:
        settings["roots"] = [str(item) for item in roots]
    limit = filesystem.get("max_result_chars")
    if isinstance(limit, int) and limit > 0:
        settings["max_result_chars"] = limit
    read_only = filesystem.get("read_only")
    if isinstance(read_only, bool):
        settings["read_only"] = read_only
    override = ext_store.get_env("FILESYSTEM_ROOTS")
    if override:
        settings["roots"] = [part for part in override.split(os.pathsep) if part]
    return settings


SETTINGS = load_settings()
MAX_RESULT_CHARS = int(SETTINGS["max_result_chars"])
READ_ONLY = bool(SETTINGS.get("read_only", True))
ROOTS = tuple(Path(os.path.expanduser(str(item))).resolve() for item in SETTINGS["roots"])


def _cut(text: str, *, note: str = "") -> str:
    text = text.strip("\n")
    if len(text) > MAX_RESULT_CHARS:
        text = text[: MAX_RESULT_CHARS - 1].rstrip() + "…"
        note = note or "That was the start of it."
    if note:
        text = f"{text}\n{note}"
    return text


def _is_under(path: Path, root: Path) -> bool:
    key = os.path.normcase(str(path))
    root_key = os.path.normcase(str(root))
    return key == root_key or key.startswith(root_key + os.sep)


def _under_roots(path: Path) -> bool:
    if any(_is_under(path, root) for root in ROOTS):
        return True
    # The desktop GUI remembers the active chat's workspace folder. Read it on
    # each check so a folder change applies without restarting this server.
    try:
        from orchestrator.workspace import active_workspace

        workspace = active_workspace()
    except Exception:  # noqa: BLE001 - a missing helper must not block the roots
        workspace = None
    return workspace is not None and _is_under(path, workspace)


def resolve_path(raw: Any, *, must_exist: bool = True) -> Path:
    """Turn spoken input into a safe absolute path, or raise ``AccessError``."""
    text = str(raw or "").strip().strip('"')
    if not text:
        raise AccessError("I need a path.")
    if ".." in Path(text).parts:
        raise AccessError(ACCESS_DENIED)
    candidate = Path(os.path.expandvars(os.path.expanduser(text)))
    if not candidate.is_absolute():
        raise AccessError(FULL_PATH_HINT)
    resolved = candidate.resolve(strict=False)
    if not _under_roots(resolved):
        raise AccessError(ACCESS_DENIED_HINT)
    if must_exist and not resolved.exists():
        raise AccessError("I couldn't find that.")
    return resolved


def _size_text(size: int) -> str:
    if size < 1024:
        return f"{size} bytes"
    if size < 1024 * 1024:
        return f"{size / 1024:.0f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def list_directory(args: dict[str, Any]) -> str:
    folder = resolve_path(args.get("path"))
    if not folder.is_dir():
        raise AccessError("That is a file, not a folder.")
    try:
        entries = sorted(folder.iterdir(), key=lambda item: (not item.is_dir(), item.name.lower()))
    except OSError as exc:
        raise AccessError("I couldn't read that folder.") from exc
    lines: list[str] = []
    for entry in entries[:MAX_DIR_ENTRIES]:
        try:
            if entry.is_dir():
                lines.append(f"[folder] {entry.name}")
            else:
                lines.append(f"[file] {entry.name} ({_size_text(entry.stat().st_size)})")
        except OSError:
            lines.append(f"[?] {entry.name}")
    if not lines:
        return "The folder is empty."
    if len(entries) > MAX_DIR_ENTRIES:
        lines.append(f"…and {len(entries) - MAX_DIR_ENTRIES} more.")
    return _cut("\n".join(lines))


def read_file(args: dict[str, Any]) -> str:
    target = resolve_path(args.get("path"))
    if not target.is_file():
        raise AccessError("That is a folder, not a file.")
    try:
        with target.open("rb") as handle:
            data = handle.read(MAX_READ_BYTES)
    except OSError as exc:
        raise AccessError("I couldn't read that file.") from exc
    if b"\x00" in data[:2048]:
        raise AccessError("That file is not text, so I can't read it.")
    text = data.decode("utf-8", errors="replace")
    note = f"It was {_size_text(target.stat().st_size)}; I read the start." if len(text) > MAX_RESULT_CHARS else ""
    return _cut(text, note=note)


def search_files(args: dict[str, Any]) -> str:
    pattern = str(args.get("pattern") or "").strip()
    if not pattern:
        raise AccessError("I need a file name or pattern.")
    if Path(pattern).is_absolute() or ".." in Path(pattern).parts:
        raise AccessError(ACCESS_DENIED)
    if args.get("root"):
        search_roots = (resolve_path(args["root"]),)
    else:
        search_roots = ROOTS
    found: list[str] = []
    for root in search_roots:
        if not root.is_dir():
            continue
        try:
            for match in root.glob(pattern):
                if match.is_file() and _under_roots(match.resolve(strict=False)):
                    found.append(str(match))
                    if len(found) >= MAX_SEARCH_RESULTS:
                        break
        except (OSError, ValueError):
            continue
        if len(found) >= MAX_SEARCH_RESULTS:
            break
    if not found:
        return "No files matched."
    lines = found[:MAX_SEARCH_RESULTS]
    text = f"Found {len(lines)} file(s):\n" + "\n".join(lines)
    if len(found) >= MAX_SEARCH_RESULTS:
        text += f"\n…I stopped at {MAX_SEARCH_RESULTS}."
    return _cut(text)


def open_file(args: dict[str, Any]) -> str:
    target = resolve_path(args.get("path"))
    if not target.is_file():
        raise AccessError("I couldn't find that file.")
    if sys.platform != "win32":
        raise AccessError("Opening files works on Windows only.")
    try:
        os.startfile(str(target))  # type: ignore[attr-defined]
    except OSError as exc:
        raise AccessError("I couldn't open that file.") from exc
    return f"Opened {target.name}."


def resolve_writable_path(raw: Any) -> Path:
    """A safe absolute path for writing: inside a root, parent folder must exist."""
    target = resolve_path(raw, must_exist=False)
    if target.is_dir():
        raise AccessError("That is a folder, not a file.")
    if not target.parent.is_dir():
        raise AccessError("That folder does not exist, so I can't write there.")
    return target


def _writable_text(args: dict[str, Any]) -> str:
    if READ_ONLY:
        raise AccessError("File writing is switched off in the config.")
    content = str(args.get("content") or "")
    if not content.strip():
        raise AccessError("I need some text to write.")
    if len(content) > MAX_WRITE_CHARS:
        raise AccessError("That text is too long for me to write.")
    if "\x00" in content:
        raise AccessError("I can only write plain text.")
    return content


def create_file(args: dict[str, Any]) -> str:
    target = resolve_writable_path(args.get("path"))
    content = _writable_text(args)
    if target.exists():
        raise AccessError("That file already exists.")
    try:
        target.write_text(content, encoding="utf-8")
    except OSError as exc:
        raise AccessError("I couldn't write that file.") from exc
    return f"Created {target.name}."


def append_file(args: dict[str, Any]) -> str:
    target = resolve_path(args.get("path"))
    if not target.is_file():
        raise AccessError("I couldn't find that file.")
    content = _writable_text(args)
    try:
        with target.open("a", encoding="utf-8") as handle:
            handle.write(content)
    except OSError as exc:
        raise AccessError("I couldn't add to that file.") from exc
    return f"Added {len(content)} characters to {target.name}."


HANDLERS: dict[str, Callable[[dict[str, Any]], str]] = {
    "fs_list_directory": list_directory,
    "fs_read_file": read_file,
    "fs_search_files": search_files,
    "fs_open_file": open_file,
    "fs_create_file": create_file,
    "fs_append_file": append_file,
}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "fs_list_directory",
        "description": "List files and folders in a whitelisted local directory.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Folder path, e.g. C:\\Users\\You\\Documents"}
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "fs_read_file",
        "description": "Read a text file from a whitelisted directory. Returns first 2000 chars.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path, e.g. C:\\Users\\You\\Documents\\resume.txt"}
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "fs_search_files",
        "description": "Search for files by name/pattern in whitelisted roots.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Glob pattern, e.g. **/*.pdf"},
                "root": {"type": "string", "description": "Optional root to search under"},
            },
            "required": ["pattern"],
            "additionalProperties": False,
        },
    },
    {
        "name": "fs_open_file",
        "description": "Open a file with its default Windows handler (ShellExecute).",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "File path to open"}},
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "fs_create_file",
        "description": "Create a text file in a whitelisted directory. The user confirms out loud first.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Full file path to create"},
                "content": {"type": "string", "description": "Plain text to write (max 20000 characters)"},
            },
            "required": ["path", "content"],
            "additionalProperties": False,
        },
    },
    {
        "name": "fs_append_file",
        "description": "Add text to the end of an existing text file in a whitelisted directory. The user confirms out loud first.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Full file path to add to"},
                "content": {"type": "string", "description": "Plain text to add (max 20000 characters)"},
            },
            "required": ["path", "content"],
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
    except AccessError as exc:
        return _fail(str(exc))
    except Exception:  # a tool must never kill the server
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
                "serverInfo": {"name": "hippo-filesystem", "version": "1.0"},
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
