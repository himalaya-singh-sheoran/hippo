"""Checks for the local expense tracker (PENDING 2.4).

Run with ``./.venv/Scripts/python.exe test_expenses_server.py``.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TEMP_DIR = Path(tempfile.mkdtemp(prefix="hippo-expenses-"))
os.environ["HIPO_EXT_DB"] = str(TEMP_DIR / "hippo.db")

from mcp_servers import expenses_server as server  # noqa: E402

CHECKS = 0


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
        return db.execute("SELECT * FROM expenses ORDER BY id").fetchall()


def test_empty_summary() -> None:
    reply = call("expense_summary")
    ok(reply["ok"], "empty summary is ok")
    ok("no expenses" in text(reply).lower(), "empty summary says so")


def test_round_trip() -> None:
    reply = call("expense_add", amount=250, category="Food", note="lunch at parquet",
                 date="2026-12-16")
    ok(reply["ok"], "add is ok")
    ok("Saved expense #1" in text(reply), "add names the new id")
    ok("INR 250" in text(reply), "add shows the money")
    ok("food" in text(reply), "category is lowercased in the reply")

    reply = call("expense_add", amount=19.99, category="food", date="2026-12-17")
    ok(reply["ok"], "second add is ok")
    stored = rows()
    ok(len(stored) == 2, "two rows stored")
    ok(stored[0]["amount_minor"] == 25000, "250 stores as 25000 minor units")
    ok(isinstance(stored[0]["amount_minor"], int), "amount is an integer, not a float")
    ok(stored[1]["amount_minor"] == 1999, "19.99 stores as 1999 minor units")
    ok(stored[0]["spent_on"] == "2026-12-16", "explicit date kept on the first row")
    ok(stored[1]["spent_on"] == "2026-12-17", "explicit date kept on the second row")
    ok(stored[1]["category"] == "food", "category stored")

    reply = call("expense_list")
    ok(reply["ok"], "list is ok")
    ok("#2" in text(reply) and "#1" in text(reply), "list shows both rows")
    ok(text(reply).index("#2") < text(reply).index("#1"), "list is newest first")
    ok("INR 19.99" in text(reply), "list shows decimals")

    reply = call("expense_summary")
    ok(reply["ok"], "summary is ok")
    ok("All time" in text(reply), "summary has the all-time total")
    ok("INR 269.99" in text(reply), "summary total is exact")

    reply = call("expense_delete", id=1)
    ok(reply["ok"] and "Deleted expense #1" in text(reply), "delete removes the row")
    ok(len(rows()) == 1, "one row left")

    reply = call("expense_delete", id=1)
    ok(reply["ok"] and "no expense #1" in text(reply), "delete of a missing id says so")


def test_rounding_and_formats() -> None:
    ok(server._parse_amount("19.99") == 1999, "string amount parses")
    ok(server._parse_amount("1,250.5") == 125050, "commas are ignored")
    ok(server._parse_amount(2.675) == 268, "half-up rounding to two decimals")
    ok(server._parse_amount("0.001") == 0, "tiny amounts round to zero minor units")
    ok(server._fmt_money(25000, "INR") == "INR 250", "whole amounts print without decimals")
    ok(server._fmt_money(25050, "INR") == "INR 250.5", "one decimal prints once")
    ok(server._fmt_money(1999, "INR") == "INR 19.99", "two decimals print")


def test_refusals() -> None:
    for bad in (0, -5, "abc", "", None, True, "1e5", "₹250"):
        reply = call("expense_add", amount=bad)
        ok(not reply["ok"], f"amount {bad!r} is refused")
    reply = call("expense_add", amount=1000000001)
    ok(not reply["ok"], "amount above the cap is refused")
    for bad_date in ("2026-02-30", "next tuesday", "18/12/2026"):
        reply = call("expense_add", amount=10, date=bad_date)
        ok(not reply["ok"], f"date {bad_date!r} is refused")
    reply = call("expense_list", month="2026-13")
    ok(not reply["ok"], "bad month is refused")
    from orchestrator.tool_registry import validate_arguments

    add_schema = next(t for t in server.TOOLS if t["name"] == "expense_add")["inputSchema"]
    ok(validate_arguments(add_schema, {"amount": 10, "month": "x"}) is not None,
       "unknown field is refused by the schema")
    ok(validate_arguments(add_schema, {"amount": 10}) is None, "valid arguments pass the schema")
    ok(validate_arguments(add_schema, {}) is not None, "missing amount is refused by the schema")
    reply = call("expense_delete")
    ok(not reply["ok"], "delete without an id is refused")
    reply = call("expense_delete", id="x")
    ok(not reply["ok"], "delete with a non-number is refused")


def test_month_and_category_filters() -> None:
    call("expense_add", amount=100, category="travel", date="2026-11-15", note="trip")
    call("expense_add", amount=200, category="food", date="2026-12-15", note="groceries")
    reply = call("expense_list", month="2026-11")
    ok(reply["ok"] and "#3" in text(reply) and "#4" not in text(reply), "month filter keeps only that month")
    reply = call("expense_list", category="food")
    ok(reply["ok"] and "groceries" in text(reply), "category filter matches")
    ok("#3" not in text(reply), "category filter drops other categories")
    reply = call("expense_list", limit=1)
    ok(reply["ok"] and text(reply).count("#") == 1, "limit keeps one row")
    reply = call("expense_summary", month="2026-11")
    ok(reply["ok"] and "November 2026" in text(reply), "summary names the month")
    ok("INR 100" in text(reply), "summary total for the month")


def test_default_date() -> None:
    call("expense_add", amount=7, category="test")
    latest = rows()[-1]
    ok(latest["spent_on"] == date.today().isoformat(), "date defaults to today")
    ok(latest["category"] == "test", "category kept")


def test_server_protocol() -> None:
    listed = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    names = [tool["name"] for tool in listed["result"]["tools"]]
    ok(
        names == ["expense_add", "expense_list", "expense_summary", "expense_delete"],
        "tools/list has the four expense tools",
    )
    called = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "expense_add", "arguments": {"amount": 5}},
        }
    )
    ok(called["result"]["ok"], "tools/call works over the protocol")
    init = server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "initialize", "params": {}})
    ok(init["result"]["serverInfo"]["name"] == "hippo-expenses", "server identity is hippo-expenses")
    ok(server.handle_message({"jsonrpc": "2.0", "id": 4, "method": "ping"})["result"] == {}, "ping works")
    ok(json.dumps(called), "replies are JSON serialisable")


def main() -> None:
    try:
        test_empty_summary()
        test_round_trip()
        test_rounding_and_formats()
        test_refusals()
        test_month_and_category_filters()
        test_default_date()
        test_server_protocol()
    finally:
        shutil.rmtree(TEMP_DIR, ignore_errors=True)
    print(f"test_expenses_server.py: {CHECKS} checks passed")


if __name__ == "__main__":
    main()
