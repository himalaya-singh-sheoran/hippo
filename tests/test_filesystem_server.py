"""Offline checks for the filesystem MCP server, including the write tools."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

TEMP_DIR = Path(tempfile.mkdtemp(prefix="hippo-fs-"))
OUTSIDE_DIR = Path(tempfile.mkdtemp(prefix="hippo-fs-out-"))
os.environ["HIPO_FILESYSTEM_ROOTS"] = str(TEMP_DIR)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import mcp_servers.filesystem_server as server  # noqa: E402


def call(name: str, **arguments: object) -> dict:
    return server.call_tool(name, dict(arguments))


def failing(name: str, **arguments: object) -> dict:
    return server.call_tool(name, dict(arguments))


def test_create_and_append_writes_text() -> None:
    note = TEMP_DIR / "notes.txt"
    result = call("fs_create_file", path=str(note), content="first line\n")
    assert result["ok"], result
    assert result["result"] == "Created notes.txt."
    assert note.read_text(encoding="utf-8") == "first line\n"

    again = call("fs_create_file", path=str(note), content="second\n")
    assert not again["ok"] and "already exists" in str(again["error"]), again

    added = call("fs_append_file", path=str(note), content="second line\n")
    assert added["ok"] and "Added 12 characters" in str(added["result"]), added
    assert note.read_text(encoding="utf-8") == "first line\nsecond line\n"

    read = call("fs_read_file", path=str(note))
    assert read["ok"] and "first line" in str(read["result"]), read


def test_writes_stay_inside_the_rules() -> None:
    cases = [
        # outside the roots
        ("fs_create_file", {"path": str(OUTSIDE_DIR / "x.txt"), "content": "hi"}),
        ("fs_append_file", {"path": str(OUTSIDE_DIR / "x.txt"), "content": "hi"}),
        # relative path
        ("fs_create_file", {"path": "notes.txt", "content": "hi"}),
        # .. escape
        ("fs_create_file", {"path": str(TEMP_DIR / ".." / "escape.txt"), "content": "hi"}),
        # missing parent folder
        ("fs_create_file", {"path": str(TEMP_DIR / "nope" / "x.txt"), "content": "hi"}),
        # a folder, not a file
        ("fs_create_file", {"path": str(TEMP_DIR), "content": "hi"}),
        # empty content
        ("fs_create_file", {"path": str(TEMP_DIR / "empty.txt"), "content": "  "}),
        # binary content
        ("fs_create_file", {"path": str(TEMP_DIR / "bin.txt"), "content": "a\x00b"}),
        # append to a missing file
        ("fs_append_file", {"path": str(TEMP_DIR / "missing.txt"), "content": "hi"}),
    ]
    for name, arguments in cases:
        result = failing(name, **arguments)
        assert not result["ok"], (name, arguments, result)
        assert "Something went wrong" not in str(result["error"]), (name, arguments)

    long_text = "x" * (server.MAX_WRITE_CHARS + 1)
    result = failing("fs_create_file", path=str(TEMP_DIR / "big.txt"), content=long_text)
    assert not result["ok"] and "too long" in str(result["error"]), result


def test_read_only_switch_blocks_writes() -> None:
    original = server.READ_ONLY
    server.READ_ONLY = True
    try:
        result = call("fs_create_file", path=str(TEMP_DIR / "blocked.txt"), content="hi")
        assert not result["ok"] and "switched off" in str(result["error"]), result
        result = call("fs_append_file", path=str(TEMP_DIR / "notes.txt"), content="hi")
        assert not result["ok"] and "switched off" in str(result["error"]), result
    finally:
        server.READ_ONLY = original
    assert not (TEMP_DIR / "blocked.txt").exists()
    assert (TEMP_DIR / "notes.txt").read_text(encoding="utf-8") == "first line\nsecond line\n"


def test_mcp_lists_all_six_tools() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "mcp_servers.filesystem_server"],
        input="\n".join(
            [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
            ]
        )
        + "\n",
        capture_output=True,
        text=True,
        timeout=60,
        cwd=str(Path(__file__).resolve().parents[1]),
    )
    assert proc.returncode == 0, proc.stderr
    lines = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    tools = lines[-1]["result"]["tools"]
    names = [tool["name"] for tool in tools]
    assert names == [
        "fs_list_directory",
        "fs_read_file",
        "fs_search_files",
        "fs_open_file",
        "fs_create_file",
        "fs_append_file",
    ], names
    for tool in tools:
        assert tool["inputSchema"]["type"] == "object"


def main() -> None:
    try:
        test_create_and_append_writes_text()
        test_writes_stay_inside_the_rules()
        test_read_only_switch_blocks_writes()
        test_mcp_lists_all_six_tools()
    finally:
        for folder in (TEMP_DIR, OUTSIDE_DIR):
            for path in sorted(folder.rglob("*"), reverse=True):
                if path.is_file():
                    path.unlink()
            try:
                folder.rmdir()
            except OSError:
                pass
    print("filesystem server checks passed")


if __name__ == "__main__":
    main()
