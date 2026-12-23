"""Checks for the email MCP server, with a throwaway SQLite file and no SMTP."""

from __future__ import annotations

import gc
import json
import os
import shutil
import socket
import ssl
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TEMP_DIR = Path(tempfile.mkdtemp(prefix="hippo-email-"))
os.environ["HIPO_EMAIL_DB"] = str(TEMP_DIR / "hippo.db")
# The preview server must run, but no browser window may open during a check.
os.environ["HIPO_EMAIL_PREVIEW_OPEN"] = "0"
# The send tests must not depend on a stored credential: the env override is
# checked before the keyring, so the checks run the same on any machine.
os.environ["HIPO_SMTP_USER"] = "test@hippo.local"
os.environ["HIPO_SMTP_PASSWORD"] = "test-password"

from mcp_servers import email_server as server  # noqa: E402


def new_draft(to: str = "mom@example.com") -> str:
    result = server.call_tool(
        "email_draft",
        {
            "to": to,
            "subject": "Running late",
            "body": "I'll be late tonight.\nDon't wait for dinner.",
        },
    )
    assert result["ok"], result
    text = result["result"]
    assert "To: mom@example.com." in text, text
    assert "Subject: Running late." in text, text
    assert "First line: I'll be late tonight." in text, text
    assert "Say 'send it' or cancel." in text, text
    return text.split("Message ID: ", 1)[1].split(".", 1)[0]


def test_send_without_any_draft_is_refused() -> None:
    result = server.call_tool("send_email", {})
    assert not result["ok"]
    assert "don't have a draft yet" in result["error"]


def test_draft_and_get() -> None:
    message_id = new_draft()
    result = server.call_tool("email_get_draft", {"message_id": message_id})
    assert result["ok"], result
    assert result["result"].startswith("To: mom@example.com.")
    assert result["result"].endswith("First line: I'll be late tonight.")


def test_contact_name_lookup() -> None:
    with server._connect() as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS preferences (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        db.execute(
            "INSERT OR REPLACE INTO preferences (key, value) VALUES (?, ?)",
            ("default_recipients", json.dumps({"Mom": "mom@example.com"})),
        )
    assert server.resolve_recipient("mom") == "mom@example.com"
    assert server.resolve_recipient("Mom <mom@example.com>") == "mom@example.com"


def test_spoken_address_normalisation() -> None:
    cases = {
        "a l i c e 7 at the rate example dot com": "alice7@example.com",
        "A L I C E 7 at the rate example.com": "alice7@example.com",
        "mom at the rate example dot com": "mom@example.com",
        "a dot b at the rate mail dot example dot com": "a.b@mail.example.com",
        "a double b at the rate example.com": "abb@example.com",
        "first underscore last at the rate sub dot domain dot org": "first_last@sub.domain.org",
        "user at the rate example dash site dot com": "user@example-site.com",
        "a l i c e seven at the rate example dot com": (
            "aliceseven@example.com"
        ),
        # Ways speech-to-text actually wrote it during live sessions.
        "alice7 at therate example.com": "alice7@example.com",
        "alice7 at the red example.com": "alice7@example.com",
        "alice7 at d rate example.com": "alice7@example.com",
        # Addresses a model built by gluing the spoken words in. The glued
        # symbol words are only stripped in front of well-known providers.
        "alice7@therate@gmail.com": "alice7@gmail.com",
        "alice7@therategmail.com": "alice7@gmail.com",
        "alice7attherategmail.com": "alice7@gmail.com",
    }
    for spoken, expected in cases.items():
        assert server.resolve_recipient(spoken) == expected, spoken
    # A real domain that merely contains the letters survives untouched.
    assert server.resolve_recipient("jobs@theratechnology.com") == "jobs@theratechnology.com"
    # A contact name that is not an address still goes through the lookup.
    assert server.resolve_recipient("mom") == "mom@example.com"


def test_bad_recipient_is_refused() -> None:
    result = server.call_tool(
        "email_draft",
        {"to": "not an address", "subject": "Hello", "body": "Body"},
    )
    assert not result["ok"]
    assert "full email address" in result["error"]


def test_unknown_tool_and_bad_arguments() -> None:
    result = server.call_tool("email_fly", {})
    assert not result["ok"]
    assert "don't have a tool" in result["error"]
    result = server.call_tool("send_email", {"message_id": "missing"})
    assert not result["ok"]
    assert "couldn't find that draft" in result["error"]


def test_send_flow_marks_the_draft_sent() -> None:
    message_id = new_draft()
    sent: dict[str, str] = {}

    def fake_send(recipient: str, subject: str, body: str) -> None:
        sent.update(recipient=recipient, subject=subject, body=body)

    original = server._send_message
    server._send_message = fake_send  # type: ignore[assignment]
    try:
        result = server.call_tool("send_email", {"message_id": message_id})
        assert result["ok"], result
        assert result["result"] == "Sent to mom@example.com."
        assert sent == {
            "recipient": "mom@example.com",
            "subject": "Running late",
            "body": "I'll be late tonight.\nDon't wait for dinner.",
        }

        again = server.call_tool("send_email", {"message_id": message_id})
        assert again["ok"]
        assert "already sent" in again["result"]
    finally:
        server._send_message = original  # type: ignore[assignment]


def test_send_without_id_sends_the_latest_draft() -> None:
    first = new_draft()
    second = server.call_tool(
        "email_draft",
        {
            "to": "dad@example.com",
            "subject": "Second draft",
            "body": "Latest body.",
        },
    )
    assert second["ok"], second
    sent: dict[str, str] = {}

    def fake_send(recipient: str, subject: str, body: str) -> None:
        sent.update(recipient=recipient, subject=subject)

    original = server._send_message
    server._send_message = fake_send  # type: ignore[assignment]
    try:
        result = server.call_tool("send_email", {})
        assert result["ok"], result
        assert sent["recipient"] == "dad@example.com"
        assert sent["subject"] == "Second draft"
        # The earlier draft is untouched.
        row = server._get_draft(first)
        assert row is not None and row["status"] == "draft"
    finally:
        server._send_message = original  # type: ignore[assignment]


def test_send_schema_has_no_required_id() -> None:
    spec = next(tool for tool in server.TOOLS if tool["name"] == "send_email")
    assert "message_id" not in spec["inputSchema"].get("required", [])


def test_connection_error_naming() -> None:
    assert server._spoken_connection_error(TimeoutError()) == (
        "The mail server didn't answer in time."
    )
    assert server._spoken_connection_error(ConnectionRefusedError()) == (
        "The mail server refused the connection."
    )
    assert server._spoken_connection_error(socket.gaierror()) == (
        "I couldn't find the mail server. Check the internet connection."
    )
    assert server._spoken_connection_error(ssl.SSLError("x")) == (
        "The secure connection to the mail server failed."
    )


def test_send_transport_fallback_then_cause_error() -> None:
    message_id = new_draft()
    attempts: list[tuple[str, int, bool]] = []

    def failing_deliver(host: str, port: int, use_ssl: bool, *_args, **_kwargs) -> None:
        attempts.append((host, port, use_ssl))
        raise TimeoutError("timed out")

    original_deliver = server._deliver
    original_transport = server.SETTINGS["transport"]
    server.SETTINGS["transport"] = "smtp"
    server._deliver = failing_deliver  # type: ignore[assignment]
    try:
        result = server.call_tool("send_email", {"message_id": message_id})
        assert not result["ok"]
        assert result["error"] == "The send failed — The mail server didn't answer in time."
    finally:
        server._deliver = original_deliver  # type: ignore[assignment]
        server.SETTINGS["transport"] = original_transport
    assert len(attempts) == 2 and attempts[1][1] == 465 and attempts[1][2] is True


def test_transport_prefers_gmail_api_when_signed_in() -> None:
    message_id = new_draft()
    api_calls: list[str] = []

    def fake_api(account: str, token_json: str, recipient: str, subject: str, body: str) -> None:
        api_calls.append(recipient)

    original_token = server._gmail_token
    original_api = server._send_via_gmail_api
    server._gmail_token = lambda: ("me@gmail.com", "{}")  # type: ignore[assignment]
    server._send_via_gmail_api = fake_api  # type: ignore[assignment]
    try:
        result = server.call_tool("send_email", {"message_id": message_id})
        assert result["ok"], result
        assert api_calls == ["mom@example.com"]
        row = server._get_draft(message_id)
        assert row is not None and row["status"] == "sent"
    finally:
        server._gmail_token = original_token  # type: ignore[assignment]
        server._send_via_gmail_api = original_api  # type: ignore[assignment]


def test_api_failure_falls_back_to_smtp() -> None:
    message_id = new_draft()
    delivered: list[str] = []

    def failing_api(*_args, **_kwargs) -> None:
        raise server.EmailError("The mail service refused to send right now.")

    def fake_deliver(host: str, port: int, use_ssl: bool, *_args, **_kwargs) -> None:
        delivered.append(f"{host}:{port}")

    original_token = server._gmail_token
    original_api = server._send_via_gmail_api
    original_deliver = server._deliver
    original_credentials = server._smtp_credentials
    server._gmail_token = lambda: ("me@gmail.com", "{}")  # type: ignore[assignment]
    server._send_via_gmail_api = failing_api  # type: ignore[assignment]
    server._deliver = fake_deliver  # type: ignore[assignment]
    server._smtp_credentials = lambda: ("test@example.com", "pw")  # type: ignore[assignment]
    try:
        result = server.call_tool("send_email", {"message_id": message_id})
        assert result["ok"], result
        assert delivered == ["smtp.gmail.com:587"]
    finally:
        server._gmail_token = original_token  # type: ignore[assignment]
        server._send_via_gmail_api = original_api  # type: ignore[assignment]
        server._deliver = original_deliver  # type: ignore[assignment]
        server._smtp_credentials = original_credentials  # type: ignore[assignment]


def test_gmail_api_only_without_token_gives_setup_hint() -> None:
    message_id = new_draft()
    original_token = server._gmail_token
    original_transport = server.SETTINGS["transport"]
    server.SETTINGS["transport"] = "gmail_api"
    server._gmail_token = lambda: None  # type: ignore[assignment]
    try:
        result = server.call_tool("send_email", {"message_id": message_id})
        assert not result["ok"]
        assert "set-gmail-oauth.ps1" in result["error"]
    finally:
        server._gmail_token = original_token  # type: ignore[assignment]
        server.SETTINGS["transport"] = original_transport


def test_smtp_failure_without_token_suggests_api_setup() -> None:
    message_id = new_draft()

    def failing_deliver(*_args, **_kwargs) -> None:
        raise TimeoutError("timed out")

    original_token = server._gmail_token
    original_deliver = server._deliver
    original_credentials = server._smtp_credentials
    server._gmail_token = lambda: None  # type: ignore[assignment]
    server._deliver = failing_deliver  # type: ignore[assignment]
    server._smtp_credentials = lambda: ("test@example.com", "pw")  # type: ignore[assignment]
    try:
        result = server.call_tool("send_email", {"message_id": message_id})
        assert not result["ok"]
        assert result["error"].startswith("The send failed — The mail server didn't answer in time.")
        assert "set-gmail-oauth.ps1" in result["error"]
    finally:
        server._gmail_token = original_token  # type: ignore[assignment]
        server._deliver = original_deliver  # type: ignore[assignment]
        server._smtp_credentials = original_credentials  # type: ignore[assignment]


def test_failed_send_keeps_the_draft() -> None:
    message_id = new_draft()

    def failing_send(recipient: str, subject: str, body: str) -> None:
        raise server.EmailError("I couldn't reach the mail server just now.")

    original = server._send_message
    server._send_message = failing_send  # type: ignore[assignment]
    try:
        result = server.call_tool("send_email", {"message_id": message_id})
        assert not result["ok"]
        assert result["error"] == (
            "The send failed — I couldn't reach the mail server just now."
        )
    finally:
        server._send_message = original  # type: ignore[assignment]

    row = server._get_draft(message_id)
    assert row is not None
    assert row["status"] == "draft"
    assert row["last_error"]
    assert row["sent_at"] is None


def test_contact_status_marks_unknown_recipients() -> None:
    known = new_draft("mom@example.com")
    created = server.call_tool(
        "email_draft",
        {"to": "stranger@example.com", "subject": "Hello", "body": "A short note."},
    )
    assert created["ok"], created
    unknown = created["result"].split("Message ID: ", 1)[1].split(".", 1)[0]
    result = server.call_tool("email_contact_status", {"message_id": known})
    assert result["ok"] and result["result"] == "known", result
    result = server.call_tool("email_contact_status", {"message_id": unknown})
    assert result["ok"] and result["result"] == "unknown", result


def test_mcp_protocol() -> None:
    init = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05"},
        }
    )
    assert init and init["result"]["serverInfo"]["name"] == "hippo-email"

    listed = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert listed is not None
    names = {tool["name"] for tool in listed["result"]["tools"]}
    assert names == {
        "email_draft",
        "send_email",
        "email_get_draft",
        "email_contact_status",
        "email_preview",
        "email_preview_events",
    }

    called = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "email_draft",
                "arguments": {"to": "mom@example.com", "subject": "Hi", "body": "Hello."},
            },
        }
    )
    assert called is not None and called["result"]["ok"]


# ---------------------------------------------------------------------------
# Browser preview
# ---------------------------------------------------------------------------


def _http(url: str, payload: dict | None = None) -> tuple[int, dict | str]:
    import urllib.error
    import urllib.request

    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        url,
        data=data,
        method="POST" if payload is not None else "GET",
        headers={"Content-Type": "application/json"} if payload is not None else {},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            body = response.read().decode("utf-8")
            status = response.status
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")
    try:
        return status, json.loads(body)
    except ValueError:
        return status, body


def _api_url(page_url: str, suffix: str = "") -> str:
    """The JSON endpoint for a page URL: /p/<token>/draft/<id>."""
    base, rest = page_url.split("/p/", 1)
    token, _kind, message_id = rest.split("/")
    return f"{base}/p/{token}/api/draft/{message_id}{suffix}"


def test_preview_edits_and_sends_the_draft() -> None:
    message_id = new_draft()
    page_url = server.open_preview(message_id)
    assert page_url.startswith("http://127.0.0.1:"), page_url

    status, body = _http(page_url)
    assert status == 200
    assert isinstance(body, str) and "Email draft" in body and "Running late" in body

    status, body = _http(
        _api_url(page_url),
        {"to": "not an address", "subject": "x", "body": "y"},
    )
    assert status == 400
    assert "full email address" in str(body)

    status, draft = _http(
        _api_url(page_url),
        {"to": "dad@example.com", "subject": "Edited in browser", "body": "New words."},
    )
    assert status == 200, draft
    assert isinstance(draft, dict) and draft["to"] == "dad@example.com"
    row = server._get_draft(message_id)
    assert row is not None and row["subject"] == "Edited in browser"

    sent: dict[str, str] = {}

    def fake_send(recipient: str, subject: str, body: str) -> None:
        sent.update(recipient=recipient, subject=subject, body=body)

    original = server._send_message
    server._send_message = fake_send  # type: ignore[assignment]
    try:
        status, reply = _http(_api_url(page_url, "/send"), {})
    finally:
        server._send_message = original  # type: ignore[assignment]
    assert status == 200, reply
    assert sent == {
        "recipient": "dad@example.com",
        "subject": "Edited in browser",
        "body": "New words.",
    }
    row = server._get_draft(message_id)
    assert row is not None and row["status"] == "sent"

    status, draft = _http(_api_url(page_url))
    assert status == 200 and isinstance(draft, dict)
    assert draft["status"] == "sent" and draft["sent_by"] == "browser"



def test_preview_rejects_a_bad_token() -> None:
    message_id = new_draft()
    page_url = server.open_preview(message_id)
    bad = page_url.replace("/p/", "/p/wrong-token", 1)
    status, _body = _http(bad)
    assert status == 403


def test_preview_events_report_a_browser_send() -> None:
    message_id = new_draft()
    page_url = server.open_preview(message_id)
    before = server.call_tool("email_preview_events", {"after_id": 0})
    assert before["ok"], before
    cursor = json.loads(before["result"])["last_id"]

    original = server._send_message
    server._send_message = lambda *_a, **_k: None  # type: ignore[assignment]
    try:
        status, _reply = _http(_api_url(page_url, "/send"), {})
    finally:
        server._send_message = original  # type: ignore[assignment]
    assert status == 200

    result = server.call_tool("email_preview_events", {"after_id": cursor})
    assert result["ok"], result
    payload = json.loads(result["result"])
    sent = [event for event in payload["events"] if event["kind"] == "sent"]
    assert sent and sent[-1]["source"] == "browser"
    assert sent[-1]["recipient"] == "mom@example.com"
    assert payload["last_id"] > cursor


if __name__ == "__main__":
    try:
        test_send_without_any_draft_is_refused()
        test_draft_and_get()
        test_contact_name_lookup()
        test_spoken_address_normalisation()
        test_bad_recipient_is_refused()
        test_unknown_tool_and_bad_arguments()
        test_send_flow_marks_the_draft_sent()
        test_send_without_id_sends_the_latest_draft()
        test_send_schema_has_no_required_id()
        test_connection_error_naming()
        test_send_transport_fallback_then_cause_error()
        test_failed_send_keeps_the_draft()
        test_contact_status_marks_unknown_recipients()
        test_mcp_protocol()
        test_preview_edits_and_sends_the_draft()
        test_preview_rejects_a_bad_token()
        test_preview_events_report_a_browser_send()
        print("email server checks passed")
    finally:
        gc.collect()
        shutil.rmtree(TEMP_DIR, ignore_errors=True)
