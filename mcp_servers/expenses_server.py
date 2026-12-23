#!/usr/bin/env python3
"""Local expense tracking MCP server over stdio.

``expense_add``, ``expense_list``, ``expense_summary`` and ``expense_delete``
keep a personal spending log in the ``expenses`` table of ``data/hippo.db``.

Money is stored as integer minor units (paise/cents), never a float: every
amount is parsed with :class:`decimal.Decimal` and rounded half up to two
decimals before it is stored. Everything stays on this machine — no network,
no accounts, and no approval gate, because the only write that removes data
deletes a single local row (the same class as ``macro_delete``).

Only JSON-RPC replies go to stdout; stdout is the MCP channel.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import sys
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Callable

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from orchestrator import ext_store  # noqa: E402

CONFIG_PATH = ext_store.config_path()
MAX_AMOUNT = Decimal("1000000000")  # one billion major units per row
MAX_CATEGORY_CHARS = 30
MAX_NOTE_CHARS = 200
MAX_LIST_ROWS = 50
DEFAULT_LIMIT = 10
MAX_RESULT_CHARS = 1500

logger = logging.getLogger("hippo.expenses")


class ExpenseError(Exception):
    """A refusal the user can hear as one short sentence."""


def _settings() -> dict[str, Any]:
    defaults: dict[str, Any] = {"currency": "INR"}
    try:
        config = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        config = {}
    section = ((config.get("tools") or {}).get("expenses") or {}) if isinstance(config, dict) else {}
    if isinstance(section, dict):
        currency = str(section.get("currency") or "").strip().upper()
        if currency:
            defaults["currency"] = currency[:8]
    return defaults


def _connect() -> sqlite3.Connection:
    path = ext_store.db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=15.0)
    db.row_factory = sqlite3.Row
    with db:
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS expenses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                amount_minor INTEGER NOT NULL,
                currency TEXT NOT NULL,
                category TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                spent_on TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        db.execute("CREATE INDEX IF NOT EXISTS idx_expenses_date ON expenses(spent_on)")
    return db


def _parse_amount(value: Any) -> int:
    """Return the amount in integer minor units, rounded half up."""
    if isinstance(value, bool) or value is None:
        raise ExpenseError("Tell me the amount, like 250 or 19.99.")
    if isinstance(value, (int, float)):
        text = str(value)
    else:
        text = " ".join(str(value).split()).replace(",", "")
    if not re.fullmatch(r"\d{1,12}(\.\d{1,4})?", text):
        raise ExpenseError("Use an amount like 250 or 19.99.")
    try:
        amount = Decimal(text)
    except InvalidOperation:
        raise ExpenseError("Use an amount like 250 or 19.99.") from None
    if not amount.is_finite() or amount <= 0:
        raise ExpenseError("The amount must be more than zero.")
    if amount > MAX_AMOUNT:
        raise ExpenseError("That amount is too large to save.")
    return int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _parse_date(value: Any) -> str:
    text = " ".join(str(value or "").split()).lower()
    today = date.today()
    if not text or text == "today":
        return today.isoformat()
    if text == "yesterday":
        return (today - timedelta(days=1)).isoformat()
    try:
        return datetime.strptime(text, "%Y-%m-%d").date().isoformat()
    except ValueError:
        raise ExpenseError("Use a date like 2026-12-18, today or yesterday.") from None


def _parse_month(value: Any) -> str | None:
    text = " ".join(str(value or "").split())
    if not text:
        return None
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", text):
        raise ExpenseError("Use a month like 2026-12.")
    return text


def _clean_category(value: Any) -> str:
    text = " ".join(str(value or "").split()).lower()
    if not text:
        return "general"
    return text[:MAX_CATEGORY_CHARS]


def _clean_note(value: Any) -> str:
    return " ".join(str(value or "").split())[:MAX_NOTE_CHARS]


def _fmt_money(minor: int, currency: str) -> str:
    text = f"{Decimal(minor) / 100:.2f}"
    if text.endswith(".00"):
        text = text[:-3]
    elif text.endswith("0"):
        text = text[:-1]
    return f"{currency} {text}"


def _month_name(month: str) -> str:
    try:
        return datetime.strptime(month, "%Y-%m").strftime("%B %Y")
    except ValueError:
        return month


def expense_add(args: dict[str, Any]) -> str:
    settings = _settings()
    minor = _parse_amount(args.get("amount"))
    category = _clean_category(args.get("category"))
    note = _clean_note(args.get("note"))
    spent_on = _parse_date(args.get("date"))
    currency = settings["currency"]
    with _connect() as db:
        cursor = db.execute(
            "INSERT INTO expenses (amount_minor, currency, category, note, spent_on) "
            "VALUES (?, ?, ?, ?, ?)",
            (minor, currency, category, note, spent_on),
        )
        row_id = int(cursor.lastrowid or 0)
    label = f"{_fmt_money(minor, currency)} on {spent_on}"
    if category and category != "general":
        label += f" for {category}"
    if note:
        label += f" — {note}"
    return f"Saved expense #{row_id}: {label}."


def expense_list(args: dict[str, Any]) -> str:
    month = _parse_month(args.get("month"))
    category = _clean_category(args.get("category")) if args.get("category") else ""
    try:
        limit = int(args.get("limit") or DEFAULT_LIMIT)
    except (TypeError, ValueError):
        limit = DEFAULT_LIMIT
    limit = max(1, min(MAX_LIST_ROWS, limit))
    clauses: list[str] = []
    params: list[Any] = []
    if month:
        clauses.append("spent_on LIKE ?")
        params.append(month + "-%")
    if category:
        clauses.append("category = ?")
        params.append(category)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    with _connect() as db:
        rows = db.execute(
            "SELECT id, amount_minor, currency, category, note, spent_on FROM expenses"
            + where
            + " ORDER BY spent_on DESC, id DESC LIMIT ?",
            (*params, limit),
        ).fetchall()
        total = db.execute(
            "SELECT COUNT(*) AS n FROM expenses" + where, tuple(params)
        ).fetchone()["n"]
    if not rows:
        scope = f" in {month}" if month else ""
        return f"I have no expenses{scope} yet."
    lines = [
        f"#{row['id']} {row['spent_on']} - {_fmt_money(int(row['amount_minor']), str(row['currency']))}"
        f" - {row['category']}"
        + (f" - {row['note']}" if row["note"] else "")
        for row in rows
    ]
    head = f"{len(rows)} expense(s)" + (f" of {total}" if total > len(rows) else "") + ":"
    return _clip(head + "\n" + "\n".join(lines))


def expense_summary(args: dict[str, Any]) -> str:
    month = _parse_month(args.get("month")) or date.today().strftime("%Y-%m")
    with _connect() as db:
        month_row = db.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(amount_minor), 0) AS total FROM expenses "
            "WHERE spent_on LIKE ?",
            (month + "-%",),
        ).fetchone()
        all_row = db.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(amount_minor), 0) AS total FROM expenses"
        ).fetchone()
        top = db.execute(
            "SELECT category, COALESCE(SUM(amount_minor), 0) AS total, COUNT(*) AS n "
            "FROM expenses WHERE spent_on LIKE ? "
            "GROUP BY category ORDER BY total DESC, category LIMIT 3",
            (month + "-%",),
        ).fetchall()
    if not month_row["n"] and not all_row["n"]:
        return "I have no expenses saved yet. Say something like: add 250 for food today."
    parts = [
        f"{_month_name(month)}: {_fmt_money(int(month_row['total']), _settings()['currency'])}"
        f" across {month_row['n']} expense(s)."
    ]
    parts.append(
        f"All time: {_fmt_money(int(all_row['total']), _settings()['currency'])}"
        f" across {all_row['n']} expense(s)."
    )
    if top:
        currency = _settings()["currency"]
        listed = ", ".join(
            f"{row['category']} {_fmt_money(int(row['total']), currency)}" for row in top
        )
        parts.append(f"Top categories this month: {listed}.")
    return _clip(" ".join(parts))


def expense_delete(args: dict[str, Any]) -> str:
    try:
        row_id = int(args.get("id"))
    except (TypeError, ValueError):
        raise ExpenseError("Tell me the number of the expense to delete.") from None
    if isinstance(args.get("id"), bool) or row_id <= 0:
        raise ExpenseError("Tell me the number of the expense to delete.")
    with _connect() as db:
        cursor = db.execute("DELETE FROM expenses WHERE id = ?", (row_id,))
        removed = cursor.rowcount
    if not removed:
        return f"I have no expense #{row_id}."
    return f"Deleted expense #{row_id}."


def _clip(text: str) -> str:
    return text if len(text) <= MAX_RESULT_CHARS else text[: MAX_RESULT_CHARS - 1].rstrip() + "…"


HANDLERS: dict[str, Callable[[dict[str, Any]], str]] = {
    "expense_add": expense_add,
    "expense_list": expense_list,
    "expense_summary": expense_summary,
    "expense_delete": expense_delete,
}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "expense_add",
        "description": (
            "Save one personal expense with its amount, category, short note and date. "
            "Use it when the user says what they spent. The date defaults to today; "
            "say 'today', 'yesterday' or give a date like 2026-12-18. Money is saved "
            "exactly as said, rounded to two decimals."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "amount": {
                    "type": "number",
                    "description": "What was spent, for example 250 or 19.99",
                },
                "category": {
                    "type": "string",
                    "description": "Short category such as food, travel, bills; defaults to general",
                },
                "note": {"type": "string", "description": "A few words about what it was for"},
                "date": {
                    "type": "string",
                    "description": "today, yesterday, or a date like 2026-12-18; defaults to today",
                },
            },
            "required": ["amount"],
            "additionalProperties": False,
        },
    },
    {
        "name": "expense_list",
        "description": (
            "List recently saved expenses, newest first, optionally only one month "
            "(2026-12) or one category. Each line shows the number, date, amount, "
            "category and note."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "month": {"type": "string", "description": "Only this month, like 2026-12"},
                "category": {"type": "string", "description": "Only this category"},
                "limit": {"type": "integer", "description": "How many lines, 1-50, default 10"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "expense_summary",
        "description": (
            "Summarise spending: one month (default: the current month) with its "
            "total, the all-time total, and the top categories. Use it when the user "
            "asks how much they spent."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "month": {"type": "string", "description": "The month to summarise, like 2026-12"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "expense_delete",
        "description": (
            "Delete one saved expense by its number, as shown by expense_list. "
            "Only the single row is removed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "integer", "description": "The expense number"}},
            "required": ["id"],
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
    except ExpenseError as exc:
        return _fail(str(exc))
    except Exception:  # a tool must never kill the server
        logger.exception("Expense tool %s failed", name)
        return _fail("Something went wrong with the expense log. Let me try again.")


def handle_message(message: dict[str, Any]) -> dict[str, Any] | None:
    method = message.get("method")
    request_id = message.get("id")
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": str(
                    message.get("params", {}).get("protocolVersion") or "2024-11-05"
                ),
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "hippo-expenses", "version": "1.0"},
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
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32602, "message": "arguments must be an object"},
            }
        return {"jsonrpc": "2.0", "id": request_id, "result": call_tool(name, arguments)}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if request_id is None:
        return None
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": -32601, "message": f"Unknown method {method}"},
    }


def main() -> None:
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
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
