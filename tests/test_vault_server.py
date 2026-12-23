"""Checks for the local vault (PENDING 2.8).

Run with ``./.venv/Scripts/python.exe test_vault_server.py``.
Uses a temp database; DPAPI is real (Windows) but only this test account's
own key is involved.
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

TEMP_DIR = Path(tempfile.mkdtemp(prefix="hippo-vault-"))
EXPORTS_DIR = TEMP_DIR / "exports"
EXPORTS_DIR.mkdir()
os.environ["HIPO_EXT_DB"] = str(TEMP_DIR / "hippo.db")
os.environ["HIPO_FILESYSTEM_ROOTS"] = str(EXPORTS_DIR)

from mcp_servers import vault_server as server  # noqa: E402
from orchestrator import macros, tool_settings  # noqa: E402

CHECKS = 0


def ok(condition: bool, label: str) -> None:
    global CHECKS
    CHECKS += 1
    assert condition, f"FAILED: {label}"


def call(tool: str, **arguments: object) -> dict:
    return server.call_tool(tool, {**arguments})


def text(reply: dict) -> str:
    return str(reply.get("result") or reply.get("error") or "")


def raw_db() -> bytes:
    with open(TEMP_DIR / "hippo.db", "rb") as handle:
        return handle.read()


def test_add_list_get_round_trip() -> None:
    reply = call("vault_list")
    ok(reply["ok"] and "no items" in text(reply).lower(), "empty vault lists empty")

    reply = call(
        "vault_add",
        name="GitHub",
        username="hippo",
        password="s3cret-pw",
        url="https://github.com",
        notes="2FA in the notes app",
        category="login",
    )
    ok(reply["ok"] and "Saved GitHub" in text(reply), "add works")

    reply = call("vault_add", name="Bank", password="bank-pw", category="finance")
    ok(reply["ok"], "second add works")

    listed = text(call("vault_list"))
    ok(reply["ok"] and "GitHub" in listed and "Bank" in listed, "list shows names")
    ok("s3cret-pw" not in listed and "bank-pw" not in listed,
       "list never contains secrets")
    ok("hippo" not in listed, "list never contains usernames")

    reply = call("vault_list", category="finance")
    ok("Bank" in text(reply) and "GitHub" not in text(reply), "category filter works")

    reply = call("vault_get", name="GitHub")
    result = text(reply)
    ok(reply["ok"] and "s3cret-pw" in result, "get reveals the password")
    ok("hippo" in result and "github.com" in result, "get reveals the fields")

    reply = call("vault_get", name="GitHub", field="password")
    ok(text(reply) == "The password for GitHub is: s3cret-pw", "field reveal")

    reply = call("vault_get", name="GitHub", field="secret")
    ok(not reply["ok"] and "password" in text(reply), "bad field refused with choices")

    reply = call("vault_get", name="Nope")
    ok(not reply["ok"] and "no vault item" in text(reply).lower(), "unknown name refuses")


def test_encryption_at_rest() -> None:
    blob = raw_db()
    ok(b"s3cret-pw" not in blob, "the password is not in the database in plain text")
    ok(b"bank-pw" not in blob, "the second password is not plain text either")
    ok(b"GitHub" not in blob, "even the name is encrypted")
    with sqlite3.connect(TEMP_DIR / "hippo.db") as db:
        meta = dict(db.execute("SELECT key, value FROM vault_meta").fetchall())
    ok(str(meta.get("wrapped_key", "")).startswith("dpapi:"),
       "the vault key is DPAPI-wrapped, not stored as-is")


def test_row_swap_refused() -> None:
    with sqlite3.connect(TEMP_DIR / "hippo.db") as db:
        rows = db.execute("SELECT id, payload FROM vault_items ORDER BY id").fetchall()
    ok(len(rows) == 2, "two rows to play with")
    first_id, first_payload = rows[0]
    second_id, second_payload = rows[1]
    with sqlite3.connect(TEMP_DIR / "hippo.db") as db:
        db.execute("UPDATE vault_items SET payload = ? WHERE id = ?", (first_payload, second_id))
    reply = call("vault_list")
    ok(not reply["ok"] and "integrity" in text(reply), "a swapped ciphertext is refused")
    with sqlite3.connect(TEMP_DIR / "hippo.db") as db:
        db.execute("UPDATE vault_items SET payload = ? WHERE id = ?", (second_payload, second_id))
    reply = call("vault_list")
    ok(reply["ok"], "restoring the payload works")


def test_update_and_delete() -> None:
    reply = call("vault_add", name="GitHub", password="new-pw")
    ok(reply["ok"] and "Updated" in text(reply), "adding an existing name updates it")
    reply = call("vault_get", name="GitHub", field="password")
    ok("new-pw" in text(reply), "the update is visible")

    reply = call("vault_delete", name="GitHub")
    ok(reply["ok"] and "Deleted" in text(reply), "delete works")
    reply = call("vault_delete", name="GitHub")
    ok(not reply["ok"] and "no vault item" in text(reply).lower(),
       "deleting twice refuses the second time")
    reply = call("vault_delete")
    ok(not reply["ok"], "delete without a name refuses")


def test_keepass_import() -> None:
    csv_path = EXPORTS_DIR / "keepass.csv"
    csv_path.write_text(
        "Title,Username,Password,URL,Notes,Group\r\n"
        "Mail,me@example.com,mail-pw,https://mail.example.com,hello,\"personal\"\r\n"
        "Router,admin,router-pw,http://192.168.1.1,\"multi\nline note\",home\r\n"
        ",skip-me,no-name,nope,nope,nope\r\n",
        encoding="utf-8",
    )
    reply = call("vault_import", path=str(csv_path))
    ok(reply["ok"] and "Imported 2 new" in text(reply), "KeePass CSV imports two rows")
    ok("mail-pw" not in text(reply), "the import never echoes a password")

    reply = call("vault_get", name="Mail", field="password")
    ok("mail-pw" in text(reply), "the imported password is stored")
    reply = call("vault_get", name="Router", field="notes")
    ok("multi" in text(reply) and "line note" in text(reply),
       "quoted multiline notes survive")
    ok("Group: personal" in text(call("vault_get", name="Mail", field="notes")),
       "the group goes into the notes")

    # Importing again updates instead of duplicating.
    reply = call("vault_import", path=str(csv_path))
    ok(reply["ok"] and "updated 2" in text(reply), "a second import updates")
    ok("Mail" in text(call("vault_list")), "no duplicate names")


def test_bitwarden_import() -> None:
    bw_path = EXPORTS_DIR / "bitwarden.json"
    bw_path.write_text(
        json.dumps(
            {
                "encrypted": False,
                "items": [
                    {
                        "name": "BW Site",
                        "folder": "web",
                        "login": {
                            "username": "bw-user",
                            "password": "bw-pw",
                            "uris": [{"uri": "https://bw.example.com"}],
                        },
                        "notes": "bw note",
                    },
                    {"name": "BW Card", "type": 3, "card": {}},
                    {"name": "BW Identity", "type": 4, "identity": {}},
                ],
            }
        ),
        encoding="utf-8",
    )
    reply = call("vault_import", path=str(bw_path))
    ok(reply["ok"] and "Imported 1 new" in text(reply), "the login item imports")
    ok("2 skipped" in text(reply) or "skipped" in text(reply).lower(),
       "card and identity items are reported as skipped")

    reply = call("vault_get", name="BW Site")
    result = text(reply)
    ok("bw-pw" in result and "bw-user" in result and "bw.example.com" in result,
       "username, password and uri are stored")
    ok("Folder: web" in result, "the folder goes into the notes")

    encrypted_path = EXPORTS_DIR / "encrypted.json"
    encrypted_path.write_text(json.dumps({"encrypted": True, "items": []}), encoding="utf-8")
    reply = call("vault_import", path=str(encrypted_path))
    ok(not reply["ok"] and "encrypted" in text(reply), "encrypted exports refuse")

    bad_json = EXPORTS_DIR / "bad.json"
    bad_json.write_text("{not json", encoding="utf-8")
    reply = call("vault_import", path=str(bad_json))
    ok(not reply["ok"], "broken JSON refuses")


def test_import_refusals() -> None:
    outside = TEMP_DIR / "outside.csv"
    outside.write_text("Title\nx\n", encoding="utf-8")
    reply = call("vault_import", path=str(outside))
    ok(not reply["ok"] and "access" in text(reply).lower(),
       "imports outside the roots refuse")

    reply = call("vault_import", path=str(EXPORTS_DIR / "missing.csv"))
    ok(not reply["ok"], "missing file refuses")

    empty = EXPORTS_DIR / "empty.csv"
    empty.write_text("", encoding="utf-8")
    reply = call("vault_import", path=str(empty))
    ok(not reply["ok"], "empty file refuses")

    reply = call("vault_import", path=str(EXPORTS_DIR / "keepass.csv"), format="nope")
    ok(not reply["ok"], "unknown format refuses")


def test_approval_wiring() -> None:
    gated = {"vault_get", "vault_add", "vault_delete", "vault_import"}
    ok(gated <= tool_settings.MANDATORY_APPROVAL_TOOLS, "secrets need approval")
    ok(gated <= set(tool_settings.APPROVAL_PROMPTS), "prompts exist")
    ok("Reveal a saved secret" in tool_settings.APPROVAL_PROMPTS["vault_get"],
       "the reveal prompt names the secret")
    ok(gated <= macros.BLOCKED_TOOLS, "macros cannot chain the vault writes")
    ok("vault_list" not in macros.BLOCKED_TOOLS, "listing is not blocked")
    ok("vault_list" not in tool_settings.MANDATORY_APPROVAL_TOOLS, "listing is ungated")


def test_server_protocol() -> None:
    listed = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    ok(
        [tool["name"] for tool in listed["result"]["tools"]]
        == ["vault_list", "vault_get", "vault_add", "vault_delete", "vault_import"],
        "tools/list has the five vault tools",
    )
    init = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {}})
    ok(init["result"]["serverInfo"]["name"] == "hippo-vault", "server identity")
    ok(server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "ping"})["result"] == {},
       "ping works")


def main() -> None:
    try:
        test_add_list_get_round_trip()
        test_encryption_at_rest()
        test_row_swap_refused()
        test_update_and_delete()
        test_keepass_import()
        test_bitwarden_import()
        test_import_refusals()
        test_approval_wiring()
        test_server_protocol()
    finally:
        shutil.rmtree(TEMP_DIR, ignore_errors=True)
    print(f"test_vault_server.py: {CHECKS} checks passed")


if __name__ == "__main__":
    main()
