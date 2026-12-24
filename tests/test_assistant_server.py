"""Checks for personalization, suggestions and Hinglish (PENDING 2.9-2.11).

Run with ``./.venv/Scripts/python.exe test_assistant_server.py``.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TEMP_DIR = Path(tempfile.mkdtemp(prefix="hippo-assistant-"))
os.environ["HIPO_EXT_DB"] = str(TEMP_DIR / "hippo.db")

from mcp_servers import assistant_server as server  # noqa: E402
from orchestrator import assistant, hinglish  # noqa: E402

CHECKS = 0


def ok(condition: bool, label: str) -> None:
    global CHECKS
    CHECKS += 1
    assert condition, f"FAILED: {label}"


def call(tool: str, **arguments: object) -> dict:
    return server.call_tool(tool, {**arguments})


def text(reply: dict) -> str:
    return str(reply.get("result") or reply.get("error") or "")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Hinglish (2.11)
# ---------------------------------------------------------------------------

def test_hinglish() -> None:
    result = hinglish.normalize("kharcha dikhao")
    ok(result.normalized == "expense show", "phrase and word map")
    ok(result.detected, "detection is reported")
    ok(("kharcha", "expense") in result.replaced, "replacements are transparent")

    ok(hinglish.normalize_text("kharcha dikhao today") == "expense show today",
       "mixed sentence")
    ok(hinglish.normalize_text("what is the weather") == "what is the weather",
       "English stays unchanged")
    # "ki" is ambiguous and deliberately never mapped, so it stays.
    ok(hinglish.normalize_text("yaad rakho ki mera naam Asha hai")
       == "remember ki my name Asha is", "phrase beats words inside it")
    ok(hinglish.normalize_text("KAL") == "tomorrow", "case-insensitive, kal is exact")
    ok(hinglish.normalize_text("kalpna") == "kalpna", "whole-word matching only")
    ok(hinglish.normalize_text("the par me ko ka") == "the par me ko ka",
       "ambiguous English/Hinglish glue words are never mapped")
    ok(hinglish.normalize("  Aaj   kaam  ").normalized == "today work",
       "NFKC and whitespace collapse")
    ok(hinglish.normalize("").normalized == "", "empty text stays empty")
    data = hinglish.normalize("dhoondo").to_dict()
    ok(data["normalized"] == "find" and data["detected"] is True, "to_dict shape")


# ---------------------------------------------------------------------------
# Profile (2.9)
# ---------------------------------------------------------------------------

def test_profile() -> None:
    ok(assistant.get_profile() == {}, "profile starts empty")
    ok(assistant.format_block() == "", "empty profile adds no prompt block")

    reply = call("personalize_set", field="tone", value="concise")
    ok(reply["ok"] and "concise" in text(reply), "tone saves")
    reply = call("personalize_set", field="detail_level", value="short")
    ok(reply["ok"], "detail_level saves")
    reply = call("personalize_set", field="address_as", value="Asha")
    ok(reply["ok"], "address_as saves")
    reply = call("personalize_set", field="language", value="hinglish")
    ok(reply["ok"], "language saves")

    profile = assistant.get_profile()
    ok(profile == {"tone": "concise", "detail_level": "short",
                   "address_as": "Asha", "language": "hinglish"},
       "profile holds exactly the saved fields")
    block = assistant.format_block(profile)
    ok(block and len(block) <= 700, "block stays under 700 chars")
    ok("concise" in block and "Asha" in block and "Hindi words" in block,
       "block carries the saved values")
    ok("detail level short" in block, "block carries detail level")

    reply = call("personalize_get")
    ok(reply["ok"] and "tone: concise" in text(reply), "get reads the profile back")

    reply = call("personalize_set", field="tone", value="shouty")
    ok(not reply["ok"] and "warm" in text(reply), "bad tone refused with the choices")
    reply = call("personalize_set", field="briefing_time", value="25:00")
    ok(not reply["ok"], "bad briefing_time refused")
    reply = call("personalize_set", field="nickname", value="x")
    ok(not reply["ok"] and "tone" in text(reply), "unknown field refused with the list")
    reply = call("personalize_set", field="tone", value="")
    ok(not reply["ok"], "empty value refused")

    reply = call("personalize_set", field="suggestions_enabled", value="false")
    ok(reply["ok"] and "off" in text(reply), "suggestions can be switched off")
    ok(not assistant.suggestions_enabled(), "flag reads back false")
    reply = call("personalize_set", field="suggestions_enabled", value="true")
    ok(reply["ok"], "suggestions can be switched on")


# ---------------------------------------------------------------------------
# Suggestions (2.10)
# ---------------------------------------------------------------------------

def seed_db() -> None:
    now = datetime.now(timezone.utc)
    old = (now - timedelta(days=10)).isoformat(timespec="seconds")
    recent = (now - timedelta(days=1)).isoformat(timespec="seconds")
    stuck = (now - timedelta(minutes=20)).isoformat(timespec="seconds")
    prev_month = (now.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    with sqlite3.connect(TEMP_DIR / "hippo.db") as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS background_jobs (id TEXT PRIMARY KEY, type TEXT,"
            " status TEXT, updated_at TEXT, error_message TEXT, result_summary TEXT)"
        )
        db.execute(
            "INSERT INTO background_jobs VALUES ('j1','web_search','failed',?,?,'search'),"
            "('j2','job_matching','queued',?,NULL,NULL)",
            (recent, "the site was slow", stuck),
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS applications (id TEXT PRIMARY KEY, title TEXT,"
            " company TEXT, status TEXT, date_added TEXT, last_contacted TEXT)"
        )
        db.execute(
            "INSERT INTO applications VALUES ('a1','Data Scientist','Acme','shortlisted',?,NULL),"
            "('a2','Fresh role','Newco','shortlisted',?,NULL)",
            (old, utc_now()),
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS expenses (id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " amount_minor INTEGER, currency TEXT, category TEXT, note TEXT,"
            " spent_on TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
        )
        db.execute(
            "INSERT INTO expenses (amount_minor, currency, category, note, spent_on)"
            " VALUES (25000,'INR','food','last month',?)",
            (prev_month + "-15",),
        )


def test_suggestions() -> None:
    ok(assistant.candidates() == [], "no candidates on an empty database")
    ok(assistant.suggestions_block() == "", "empty block when there are no hints")

    seed_db()
    items = assistant.candidates(limit=10)
    kinds = [item.kind for item in items]
    ok(kinds == ["failed_job", "stale_application", "stuck_job", "expense_gap"],
       "fixed priority order: failed > stale application > stuck > expense gap")
    ok(all(len(item.id) for item in items), "every hint has an id")
    ok(any("Data Scientist" in item.text for item in items),
       "the old application is named, the fresh one is not")
    ok(any("No expenses logged" in item.text for item in items), "expense gap hint")

    # The config cap (tools.assistant.max_suggestions: 3) applies by default.
    ok(len(assistant.candidates()) == 3, "default limit comes from the config")
    limited = assistant.candidates(limit=2)
    ok(len(limited) == 2 and limited[0].kind == "failed_job", "limit keeps the top hints")

    block = assistant.suggestions_block()
    ok("at most one" in block and "unprompted" in block, "block rules the mention")
    ok(len(block) <= 700, "block stays under 700 chars")

    reply = call("suggestion_list")
    ok(reply["ok"] and "failed-job:j1" in text(reply), "list shows ids")

    failed_id = items[0].id
    ok(assistant.dismiss(failed_id), "dismiss works")
    ok(failed_id not in {item.id for item in assistant.candidates()},
       "dismissed hint is filtered out")
    ok(assistant.dismiss(failed_id), "a second dismiss is harmless")
    ok(not assistant.dismiss("failed-job:j1-missing"), "unknown id is not dismissed")
    reply = call("suggestion_dismiss", id="nope")
    ok(not reply["ok"] or "don't have" in text(reply), "server refuses unknown ids")

    assistant.set_field("suggestions_enabled", "false")
    ok(assistant.candidates() == [], "disabled profile stops candidates")
    ok(assistant.suggestions_block() == "", "disabled profile stops the block")
    reply = call("suggestion_list")
    ok("turned off" in text(reply), "list explains the switch")
    assistant.set_field("suggestions_enabled", "true")


# ---------------------------------------------------------------------------
# Tool search speaks Hinglish (2.11 integration)
# ---------------------------------------------------------------------------

class FakeTool:
    server = "expenses"
    name = "expense_add"
    description = "Save one personal expense with its amount, category, note and date."
    input_schema = {"type": "object", "properties": {"amount": {"type": "number"}}}


class FakeFsTool:
    server = "filesystem"
    name = "fs_list_directory"
    description = "List one folder inside the allowed roots."
    input_schema = {"type": "object", "properties": {"path": {"type": "string"}}}


class FakeDocTool:
    server = "documents"
    name = "doc_build"
    description = "Build a new Word, Excel, or PowerPoint file."
    input_schema = {"type": "object", "properties": {"format": {"type": "string"}}}


class FakeWebTool:
    server = "web_search"
    name = "web_search"
    description = "Search the web for information. Returns a list of result snippets."
    input_schema = {"type": "object", "properties": {"query": {"type": "string"}}}


class FakeManager:
    async def list_tools(self):
        return [FakeTool(), FakeFsTool(), FakeDocTool()]


class FakeWebManager:
    async def list_tools(self):
        return [FakeWebTool()]


def test_tool_search_understands_hinglish() -> None:
    from orchestrator.session_store import SessionStore
    from orchestrator.tool_link import ToolCatalogue

    store = SessionStore(TEMP_DIR / "sessions.db")
    catalogue = ToolCatalogue(store, manager=FakeManager(), use_config_servers=False)
    asyncio.run(catalogue.refresh())
    found = catalogue.search("kharcha dikhao", None)
    ok(found["ok"], "search runs")
    names = [item["name"] for item in found.get("results", [])]
    ok("expense_add" in names, "Hinglish query finds the expense tool")
    found = catalogue.search("expense", None)
    names = [item["name"] for item in found.get("results", [])]
    ok("expense_add" in names, "English query still finds it")

    # Curated synonyms: "folder" finds the filesystem list tool, "document"
    # finds the document builder even when the tool description does not say it.
    found = catalogue.search("folder", None)
    names = [item["name"] for item in found.get("results", [])]
    ok("fs_list_directory" in names, "folder synonym finds fs_list_directory")
    found = catalogue.search("create a document", None)
    names = [item["name"] for item in found.get("results", [])]
    ok("doc_build" in names, "document synonym finds doc_build")

    # A zero-result search writes one metric line (query only, no transcript).
    metrics = TEMP_DIR / "search_metrics.jsonl"
    old_metrics = os.environ.get("HIPO_METRICS_PATH")
    os.environ["HIPO_METRICS_PATH"] = str(metrics)
    try:
        missed = catalogue.search("zzzznotatool", None)
    finally:
        if old_metrics is None:
            os.environ.pop("HIPO_METRICS_PATH", None)
        else:
            os.environ["HIPO_METRICS_PATH"] = old_metrics
    ok(missed["ok"] and missed["results"] == [], "unknown query returns no results")
    lines = metrics.read_text(encoding="utf-8").strip().splitlines()
    ok(len(lines) == 1, "one miss metric line is written")
    metric = json.loads(lines[0])
    ok(metric["stage"] == "tool_search", "miss metric has the tool_search stage")
    ok(metric["query"] == "zzzznotatool" and "transcript" not in metric,
       "miss metric keeps the query and no transcript")
    store.close()


def test_tool_search_finds_web_for_general_question() -> None:
    from orchestrator.session_store import SessionStore
    from orchestrator.tool_link import ToolCatalogue

    store = SessionStore(TEMP_DIR / "sessions_web.db")
    catalogue = ToolCatalogue(store, manager=FakeWebManager(), use_config_servers=False)
    asyncio.run(catalogue.refresh())
    found = catalogue.search("best place to eat dosa in Hyderabad", None)
    ok(found["ok"], "search runs")
    names = [item["name"] for item in found.get("results", [])]
    ok("web_search" in names, "a general question still finds web_search")
    store.close()


# ---------------------------------------------------------------------------
# Server protocol
# ---------------------------------------------------------------------------

def test_server_protocol() -> None:
    listed = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    names = [tool["name"] for tool in listed["result"]["tools"]]
    ok(
        names == [
            "personalize_set",
            "personalize_get",
            "suggestion_list",
            "suggestion_dismiss",
            "hinglish_normalize",
        ],
        "tools/list has the five assistant tools",
    )
    init = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {}})
    ok(init["result"]["serverInfo"]["name"] == "hippo-assistant", "server identity")
    called = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "hinglish_normalize", "arguments": {"text": "bhej do"}},
        }
    )
    payload = json.loads(str(called["result"]["result"]))
    ok(payload["normalized"] == "send", "hinglish tool normalizes over the protocol")
    ok(server.handle_message({"jsonrpc": "2.0", "id": 4, "method": "ping"})["result"] == {},
       "ping works")


def main() -> None:
    try:
        test_hinglish()
        test_profile()
        test_suggestions()
        test_tool_search_understands_hinglish()
        test_tool_search_finds_web_for_general_question()
        test_server_protocol()
    finally:
        shutil.rmtree(TEMP_DIR, ignore_errors=True)
    print(f"test_assistant_server.py: {CHECKS} checks passed")


if __name__ == "__main__":
    main()
