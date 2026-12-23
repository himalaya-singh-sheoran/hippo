"""Checks for Phase 3: desktop permission cards and tool trace."""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.environ.setdefault("HIPO_NO_OCR_WARM", "1")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from orchestrator import tool_settings, voice_tools  # noqa: E402
from orchestrator.tool_registry import Tool, ToolRegistry  # noqa: E402


def _make_executor() -> tuple[voice_tools.HippoToolExecutor, ToolRegistry, list[str]]:
    calls: list[str] = []

    async def handler(arguments):
        calls.append(str(arguments.get("url") or ""))
        return "Fetched page"

    registry = ToolRegistry()
    registry.register(
        Tool(
            name="web_fetch",
            description="Fetch a page",
            parameters={"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]},
            handler=handler,
            requires_approval=True,
            approval_prompt="Fetch {url}? Say yes or no.",
        )
    )
    executor = voice_tools.HippoToolExecutor(
        registry=registry,
        manager=SimpleNamespace(call=None, servers=lambda: []),
        config={},
        auto_start=False,
    )
    return executor, registry, calls


def _vendor_emitter(events: list[dict]):
    """Mimic the vendor's ``emit(kind, **payload)`` event-sink contract.

    The realtime client installs this form as the executor's sink
    (``_ToolCallCoordinator.start`` → ``set_event_sink(self._emit)``). Using it
    here exercises the real wiring instead of a dict-style ``list.append`` sink
    that would hide the double-wrap bug (issue #33).
    """

    def emit(kind, **payload):
        event: dict = {"type": kind}
        event.update(payload)
        events.append(event)

    return emit


async def _await_request(events: list[dict], sink) -> str:
    import time

    deadline = time.time() + 3
    while time.time() < deadline:
        for event in events:
            if event.get("type") == "approval_requested":
                return str(event["approval_id"])
        await asyncio.sleep(0.01)
    raise AssertionError("no approval request")


async def _session_allow(executor, events: list[dict]) -> None:
    task = asyncio.create_task(executor.execute("web_fetch", {"url": "https://once.example"}))
    approval_id = await _await_request(events, executor)
    executor.resolve_gui_approval(approval_id, "allow_session")
    first = await task
    assert first == "Fetched page"
    second = await executor.execute("web_fetch", {"url": "https://twice.example"})
    assert second == "Fetched page"
    assert len([e for e in events if e["type"] == "approval_requested"]) == 1


def test_executor_gui_approval() -> None:
    executor, _, calls = _make_executor()
    events: list[dict] = []
    executor.set_event_sink(_vendor_emitter(events))
    executor.set_turn_origin("typed")

    async def run(decision: str | None) -> str:
        task = asyncio.create_task(executor.execute("web_fetch", {"url": "https://example.com"}))
        approval_id = await _await_request(events, executor)
        if decision:
            assert executor.resolve_gui_approval(approval_id, decision)
        return await task

    # Allow once runs the tool.
    out = asyncio.run(run("allow_once"))
    assert out == "Fetched page", out
    assert calls == ["https://example.com"]
    assert [e["type"] for e in events] == ["approval_requested", "approval_resolved"]
    assert events[-1]["decision"] == "allow_once"
    assert events[0]["tool_name"] == "web_fetch"
    assert events[0]["mandatory"] is True
    assert "Say yes" not in events[0]["prompt"], events[0]["prompt"]

    # Deny returns the denial and never calls the tool.
    events.clear()
    out = asyncio.run(run("deny"))
    assert out == "The user denied approval.", out
    assert calls == ["https://example.com"]

    # Mandatory "always" is downgraded to one call only.
    events.clear()
    out = asyncio.run(run("allow_session"))
    assert out == "Fetched page"
    assert events[-1]["decision"] == "allow_once", events[-1]

    # Expired approval is safe.
    events.clear()
    original_ttl = voice_tools.APPROVAL_TTL_SECONDS
    voice_tools.APPROVAL_TTL_SECONDS = 0.05
    try:
        out = asyncio.run(run(None))
    finally:
        voice_tools.APPROVAL_TTL_SECONDS = original_ttl
    assert out == "The approval request expired before the user answered.", out

    # A voice turn keeps the spoken path: no card events.
    events.clear()
    executor.set_turn_origin("voice")
    out = asyncio.run(executor.execute("web_fetch", {"url": "https://voice.example"}))
    assert "Say yes or no" in out or "example.com" in out, out
    assert not any(e["type"].startswith("approval_") for e in events)
    executor.set_turn_origin("typed")

    # Non-mandatory tools can be allowed for the whole session.
    events.clear()
    saved = tool_settings.MANDATORY_APPROVAL_TOOLS.copy()
    tool_settings.MANDATORY_APPROVAL_TOOLS.discard("web_fetch")
    try:
        asyncio.run(_session_allow(executor, events))
    finally:
        tool_settings.MANDATORY_APPROVAL_TOOLS.clear()
        tool_settings.MANDATORY_APPROVAL_TOOLS.update(saved)

    # Secret-looking arguments are masked on the card.
    safe = executor._safe_arguments({"url": "https://x", "api_key": "sk-123", "note": "n" * 400})
    assert safe["api_key"] == "••••"
    assert len(safe["note"]) <= 301


def test_event_sink_uses_vendor_contract() -> None:
    """_emit_event must call the vendor ``emit(kind, **payload)`` sink so the
    event reaches the window as ``{"type": ...}``, not ``{"type": {...}}``
    (issue #33). A dict-style sink keeps working for tests/backends."""
    executor, _, _ = _make_executor()

    # Vendor form: emit(kind, **payload) rebuilds {"type": kind, **payload}.
    events: list[dict] = []
    executor.set_event_sink(_vendor_emitter(events))
    executor._emit_event(
        {"type": "approval_requested", "approval_id": "x", "tool_name": "web_fetch"}
    )
    assert events == [
        {"type": "approval_requested", "approval_id": "x", "tool_name": "web_fetch"}
    ], events

    # Dict-style sink (back-compat for a test's list.append or a backend).
    plain: list[dict] = []
    executor.set_event_sink(plain.append)
    executor._emit_event({"type": "approval_resolved", "decision": "allow_once"})
    assert plain == [{"type": "approval_resolved", "decision": "allow_once"}], plain


def test_duplicate_assistant_message_persists_once() -> None:
    """Issue #32: a tool_call finalize followed by the identical assistant_text
    at response end persists (and renders) the line once, not twice. A genuine
    repeat after a tool result still saves."""
    from PySide6.QtWidgets import QApplication

    from orchestrator.session_store import SessionStore
    from hippo_gui.backend import LocalBackend
    from hippo_gui.window import MainWindow

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="hippo-dup-"))
    try:
        backend = LocalBackend()
        backend.store.close()
        store = SessionStore(tmp / "dup.db")
        backend.store = store
        backend.set_gui_setting("voice_on", False)

        class FakeEngine:
            def send_text(self, text):
                pass

            def resolve_approval(self, approval_id, decision):
                pass

        win = MainWindow(engine=None, backend=backend)
        win.engine = FakeEngine()
        win.show()
        app.processEvents()
        sid = win.active_session_id

        line = "Sure, let me fetch that page for you."
        # The model streamed the pre-tool line, then called a tool.
        win._assistant_text = line
        win._response_session_id = sid
        win._on_event(
            {
                "type": "tool_call",
                "call_id": "c1",
                "name": "web_fetch",
                "arguments": '{"url": "https://example.com"}',
            }
        )
        app.processEvents()
        # At response end the server re-sends the identical transcript.
        win._on_event({"type": "assistant_text", "text": line})
        app.processEvents()

        assistants = [m for m in backend.messages(sid) if m["role"] == "assistant"]
        assert len(assistants) == 1, assistants
        assert assistants[0]["text"] == line, assistants[0]

        # A tool result disarms the guard: a genuine repeat still saves.
        win._on_event(
            {
                "type": "tool_result",
                "call_id": "c1",
                "name": "web_fetch",
                "ok": True,
                "duration_ms": 10,
                "status": "Fetched page",
            }
        )
        app.processEvents()
        win._on_event({"type": "assistant_text", "text": line})
        app.processEvents()
        assistants = [m for m in backend.messages(sid) if m["role"] == "assistant"]
        assert len(assistants) == 2, assistants

        win.close()
        store.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_typed_approval_card_end_to_end() -> None:
    """Issue #33 end to end: the executor's approval event reaches the window
    through the vendor ``emit(kind, **payload)`` sink, a visible card appears,
    and clicking Allow with the mouse resolves the pending tool call.

    Before the fix ``_emit_event`` called ``sink(dict(event))`` on the vendor
    emitter, producing ``{"type": {"type": ...}}``; the window never matched
    ``approval_requested`` so a typed turn showed no card. This drives the real
    executor → vendor sink → window → mouse path.
    """
    from PySide6.QtWidgets import QApplication

    from orchestrator.session_store import SessionStore
    from hippo_gui.backend import LocalBackend
    from hippo_gui.window import MainWindow

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="hippo-e2e-"))
    try:
        backend = LocalBackend()
        backend.store.close()
        store = SessionStore(tmp / "e2e.db")
        backend.store = store
        backend.set_gui_setting("voice_on", False)

        executor, _, calls = _make_executor()
        executor.set_turn_origin("typed")

        win = MainWindow(engine=None, backend=backend)

        class FakeEngine:
            def resolve_approval(self, approval_id, decision):
                executor.resolve_gui_approval(approval_id, decision)

            def send_text(self, text):
                pass

        win.engine = FakeEngine()
        win.show()
        app.processEvents()
        sid = win.active_session_id
        win._response_session_id = sid

        # The vendor installs emit(kind, **payload) as the sink; forward each
        # event to the window the way the engine's Qt signal does.
        emitted = {"approval_requested": False}

        def vendor_sink(kind, **payload):
            event = {"type": kind}
            event.update(payload)
            if kind == "approval_requested":
                emitted["approval_requested"] = True
            win._on_event(event)

        executor.set_event_sink(vendor_sink)

        async def run():
            task = asyncio.create_task(
                executor.execute("web_fetch", {"url": "https://example.com"})
            )
            # Let the task run until the approval event has been emitted.
            for _ in range(300):
                if emitted["approval_requested"]:
                    break
                await asyncio.sleep(0.01)
            assert emitted["approval_requested"], "no approval_requested reached the window"
            entries = list(win._approvals.values())
            assert len(entries) == 1, entries
            card = entries[0]["widget"]
            assert win.chat_layout.indexOf(card) >= 0, "the card is not visible in the chat"
            card.allow_btn.click()  # mouse click → decided → engine.resolve_approval
            return await task

        result = asyncio.run(run())
        app.processEvents()

        assert result == "Fetched page", result
        assert calls == ["https://example.com"], calls
        entry = next(iter(win._approvals.values()))
        assert entry["resolved"] and entry["decision"] == "allow_once", entry
        assert entry["widget"].note.text() == "Allowed once"

        win.close()
        store.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_delete_session_transaction_rolls_back() -> None:
    """Issue #6 / P3 task 2: a crash between the FTS delete and the session
    delete rolls the whole transaction back — no orphaned FTS rows, and the
    session plus its events survive."""
    from orchestrator.session_store import SessionStore

    tmp = Path(tempfile.mkdtemp(prefix="hippo-tx-"))
    try:
        store = SessionStore(tmp / "tx.db")
        sid = str(store.create_session(title="tx")["id"])
        store.append_event(sid, "message.user", {"text": "hello world"})
        store.append_event(sid, "message.assistant", {"text": "hi there"})
        real_conn = store._conn()
        fts_before = real_conn.execute(
            "SELECT COUNT(*) FROM chat_events_fts WHERE session_id = ?", (sid,)
        ).fetchone()[0]
        assert fts_before == 2, fts_before

        class FailingConn:
            """Proxy that crashes on the session delete (after the FTS delete)."""

            def execute(self, sql, *args, **kwargs):
                if "DELETE FROM chat_sessions" in sql:
                    raise RuntimeError("simulated crash between FTS and session delete")
                return real_conn.execute(sql, *args, **kwargs)

            def __getattr__(self, name):
                return getattr(real_conn, name)

        store._conn = lambda: FailingConn()
        raised = False
        try:
            store.delete_session(sid)
        except RuntimeError:
            raised = True
        finally:
            del store._conn  # restore the real connection

        assert raised, "delete_session must propagate the crash"
        # Rollback: session, events, and FTS rows are all intact.
        assert store.get_session(sid) is not None, "the session must survive"
        assert len(store.get_events(sid)) == 2, "the events must survive"
        fts_after = real_conn.execute(
            "SELECT COUNT(*) FROM chat_events_fts WHERE session_id = ?", (sid,)
        ).fetchone()[0]
        assert fts_after == fts_before, "no orphaned or lost FTS rows"
        store.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_export_chat_markdown_and_text() -> None:
    """P3 task 3: a local chat export in Markdown and plain text, no network."""
    from orchestrator.session_store import SessionStore
    from hippo_gui.backend import LocalBackend

    tmp = Path(tempfile.mkdtemp(prefix="hippo-export-"))
    try:
        backend = LocalBackend()
        backend.store.close()
        store = SessionStore(tmp / "export.db")
        backend.store = store
        sid = str(backend.ensure_session()["id"])
        backend.append_message(sid, "user", "What is 2 + 2?")
        backend.append_message(sid, "assistant", "It is **4**.")

        md = backend.export_chat(sid, "markdown")
        assert md.startswith("# "), md
        assert "**You:** What is 2 + 2?" in md, md
        assert "**Hippo:** It is **4**." in md, md

        txt = backend.export_chat(sid, "text")
        assert "You: What is 2 + 2?" in txt, txt
        assert "Hippo: It is **4**." in txt, txt
        assert "**You:**" not in txt, "text mode must not use Markdown bold"

        # An empty chat still exports a readable placeholder.
        empty = str(store.create_session(title="Empty")["id"])
        assert "(no messages)" in backend.export_chat(empty, "text")

        # A missing chat raises a clean backend error.
        try:
            backend.export_chat("no-such-session")
            assert False, "export_chat must reject an unknown session"
        except Exception as exc:  # noqa: BLE001
            assert type(exc).__name__ == "BackendError", exc
        store.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_delete_session_confirm_dialog() -> None:
    """P3 task 1: deleting a chat asks first. Cancel keeps it; Confirm deletes
    it and the toast says so."""
    from PySide6.QtWidgets import QApplication

    from orchestrator.session_store import SessionStore
    from hippo_gui import window as window_module
    from hippo_gui.backend import LocalBackend
    from hippo_gui.window import MainWindow

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="hippo-del-"))
    try:
        backend = LocalBackend()
        backend.store.close()
        store = SessionStore(tmp / "del.db")
        backend.store = store
        backend.set_gui_setting("voice_on", False)

        class FakeEngine:
            def new_chat(self):
                pass

            def send_text(self, text):
                pass

            def resolve_approval(self, approval_id, decision):
                pass

        win = MainWindow(engine=None, backend=backend)
        win.engine = FakeEngine()
        win.show()
        app.processEvents()
        sid = win.active_session_id
        # A second chat so deleting the active one is not "the last session".
        store.create_session(title="Other")

        toasts: list[str] = []
        win.show_toast = lambda text, *args, **kwargs: toasts.append(str(text))

        dialogs: list[str] = []
        answer_box = {"value": False}

        class FakeThemedDialog:
            """Stands in for ThemedDialog inside window.py (module-level name)."""

            @staticmethod
            def confirm(parent, title, message, *, confirm_label="Confirm",
                        cancel_label="Cancel", danger=True):
                dialogs.append(str(title))
                return answer_box["value"]

        original_dialog = window_module.ThemedDialog
        window_module.ThemedDialog = FakeThemedDialog
        try:
            # Cancel: the chat survives and no delete toast appears.
            win._close_session(sid)
            assert backend.get_session(sid) is not None, "Cancel must keep the chat"
            assert dialogs and "Delete chat" in dialogs[0], dialogs
            assert not any("deleted" in t.lower() for t in toasts), toasts

            # Confirm: the chat is deleted and the toast says so.
            answer_box["value"] = True
            win._close_session(sid)
            assert backend.get_session(sid) is None, "Confirm must delete the chat"
            assert any("Chat deleted" in t for t in toasts), toasts
        finally:
            window_module.ThemedDialog = original_dialog

        win.close()
        store.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_engine_controls() -> None:
    from hippo_gui.engine import Engine

    engine = Engine(Path("."))
    items: list[tuple] = []

    class FakeQueue:
        def put(self, item):
            items.append(item)

    engine._controls = FakeQueue()
    engine.send_text("hello")
    assert items[0] == ("set_turn_origin", "typed"), items[0]
    assert items[1][1]["item"]["content"][0]["text"] == "hello"
    assert items[2] == ("send", {"type": "response.create"})
    engine.resolve_approval("aid", "allow_once")
    assert items[-1] == ("resolve_approval", {"approval_id": "aid", "decision": "allow_once"})


def test_backend_audit() -> None:
    from orchestrator.session_store import SessionStore
    from hippo_gui.backend import LocalBackend

    tmp = Path(tempfile.mkdtemp(prefix="hippo-phase3-"))
    store = SessionStore(tmp / "audit.db")
    backend = LocalBackend()
    backend.store.close()
    backend.store = store
    sid = str(backend.ensure_session()["id"])
    backend.record_approval_decision(sid, "web_fetch", "allow_once", approval_id="a1", mandatory=True)
    events = [e for e in store.get_events(sid) if e.get("type") == "approval.decided"]
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["tool_name"] == "web_fetch" and payload["decision"] == "allow_once"
    assert "arguments" not in payload
    store.close()


def test_gui_cards_and_trace() -> None:
    from PySide6.QtWidgets import QApplication
    from orchestrator.session_store import SessionStore
    from hippo_gui.backend import LocalBackend
    from hippo_gui.widgets import ApprovalCard
    from hippo_gui.window import MainWindow

    tmp = Path(tempfile.mkdtemp(prefix="hippo-phase3-gui-"))
    app = QApplication.instance() or QApplication([])
    store = SessionStore(tmp / "gui.db")
    backend = LocalBackend()
    backend.store.close()
    backend.store = store
    backend.set_gui_setting("voice_on", False)

    class FakeEngine:
        def __init__(self):
            self.decisions: list[tuple[str, str]] = []
            self.sent_texts: list[str] = []

        def resolve_approval(self, approval_id, decision):
            self.decisions.append((approval_id, decision))

        def send_text(self, text):
            self.sent_texts.append(text)

    engine = FakeEngine()
    win = MainWindow(engine=None, backend=backend)
    win.engine = engine
    win.show()
    app.processEvents()
    sid = win.active_session_id

    # A mandatory approval card shows in the chat and audits a decision.
    win._on_event(
        {
            "type": "approval_requested",
            "approval_id": "a1",
            "tool_name": "web_fetch",
            "prompt": "Fetch https://example.com?",
            "arguments": {"url": "https://example.com"},
            "mandatory": True,
            "ttl_seconds": 120,
        }
    )
    app.processEvents()
    card = win._approvals["a1"]["widget"]
    assert win._approvals["a1"]["session_id"] == sid
    assert win.chat_layout.indexOf(card) >= 0
    assert card.always_btn.isHidden(), "mandatory tools must not offer 'Always allow'"
    assert card.allow_btn.isEnabled()
    card.allow_btn.click()
    app.processEvents()
    assert engine.decisions == [("a1", "allow_once")]
    assert card.resolved and card.note.text() == "Allowed once"
    audit = [
        e for e in store.get_events(sid)
        if e.get("type") == "approval.decided"
    ]
    assert len(audit) == 1 and audit[0]["payload"]["decision"] == "allow_once"

    # A non-mandatory card offers 'Always allow'.
    win._on_event(
        {
            "type": "approval_requested",
            "approval_id": "a2",
            "tool_name": "safe_tool",
            "prompt": "Run safe tool?",
            "arguments": {},
            "mandatory": False,
            "ttl_seconds": 120,
        }
    )
    app.processEvents()
    card2 = win._approvals["a2"]["widget"]
    assert not card2.always_btn.isHidden()

    # The card settles when the engine reports it resolved.
    win._on_event(
        {"type": "approval_resolved", "approval_id": "a2", "decision": "deny"}
    )
    app.processEvents()
    assert card2.resolved and card2.note.text() == "Denied"
    assert engine.decisions == [("a1", "allow_once")]

    # Countdown expiry emits an expired decision.
    expiring = ApprovalCard("x1", "tool", "Run?", "", ttl_seconds=1, theme="dark")
    decisions: list[str] = []
    expiring.decided.connect(decisions.append)
    expiring._tick()
    assert decisions == ["expired"] and expiring.note.text() == "Expired — denied"

    # Tool trace events fill the trace tab.
    win._on_event(
        {
            "type": "tool_call",
            "call_id": "c1",
            "name": "web_fetch",
            "arguments": '{"url": "https://example.com"}',
        }
    )
    win._on_event(
        {
            "type": "tool_result",
            "call_id": "c1",
            "name": "web_fetch",
            "ok": True,
            "duration_ms": 250,
            "status": "Fetched page",
        }
    )
    win._set_context_open(True, "trace")
    app.processEvents()
    assert win.context_panel.isVisible() and win._panel_tab == "trace"
    from PySide6.QtWidgets import QFrame

    rows = win.findChildren(QFrame, "traceRow")
    assert len(rows) == 1
    assert win._trace[sid][0]["status"] == "ok"
    win._on_event(
        {
            "type": "tool_result",
            "call_id": "c2",
            "name": "web_fetch",
            "ok": False,
            "duration_ms": 10,
            "status": "The user denied approval.",
        }
    )
    app.processEvents()
    statuses = [item["status"] for item in win._trace[sid]]
    assert statuses == ["ok", "denied"], statuses

    # A typed message while a card waits is refused with guidance: the tool
    # call is pending on the server and a response.create would be rejected
    # (measured 2026-12-20: function_call_output_pending after the user typed
    # "yes" instead of answering the card).
    win._on_event(
        {
            "type": "approval_requested",
            "approval_id": "a3",
            "tool_name": "doc_build",
            "prompt": "Create that docx file?",
            "arguments": {},
            "mandatory": True,
            "ttl_seconds": 120,
        }
    )
    app.processEvents()
    win._ready = True
    win.msg_input.setPlainText("yes")
    win._send_current()
    app.processEvents()
    assert engine.sent_texts == []
    assert win.msg_input.toPlainText().strip() == "yes"
    # Answering the card unblocks the composer.
    win._approvals["a3"]["resolved"] = True
    win._approvals["a3"]["widget"].settle("allow_once")
    win.msg_input.setPlainText("yes")
    win._send_current()
    app.processEvents()
    assert engine.sent_texts, "the composer must send once the card is answered"
    win.close()
    store.close()


def test_pending_approval_retry_guard() -> None:
    """A spoken-approval retry storm must not dispatch or lose the question.

    Measured 2026-12-20: the model re-called an approval-gated tool with fresh
    arguments while the user had not answered; every retry dispatched, stacked
    context and blew the 8,192-token limit. The guard holds the original
    pending call and tells the model to wait.
    """
    executor, _registry, calls = _make_executor()
    executor.set_turn_origin("voice")

    async def run() -> None:
        first = await executor.execute("web_fetch", {"url": "https://once.example"})
        assert first == "Fetch https://once.example? Say yes or no."
        # A different call for the same tool while pending: held, not dispatched.
        second = await executor.execute("web_fetch", {"url": "https://other.example"})
        assert "wait for their answer" in second.lower(), second
        assert calls == []
        # The exact same call again: the original question comes back.
        repeat = await executor.execute("web_fetch", {"url": "https://once.example"})
        assert repeat == first
        assert calls == []
        # The user answers yes; the original call now runs.
        executor.on_user_transcript("yes")
        third = await executor.execute("web_fetch", {"url": "https://once.example"})
        assert third == "Fetched page", third
        assert calls == ["https://once.example"], calls

    asyncio.run(run())


def test_voice_yes_preapproves_skill_tools() -> None:
    """A spoken yes right after the model asked approves the call that follows.

    Measured 2026-12-20: the model asked the approval question out loud before
    calling skill_save (describe says "[asks approval]"); the user said
    "Yes."; the call then arrived with no pending approval and the gate asked
    again in a loop. The preapprove path — the email draft's "send it" pattern
    — consumes that yes for the skill tools and doc_build.
    """
    from orchestrator import voice_tools as vt

    class FakeManager:
        async def call(self, name, arguments, timeout=None):
            return {"ok": True, "result": f"fake {name} result"}

    registry = vt.build_tool_registry(FakeManager())  # type: ignore[arg-type]
    for name in ("skill_save", "skill_delete", "skill_import", "doc_build"):
        assert registry.get(name).preapprove_with_consent, name
    assert not registry.get("web_fetch").preapprove_with_consent

    executor = vt.HippoToolExecutor(
        registry=registry,
        manager=FakeManager(),  # type: ignore[arg-type]
        config={},
        auto_start=False,
    )
    executor.set_turn_origin("voice")

    async def run() -> None:
        # No consent yet: the gate asks.
        asked = await executor.execute("skill_save", {"name": "t", "body": "b"})
        assert "Say yes or no" in asked, asked
        # The user answers with a clear yes; the next call is the confirmation.
        executor.on_user_transcript("Yes.")
        saved = await executor.execute("skill_save", {"name": "t", "body": "b"})
        assert saved == "fake skill_save result", saved
        # One yes approves one call: a second call asks again.
        again = await executor.execute("skill_save", {"name": "t", "body": "b"})
        assert "Say yes or no" in again, again
        # An unrelated utterance never pre-approves.
        executor.on_user_transcript("what is the weather")
        refused = await executor.execute("skill_save", {"name": "t", "body": "b"})
        assert "Say yes or no" in refused, refused

    asyncio.run(run())


def test_consent_matcher_accepts_natural_yes() -> None:
    """The exact utterances that used to break the all-word match.

    Measured 2026-12-20: "Uh yes, please save it." was rejected because
    "save" was not a consent word, and the approval was lost.
    """
    from orchestrator import voice_tools as vt

    assert vt.is_consent("Uh yes, please save it.")
    assert vt.is_consent("yes, go ahead and create it")
    assert vt.is_consent("Please create the document.")  # measured 2026-12-20
    assert vt.is_consent("save it now")
    assert not vt.is_consent("say yes or no")  # the question's own echo
    assert not vt.is_consent("create that docx file at C:")  # echo with nouns
    assert not vt.is_consent("no")
    assert not vt.is_consent("yes, but wait")
    assert not vt.is_consent("Have you created it?")  # a question is not a yes


def test_spoken_yes_runs_the_pending_call() -> None:
    """A spoken yes runs the approved call itself — no model repeat needed.

    Measured 2026-12-20: the model asked, the user said yes, and the model
    answered with text instead of re-calling doc_build; nothing ran and the
    model claimed success. The executor now runs the consented call and
    announces it; a model repeat is answered from the recently-done guard.
    """
    from orchestrator import voice_tools as vt

    calls: list[tuple[str, dict]] = []

    class FakeManager:
        async def call(self, name, arguments, timeout=None):
            calls.append((name, dict(arguments)))
            return {"ok": True, "result": "Created the file."}

    registry = vt.build_tool_registry(FakeManager())  # type: ignore[arg-type]
    executor = vt.HippoToolExecutor(
        registry=registry,
        manager=FakeManager(),  # type: ignore[arg-type]
        config={},
        auto_start=False,
    )
    executor.set_turn_origin("voice")
    args = {"format": "docx", "path": "r.docx", "spec": {"blocks": ["x"]}}

    asked = asyncio.run(executor.execute("doc_build", args))
    assert "Say yes or no" in asked, asked
    assert calls == []

    # Outside a running loop: the yes is recorded, no task is scheduled.
    executor.on_user_transcript("Uh yes, please save it.")
    pending = executor._pending
    assert pending is not None and pending.approved
    assert pending.arguments == args

    asyncio.run(executor._auto_run(pending))
    assert calls == [("doc_build", args)], calls
    assert executor._pending is None
    assert executor._notices and executor._notices[0].startswith("Done"), executor._notices

    # A model repeat is answered, not run twice and not asked again.
    repeat = asyncio.run(executor.execute("doc_build", args))
    assert "already done" in repeat, repeat
    assert len(calls) == 1, calls


def test_notice_waits_while_a_tool_call_is_in_flight() -> None:
    """A held notice must not fire while a tool call blocks the server.

    Measured 2026-12-20: the status poller flushed a notice with
    response.create while a GUI approval card was blocking the doc_build
    call; the server rejected it with function_call_output_pending.
    """
    from orchestrator import voice_tools as vt

    class FakeConnection:
        def __init__(self) -> None:
            self.sent: list[dict] = []

        async def send(self, event: dict) -> None:
            self.sent.append(event)

    connection = FakeConnection()
    executor = vt.HippoToolExecutor(
        registry=vt.ToolRegistry(),
        manager=SimpleNamespace(call=None, servers=lambda: []),
        config={},
        auto_start=False,
    )
    executor.on_connection(connection)
    executor._last_activity -= 10.0  # a fresh executor would not be "quiet"

    # A tool call is running (or blocked on a card): the notice must wait.
    executor._inflight_tools = 1
    asyncio.run(executor._announce("A job finished."))
    assert executor._notices == ["A job finished."]
    asyncio.run(executor._flush_notices())
    assert executor._notices == ["A job finished."]
    assert connection.sent == []

    # The call finished: the poller speaks the held notice.
    executor._inflight_tools = 0
    asyncio.run(executor._flush_notices())
    assert executor._notices == []
    kinds = [str(event.get("type")) for event in connection.sent]
    assert "conversation.item.create" in kinds and "response.create" in kinds


def test_doc_build_approval_shows_resolved_path() -> None:
    """The doc_build question names the workspace-resolved landing path.

    The model passes a bare filename (it cannot see the chat header); the
    approval must show where the file will really land, not the raw string.
    """
    from orchestrator import voice_tools as vt

    class FakeManager:
        async def call(self, name, arguments, timeout=None):
            return {"ok": True, "result": ""}

    registry = vt.build_tool_registry(FakeManager())  # type: ignore[arg-type]
    tool = registry.get("doc_build")
    assert tool is not None and tool.requires_approval
    assert tool.approval_prompt_fn is not None

    tmp = Path(tempfile.mkdtemp(prefix="hippo-approve-"))
    ws = tmp / "ws"
    ws.mkdir()
    old_ws = os.environ.get("HIPO_ACTIVE_WORKSPACE_FILE")
    os.environ["HIPO_ACTIVE_WORKSPACE_FILE"] = str(tmp / "ws.txt")
    (tmp / "ws.txt").write_text(str(ws), encoding="utf-8")
    try:
        async def ask() -> tuple[str, str]:
            return (
                await registry.approval_question(
                    "doc_build", {"format": "docx", "path": "report.docx"}
                ),
                await registry.approval_question(
                    "doc_build", {"format": "xlsx", "path": str(ws / "book.xlsx")}
                ),
            )

        relative, absolute = asyncio.run(ask())
        assert str(ws / "report.docx") in relative, relative
        assert str(ws / "book.xlsx") in absolute, absolute
        assert "docx" in relative and "xlsx" in absolute
    finally:
        if old_ws is None:
            os.environ.pop("HIPO_ACTIVE_WORKSPACE_FILE", None)
        else:
            os.environ["HIPO_ACTIVE_WORKSPACE_FILE"] = old_ws
        shutil.rmtree(tmp, ignore_errors=True)


def test_backend_system_prompt_and_settings_page() -> None:
    from PySide6.QtWidgets import QApplication

    from hippo_gui.backend import LocalBackend
    from hippo_gui.settings import SettingsPage
    from orchestrator.session_store import SessionStore

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="hippo-sys-"))
    try:
        (tmp / "configs").mkdir()
        shutil.copy(ROOT / "configs" / "hippo.yaml", tmp / "configs" / "hippo.yaml")
        backend = LocalBackend(project_root=tmp)
        backend.store.close()
        backend.store = SessionStore(tmp / "sys.db")
        before = backend.system_prompt_info()
        assert before["workbench"]["text"] == before["workbench"]["default"]
        assert not before["workbench"]["custom"]
        assert before["voice"]["text"]

        page = SettingsPage(backend=backend)
        page.show_section("system")
        app.processEvents()
        page.system_workbench_text.setPlainText("Custom workbench prompt")
        page._on_system_workbench_save()
        app.processEvents()
        assert backend.system_prompt_info()["workbench"]["custom"]
        page._on_system_workbench_reset()
        app.processEvents()
        assert not backend.system_prompt_info()["workbench"]["custom"]

        # Saving the voice prompt writes the temp config and asks for a restart.
        applied: list[dict] = []
        page.pipeline_applied.connect(applied.append)
        page.system_voice_text.setPlainText("You are a temp test voice prompt.")
        page._on_system_voice_save()
        app.processEvents()
        assert "temp test voice prompt" in backend.system_prompt_info()["voice"]["text"]
        assert applied, "saving the voice prompt must request a voice restart"
        page.close()
        backend.store.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_settings_integrations_page() -> None:
    import time

    from PySide6.QtWidgets import QApplication, QLabel

    from hippo_gui.settings import SettingsPage

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="hippo-int-"))
    try:
        (tmp / "configs").mkdir()
        shutil.copy(ROOT / "configs" / "hippo.yaml", tmp / "configs" / "hippo.yaml")
        from hippo_gui.backend import LocalBackend
        from orchestrator.session_store import SessionStore

        backend = LocalBackend(project_root=tmp)
        backend.store.close()
        backend.store = SessionStore(tmp / "int.db")
        backend.integrations_snapshot = lambda: [
            {
                "id": "tts",
                "name": "goonj TTS",
                "status": "offline",
                "detail": "Not answering at http://127.0.0.1:8091/health",
                "hint": "Run scripts\\start-tts.ps1.",
                "testable": True,
                "api_key": "must-not-appear",
            }
        ]
        backend.test_integration = lambda cid: {
            "ok": False,
            "status": "offline",
            "detail": "Not answering at http://127.0.0.1:8091/health",
            "hint": "Run scripts\\start-tts.ps1.",
        }
        page = SettingsPage(backend=backend)
        page.show_section("integrations")
        deadline = time.time() + 3
        while not page._integrations and time.time() < deadline:
            app.processEvents()
            time.sleep(0.02)
        app.processEvents()
        assert page._integrations, "integrations page must load its cards"
        texts = [label.text() for label in page.findChildren(QLabel)]
        assert any("goonj TTS" in text for text in texts)
        assert any("offline" in text for text in texts)
        assert any("start-tts.ps1" in text for text in texts)
        assert not any("must-not-appear" in text for text in texts)
        # Legacy workbench CTA is removed from the Integrations page.
        assert not hasattr(page, "shared_tab_link_btn")

        button = page._integration_buttons["tts"]
        page._test_integration("tts", button)
        deadline = time.time() + 3
        while "tts" not in page._integration_results and time.time() < deadline:
            app.processEvents()
            time.sleep(0.02)
        app.processEvents()
        assert page._integration_results["tts"]["ok"] is False
        result_text = page._integration_labels["tts"].text()
        assert "Not answering" in result_text and "start-tts.ps1" in result_text
        page.close()
        backend.store.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_engine_status_banner() -> None:
    from PySide6.QtWidgets import QApplication

    from hippo_gui.backend import LocalBackend
    from hippo_gui.window import MainWindow
    from orchestrator.session_store import SessionStore

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="hippo-banner-"))
    try:
        backend = LocalBackend()
        backend.store.close()
        backend.store = SessionStore(tmp / "banner.db")
        backend.set_gui_setting("voice_on", False)

        class FakeEngine:
            def send_text(self, text):
                pass

        win = MainWindow(engine=None, backend=backend)
        win.engine = FakeEngine()
        win.show()
        app.processEvents()
        assert win.status_banner.isHidden(), "banner starts hidden"

        win._on_event({"type": "error", "message": "Server closed the connection"})
        app.processEvents()
        assert win.status_banner.isVisible()
        text = win.status_banner_label.text()
        assert "Server closed the connection" in text
        assert "stop-all.ps1" in text and "start-all.ps1" in text

        win._on_event({"type": "status", "state": "connected"})
        app.processEvents()
        assert win.status_banner.isHidden()

        win._on_event({"type": "status", "state": "reconnecting"})
        app.processEvents()
        assert win.status_banner.isVisible()
        assert "Reconnecting" in win.status_banner_label.text()
        win.close()
        backend.store.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> None:
    test_executor_gui_approval()
    test_event_sink_uses_vendor_contract()
    test_duplicate_assistant_message_persists_once()
    test_typed_approval_card_end_to_end()
    test_delete_session_transaction_rolls_back()
    test_export_chat_markdown_and_text()
    test_delete_session_confirm_dialog()
    test_pending_approval_retry_guard()
    test_consent_matcher_accepts_natural_yes()
    test_voice_yes_preapproves_skill_tools()
    test_spoken_yes_runs_the_pending_call()
    test_notice_waits_while_a_tool_call_is_in_flight()
    test_doc_build_approval_shows_resolved_path()
    test_engine_controls()
    test_backend_audit()
    test_gui_cards_and_trace()
    test_backend_system_prompt_and_settings_page()
    test_settings_integrations_page()
    test_engine_status_banner()
    print("test_phase3_approvals.py: all checks passed")


if __name__ == "__main__":
    main()
