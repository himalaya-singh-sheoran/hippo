"""Checks for the knowledge MCP server: throwaway notes folder, no network.

Run with ``./.venv/Scripts/python.exe test_knowledge_server.py``.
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

TEMP_DIR = Path(tempfile.mkdtemp(prefix="hippo-knowledge-"))
NOTES_DIR = TEMP_DIR / "notes"
NOTES_DIR.mkdir()
os.environ["HIPO_KNOWLEDGE_DB"] = str(TEMP_DIR / "hippo.db")
os.environ["HIPO_KNOWLEDGE_ROOTS"] = str(NOTES_DIR)

from mcp_servers import knowledge_server as server  # noqa: E402
from orchestrator import preferences  # noqa: E402


def call(name: str, **arguments: object) -> str:
    reply = server.call_tool(name, {"name": name, **arguments})
    assert reply["ok"], reply
    return str(reply["result"])


def failing(name: str, **arguments: object) -> dict:
    return server.call_tool(name, {"name": name, **arguments})


def test_notes_are_indexed_and_searched() -> None:
    (NOTES_DIR / "bangalore_trip.md").write_text(
        "# Bangalore trip\n\nWe decided to take the morning train to Bangalore "
        "and stay near MG Road. Book the hotel before Friday.\n",
        encoding="utf-8",
    )
    (NOTES_DIR / "recipes.txt").write_text(
        "Aloo paratha needs potatoes, flour and butter.\n", encoding="utf-8"
    )
    (NOTES_DIR / "notes.docx").write_bytes(b"not a real docx")  # unreadable: skipped

    found = call("kb_search", query="bangalore trip train decision")
    assert "bangalore_trip.md" in found, found
    assert "morning train" in found, found
    assert "recipes.txt" not in found, found

    nothing = call("kb_search", query="quantum telescope")
    assert "nothing in your notes" in nothing, nothing

    empty = failing("kb_search", query="   ")
    assert not empty["ok"]

    # A changed file is re-indexed on the next search.
    (NOTES_DIR / "bangalore_trip.md").write_text(
        "# Bangalore trip\n\nWe changed the plan: take the evening flight instead.\n",
        encoding="utf-8",
    )
    changed = call("kb_search", query="evening flight plan")
    assert "evening flight" in changed, changed
    assert "morning train" not in changed, changed


def test_pinned_facts_are_saved_encrypted_and_formatted() -> None:
    text = call("preference_save", key="city", value="Hyderabad")
    assert "Hyderabad" in text
    call("preference_save", key="name", value="Asha")

    read = call("preference_read")
    assert "Asha" in read and "Hyderabad" in read

    with sqlite3.connect(os.environ["HIPO_KNOWLEDGE_DB"]) as db:
        stored = db.execute(
            "SELECT value FROM preferences WHERE key = 'pinned_facts'"
        ).fetchone()[0]
    assert "hyderabad" not in stored.lower(), "facts must not sit in plain text"
    if os.name == "nt":
        assert stored.startswith("dpapi:"), stored[:12]

    facts = preferences.load_pinned()
    assert facts == {"city": "Hyderabad", "name": "Asha"}, facts
    block = preferences.with_pinned("You are Hippo.", facts)
    assert block.startswith("You are Hippo.")
    assert "city: Hyderabad" in block and "name: Asha" in block

    bad = failing("preference_save", key="", value="x")
    assert not bad["ok"]


def main() -> None:
    try:
        test_notes_are_indexed_and_searched()
        test_pinned_facts_are_saved_encrypted_and_formatted()
    finally:
        shutil.rmtree(TEMP_DIR, ignore_errors=True)
    print("knowledge server checks passed")


if __name__ == "__main__":
    main()
