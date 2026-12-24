"""Checks for the voice-loop tool wiring (no audio devices or MCP processes)."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
# The job runner and the tool servers must not touch the real data/hippo.db.
os.environ["HIPO_JOBS_DB"] = str(Path(tempfile.mkdtemp(prefix="hippo-voice-jobs-")) / "hippo.db")
os.environ["HIPO_JOB_HUNT_DB"] = os.environ["HIPO_JOBS_DB"]
os.environ["HIPO_KNOWLEDGE_DB"] = os.environ["HIPO_JOBS_DB"]
# Prompt-budget metrics from the session-start test must not touch real logs.
os.environ.setdefault(
    "HIPO_METRICS_PATH",
    str(Path(tempfile.mkdtemp(prefix="hippo-voice-metrics-")) / "metrics.jsonl"),
)
# Per-tool timeout overrides must not read the real configs/tools.local.yaml.
os.environ["HIPO_TOOLS_LOCAL"] = str(
    Path(tempfile.mkdtemp(prefix="hippo-voice-tools-")) / "tools.local.yaml"
)

from orchestrator.voice_tools import (  # noqa: E402
    ALL_TOOLS,
    TOOLS,
    HippoToolExecutor,
    build_tool_registry,
    is_apply_consent,
    is_consent,
    is_denial,
    is_send_consent,
)


class FakeManager:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.preview_events: list[dict] = []
        self.job_updates: list[dict] = []
        self.jobs_last_at = ""
        self.job_search_reply: dict | None = None
        self.contact_status = "known"

    async def call(self, name: str, arguments: dict, **_kwargs):
        self.calls.append((name, dict(arguments)))
        if name == "email_preview_events":
            return {
                "ok": True,
                "result": json.dumps(
                    {"last_id": 2 if self.preview_events else 0, "events": self.preview_events}
                ),
                "error": None,
            }
        if name == "background_jobs_updates":
            return {
                "ok": True,
                "result": json.dumps(
                    {"last_at": self.jobs_last_at, "jobs": self.job_updates}
                ),
                "error": None,
            }
        if name == "job_search_run":
            payload = self.job_search_reply or {
                "ok": True,
                "summary": "found 2 matches for data scientist jobs in Hyderabad",
                "matches": [],
            }
            return {"ok": True, "result": json.dumps(payload), "error": None}
        if name == "email_get_draft":
            return {
                "ok": True,
                "result": "To: mom@example.com. Subject: Running late. First line: I'll be late.",
                "error": None,
            }
        if name == "email_contact_status":
            return {"ok": True, "result": self.contact_status, "error": None}
        if name == "job_draft_get":
            number = arguments.get("job_number")
            return {
                "ok": True,
                "result": (
                    f"Draft ready for job #{number}: Data Scientist at Acme. "
                    "Subject: Application for Data Scientist. First line: I would like to apply."
                ),
                "error": None,
            }
        if name == "email_draft":
            return {
                "ok": True,
                "result": (
                    "To: mom@example.com. Subject: Running late. First line: I'll be late. "
                    "Message ID: abc123. Say 'send it' or cancel."
                ),
                "error": None,
            }
        return {"ok": True, "result": f"{name} result", "error": None}

    async def close(self) -> None:
        return None


class FakeConnection:
    """Records the events the client would send to the Realtime server."""

    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send(self, event: dict) -> None:
        self.sent.append(event)


def called(manager: FakeManager, name: str) -> list[dict]:
    return [args for called_name, args in manager.calls if called_name == name]


def build_executor() -> tuple[HippoToolExecutor, FakeManager]:
    manager = FakeManager()
    executor = HippoToolExecutor(
        registry=build_tool_registry(manager),  # type: ignore[arg-type]
        manager=manager,  # type: ignore[arg-type]
        config={},
        auto_start=False,
    )
    # A fresh executor is quiet, so a notice is spoken on the next poll.
    executor._last_activity -= 10.0
    return executor, manager


def test_catalogue() -> None:
    names = [tool["name"] for tool in ALL_TOOLS]
    assert names == [
        "fs_list_directory",
        "fs_read_file",
        "fs_search_files",
        "fs_open_file",
        "fs_create_file",
        "fs_append_file",
        "web_search",
        "web_fetch",
        "get_stock_price",
        "browser_tabs",
        "browser_open",
        "browser_read",
        "browser_search",
        "browser_click",
        "browser_type",
        "browser_screenshot",
        "browser_close",
        "app_launch",
        "app_list_running",
        "app_close",
        "background_jobs_list",
        "background_jobs_status",
        "background_jobs_cancel",
        "email_draft",
        "send_email",
        "email_preview",
        "job_profile_save",
        "job_profile_read",
        "job_resume_load",
        "job_search_start",
        "job_matches_list",
        "job_status_set",
        "job_applications_list",
        "job_export_excel",
        "job_apply_draft",
        "job_apply_confirm",
        "kb_search",
        "preference_save",
        "preference_read",
        "kg_build",
        "kg_stats",
        "kg_neighbors",
        "kg_path",
        "kg_related_notes",
        "expense_add",
        "expense_list",
        "expense_summary",
        "expense_delete",
        "personalize_set",
        "personalize_get",
        "suggestion_list",
        "suggestion_dismiss",
        "hinglish_normalize",
        "doc_extract",
        "doc_build",
        "media_transcribe",
        "screen_ocr",
        "clipboard_get",
        "clipboard_set",
        "clipboard_history",
        "clipboard_search",
        "clipboard_clear_history",
        "git_status",
        "git_log",
        "git_diff",
        "git_branch_list",
        "git_stage",
        "git_commit",
        "git_branch_create",
        "sandbox_run",
        "vault_list",
        "vault_get",
        "vault_add",
        "vault_delete",
        "vault_import",
        "skill_list",
        "skill_get",
        "skill_save",
        "skill_delete",
        "skill_import",
        "skill_enable",
        "skill_disable",
        "macro_create",
        "macro_list",
        "macro_get",
        "macro_edit",
        "macro_delete",
        "macro_export",
        "macro_import",
        "macro_run",
    ]
    assert "email_get_draft" not in names
    assert "job_draft_get" not in names
    assert "email_preview_events" not in names
    assert "background_jobs_updates" not in names
    assert "job_search_run" not in names
    for tool in ALL_TOOLS:
        assert tool["type"] == "function"
        assert tool["parameters"]["type"] == "object"
        assert tool["name"] in tool["description"].lower() or tool["description"]
    # Only the mcplink gateway is advertised to the model; the full catalogue
    # stays internal so a voice turn stays far below the context window.
    assert [tool["name"] for tool in TOOLS] == ["mcplink"]
    assert TOOLS[0]["type"] == "function"
    assert TOOLS[0]["parameters"]["type"] == "object"


def test_registry_marks_web_fetch_for_approval() -> None:
    registry = build_tool_registry(FakeManager())  # type: ignore[arg-type]
    web = registry.get("web_fetch")
    assert web is not None and web.requires_approval
    assert registry.approval_prompt("web_fetch", {"url": "https://example.com"}) == (
        "Fetch https://example.com? Say yes or no."
    )
    send = registry.get("send_email")
    assert send is not None and send.requires_approval
    assert send.preapprove_with_consent
    confirm = registry.get("job_apply_confirm")
    assert confirm is not None and confirm.requires_approval
    assert confirm.preapprove_with_consent
    create = registry.get("fs_create_file")
    assert create is not None and create.requires_approval
    assert registry.approval_prompt("fs_create_file", {"path": "C:\\Users\\You\\Documents\\note.txt"}) == (
        "Create C:\\Users\\You\\Documents\\note.txt? Say yes or no."
    )
    append = registry.get("fs_append_file")
    assert append is not None and append.requires_approval
    assert registry.approval_prompt("fs_append_file", {"path": "C:\\x\\note.txt"}) == (
        "Add to C:\\x\\note.txt? Say yes or no."
    )
    for name in (
        "fs_list_directory",
        "fs_read_file",
        "fs_search_files",
        "fs_open_file",
        "web_search",
        "get_stock_price",
        "browser_tabs",
        "browser_open",
        "browser_read",
        "browser_search",
        "browser_screenshot",
        "browser_close",
        "app_launch",
        "app_list_running",
        "app_close",
        "background_jobs_list",
        "background_jobs_status",
        "background_jobs_cancel",
        "email_draft",
        "email_preview",
        "job_profile_save",
        "job_profile_read",
        "job_resume_load",
        "job_search_start",
        "job_matches_list",
        "job_status_set",
        "job_applications_list",
        "job_export_excel",
        "job_apply_draft",
        "kb_search",
        "preference_save",
        "preference_read",
        "kg_build",
        "kg_stats",
        "kg_neighbors",
        "kg_path",
        "kg_related_notes",
        "expense_add",
        "expense_list",
        "expense_summary",
        "expense_delete",
        "personalize_set",
        "personalize_get",
        "suggestion_list",
        "suggestion_dismiss",
        "hinglish_normalize",
        "doc_extract",
        "media_transcribe",
        "clipboard_get",
        "clipboard_history",
        "clipboard_search",
        "clipboard_clear_history",
        "git_status",
        "git_log",
        "git_diff",
        "git_branch_list",
        "macro_run",
    ):
        tool = registry.get(name)
        assert tool is not None and not tool.requires_approval, name
    screen = registry.get("screen_ocr")
    assert screen is not None and screen.requires_approval
    assert registry.approval_prompt("screen_ocr", {}) == (
        "Read the screen and extract its text? Say yes or no."
    )
    clipboard = registry.get("clipboard_set")
    assert clipboard is not None and clipboard.requires_approval
    assert registry.approval_prompt("clipboard_set", {"text": "hi"}) == (
        "Replace the clipboard text? Say yes or no."
    )
    for git_tool, prompt in (
        ("git_stage", "Stage those files? Say yes or no."),
        ("git_commit", "Commit with that message? Say yes or no."),
        ("git_branch_create", "Create that branch? Say yes or no."),
    ):
        tool = registry.get(git_tool)
        assert tool is not None and tool.requires_approval, git_tool
        assert registry.approval_prompt(git_tool, {}) == prompt, git_tool
    sandbox = registry.get("sandbox_run")
    assert sandbox is not None and sandbox.requires_approval
    assert registry.approval_prompt("sandbox_run", {}) == (
        "Run this code in the sandbox? Say yes or no."
    )
    vault = registry.get("vault_list")
    assert vault is not None and not vault.requires_approval
    for vault_tool in ("vault_get", "vault_add", "vault_delete", "vault_import"):
        tool = registry.get(vault_tool)
        assert tool is not None and tool.requires_approval, vault_tool
    assert "email_get_draft" not in registry.names()


def test_consent_matching() -> None:
    for text in ("yes", "Yeah.", "yes please", "haan", "haanji", "theek hai", "fetch it", "go ahead"):
        assert is_consent(text), text
    for text in ("say yes or no", "yes or no", "no", "what's the weather", "yesterday"):
        assert not is_consent(text), text
    assert is_denial("no")
    assert is_denial("cancel that")
    assert not is_denial("yes")


def test_filesystem_tool_routes_through_mcp() -> None:
    async def run() -> None:
        executor, manager = build_executor()
        result = await executor.execute("fs_read_file", {"path": "C:\\Users\\You\\Documents\\resume.txt"})
        assert result == "fs_read_file result"
        assert manager.calls == [
            ("fs_read_file", {"path": "C:\\Users\\You\\Documents\\resume.txt"})
        ]

    asyncio.run(run())


def test_web_and_app_tools_route_without_approval() -> None:
    async def run() -> None:
        executor, manager = build_executor()
        assert await executor.execute("web_search", {"query": "weather pune"}) == "web_search result"
        assert await executor.execute("get_stock_price", {"symbol": "^NSEI"}) == "get_stock_price result"
        assert await executor.execute("app_list_running", {}) == "app_list_running result"
        assert await executor.execute("app_launch", {"name": "notepad"}) == "app_launch result"
        assert manager.calls == [
            ("web_search", {"query": "weather pune"}),
            ("get_stock_price", {"symbol": "^NSEI"}),
            ("app_list_running", {}),
            ("app_launch", {"name": "notepad"}),
        ]

    asyncio.run(run())


def test_web_fetch_waits_for_spoken_yes() -> None:
    async def run() -> None:
        executor, manager = build_executor()
        url = {"url": "https://example.com/page/"}

        first = await executor.execute("web_fetch", url)
        assert first == "Fetch https://example.com/page/? Say yes or no."
        assert manager.calls == []

        executor.on_user_transcript("what's the weather")
        second = await executor.execute("web_fetch", {"url": "https://example.com/page"})
        assert second == "Fetch https://example.com/page/? Say yes or no."
        assert manager.calls == []

        executor.on_user_transcript("yes")
        third = await executor.execute("web_fetch", {"url": "https://example.com/page"})
        assert third == "web_fetch result"
        assert manager.calls == [("web_fetch", {"url": "https://example.com/page"})]

    asyncio.run(run())


def test_web_fetch_different_url_needs_its_own_approval() -> None:
    async def run() -> None:
        executor, manager = build_executor()
        await executor.execute("web_fetch", {"url": "https://example.com/a"})
        executor.on_user_transcript("yes")
        # The spoken yes runs the approved call by itself (auto-run), so the
        # model never has to repeat it.
        await asyncio.sleep(0.01)
        assert manager.calls == [("web_fetch", {"url": "https://example.com/a"})]

        prompt = await executor.execute("web_fetch", {"url": "https://example.com/b"})
        assert prompt == "Fetch https://example.com/b? Say yes or no."
        assert len(manager.calls) == 1, manager.calls

    asyncio.run(run())


def test_other_tool_calls_do_not_cancel_a_pending_approval() -> None:
    async def run() -> None:
        executor, manager = build_executor()
        await executor.execute("web_fetch", {"url": "https://example.com/page"})
        executor.on_user_transcript("yes")

        files = await executor.execute("fs_list_directory", {"path": "C:\\Users\\You"})
        assert files == "fs_list_directory result"
        # Let the auto-run task finish and record its result.
        await asyncio.sleep(0.01)

        # The spoken yes ran the approved web_fetch by itself, exactly once,
        # even though another tool call happened in between; the repeat is
        # answered with the stored result, not run or asked again.
        fetched = await executor.execute("web_fetch", {"url": "https://example.com/page"})
        assert "already done" in fetched and "web_fetch result" in fetched
        assert called(manager, "web_fetch") == [{"url": "https://example.com/page"}]

    asyncio.run(run())


def test_web_fetch_retry_stays_blocked_until_consent() -> None:
    async def run() -> None:
        executor, manager = build_executor()
        url = {"url": "https://example.com/page"}

        await executor.execute("web_fetch", url)
        again = await executor.execute("web_fetch", url)
        assert again == "Fetch https://example.com/page? Say yes or no."
        assert manager.calls == []

        executor.on_user_transcript("no")
        after_no = await executor.execute("web_fetch", url)
        assert after_no == "Fetch https://example.com/page? Say yes or no."
        assert manager.calls == []

    asyncio.run(run())


def test_send_consent_matching() -> None:
    for text in ("send it", "yes send it", "okay, send the email", "send it now", "please send it"):
        assert is_send_consent(text), text
    for text in ("send me the weather", "send it tomorrow morning", "don't send it", "no", "cancel"):
        assert not is_send_consent(text), text
    assert is_denial("don't send it")


def test_send_email_asks_with_the_draft_summary() -> None:
    async def run() -> None:
        executor, manager = build_executor()
        prompt = await executor.execute("send_email", {"message_id": "abc123"})
        assert prompt == (
            "To: mom@example.com. Subject: Running late. First line: I'll be late. "
            "Say 'send it' or cancel."
        )
        assert called(manager, "send_email") == []

        executor.on_user_transcript("no")
        again = await executor.execute("send_email", {"message_id": "abc123"})
        assert again == prompt
        assert called(manager, "send_email") == []

    asyncio.run(run())


def test_spoken_send_it_approves_the_pending_send() -> None:
    async def run() -> None:
        executor, manager = build_executor()
        await executor.execute("send_email", {"message_id": "abc123"})
        executor.on_user_transcript("send it")

        result = await executor.execute("send_email", {"message_id": "abc123"})
        assert result == "send_email result"
        assert called(manager, "send_email") == [{"message_id": "abc123"}]

    asyncio.run(run())


def test_send_it_from_the_draft_turn_skips_the_second_question() -> None:
    async def run() -> None:
        executor, manager = build_executor()
        await executor.execute("email_draft", {"to": "mom@example.com", "subject": "s", "body": "b"})
        executor.on_user_transcript("send it")

        result = await executor.execute("send_email", {"message_id": "abc123"})
        assert result == "send_email result"
        assert called(manager, "send_email") == [{"message_id": "abc123"}]

    asyncio.run(run())


def test_send_without_id_targets_the_latest_draft() -> None:
    async def run() -> None:
        executor, manager = build_executor()
        await executor.execute("email_draft", {"to": "mom@example.com", "subject": "s", "body": "b"})
        executor.on_user_transcript("send it")

        result = await executor.execute("send_email", {})
        assert result == "send_email result"
        assert called(manager, "send_email") == [{}]

    asyncio.run(run())


def test_stale_draft_id_needs_the_full_question() -> None:
    async def run() -> None:
        executor, manager = build_executor()
        await executor.execute("email_draft", {"to": "mom@example.com", "subject": "s", "body": "b"})
        executor.on_user_transcript("send it")

        prompt = await executor.execute("send_email", {"message_id": "old09"})
        assert prompt.endswith("Say 'send it' or cancel.")
        assert called(manager, "send_email") == []

    asyncio.run(run())


def test_unrelated_speech_does_not_send_email() -> None:
    async def run() -> None:
        executor, manager = build_executor()
        executor.on_user_transcript("send me the weather report")

        prompt = await executor.execute("send_email", {"message_id": "abc123"})
        assert prompt.endswith("Say 'send it' or cancel.")
        assert called(manager, "send_email") == []

    asyncio.run(run())


def test_send_consent_is_used_once() -> None:
    async def run() -> None:
        executor, manager = build_executor()
        await executor.execute("email_draft", {"to": "mom@example.com", "subject": "s", "body": "b"})
        executor.on_user_transcript("send it")

        await executor.execute("send_email", {"message_id": "abc123"})
        prompt = await executor.execute("send_email", {"message_id": "abc123"})
        assert prompt.endswith("Say 'send it' or cancel.")
        assert called(manager, "send_email") == [{"message_id": "abc123"}]

    asyncio.run(run())


def test_browser_send_makes_hippo_speak_it() -> None:
    async def run() -> None:
        executor, manager = build_executor()
        connection = FakeConnection()
        executor.on_connection(connection)
        manager.preview_events = [
            {"id": 2, "kind": "sent", "source": "browser", "recipient": "mom@example.com"}
        ]

        await executor._sync_preview_events()

        assert [event["type"] for event in connection.sent] == [
            "conversation.item.create",
            "response.create",
        ]
        assert connection.sent[0]["item"]["role"] == "user"
        assert "mom@example.com" in connection.sent[0]["item"]["content"][0]["text"]
        assert "mom@example.com" in connection.sent[1]["response"]["instructions"]
        assert executor._notices == []

        # A tool reply from the same agent turn is not sent twice.
        assert await executor.execute("fs_read_file", {"path": "C:\\x.txt"}) == "fs_read_file result"

    asyncio.run(run())


def test_preview_notice_waits_for_a_tool_reply_without_a_link() -> None:
    async def run() -> None:
        executor, manager = build_executor()
        manager.preview_events = [
            {"id": 2, "kind": "sent", "source": "browser", "recipient": "dad@example.com"}
        ]

        await executor._sync_preview_events()
        reply = await executor.execute("fs_read_file", {"path": "C:\\x.txt"})

        assert "dad@example.com" in reply
        assert executor._notices == []

    asyncio.run(run())


def test_finished_job_is_said_once_while_hippo_is_quiet() -> None:
    async def run() -> None:
        executor, manager = build_executor()
        connection = FakeConnection()
        executor.on_connection(connection)
        manager.jobs_last_at = "2026-12-14T11:12:00+00:00"
        manager.job_updates = [
            {
                "id": "job-1",
                "type": "web_search",
                "status": "completed",
                "summary": "3 matches found.",
            }
        ]

        await executor._sync_job_events()

        assert [event["type"] for event in connection.sent] == [
            "conversation.item.create",
            "response.create",
        ]
        assert "web search job finished" in connection.sent[0]["item"]["content"][0]["text"]
        assert "3 matches found" in connection.sent[1]["response"]["instructions"]
        assert executor._notices == []
        assert executor._jobs_cursor == "2026-12-14T11:12:00+00:00"

        # The same job is never read out a second time.
        await executor._sync_job_events()
        assert len(connection.sent) == 2

    asyncio.run(run())


def test_finished_job_waits_for_the_answer_to_end() -> None:
    async def run() -> None:
        executor, manager = build_executor()
        connection = FakeConnection()
        executor.on_connection(connection)
        executor.on_response_started()
        manager.job_updates = [
            {"id": "job-2", "type": "job_matching", "status": "failed", "summary": "site was slow"}
        ]

        await executor._sync_job_events()
        await executor._flush_notices()
        assert connection.sent == []
        assert len(executor._notices) == 1

        # The answer ended, but the first poll may still be too soon.
        executor.on_response_done()
        await executor._flush_notices()
        assert connection.sent == []

        executor._last_activity -= 10.0
        await executor._flush_notices()
        assert len(connection.sent) == 2
        assert "site was slow" in connection.sent[1]["response"]["instructions"]
        assert executor._notices == []

    asyncio.run(run())


def test_two_jobs_are_not_spoken_at_the_same_time() -> None:
    async def run() -> None:
        executor, manager = build_executor()
        connection = FakeConnection()
        executor.on_connection(connection)
        manager.jobs_last_at = "2026-12-14T11:12:00+00:00"
        manager.job_updates = [
            {"id": "job-a", "type": "web_search", "status": "completed", "summary": "3 matches."},
            {"id": "job-b", "type": "job_matching", "status": "failed", "summary": "slow site"},
        ]

        # One poll: the first job is spoken, the second waits.
        await executor._sync_job_events()
        assert len(connection.sent) == 2
        assert len(executor._notices) == 1

        # Still busy, so the held job keeps waiting.
        await executor._flush_notices()
        assert len(connection.sent) == 2

        # The spoken answer ended, then the quiet poll says the second job.
        executor.on_response_done()
        executor._last_activity -= 10.0
        await executor._flush_notices()
        assert len(connection.sent) == 4
        assert "slow site" in connection.sent[3]["response"]["instructions"]
        assert executor._notices == []

    asyncio.run(run())


def test_job_search_runner_reports_a_found_summary() -> None:
    async def run() -> None:
        executor, manager = build_executor()
        await executor._start_job_runner()
        try:
            handler = executor._runner._handlers["job_matching"]
            result = await handler({"query": "data scientist jobs in Hyderabad"})
        finally:
            await executor._runner.stop()
        assert result.ok
        assert "found 2 matches" in result.summary
        assert called(manager, "job_search_run") == [
            {"query": "data scientist jobs in Hyderabad"}
        ]

    asyncio.run(run())


def test_job_search_runner_reports_an_offline_failure() -> None:
    async def run() -> None:
        executor, manager = build_executor()
        manager.job_search_reply = {
            "ok": False,
            "summary": "I can't reach the internet right now. I still have your last list of 2 matches.",
            "matches": [],
        }
        await executor._start_job_runner()
        try:
            handler = executor._runner._handlers["job_matching"]
            result = await handler({"query": "data scientist jobs in Hyderabad"})
        finally:
            await executor._runner.stop()
        assert not result.ok
        assert "internet" in (result.error or "")
        assert "2 matches" in (result.error or "")

    asyncio.run(run())


def test_unknown_recipient_needs_send_anyway() -> None:
    from orchestrator.voice_tools import is_send_anyway_consent

    for text in ("send anyway", "yes send anyway", "send it anyway"):
        assert is_send_anyway_consent(text), text
    for text in ("send it", "yes", "no", "cancel"):
        assert not is_send_anyway_consent(text), text

    async def run() -> None:
        executor, manager = build_executor()
        manager.contact_status = "unknown"

        prompt = await executor.execute("send_email", {"message_id": "abc123"})
        assert "not in your contacts" in prompt, prompt
        assert prompt.endswith("Say 'send anyway' or cancel."), prompt
        assert called(manager, "send_email") == []

        executor.on_user_transcript("send it")
        again = await executor.execute("send_email", {"message_id": "abc123"})
        assert again == prompt
        assert called(manager, "send_email") == []

        executor.on_user_transcript("send anyway")
        result = await executor.execute("send_email", {"message_id": "abc123"})
        assert result == "send_email result"
        assert called(manager, "send_email") == [{"message_id": "abc123"}]

    asyncio.run(run())


def test_unknown_recipient_asks_even_after_send_it_in_the_draft_turn() -> None:
    async def run() -> None:
        executor, manager = build_executor()
        manager.contact_status = "unknown"
        await executor.execute("email_draft", {"to": "new@example.com", "subject": "s", "body": "b"})
        executor.on_user_transcript("send it")

        prompt = await executor.execute("send_email", {"message_id": "abc123"})
        assert "not in your contacts" in prompt, prompt
        assert called(manager, "send_email") == []

        executor.on_user_transcript("send anyway")
        result = await executor.execute("send_email", {"message_id": "abc123"})
        assert result == "send_email result"
        assert called(manager, "send_email") == [{"message_id": "abc123"}]

    asyncio.run(run())


def test_apply_consent_matching() -> None:
    for text in ("apply to this one", "yes apply", "apply to it", "okay apply for this job"):
        assert is_apply_consent(text), text
    for text in ("apply to the second one", "don't apply", "no", "send it", "apply to this tomorrow"):
        assert not is_apply_consent(text), text


def test_apply_draft_then_spoken_yes_confirms_once() -> None:
    async def run() -> None:
        executor, manager = build_executor()
        draft = await executor.execute("job_apply_draft", {"job_number": 1})
        assert draft == "job_apply_draft result"
        assert executor._last_draft_job == 1

        executor.on_user_transcript("apply to this one")
        result = await executor.execute("job_apply_confirm", {"job_number": 1})
        assert result == "job_apply_confirm result"
        assert called(manager, "job_apply_confirm") == [{"job_number": 1}]

        # A second confirm needs a fresh spoken yes.
        prompt = await executor.execute("job_apply_confirm", {"job_number": 1})
        assert prompt.endswith("Say 'apply to this one' or cancel."), prompt
        assert len(called(manager, "job_apply_confirm")) == 1

    asyncio.run(run())


def test_apply_confirm_for_another_job_asks_with_its_draft() -> None:
    async def run() -> None:
        executor, manager = build_executor()
        await executor.execute("job_apply_draft", {"job_number": 1})
        executor.on_user_transcript("apply to this one")

        prompt = await executor.execute("job_apply_confirm", {"job_number": 2})
        assert prompt.startswith("Draft ready for job #2"), prompt
        assert prompt.endswith("Say 'apply to this one' or cancel."), prompt
        assert called(manager, "job_apply_confirm") == []
        assert called(manager, "job_draft_get")[-1] == {"job_number": 2}

        executor.on_user_transcript("no")
        again = await executor.execute("job_apply_confirm", {"job_number": 2})
        assert again == prompt
        assert called(manager, "job_apply_confirm") == []

    asyncio.run(run())


def test_sub_agent_tool_sets_match_the_catalogue() -> None:
    from orchestrator import sub_agents

    names = [tool["name"] for tool in ALL_TOOLS]
    sub_agents.validate_tool_sets(names)
    jobs = sub_agents.SUB_AGENTS["jobs"]
    email = sub_agents.SUB_AGENTS["email"]
    assert "job_search_start" in jobs.tools and "job_status_set" in jobs.tools
    assert "email_draft" in email.tools and "send_email" in email.tools
    assert "send_email" not in jobs.tools and "job_search_start" not in email.tools
    assert sub_agents.owner_of("job_matches_list") == "jobs"
    assert sub_agents.owner_of("send_email") == "email"
    assert sub_agents.owner_of("web_search") is None
    block = sub_agents.routing_block()
    assert "jobs helper" in block and "email helper" in block and "send it" in block
    assert "never" in sub_agents.prompt_for("jobs")
    assert "send it" in sub_agents.prompt_for("email")


def test_pinned_facts_go_into_the_session_instructions() -> None:
    async def run() -> None:
        from orchestrator import preferences

        preferences.save_fact("city", "Hyderabad")
        config = {
            "blocks": {"llm": {"settings": {"init_chat_prompt": "You are Hippo."}}}
        }
        manager = FakeManager()
        executor = HippoToolExecutor(
            registry=build_tool_registry(manager),  # type: ignore[arg-type]
            manager=manager,  # type: ignore[arg-type]
            config=config,
            auto_start=False,
        )
        connection = FakeConnection()
        executor.on_connection(connection)
        await executor._apply_pinned_instructions()
        assert len(connection.sent) == 1, connection.sent
        event = connection.sent[0]
        assert event["type"] == "session.update"
        assert event["session"]["type"] == "realtime"
        instructions = event["session"]["instructions"]
        assert "You are Hippo." in instructions
        assert "jobs helper" in instructions
        assert "city: Hyderabad" in instructions

        # A saved fact reaches the session at once, without a restart.
        preferences.save_fact("name", "Asha")
        await executor.execute("preference_save", {"key": "language", "value": "English"})
        assert len(connection.sent) == 2, connection.sent
        instructions = connection.sent[1]["session"]["instructions"]
        assert "name: Asha" in instructions and "city: Hyderabad" in instructions

    asyncio.run(run())


def test_hippo_md_edit_is_refreshed_without_restart() -> None:
    """A mid-session HIPPO.md edit reaches the voice instructions on the next
    check, without a full session restart (P5 task 5)."""
    import os as _os

    from orchestrator import workspace

    tmp = Path(tempfile.mkdtemp(prefix="hippo-hippo-md-"))
    _os.environ["HIPO_ACTIVE_WORKSPACE_FILE"] = str(tmp / "active_workspace.txt")
    hippo_md = tmp / "workspace" / "HIPPO.md"
    hippo_md.parent.mkdir(parents=True)
    hippo_md.write_text("rule one\n", encoding="utf-8")

    try:
        workspace.set_active_workspace(str(hippo_md.parent))

        async def run() -> None:
            config = {"blocks": {"llm": {"settings": {"init_chat_prompt": "You are Hippo."}}}}
            manager = FakeManager()
            executor = HippoToolExecutor(
                registry=build_tool_registry(manager),  # type: ignore[arg-type]
                manager=manager,  # type: ignore[arg-type]
                config=config,
                auto_start=False,
            )
            connection = FakeConnection()
            executor.on_connection(connection)

            # First check: HIPPO.md is read into the instructions.
            await executor._maybe_refresh_instructions()
            assert len(connection.sent) == 1, connection.sent
            first = connection.sent[0]["session"]["instructions"]
            assert "rule one" in first, first

            # No change: no re-send.
            await executor._maybe_refresh_instructions()
            assert len(connection.sent) == 1, connection.sent

            # Edit the file (sleep so the mtime actually changes).
            await asyncio.sleep(0.02)
            hippo_md.write_text("rule two\n", encoding="utf-8")
            await asyncio.sleep(0.02)

            # The next check picks up the edit without a restart.
            await executor._maybe_refresh_instructions()
            assert len(connection.sent) == 2, connection.sent
            latest = connection.sent[1]["session"]["instructions"]
            assert "rule two" in latest, latest
            assert "rule one" not in latest, latest

        asyncio.run(run())
    finally:
        workspace.set_active_workspace(None)
        _os.environ.pop("HIPO_ACTIVE_WORKSPACE_FILE", None)


def test_validate_arguments_names_fields_and_example() -> None:
    from orchestrator.tool_registry import validate_arguments

    schema = {
        "type": "object",
        "properties": {
            "format": {"type": "string", "enum": ["docx", "xlsx"]},
            "path": {"type": "string"},
            "content": {"type": "string"},
        },
        "required": ["format", "path", "content"],
        "additionalProperties": False,
    }
    missing = validate_arguments(schema, {"path": "a.docx", "content": "hi"})
    assert missing is not None and "format is required" in missing, missing
    assert "Allowed fields: format, path, content" in missing, missing
    assert "Example:" in missing and '"format":"docx"' in missing, missing
    assert "call again once" in missing, missing

    unknown = validate_arguments(
        schema,
        {"format": "docx", "path": "a", "content": "c", "name": "typo"},
    )
    assert unknown is not None and "unknown field name" in unknown, unknown
    assert "Allowed fields:" in unknown, unknown

    wrong = validate_arguments(
        schema, {"format": "docx", "path": "a", "content": 12}
    )
    assert wrong is not None and "content must be a string" in wrong, wrong


def test_unclear_approval_reasks_once_and_keeps_pending() -> None:
    async def run() -> None:
        executor, manager = build_executor()
        url = {"url": "https://example.com/page"}
        prompt = await executor.execute("web_fetch", url)
        assert prompt == "Fetch https://example.com/page? Say yes or no."
        pending = executor._pending
        assert pending is not None and not pending.reasked

        executor.on_user_transcript("hmm maybe")
        assert executor._pending is pending
        assert pending.reasked
        assert not pending.approved
        assert manager.calls == []

        # A second unclear answer does not re-ask again; the call stays blocked.
        executor.on_user_transcript("what time is it")
        again = await executor.execute("web_fetch", url)
        assert again == prompt
        assert manager.calls == []

        # A clear yes still runs the same call once.
        executor.on_user_transcript("yes")
        await asyncio.sleep(0.01)
        assert called(manager, "web_fetch") == [url]

    asyncio.run(run())


def test_voice_approval_denial_and_expiry_do_not_run() -> None:
    from orchestrator import voice_tools

    async def run() -> None:
        executor, manager = build_executor()
        url = {"url": "https://example.com/page"}
        await executor.execute("web_fetch", url)
        executor.on_user_transcript("no")
        assert executor._pending is None
        again = await executor.execute("web_fetch", url)
        assert manager.calls == []
        assert "Say yes or no" in again

        # An expired pending approval never runs, even after a clear yes.
        old_ttl = voice_tools.APPROVAL_TTL_SECONDS
        voice_tools.APPROVAL_TTL_SECONDS = 0.05
        try:
            await executor.execute("web_fetch", url)
            await asyncio.sleep(0.1)
            executor.on_user_transcript("yes")
            await asyncio.sleep(0.01)
        finally:
            voice_tools.APPROVAL_TTL_SECONDS = old_ttl
        assert manager.calls == []

    asyncio.run(run())


def test_mcp_start_error_names_server_and_check_command() -> None:
    from orchestrator.mcp_client import McpError, McpServer

    async def run() -> None:
        server = McpServer(
            "broken",
            "C:\\definitely-missing-hippo-folder\\missing-mcp.exe",
            [],
        )
        try:
            await server.start()
            raise AssertionError("start should fail")
        except McpError:
            pass
        reply = await server.call_tool("anything", {})
        assert not reply["ok"], reply
        error = str(reply.get("error") or "")
        assert "broken" in error, error
        assert "start-mcp-servers.ps1" in error, error
        assert "not running" in error, error

    asyncio.run(run())


def test_per_tool_timeout_override() -> None:
    """A tool whose handler outlasts its per-tool override is cut off at the
    override, not the 15 s default; without an override the same handler runs."""
    import time as _time

    from orchestrator.tool_registry import Tool, ToolRegistry

    def slow_handler(_args):
        _time.sleep(0.5)
        return "done"

    schema = {"type": "object", "properties": {}}

    # With a 0.3 s override the 0.5 s handler is cut off well before the
    # registry's 15 s default would fire.
    registry = ToolRegistry()
    registry.register(
        Tool(
            name="slow",
            description="slow",
            parameters=schema,
            handler=slow_handler,
            timeout_seconds=lambda: 0.3,
        )
    )
    result = asyncio.run(registry.dispatch("slow", {}))
    assert not result["ok"], result
    assert "too long" in str(result.get("error")), result

    # Without an override the same handler finishes (0.5 s < 15 s default).
    plain = ToolRegistry()
    plain.register(
        Tool(name="slow", description="slow", parameters=schema, handler=slow_handler)
    )
    result2 = asyncio.run(plain.dispatch("slow", {}))
    assert result2["ok"], result2
    assert result2["result"] == "done", result2


def test_tool_timeout_reads_settings() -> None:
    """The voice path reads the per-tool timeout the Tools panel set (a global
    override), and the registered tool resolves it at dispatch time."""
    from orchestrator import tool_settings, voice_tools

    # No override yet -> None -> the flat 15 s default applies.
    assert voice_tools._tool_timeout("email_draft") is None

    tool_settings.set_global("email_draft", {"timeout_seconds": 42.0})
    try:
        assert voice_tools._tool_timeout("email_draft") == 42.0
        # The registered MCP tool carries a resolver that reads the override.
        registry = voice_tools.build_tool_registry(FakeManager())
        tool = registry.get("email_draft")
        assert tool is not None
        assert callable(tool.timeout_seconds)
        assert tool.timeout_seconds() == 42.0
        # An unknown tool has no override.
        assert voice_tools._tool_timeout("no_such_tool") is None
    finally:
        tool_settings.reset_global("email_draft")


def test_failed_handshake_cleans_up_server() -> None:
    """A server whose process starts but never answers the handshake is closed:
    no running process and no orphaned reader tasks (the 'Task was destroyed'
    class of shutdown logs)."""
    from orchestrator.mcp_client import McpError, McpServer

    async def run() -> None:
        server = McpServer(
            "silent",
            sys.executable,
            ["-c", "import time; time.sleep(60)"],
            start_timeout=0.5,
        )
        try:
            await server.start()
            raise AssertionError("start should fail")
        except McpError:
            pass
        assert not server.running
        assert server._process is None
        assert server._reader_task is None
        assert server._stderr_task is None
        assert server._start_error

    asyncio.run(run())


def test_close_during_start_kills_the_child() -> None:
    """Shutdown landing while the process is being created must not orphan the
    child: start() notices _closed and tears the process down."""
    from orchestrator.mcp_client import McpError, McpServer

    async def run() -> None:
        server = McpServer(
            "slow",
            sys.executable,
            ["-c", "import time; time.sleep(60)"],
            start_timeout=5.0,
        )
        real_create = asyncio.create_subprocess_exec
        captured: dict = {}

        async def fake_create(*args, **kwargs):
            proc = await real_create(*args, **kwargs)
            captured["proc"] = proc
            # Shutdown lands here, before start() has assigned self._process.
            await server.close()
            return proc

        asyncio.create_subprocess_exec = fake_create
        try:
            try:
                await server.start()
                raise AssertionError("start should fail")
            except McpError:
                pass
        finally:
            asyncio.create_subprocess_exec = real_create

        proc = captured.get("proc")
        assert proc is not None
        # The child was terminated by the cleanup, not orphaned.
        assert proc.returncode is not None, "child process was orphaned"
        assert not server.running
        assert server._process is None

    asyncio.run(run())


if __name__ == "__main__":
    test_catalogue()
    test_registry_marks_web_fetch_for_approval()
    test_consent_matching()
    test_send_consent_matching()
    test_filesystem_tool_routes_through_mcp()
    test_web_and_app_tools_route_without_approval()
    test_web_fetch_waits_for_spoken_yes()
    test_web_fetch_different_url_needs_its_own_approval()
    test_other_tool_calls_do_not_cancel_a_pending_approval()
    test_web_fetch_retry_stays_blocked_until_consent()
    test_send_email_asks_with_the_draft_summary()
    test_spoken_send_it_approves_the_pending_send()
    test_send_it_from_the_draft_turn_skips_the_second_question()
    test_send_without_id_targets_the_latest_draft()
    test_stale_draft_id_needs_the_full_question()
    test_unrelated_speech_does_not_send_email()
    test_send_consent_is_used_once()
    test_browser_send_makes_hippo_speak_it()
    test_preview_notice_waits_for_a_tool_reply_without_a_link()
    test_finished_job_is_said_once_while_hippo_is_quiet()
    test_finished_job_waits_for_the_answer_to_end()
    test_two_jobs_are_not_spoken_at_the_same_time()
    test_job_search_runner_reports_a_found_summary()
    test_job_search_runner_reports_an_offline_failure()
    test_unknown_recipient_needs_send_anyway()
    test_unknown_recipient_asks_even_after_send_it_in_the_draft_turn()
    test_apply_consent_matching()
    test_apply_draft_then_spoken_yes_confirms_once()
    test_apply_confirm_for_another_job_asks_with_its_draft()
    test_sub_agent_tool_sets_match_the_catalogue()
    test_pinned_facts_go_into_the_session_instructions()
    test_validate_arguments_names_fields_and_example()
    test_unclear_approval_reasks_once_and_keeps_pending()
    test_voice_approval_denial_and_expiry_do_not_run()
    test_mcp_start_error_names_server_and_check_command()
    test_per_tool_timeout_override()
    test_tool_timeout_reads_settings()
    test_failed_handshake_cleans_up_server()
    test_close_during_start_kills_the_child()
    print("voice tool checks passed")
