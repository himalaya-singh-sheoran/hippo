"""Checks for the clipboard history server (PENDING 2.5).

Run with ``./.venv/Scripts/python.exe test_clipboard_server.py``.
The win32 clipboard calls are patched, so no real clipboard is touched.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TEMP_DIR = Path(tempfile.mkdtemp(prefix="hippo-clipboard-"))
os.environ["HIPO_EXT_DB"] = str(TEMP_DIR / "hippo.db")
os.environ["HIPO_CLIPBOARD_WATCH"] = "0"

from mcp_servers import clipboard_server as server  # noqa: E402
from orchestrator import macros, tool_settings  # noqa: E402

CHECKS = 0

# A patchable fake clipboard: the tests set these.
FAKE_STATE = {"text": None, "private": False, "sequence": 1}


def fake_read_text() -> str | None:
    return FAKE_STATE["text"]


def fake_write_text(text: str) -> None:
    FAKE_STATE["text"] = text
    FAKE_STATE["sequence"] += 1


def fake_is_private() -> bool:
    return FAKE_STATE["private"]


def fake_sequence() -> int:
    return FAKE_STATE["sequence"]


def ok(condition: bool, label: str) -> None:
    global CHECKS
    CHECKS += 1
    assert condition, f"FAILED: {label}"


def call(tool: str, **arguments: object) -> dict:
    return server.call_tool(tool, {**arguments})


def text(reply: dict) -> str:
    return str(reply.get("result") or reply.get("error") or "")


def rows() -> list[sqlite3.Row]:
    with sqlite3.connect(TEMP_DIR / "hippo.db") as db:
        db.row_factory = sqlite3.Row
        return db.execute(
            "SELECT * FROM clipboard_history ORDER BY created_at, id"
        ).fetchall()


def patch_io() -> None:
    server._read_text = fake_read_text
    server._write_text = fake_write_text
    server._is_private = fake_is_private
    server._sequence = fake_sequence


def reset_clipboard(value: str | None = None, private: bool = False) -> None:
    FAKE_STATE["text"] = value
    FAKE_STATE["private"] = private
    FAKE_STATE["sequence"] += 1


def test_secret_screen() -> None:
    ok(server._is_sensitive("sk-abc123token"), "sk- prefix is a secret")
    ok(server._is_sensitive("ghp_" + "x" * 20), "github prefix is a secret")
    ok(server._is_sensitive("AKIA" + "X" * 16), "AWS key prefix is a secret")
    ok(server._is_sensitive("eyJhbGciOiJIUzI1"), "JWT prefix is a secret")
    ok(server._is_sensitive("A" * 20), "a lone long token is a secret")
    ok(server._is_sensitive("-----BEGIN RSA PRIVATE KEY-----\nabc"), "PEM key is a secret")
    ok(server._is_sensitive(""), "empty text is skipped")
    ok(not server._is_sensitive("milk and eggs"), "ordinary text is kept")
    ok(not server._is_sensitive("meet me at 5"), "short tokens are kept")
    ok(not server._is_sensitive("https://example.com/a-very-long-url-path"),
       "URLs with punctuation are kept")


def test_record_dedupe_and_get() -> None:
    patch_io()
    reset_clipboard("milk and eggs")
    reply = call("clipboard_get")
    ok(reply["ok"] and "milk and eggs" in text(reply), "get reads the clipboard")
    ok("saved it to the history" in text(reply), "get records the item")
    ok(len(rows()) == 1, "one row stored")

    reply = call("clipboard_get")
    ok(reply["ok"] and "saved it" not in text(reply), "the same text is not stored twice")
    ok(len(rows()) == 1, "dedupe keeps one row")

    reset_clipboard("eggs and bread")
    call("clipboard_get")
    ok(len(rows()) == 2, "a new text is stored")

    reset_clipboard(None)
    reply = call("clipboard_get")
    ok(reply["ok"] and "empty" in text(reply).lower(), "empty clipboard says so")

    reset_clipboard("sk-live-abcdef123456")
    reply = call("clipboard_get")
    ok(reply["ok"] and "secret" in text(reply), "secrets are read but not kept")
    ok(len(rows()) == 2, "secret not stored")


def test_private_items() -> None:
    patch_io()
    reset_clipboard("password123", private=True)
    reply = call("clipboard_get")
    ok(reply["ok"] and "private" in text(reply), "private items are refused")
    ok(len(rows()) == 2, "private item not stored")

    ok(not server._capture_current(), "capture skips private items")
    FAKE_STATE["private"] = False


def test_set_and_search_and_clear() -> None:
    patch_io()
    reset_clipboard("old value")
    reply = call("clipboard_set", text="new copied text")
    ok(reply["ok"] and "updated" in text(reply), "set writes the clipboard")
    ok(FAKE_STATE["text"] == "new copied text", "the fake clipboard holds the text")
    ok(len(rows()) == 3, "set records the item")

    reply = call("clipboard_set", text="   ")
    ok(not reply["ok"] and "Tell me" in text(reply), "empty set refused")

    reply = call("clipboard_search", query="copied")
    ok(reply["ok"] and "new copied text" in text(reply), "search finds the item")
    reply = call("clipboard_search", query="nothing matches this")
    ok(reply["ok"] and "nothing" in text(reply).lower(), "search without matches says so")
    reply = call("clipboard_search")
    ok(not reply["ok"], "search without a query refused")

    reply = call("clipboard_history", limit=2)
    ok(reply["ok"] and text(reply).count("#") == 2, "history respects the limit")

    reply = call("clipboard_clear_history")
    ok(reply["ok"] and "cleared" in text(reply), "clear works")
    ok(len(rows()) == 0, "history emptied")
    reply = call("clipboard_history")
    ok("empty" in text(reply).lower(), "empty history says so")


def test_caps_and_retention() -> None:
    patch_io()
    settings = {
        "watch": False,
        "max_chars": 4000,
        "max_items": 5,
        "retention_days": 30,
    }
    original = server._settings
    server._settings = lambda: settings
    try:
        for index in range(8):
            ok(server._record(f"item number {index}"), f"item {index} recorded")
        stored = rows()
        ok(len(stored) == 5, "the cap keeps the newest items")
        ok("item number 7" in stored[-1]["text"], "the newest item survives")
        ok(all("item number 0" not in row["text"] for row in stored),
           "the oldest items are pruned")
    finally:
        server._settings = original

    # Retention: an old row is pruned on the next insert.
    with sqlite3.connect(TEMP_DIR / "hippo.db") as db:
        db.execute(
            "INSERT INTO clipboard_history (content_hash, text, length, created_at) "
            "VALUES ('old', 'ancient item', 12, datetime('now', '-40 days'))"
        )
    server._record("fresh item")
    stored = rows()
    ok(all(row["text"] != "ancient item" for row in stored), "old rows are pruned")


def test_watcher_loop() -> None:
    patch_io()
    server._stop.clear()
    reset_clipboard("watched copy")
    # One iteration of the loop body: sequence changes, capture runs.
    last_seq = server._sequence()
    reset_clipboard("watched copy 2")
    seq = server._sequence()
    ok(seq != last_seq, "the fake sequence changes on writes")
    ok(server._capture_current(), "capture records the new text")
    ok(any("watched copy 2" in row["text"] for row in rows()), "the watcher text is stored")


def test_approval_wiring() -> None:
    ok("clipboard_set" in tool_settings.MANDATORY_APPROVAL_TOOLS, "clipboard_set needs approval")
    ok("clipboard_set" in tool_settings.APPROVAL_PROMPTS, "approval prompt exists")
    ok("clipboard_set" in macros.BLOCKED_TOOLS, "macros cannot chain clipboard_set")
    ungated = {
        "clipboard_get",
        "clipboard_history",
        "clipboard_search",
        "clipboard_clear_history",
    }
    ok(not (ungated & macros.BLOCKED_TOOLS), "the read tools are not blocked")
    ok(not (ungated & tool_settings.MANDATORY_APPROVAL_TOOLS), "the read tools are ungated")


def test_server_protocol() -> None:
    listed = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    names = [tool["name"] for tool in listed["result"]["tools"]]
    ok(
        names
        == [
            "clipboard_get",
            "clipboard_set",
            "clipboard_history",
            "clipboard_search",
            "clipboard_clear_history",
        ],
        "tools/list has the five clipboard tools",
    )
    init = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {}})
    ok(init["result"]["serverInfo"]["name"] == "hippo-clipboard", "server identity")
    ok(server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "ping"})["result"] == {},
       "ping works")


def main() -> None:
    try:
        test_secret_screen()
        test_record_dedupe_and_get()
        test_private_items()
        test_set_and_search_and_clear()
        test_caps_and_retention()
        test_watcher_loop()
        test_approval_wiring()
        test_server_protocol()
    finally:
        shutil.rmtree(TEMP_DIR, ignore_errors=True)
    print(f"test_clipboard_server.py: {CHECKS} checks passed")


if __name__ == "__main__":
    main()
