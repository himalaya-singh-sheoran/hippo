"""Checks for the local knowledge graph (PENDING 2.12 and 2.13).

Run with ``./.venv/Scripts/python.exe test_kg_server.py``.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TEMP_DIR = Path(tempfile.mkdtemp(prefix="hippo-kg-"))
NOTES_DIR = TEMP_DIR / "notes"
(TRAVEL_DIR := NOTES_DIR / "travel").mkdir(parents=True)
(FINANCE_DIR := NOTES_DIR / "finance").mkdir(parents=True)
os.environ["HIPO_KNOWLEDGE_DB"] = str(TEMP_DIR / "hippo.db")
os.environ["HIPO_KNOWLEDGE_ROOTS"] = str(NOTES_DIR)

from mcp_servers import knowledge_server as server  # noqa: E402

CHECKS = 0


def ok(condition: bool, label: str) -> None:
    global CHECKS
    CHECKS += 1
    assert condition, f"FAILED: {label}"


def call(tool: str, **arguments: object) -> dict:
    return server.call_tool(tool, {**arguments})


def text(reply: dict) -> str:
    return str(reply.get("result") or reply.get("error") or "")


TRIP = TRAVEL_DIR / "trip.md"
BUDGET = FINANCE_DIR / "budget.md"

TRIP.write_text(
    "# Trip to Bangalore\n\n"
    "We fly to Bangalore next month. Bangalore is in Karnataka. "
    "Amazon has an office there too.\n\nHotel: Chikpet stay.\n",
    encoding="utf-8",
)
BUDGET.write_text(
    "# Budget for Bangalore trip\n\n"
    "Flights to Bangalore cost 8000. Karnataka stay is 5000. "
    "Amazon gift card 500.\n",
    encoding="utf-8",
)


def test_entity_extraction() -> None:
    entities = server._extract_entities(
        "The City of New York is big. Bangalore rocks. The the the."
    )
    ok("New York" in entities, "multi-word capitalized phrase is one entity")
    ok("Bangalore" in entities, "single entity found")
    ok("The" not in entities, "stopword never becomes an entity")
    ok(len(entities) <= server.MAX_ENTITIES_PER_CHUNK, "chunk cap holds")
    ok(server._entity_key("New York") == "entity:new york", "keys are normalised")


def test_empty_build() -> None:
    reply = call("kg_build")
    ok(reply["ok"] and "no indexed notes" in text(reply), "empty index says so")
    reply = call("kg_stats")
    ok(reply["ok"] and "empty" in text(reply).lower(), "stats before build say empty")


def test_index_and_build() -> None:
    reply = call("kb_search", query="Bangalore")
    ok(reply["ok"] and "Bangalore" in text(reply), "kb_search indexed the notes")
    reply = call("kg_build")
    ok(reply["ok"] and "Built the knowledge graph" in text(reply), "build reports counts")
    reply = call("kg_stats")
    stats = text(reply)
    ok(reply["ok"] and "entities" in stats and "notes" in stats, "stats list the counts")
    ok("2 notes" in stats, "both notes are in the graph")
    with sqlite3.connect(TEMP_DIR / "hippo.db") as db:
        meta = dict(db.execute("SELECT key, value FROM kg_meta").fetchall())
    ok(meta.get("built_at"), "kg_meta records built_at")
    ok(int(meta.get("nodes", "0")) > 0, "nodes were written")


def test_neighbors_and_path() -> None:
    reply = call("kg_neighbors", entity="Bangalore")
    result = text(reply)
    ok(reply["ok"] and "Bangalore is linked to" in result, "neighbors answer")
    ok("Karnataka" in result and "Amazon" in result, "co-occurring entities are linked")
    ok("trip.md" in result and "budget.md" in result, "mentioning notes are linked")

    reply = call("kg_neighbors", entity="Atlantis")
    ok(not reply["ok"] or "don't know" in text(reply), "unknown entity refuses")

    reply = call("kg_path", from_entity="Bangalore", to_entity="Karnataka")
    ok(reply["ok"] and "Bangalore" in text(reply) and "Karnataka" in text(reply),
       "path between co-occurring entities")
    ok("→" in text(reply), "path is shown as a chain")

    reply = call("kg_path", from_entity="Bangalore", to_entity="Amazon")
    ok(reply["ok"] and "Amazon" in text(reply), "second entity pair connects")

    reply = call("kg_path", from_entity="Bangalore", to_entity="Atlantis")
    ok("don't know" in text(reply), "path to an unknown entity refuses")

    reply = call("kg_path", from_entity="Bangalore")
    ok(not reply["ok"] and "two entities" in text(reply), "missing end refuses")


def test_related_notes() -> None:
    reply = call("kg_related_notes", target="trip")
    result = text(reply)
    ok(reply["ok"] and "budget.md" in result, "the other note is related")
    ok("shares" in result and "different folder" in result,
       "cross-context link is marked")

    reply = call("kg_related_notes", target="trip.md")
    ok(reply["ok"] and "budget.md" in text(reply), "file name resolves too")

    reply = call("kg_related_notes", target="Bangalore")
    result = text(reply)
    ok(reply["ok"] and "trip.md" in result and "budget.md" in result,
       "entity target lists mentioning notes")

    reply = call("kg_related_notes", target="Atlantis")
    ok("don't know" in text(reply), "unknown target refuses")

    reply = call("kg_related_notes")
    ok(not reply["ok"] and "Tell me" in text(reply), "missing target refuses")


def test_stale_rebuild() -> None:
    BUDGET.unlink()
    reply = call("kg_build")
    ok(reply["ok"] and "1 notes" in text(reply), "rebuild drops the deleted note")
    reply = call("kg_related_notes", target="trip")
    ok("no related notes" in text(reply).lower(), "stale link is gone")
    reply = call("kg_neighbors", entity="Bangalore")
    ok("budget.md" not in text(reply), "stale mention is gone")
    reply = call("kg_stats")
    ok("1 notes" in text(reply), "stats follow the rebuild")


def test_server_protocol() -> None:
    listed = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    names = [tool["name"] for tool in listed["result"]["tools"]]
    ok(
        names
        == [
            "kb_search",
            "preference_save",
            "preference_read",
            "kg_build",
            "kg_stats",
            "kg_neighbors",
            "kg_path",
            "kg_related_notes",
        ],
        "tools/list has the knowledge and graph tools",
    )
    init = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {}})
    ok(init["result"]["serverInfo"]["name"] == "hippo-knowledge", "server identity")
    ok(json.dumps(listed), "replies are JSON serialisable")


def main() -> None:
    try:
        test_entity_extraction()
        test_empty_build()
        test_index_and_build()
        test_neighbors_and_path()
        test_related_notes()
        test_stale_rebuild()
        test_server_protocol()
    finally:
        shutil.rmtree(TEMP_DIR, ignore_errors=True)
    print(f"test_kg_server.py: {CHECKS} checks passed")


if __name__ == "__main__":
    main()
