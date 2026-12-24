"""Checks for Phase 6: memory panel, context inspector, forget/clear, HIPPO.md.

Run with ``./.venv/Scripts/python.exe test_memory_ui.py``.
Everything stays local: throwaway databases and folders under a temp dir.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.environ.setdefault("HIPO_NO_OCR_WARM", "1")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

TEMP_DIR = Path(tempfile.mkdtemp(prefix="hippo-memory-"))
os.environ["HIPO_KNOWLEDGE_DB"] = str(TEMP_DIR / "hippo.db")
os.environ["HIPO_JOBS_DB"] = str(TEMP_DIR / "hippo.db")
os.environ["HIPO_ACTIVE_WORKSPACE_FILE"] = str(TEMP_DIR / "active_workspace.txt")

from orchestrator import preferences, workspace  # noqa: E402
from orchestrator.session_store import SessionStore  # noqa: E402


# ---------------------------------------------------------------------------
# Pinned facts: save / read / delete
# ---------------------------------------------------------------------------

def test_pinned_facts_round_trip() -> None:
    db = TEMP_DIR / "prefs.db"
    facts = preferences.save_fact("Name", "  Asha  ", path=db)
    assert facts == {"name": "Asha"}
    assert preferences.load_pinned(path=db) == {"name": "Asha"}
    facts = preferences.save_fact("city", "Bangalore", path=db)
    assert facts == {"name": "Asha", "city": "Bangalore"}
    # The stored blob is sealed, never the plain JSON.
    import sqlite3

    with sqlite3.connect(db) as conn:
        stored = conn.execute(
            "SELECT value FROM preferences WHERE key = 'pinned_facts'"
        ).fetchone()[0]
    assert "Asha" not in stored
    assert stored.startswith(("dpapi:", "plain:"))
    # Delete one, keep the rest.
    remaining = preferences.delete_fact("name", path=db)
    assert remaining == {"city": "Bangalore"}
    assert preferences.load_pinned(path=db) == {"city": "Bangalore"}
    # Deleting the last fact removes the whole row.
    assert preferences.delete_fact("city", path=db) == {}
    assert preferences.load_pinned(path=db) == {}
    # Unknown keys and empty input are refused.
    for bad in ("", "   "):
        try:
            preferences.delete_fact(bad, path=db)
            raise AssertionError("empty key must fail")
        except ValueError:
            pass
    try:
        preferences.delete_fact("ghost", path=db)
        raise AssertionError("unknown fact must fail")
    except ValueError:
        pass


# ---------------------------------------------------------------------------
# HIPPO.md workspace context
# ---------------------------------------------------------------------------

def test_workspace_context_block() -> None:
    folder = TEMP_DIR / "ws"
    folder.mkdir()
    assert workspace.context_block(folder) == ""
    assert workspace.context_block(None) == ""
    assert workspace.context_block(TEMP_DIR / "missing") == ""

    hippo = folder / "HIPPO.md"
    hippo.write_text("# Notes\n\nAlways answer in short paragraphs.\n", encoding="utf-8")
    block = workspace.context_block(folder)
    assert "HIPPO.md" in block
    assert str(folder) in block
    assert "Always answer in short paragraphs." in block
    assert "approval gates" in block  # labelled so it cannot bypass gates

    status = workspace.context_file_status(folder)
    assert status == {"exists": True, "chars": len(hippo.read_text().strip()), "truncated": False}

    # A folder named HIPPO.md is not a context file.
    other = TEMP_DIR / "ws_dir"
    (other / "HIPPO.md").mkdir(parents=True)
    assert workspace.context_block(other) == ""
    assert workspace.context_file_status(other)["exists"] is False

    # Long files are capped with a marker.
    big = TEMP_DIR / "ws_big"
    big.mkdir()
    (big / "HIPPO.md").write_text("x" * (workspace.CONTEXT_MAX_CHARS + 500), encoding="utf-8")
    big_block = workspace.context_block(big)
    assert "file continues" in big_block
    assert len(big_block) < workspace.CONTEXT_MAX_CHARS + 300
    assert workspace.context_file_status(big)["truncated"] is True

    # An empty file adds nothing.
    empty = TEMP_DIR / "ws_empty"
    empty.mkdir()
    (empty / "HIPPO.md").write_text("   \n", encoding="utf-8")
    assert workspace.context_block(empty) == ""


def test_prompts_include_the_context_block() -> None:
    # Voice path: the executor builds its instructions from the active
    # workspace file, so the block must show up there.
    from orchestrator import voice_tools

    folder = TEMP_DIR / "ws_voice"
    folder.mkdir()
    (folder / "HIPPO.md").write_text("VOICE_MARK: keep answers brief.\n", encoding="utf-8")
    workspace.set_active_workspace(str(folder))
    executor = voice_tools.HippoToolExecutor(
        registry=voice_tools.ToolRegistry(),
        manager=SimpleNamespace(call=None, servers=lambda: []),
        config={},
        auto_start=False,
    )
    instructions = executor._base_instructions()
    assert "VOICE_MARK: keep answers brief." in instructions

    # Without a workspace there is no context block.
    workspace.set_active_workspace(None)
    bare = voice_tools.HippoToolExecutor(
        registry=voice_tools.ToolRegistry(),
        manager=SimpleNamespace(call=None, servers=lambda: []),
        config={},
        auto_start=False,
    )
    assert "VOICE_MARK" not in bare._base_instructions()

    # Workbench path: the per-session workspace feeds the same helper.
    from orchestrator import agent_runtime

    store = SessionStore(TEMP_DIR / "agent.db")
    runtime = agent_runtime.AgentRuntime.__new__(agent_runtime.AgentRuntime)
    runtime.store = store
    prompt = runtime._system_prompt(False, {"workspace": str(folder)})
    assert "VOICE_MARK: keep answers brief." in prompt
    prompt = runtime._system_prompt(False, {"workspace": ""})
    assert "VOICE_MARK" not in prompt
    store.close()


# ---------------------------------------------------------------------------
# Knowledge index read helpers
# ---------------------------------------------------------------------------

def test_knowledge_read_helpers() -> None:
    from mcp_servers import knowledge_server

    assert knowledge_server.recent_notes() == []
    assert knowledge_server.kg_summary() == {}

    notes = TEMP_DIR / "notes"
    notes.mkdir()
    (notes / "trip.md").write_text("# Trip\n\nTrain to Bangalore on Friday.\n", encoding="utf-8")
    os.environ["HIPO_KNOWLEDGE_ROOTS"] = str(notes)
    reply = knowledge_server.call_tool("kb_search", {"name": "kb_search", "query": "bangalore train"})
    assert reply["ok"], reply
    recent = knowledge_server.recent_notes()
    assert recent and "trip.md" in recent[0]["path"]
    assert knowledge_server.kg_summary() == {}
    built = knowledge_server.call_tool("kg_build", {"name": "kg_build"})
    assert built["ok"], built
    assert knowledge_server.kg_summary().get("built_at")


# ---------------------------------------------------------------------------
# Session store: clear_events
# ---------------------------------------------------------------------------

def test_session_store_clear_events() -> None:
    store = SessionStore(TEMP_DIR / "store.db")
    session = store.create_session("Old chat")
    sid = str(session["id"])
    store.append_event(sid, "message.user", {"text": "one"})
    store.append_event(sid, "message.assistant", {"text": "two"})
    store.update_session(sid, summary='{"goal": "x"}', summary_through_seq=1)
    assert store.get_session(sid)["last_seq"] == 2
    deleted = store.clear_events(sid)
    assert deleted == 2
    fresh = store.get_session(sid)
    assert fresh is not None  # the session row survives
    assert fresh["last_seq"] == 0
    assert fresh["summary"] == '{"goal": "x"}'  # clear_events keeps the summary
    again = store.append_event(sid, "chat.forgotten", {"deleted_events": deleted})
    assert again["seq"] == 1  # the sequence restarts cleanly
    store.close()


# ---------------------------------------------------------------------------
# LocalBackend: memory + context-info methods
# ---------------------------------------------------------------------------

def _backend(tag: str):
    """A backend on its own throwaway store: tests must not share sessions."""
    from hippo_gui.backend import LocalBackend

    backend = LocalBackend()
    backend.store.close()
    backend.store = SessionStore(TEMP_DIR / f"backend-{tag}.db")
    return backend


def test_backend_memory_and_context() -> None:
    from hippo_gui.backend import BackendError

    backend = _backend("ctx")
    # Facts.
    backend.memory_save_fact("name", "Asha")
    assert backend.memory_facts() == {"name": "Asha"}
    try:
        backend.memory_save_fact("", "x")
        raise AssertionError("empty key must fail")
    except BackendError:
        pass
    backend.memory_delete_fact("name")
    assert backend.memory_facts() == {}

    # Notes card data shape.
    notes = backend.memory_notes()
    assert "notes" in notes and "graph" in notes

    # Context info.
    session = backend.create_session("Ctx")
    sid = str(session["id"])
    backend.append_message(sid, "user", "Hello there")
    backend.append_message(sid, "assistant", "Hi! " + ("word " * 40))
    info = backend.context_info(sid)
    assert info["message_count"] == 2
    assert info["token_estimate"] > 20
    budget = info["prompt_budget"]
    assert budget["source"] == "voice"
    assert budget["blocks"] and budget["ceiling_tokens"] > 0
    assert budget["total_tokens"] <= budget["ceiling_tokens"]
    assert all(set(item) == {"block", "chars", "tokens"} for item in budget["blocks"])
    assert any(item["block"] == "base" for item in budget["blocks"])
    assert info["has_summary"] is False
    assert info["since_summary"] == 2
    assert info["last_compacted_at"] == ""
    backend.store.update_session(
        sid,
        summary=json.dumps(
            {"goal": "Test the inspector", "durable_facts": ["likes tea"], "source_seq": 1}
        ),
        summary_through_seq=1,
    )
    backend.store.append_event(sid, "context.compacted", {"tokens_before": 100})
    info = backend.context_info(sid)
    assert info["has_summary"] is True
    assert any("Test the inspector" in line for line in info["summary_lines"])
    assert info["since_summary"] == 1
    assert info["last_compacted_at"]

    # Clear summary keeps the transcript.
    backend.clear_summary(sid)
    info = backend.context_info(sid)
    assert info["has_summary"] is False and info["since_summary"] == 2
    assert info["message_count"] == 2

    # Forget clears events (one audit event remains) and the summary.
    backend.store.update_session(sid, summary='{"goal": "x"}', summary_through_seq=2)
    deleted = backend.forget_chat(sid)
    assert deleted == 3  # two messages + the compaction event
    events = backend.store.get_events(sid)
    assert [event["type"] for event in events] == ["chat.forgotten"]
    fresh = backend.store.get_session(sid)
    assert fresh["summary"] is None and fresh["summary_through_seq"] == 0

    # HIPPO.md status for the chat's workspace.
    folder = TEMP_DIR / "ws_backend"
    folder.mkdir()
    backend.set_workspace(sid, str(folder))
    assert backend.workspace_context_info(sid) == {"exists": False, "chars": 0, "truncated": False}
    (folder / "HIPPO.md").write_text("rule one\n", encoding="utf-8")
    assert backend.workspace_context_info(sid)["exists"] is True
    backend.store.close()


# ---------------------------------------------------------------------------
# GUI: Settings → Memory page (mask / reveal / edit / delete / add)
# ---------------------------------------------------------------------------

def test_settings_memory_page() -> None:
    from PySide6.QtWidgets import QApplication, QPushButton

    from hippo_gui.settings import SettingsPage

    app = QApplication.instance() or QApplication([])
    backend = _backend("settings")
    page = SettingsPage(backend=backend)
    page.show_section("memory")
    app.processEvents()

    backend.memory_save_fact("name", "Asha")
    backend.memory_save_fact("signature", "Regards, Asha")
    page.refresh_memory()
    app.processEvents()

    # Values start masked; no label shows a raw fact value. (The notes card
    # legitimately prints note folder paths, which contain the Windows
    # username, so compare against the fact values themselves.)
    texts = _all_texts(page)
    assert any("name" in text for text in texts)
    leaked = [
        text for text in texts if text.strip() == "Asha" or "Regards, Asha" in text
    ]
    assert not leaked, f"facts must stay masked, leaked: {leaked!r}"
    assert "2 fact(s) pinned" in page.memory_status.text()

    # Reveal shows one value; hide masks it again.
    page._on_memory_reveal("name")
    app.processEvents()
    assert any(text.strip() == "Asha" for text in _all_texts(page))
    page._on_memory_reveal("name")
    app.processEvents()
    assert not any(text.strip() == "Asha" for text in _all_texts(page))

    # Add through the row inputs.
    page.memory_new_key.setText("city")
    page.memory_new_value.setText("Bangalore")
    page._on_memory_add()
    app.processEvents()
    assert backend.memory_facts()["city"] == "Bangalore"
    assert page.memory_new_key.text() == "" and page.memory_new_value.text() == ""

    # Edit replaces the value: the row rebuilds with a prefilled editor.
    from PySide6.QtWidgets import QLineEdit

    page._on_memory_edit("city")
    app.processEvents()
    edits = [w for w in page.findChildren(QLineEdit) if w.text() == "Bangalore"]
    assert edits, "the edit row must prefill the current value"
    edits[0].setText("Mumbai")
    page._on_memory_edit_save("city", edits[0])
    app.processEvents()
    assert backend.memory_facts()["city"] == "Mumbai"

    # Delete is a two-step confirm.
    buttons = [b for b in page.findChildren(QPushButton) if b.text() == "Delete"]
    assert buttons
    target = buttons[0]
    page._on_memory_delete("signature", target)
    app.processEvents()
    assert "signature" in backend.memory_facts(), "first click only arms"
    assert target.text() == "Sure?"
    page._on_memory_delete("signature", target)
    app.processEvents()
    assert "signature" not in backend.memory_facts()

    # The notes card renders without a crash and reports its state.
    assert "indexed note(s)" in page.memory_notes_status.text()
    page.close()
    backend.store.close()


def _all_texts(widget) -> list[str]:
    from PySide6.QtWidgets import QLabel

    return [label.text() for label in widget.findChildren(QLabel)]


# ---------------------------------------------------------------------------
# GUI: context tab inspector, forget, clear summary, HIPPO.md hint
# ---------------------------------------------------------------------------

def test_context_tab_and_forget() -> None:
    from PySide6.QtWidgets import QApplication, QLabel, QPushButton

    from hippo_gui.window import MainWindow

    app = QApplication.instance() or QApplication([])
    backend = _backend("window")
    backend.set_gui_setting("voice_on", False)

    class _FakeSignal:
        def connect(self, _fn):
            pass

    class FakeEngine:
        def __init__(self):
            self.event = _FakeSignal()
            self.new_chats = 0

        def new_chat(self):
            self.new_chats += 1

        def set_muted(self, muted):
            pass

    engine = FakeEngine()
    win = MainWindow(engine=engine, backend=backend)
    win.show()
    app.processEvents()
    sid = str(win.active_session_id)

    # Inspector: counts and estimates for a chat with messages.
    backend.append_message(sid, "user", "Remember the milk")
    backend.append_message(sid, "assistant", "Will do.")
    win._messages = backend.messages(sid)
    win._set_context_tab("context")
    app.processEvents()
    values = [label.text() for label in win.ctx_info_rows]
    assert values[0] == "2", values
    assert values[1] != "—" and values[1] != "0"
    assert values[2] == "2"  # since summary
    assert values[3] == "Never"
    assert "No summary yet" in win.ctx_summary_view.toPlainText()
    assert not win.ctx_clear_summary_btn.isEnabled()
    budget_text = win.ctx_budget_view.toPlainText()
    assert "base:" in budget_text and "Total:" in budget_text
    assert "Everything stays on this device" in win.ctx_budget_note.text()

    # A stored summary renders as lines and enables Clear summary.
    backend.store.update_session(
        sid,
        summary=json.dumps({"goal": "Buy milk", "open_tasks": ["buy oats"]}),
        summary_through_seq=1,
    )
    win._render_context_inspector()
    app.processEvents()
    assert "Buy milk" in win.ctx_summary_view.toPlainText()
    assert "buy oats" in win.ctx_summary_view.toPlainText()
    assert win.ctx_clear_summary_btn.isEnabled()
    assert win.ctx_info_rows[2].text() == "1", (
        f"since-summary label is {win.ctx_info_rows[2].text()!r}; "
        f"backend says {backend.context_info(sid)['since_summary']}"
    )

    # Clear summary (confirmed) keeps the transcript.
    _answer_questions(True)
    try:
        win._clear_chat_summary()
    finally:
        _restore_questions()
    app.processEvents()
    assert backend.store.get_session(sid)["summary"] is None
    assert len(backend.messages(sid)) == 2

    # HIPPO.md hint in the Files tab.
    folder = TEMP_DIR / "ws_gui"
    folder.mkdir()
    (folder / "HIPPO.md").write_text("Be brief.\n", encoding="utf-8")
    backend.set_workspace(sid, str(folder))
    win._sync_workspace()
    win._set_context_tab("files")
    app.processEvents()
    hints = [
        label.text()
        for label in win.findChildren(QLabel)
        if "HIPPO.md" in label.text() and "prompt" in label.text()
    ]
    assert hints, "the Files tab must show the HIPPO.md indicator"

    # Forget this chat (confirmed): transcript, trace and model context go.
    win._trace[sid] = [{"name": "web_fetch", "status": "ok"}]
    _answer_questions(True)
    try:
        win._forget_current_chat()
    finally:
        _restore_questions()
    app.processEvents()
    assert backend.messages(sid) == []
    assert win._messages == []
    assert sid not in win._trace
    assert engine.new_chats == 1, "forgetting must restart the voice session"
    assert any(
        event["type"] == "chat.forgotten" for event in backend.store.get_events(sid)
    )

    # A declined confirmation changes nothing.
    backend.append_message(sid, "user", "kept")
    win._messages = backend.messages(sid)
    _answer_questions(False)
    try:
        win._forget_current_chat()
    finally:
        _restore_questions()
    app.processEvents()
    assert len(backend.messages(sid)) == 1
    win.close()
    backend.store.close()


def test_sidebar_search_and_lifecycle() -> None:
    from PySide6.QtWidgets import QApplication, QLabel

    from hippo_gui.window import MainWindow

    app = QApplication.instance() or QApplication([])
    backend = _backend("search")
    backend.set_gui_setting("voice_on", False)

    chat = backend.create_session("Chat one")
    sid = str(chat["id"])
    backend.append_message(sid, "user", "the blue umbrella plan")
    backend.append_message(sid, "assistant", "Understood, noted.")
    backend.append_message(sid, "user", "thanks")
    other = backend.create_session("Other chat")
    other_id = str(other["id"])
    backend.set_gui_setting("active_session", sid)

    class _FakeSignal:
        def connect(self, _fn):
            pass

    class FakeEngine:
        def __init__(self):
            self.event = _FakeSignal()
            self.new_chats = 0

        def new_chat(self):
            self.new_chats += 1

        def set_muted(self, muted):
            pass

    engine = FakeEngine()
    win = MainWindow(engine=engine, backend=backend)
    win.show()
    app.processEvents()
    win.sessions = backend.sessions()
    win._render_sessions()

    # Default scope: title and preview only, so the old message is not found.
    win.search_input.setText("umbrella")
    app.processEvents()
    titles = [
        t
        for label in win.session_inner.findChildren(QLabel)
        for t in (label.text(), getattr(label, "full_text", lambda: "")())
    ]
    assert any("No chats match" in text for text in titles), titles
    assert not win.search_all_messages.isChecked()

    # All messages: the FTS5 search finds the chat and shows a snippet.
    win.search_all_messages.setChecked(True)
    app.processEvents()
    labels = [
        t
        for label in win.session_inner.findChildren(QLabel)
        for t in (label.text(), getattr(label, "full_text", lambda: "")())
    ]
    assert any("Chat one" in text for text in labels), labels
    assert any("umbrella" in text for text in labels), labels
    assert not any("Other chat" in text for text in labels), labels

    # Forget clears the transcript and the search index, and restarts voice.
    _answer_questions(True)
    try:
        win._forget_current_chat()
    finally:
        _restore_questions()
    app.processEvents()
    win.search_input.setText("umbrella")
    app.processEvents()
    assert backend.messages(sid) == []
    assert engine.new_chats == 1
    assert backend.search_sessions("umbrella", all_messages=True) == []
    labels = [
        t
        for label in win.session_inner.findChildren(QLabel)
        for t in (label.text(), getattr(label, "full_text", lambda: "")())
    ]
    assert any("No chats match" in text for text in labels), labels

    # Delete removes the chat from the sidebar and from search.
    backend.append_message(other_id, "user", "unique giraffe phrase")
    win.search_input.setText("giraffe")
    app.processEvents()
    assert [item["id"] for item in backend.search_sessions("giraffe", all_messages=True)] == [other_id]
    # Deleting a chat now confirms first (P3 task 1); answer Yes.
    _answer_questions(True)
    try:
        win._close_session(other_id)
    finally:
        _restore_questions()
    app.processEvents()
    assert backend.search_sessions("giraffe", all_messages=True) == []
    labels = [
        t
        for label in win.session_inner.findChildren(QLabel)
        for t in (label.text(), getattr(label, "full_text", lambda: "")())
    ]
    assert not any("Other chat" in text for text in labels), labels
    win.close()
    backend.store.close()


def _answer_questions(yes: bool) -> None:
    import hippo_gui.window as window_mod

    # P7: themed dialogs replaced QMessageBox/QInputDialog in window.py, so
    # only ThemedDialog needs faking here.
    class FakeThemedDialog:
        @staticmethod
        def confirm(parent, title, message, *, confirm_label="Confirm",
                    cancel_label="Cancel", danger=True):
            return yes

        @staticmethod
        def prompt(parent, title, message, *, text="", placeholder="",
                   confirm_label="Save"):
            return text if yes else None

    window_mod._FAKE_THEMED_DIALOG = window_mod.ThemedDialog
    window_mod.ThemedDialog = FakeThemedDialog


def _restore_questions() -> None:
    import hippo_gui.window as window_mod

    window_mod.ThemedDialog = window_mod._FAKE_THEMED_DIALOG
    del window_mod._FAKE_THEMED_DIALOG


def main() -> None:
    test_pinned_facts_round_trip()
    test_workspace_context_block()
    test_prompts_include_the_context_block()
    test_knowledge_read_helpers()
    test_session_store_clear_events()
    test_backend_memory_and_context()
    test_settings_memory_page()
    test_context_tab_and_forget()
    test_sidebar_search_and_lifecycle()
    print("test_memory_ui.py: all checks passed")


if __name__ == "__main__":
    main()