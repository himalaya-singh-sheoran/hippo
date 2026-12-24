"""Headless checks for the progress-status UI (hippo_gui/progress.py).

Covers the pure helpers, the ActivityTraceWidget / ActivityStepRow component
(lifecycle, ordering, collapse, cancellation, props, explicit API and pinned
expansion) and the EngineStepTracker adapter (mcplink resolution, error/cancel
mapping, stray-event handling), plus an offscreen MainWindow smoke test that
proves tool events update the trace drawer in place without rebuilding the
chat.

Run: python test_progress_ui.py
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

# Keep the test off the real data/ and off the screen. The DB env vars must be
# set before the backend/session-store modules are imported.
_TMP_DIR = Path(tempfile.mkdtemp(prefix="hippo-progress-"))
os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ["HIPO_DB_PATH"] = str(_TMP_DIR / "hippo.db")
os.environ["HIPO_KNOWLEDGE_DB"] = str(_TMP_DIR / "knowledge.db")
os.environ["HIPO_JOBS_DB"] = str(_TMP_DIR / "jobs.db")

import sys  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtWidgets import QApplication

from hippo_gui.progress import (
    ActivityStepRow,
    ActivityTraceWidget,
    EngineStepTracker,
    StepStack,
    format_duration,
    friendly_tool_name,
    pretty_json,
)

APP = QApplication.instance() or QApplication([])

MCPLINK_SEARCH = (
    '{"action": "execute", "name": "web_search", '
    '"arguments": {"query": "climate news"}}'
)


def make_stack() -> StepStack:
    """A stack tuned for tests: instant summary collapse, no animations."""
    stack = StepStack(summary_delay_s=0.0)
    stack.set_reduced_motion(True)
    return stack


def steps_of(stack: StepStack) -> list:
    return [stack._rows[sid].step for sid in stack._order if sid in stack._rows]


class PureHelperTests(unittest.TestCase):
    def test_format_duration(self):
        self.assertEqual(format_duration(0.4), "0.4s")
        self.assertEqual(format_duration(2.34), "2.3s")
        self.assertEqual(format_duration(9.96), "10.0s")
        self.assertEqual(format_duration(65), "1m 05s")
        self.assertEqual(format_duration(3600), "60m 00s")
        self.assertEqual(format_duration(-3), "0.0s")

    def test_pretty_json(self):
        self.assertEqual(pretty_json('{"a": 1}'), '{\n  "a": 1\n}')
        # Truncated previews fall back to the raw text.
        self.assertEqual(pretty_json('{"action": "exe'), '{"action": "exe')
        self.assertEqual(pretty_json(""), "")

    def test_friendly_tool_name_passthrough(self):
        self.assertEqual(friendly_tool_name("web_search", "{}"), "web_search")
        self.assertEqual(friendly_tool_name("", "{}"), "tool")

    def test_friendly_tool_name_mcplink(self):
        self.assertEqual(friendly_tool_name("mcplink", MCPLINK_SEARCH), "web_search")
        # The engine truncates argument previews; the regex fallback copes.
        truncated = '{"action": "execute", "name": "web_sear'
        self.assertEqual(friendly_tool_name("mcplink", truncated), "web_sear")
        self.assertEqual(
            friendly_tool_name("mcplink", '{"action": "search", "query": "news"}'),
            "tools matching “news”",
        )
        self.assertEqual(friendly_tool_name("mcplink", '{"action": "list"}'), "tool list")
        self.assertEqual(
            friendly_tool_name("mcplink", '{"action": "describe", "name": "git"}'),
            "details of git",
        )
        self.assertEqual(friendly_tool_name("mcplink", ""), "tool")


class StepStackTests(unittest.TestCase):
    def setUp(self):
        self.stack = make_stack()

    def test_start_update_end_lifecycle(self):
        sid = self.stack.step_start(kind="thinking")
        self.assertTrue(self.stack.has_content)
        self.assertEqual(self.stack.active_count(), 1)
        row = self.stack._rows[sid]
        self.assertEqual(row.step.status, "running")
        self.assertIsNone(row.step.ended_at)

        self.stack.step_update(sid, detail="pondering…")
        self.assertEqual(row.step.detail, "pondering…")

        self.stack.step_end(sid, status="ok")
        self.assertEqual(row.step.status, "ok")
        self.assertIsNotNone(row.step.ended_at)
        frozen = row.step.ended_at
        self.assertIn("Thought for", row._label.text())
        self.assertEqual(self.stack.active_count(), 0)

        # The frozen duration must not keep ticking.
        self.stack._tick()
        self.assertEqual(row.step.ended_at, frozen)

    def test_unknown_and_out_of_order_ids_are_ignored(self):
        self.stack.step_update("nope", detail="x")
        self.stack.step_end("nope", status="ok")  # must not raise
        self.assertFalse(self.stack.has_content)

    def test_duplicate_end_keeps_first_result(self):
        sid = self.stack.step_start(kind="thinking")
        self.stack.step_end(sid, status="ok")
        ended = self.stack._rows[sid].step.ended_at
        self.stack.step_end(sid, status="error")
        self.assertEqual(self.stack._rows[sid].step.status, "ok")
        self.assertEqual(self.stack._rows[sid].step.ended_at, ended)

    def test_reopen_same_id_replaces_in_place(self):
        sid = self.stack.step_start(kind="thinking", id="x")
        self.stack.step_end(sid, status="ok")
        again = self.stack.step_start(kind="thinking", id="x", label="Thinking again")
        self.assertEqual(again, "x")
        self.assertEqual(len(self.stack._order), 1)
        row = self.stack._rows["x"]
        self.assertEqual(row.step.status, "running")
        self.assertEqual(row.step.label, "Thinking again")

    def test_rows_are_ordered_newest_last(self):
        a = self.stack.step_start(kind="thinking")
        b = self.stack.step_start(kind="calling_tool", tool_name="web_search")
        c = self.stack.step_start(kind="speaking")
        self.assertEqual(self.stack._order, [a, b, c])

    def test_collapse_to_summary_when_all_done(self):
        a = self.stack.step_start(kind="thinking")
        b = self.stack.step_start(kind="calling_tool", tool_name="web_search")
        self.stack.step_end(a, status="ok")
        self.assertFalse(self.stack.collapsed)  # one step still running
        self.stack.step_end(b, status="ok")
        self.assertTrue(self.stack.collapsed)
        summary = self.stack._summary_label.text()
        self.assertIn("Thought for", summary)
        self.assertIn("Called web_search", summary)
        # Clicking the header re-expands the step rows.
        self.stack.set_expanded(True, animate=False)
        self.assertFalse(self.stack.collapsed)
        self.assertFalse(self.stack._rows[a].isHidden())

    def test_no_auto_collapse_while_a_row_is_expanded(self):
        a = self.stack.step_start(kind="thinking", detail="pondering")
        self.stack._rows[a].toggle(True)
        self.stack.step_end(a, status="ok")
        self.assertFalse(self.stack.collapsed)

    def test_clear_resets_everything(self):
        self.stack.step_start(kind="thinking")
        self.stack.step_start(kind="speaking")
        self.stack.clear()
        self.assertFalse(self.stack.has_content)
        self.assertEqual(self.stack._order, [])
        self.assertFalse(self.stack.collapsed)

    def test_show_completed_false_hides_finished_rows(self):
        self.stack.set_show_completed(False)
        sid = self.stack.step_start(kind="thinking")
        self.stack.step_end(sid, status="ok")
        self.assertTrue(self.stack._rows[sid].isHidden())

    def test_cancelled_row_freezes_and_says_cancelled(self):
        sid = self.stack.step_start(kind="calling_tool", tool_name="web_search")
        self.stack.step_end(sid, status="cancelled")
        row = self.stack._rows[sid]
        self.assertIn("Cancelled", row._label.text())
        self.assertFalse(row._time.isHidden())  # frozen timer stays visible

    def test_auto_expand_while_running_collapses_on_end(self):
        self.stack.set_auto_expand_while_running(True)
        sid = self.stack.step_start(kind="thinking", detail="pondering")
        row = self.stack._rows[sid]
        self.assertTrue(row.expanded)
        self.stack.step_end(sid, status="ok")
        self.assertFalse(row.expanded)

    def test_detail_update_and_toggle(self):
        sid = self.stack.step_start(kind="calling_tool", tool_name="web_search")
        self.stack.step_update(sid, detail="Arguments\n{}")
        row = self.stack._rows[sid]
        self.assertFalse(row.expanded)
        row.toggle(True)
        self.assertTrue(row.expanded)
        self.assertIn("Arguments", row._detail.toPlainText())
        row.toggle(False)
        self.assertFalse(row.expanded)

    def test_stall_hint_after_quiet_period(self):
        self.stack.set_stall_hint_s(0.001)
        sid = self.stack.step_start(kind="thinking")
        self.stack._rows[sid].step.last_update -= 5.0
        self.stack._tick()
        self.assertIn("still working", self.stack._rows[sid]._label.text())
        # An update clears the hint.
        self.stack.step_update(sid, detail="back again")
        self.assertNotIn("still working", self.stack._rows[sid]._label.text())

    def test_stall_hint_disabled_with_zero(self):
        self.stack.set_stall_hint_s(0.0)  # 0 disables the hint
        sid = self.stack.step_start(kind="thinking")
        self.stack._rows[sid].step.last_update -= 5.0
        self.stack._tick()
        self.assertNotIn("still working", self.stack._rows[sid]._label.text())


class ActivityTraceApiTests(unittest.TestCase):
    def setUp(self):
        self.trace = ActivityTraceWidget(summary_delay_s=0.0)
        self.trace.set_reduced_motion(True)
        self.trace.show()

    def test_add_update_complete_contract(self):
        row = self.trace.add_step("think", "Thinking")
        self.assertIsInstance(row, ActivityStepRow)
        self.assertEqual(row.status, "running")
        self.assertTrue(self.trace._rows["think"] is row)

        self.trace.update_step(
            "think", status="ok", duration=2.4, detail="Plan ready"
        )
        self.assertEqual(row.status, "ok")
        self.assertAlmostEqual(row.duration_sec, 2.4, places=2)
        self.assertEqual(row.detail_text, "Plan ready")
        self.assertTrue(self.trace.expanded)

        self.trace.complete_turn(summary="Thought for 2.4s")
        self.assertFalse(self.trace.expanded)
        self.assertEqual(self.trace._summary_label.text(), "Thought for 2.4s")

    def test_complete_turn_keeps_user_pinned_trace_open(self):
        self.trace.add_step("a", "Thinking")
        self.trace.add_step("b", "Calling web_search")
        self.trace.set_expanded(True, animate=False)
        self.trace._user_pinned = True
        self.trace.complete_turn()
        self.assertTrue(self.trace.expanded)

    def test_step_chevron_and_expansion_require_detail(self):
        row = self.trace.add_step("a", "Thinking")
        self.assertFalse(row.has_detail)
        self.assertTrue(row._chevron.isHidden())
        self.trace.update_step("a", detail="Arguments\n{}")
        self.assertTrue(row.has_detail)
        self.assertFalse(row._chevron.isHidden())
        row.toggle(True)
        self.assertTrue(row.expanded)
        # The detail box must be tall enough to show its text (not a 25px slit).
        self.assertGreaterEqual(
            row._detail_wrap.maximumHeight(),
            row._detail.fontMetrics().lineSpacing() + 30,
        )
        self.assertTrue(row._detail.isVisible())
        self.trace.set_expanded(False, animate=False)
        self.assertFalse(self.trace.expanded)
        self.assertFalse(self.trace._body.isVisible())
        self.trace.set_expanded(True, animate=False)
        self.assertTrue(self.trace._body.isVisible())
        self.assertEqual(self.trace._body.maximumHeight(), 16777215)


class EngineStepTrackerTests(unittest.TestCase):
    def setUp(self):
        self.stack = make_stack()
        self.tracker = EngineStepTracker(self.stack)

    def test_happy_path_multi_step_turn(self):
        self.tracker.handle({"type": "speech_started"})
        self.tracker.handle({"type": "speech_stopped"})
        self.assertEqual(len(self.stack._order), 1)
        self.assertEqual(steps_of(self.stack)[0].kind, "transcribing")

        self.tracker.handle({"type": "user_transcript", "text": "Search climate news."})
        transcript = steps_of(self.stack)[0]
        self.assertEqual(transcript.status, "ok")
        self.assertEqual(transcript.detail, "Search climate news.")

        self.tracker.handle({"type": "response_started"})
        self.assertEqual(steps_of(self.stack)[1].kind, "thinking")

        self.tracker.handle(
            {"type": "tool_call", "name": "mcplink", "arguments": MCPLINK_SEARCH}
        )
        tool = steps_of(self.stack)[-1]
        self.assertEqual(tool.kind, "calling_tool")
        self.assertEqual(tool.tool_name, "web_search")
        self.assertIn("Arguments", tool.detail)
        # The zero-second first thinking phase adds no value and is pruned.
        self.assertFalse(any(step.kind == "thinking" for step in steps_of(self.stack)))

        self.tracker.handle(
            {
                "type": "tool_result",
                "name": "mcplink",
                "ok": True,
                "status": '{"hits": 12}',
            }
        )
        self.assertEqual(tool.status, "ok")
        self.assertIn("Result", tool.detail)
        self.assertIn('"hits": 12', tool.detail)

        self.tracker.handle({"type": "assistant_delta", "delta": "Here you go"})
        self.tracker.handle({"type": "playback_started"})
        self.assertEqual(steps_of(self.stack)[-1].kind, "speaking")
        self.tracker.handle({"type": "playback_stopped"})
        self.assertEqual(steps_of(self.stack)[-1].status, "ok")

        self.tracker.handle({"type": "response_done", "status": "completed"})
        self.assertTrue(
            all(step.status in {"ok", "error", "cancelled"} for step in steps_of(self.stack))
        )
        self.assertTrue(self.stack.collapsed)

    def test_tool_error_gets_detail_and_retry_hint(self):
        self.tracker.handle({"type": "response_started"})
        self.tracker.handle(
            {
                "type": "tool_call",
                "name": "mcplink",
                "arguments": '{"action": "execute", "name": "send_email"}',
            }
        )
        self.tracker.handle(
            {
                "type": "tool_result",
                "name": "mcplink",
                "ok": False,
                "status": "SMTPError: relay refused",
            }
        )
        tool = steps_of(self.stack)[-1]
        self.assertEqual(tool.status, "error")
        self.assertIn("SMTPError: relay refused", tool.detail)
        self.assertIn("retry", tool.detail.lower())

    def test_cancelled_response_closes_open_steps(self):
        self.tracker.handle({"type": "response_started"})
        self.tracker.handle(
            {
                "type": "tool_call",
                "name": "mcplink",
                "arguments": '{"action": "execute", "name": "calendar_list"}',
            }
        )
        self.tracker.handle({"type": "response_done", "status": "cancelled"})
        steps = steps_of(self.stack)
        # The trivial thinking step was pruned; the still-open tool is cancelled.
        self.assertEqual([step.status for step in steps], ["cancelled"])
        self.assertIn("Cancelled", self.stack._rows[self.stack._order[-1]]._label.text())
        self.assertTrue(self.stack.collapsed)

    def test_transcription_error_marks_step(self):
        self.tracker.handle({"type": "speech_stopped"})
        self.tracker.handle(
            {"type": "error", "message": "transcription_error: audio too short"}
        )
        step = steps_of(self.stack)[-1]
        self.assertEqual(step.status, "error")
        self.assertIn("audio too short", step.detail)

    def test_stray_tool_events_are_ignored(self):
        # A result with no open step must not raise or invent rows.
        self.tracker.handle(
            {"type": "tool_result", "name": "mcplink", "ok": True, "status": "{}"}
        )
        self.assertFalse(self.stack.has_content)
        # A call before any response started belongs to no turn.
        self.tracker.handle(
            {"type": "tool_call", "name": "mcplink", "arguments": MCPLINK_SEARCH}
        )
        self.assertFalse(self.stack.has_content)

    def test_disconnect_aborts_open_steps(self):
        self.tracker.handle({"type": "response_started"})
        self.tracker.handle({"type": "status", "state": "disconnected"})
        step = steps_of(self.stack)[-1]
        self.assertEqual(step.status, "cancelled")

    def test_reset_clears_stack_and_state(self):
        self.tracker.handle({"type": "response_started"})
        self.tracker.reset()
        self.assertFalse(self.stack.has_content)
        self.assertFalse(self.tracker._turn_open)
        # Late events from the old turn change nothing.
        self.tracker.handle(
            {"type": "tool_result", "name": "mcplink", "ok": True, "status": "{}"}
        )
        self.assertFalse(self.stack.has_content)

    def test_tool_lookup_hidden_and_followup_is_reviewing(self):
        self.tracker.handle({"type": "speech_stopped"})
        self.tracker.handle({"type": "user_transcript", "text": "Latest Naruto season?"})
        self.tracker.handle({"type": "response_started"})
        self.tracker.handle(
            {
                "type": "tool_call",
                "call_id": "s1",
                "name": "mcplink",
                "arguments": '{"action": "search", "query": "latest season of Naruto"}',
            }
        )
        # Internal gateway lookup is hidden from the visible step list.
        self.assertFalse(
            any(step.kind == "calling_tool" for step in steps_of(self.stack))
        )
        self.tracker.handle(
            {
                "type": "tool_result",
                "call_id": "s1",
                "name": "mcplink",
                "ok": True,
                "status": "{}",
            }
        )
        self.tracker.handle({"type": "response_done", "status": "completed"})
        self.assertTrue(self.tracker.awaiting_followup)

        self.tracker.handle({"type": "response_started"})
        # Only a hidden search ran, so the follow-up pass is still thinking.
        self.assertEqual(steps_of(self.stack)[-1].kind, "thinking")
        self.tracker.handle(
            {
                "type": "tool_call",
                "call_id": "w1",
                "name": "mcplink",
                "arguments": MCPLINK_SEARCH,
            }
        )
        tool = steps_of(self.stack)[-1]
        self.assertEqual(tool.tool_name, "web_search")
        self.assertEqual(tool.label, "Searching web for “climate news”")
        self.tracker.handle({"type": "response_done", "status": "completed"})
        # The tool result arrives after response_done: keep the row open.
        self.assertTrue(self.tracker.awaiting_followup)
        self.assertEqual(tool.status, "running")
        self.tracker.handle(
            {
                "type": "tool_result",
                "call_id": "w1",
                "name": "mcplink",
                "ok": True,
                "status": '{"results": [{"title": "x"}]}',
            }
        )
        self.assertEqual(tool.status, "ok")
        self.assertIn("Result", tool.detail)
        self.assertIn('"results"', tool.detail)

        self.tracker.handle({"type": "response_started"})
        self.assertEqual(steps_of(self.stack)[-1].kind, "reviewing")
        self.tracker.handle({"type": "assistant_text", "text": "The latest is Boruto."})
        self.tracker.handle({"type": "playback_started"})
        self.tracker.handle({"type": "playback_stopped"})
        self.tracker.handle({"type": "response_done", "status": "completed"})
        self.assertFalse(self.tracker.awaiting_followup)

    def test_speech_started_starts_a_fresh_turn(self):
        self.tracker.handle({"type": "response_started"})
        self.tracker.handle(
            {"type": "tool_call", "name": "mcplink", "arguments": MCPLINK_SEARCH}
        )
        self.tracker.handle({"type": "speech_started"})  # barge-in
        self.assertFalse(self.stack.has_content)
        self.tracker.handle({"type": "speech_stopped"})
        self.assertEqual(len(self.stack._order), 1)
        self.assertEqual(steps_of(self.stack)[0].kind, "transcribing")


class MainWindowSmokeTests(unittest.TestCase):
    """Offscreen integration: tool events update the trace in place.

    The chat no longer embeds a StepStack; the Phase 3 trace drawer keeps one
    row per tool call in ``window._trace`` and updates it in place while the
    chat layout stays untouched.
    """

    @classmethod
    def setUpClass(cls):
        from hippo_gui.backend import LocalBackend
        from hippo_gui.window import MainWindow

        cls.backend = LocalBackend()
        cls.window = MainWindow(None, cls.backend)
        cls.window.show()
        APP.processEvents()

    @classmethod
    def tearDownClass(cls):
        cls.window._closing = True
        cls.window.close()
        cls.backend.close()

    def setUp(self):
        window = self.window
        window.active_session_id = str(window.backend.ensure_session().get("id") or "")
        window._trace.pop(window.active_session_id, None)
        window._reset_steps()

    def _trace_items(self) -> list:
        return self.window._trace.get(self.window.active_session_id, [])

    def _rendered_rows(self) -> list:
        layout = self.window.trace_layout
        rows = []
        for index in range(layout.count()):
            item = layout.itemAt(index)
            widget = item.widget() if item is not None else None
            if widget is not None and widget.objectName() == "traceRow":
                rows.append(widget)
        return rows

    def test_tool_events_update_trace_in_place(self):
        window = self.window
        window._on_event({"type": "response_started"})
        APP.processEvents()
        chat_before = [
            window.chat_layout.itemAt(i).widget()
            for i in range(window.chat_layout.count())
        ]

        window._on_event(
            {"type": "tool_call", "call_id": "c1", "name": "mcplink", "arguments": MCPLINK_SEARCH}
        )
        items = self._trace_items()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["status"], "running")
        self.assertEqual(len(self._rendered_rows()), 1)

        window._on_event(
            {
                "type": "tool_result",
                "call_id": "c1",
                "name": "mcplink",
                "ok": True,
                "status": '{"hits": 1}',
                "duration_ms": 42,
            }
        )
        window._on_event({"type": "response_done", "status": "completed"})
        APP.processEvents()
        items = self._trace_items()
        # One row, updated in place — not a second row, not a rebuilt chat.
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["status"], "ok")
        self.assertEqual(items[0]["result"], '{"hits": 1}')
        self.assertEqual(items[0]["duration_ms"], 42)
        self.assertEqual(len(self._rendered_rows()), 1)
        chat_after = [
            window.chat_layout.itemAt(i).widget()
            for i in range(window.chat_layout.count())
        ]
        self.assertEqual(chat_after, chat_before)

    def test_render_chat_keeps_the_trace(self):
        window = self.window
        window._on_event({"type": "response_started"})
        window._on_event(
            {"type": "tool_call", "call_id": "c2", "name": "web_search", "arguments": MCPLINK_SEARCH}
        )
        before = self._trace_items()
        window._render_chat()  # full chat rebuild mid-turn
        self.assertIs(self._trace_items(), before)
        self.assertEqual(len(self._rendered_rows()), 1)

    def test_tool_rounds_stay_in_one_trace(self):
        window = self.window
        window._on_event({"type": "speech_started"})
        trace = window._active_trace
        self.assertIsNotNone(trace)
        trace.set_reduced_motion(True)
        window._on_event({"type": "speech_stopped"})
        window._on_event({"type": "user_transcript", "text": "Latest Naruto season?"})
        window._on_event({"type": "response_started"})
        window._on_event(
            {
                "type": "tool_call",
                "call_id": "s1",
                "name": "mcplink",
                "arguments": '{"action": "search", "query": "latest season of Naruto"}',
            }
        )
        window._on_event({"type": "response_done", "status": "completed"})
        self.assertFalse(window._trace_turn_closed)
        window._on_event(
            {
                "type": "tool_result",
                "call_id": "s1",
                "name": "mcplink",
                "ok": True,
                "status": "{}",
            }
        )
        window._on_event({"type": "response_started"})
        window._on_event(
            {
                "type": "tool_call",
                "call_id": "w1",
                "name": "mcplink",
                "arguments": MCPLINK_SEARCH,
            }
        )
        window._on_event({"type": "response_done", "status": "completed"})
        self.assertFalse(window._trace_turn_closed)
        window._on_event(
            {
                "type": "tool_result",
                "call_id": "w1",
                "name": "mcplink",
                "ok": True,
                "status": '{"results": []}',
            }
        )
        window._on_event({"type": "response_started"})
        window._on_event({"type": "assistant_text", "text": "The latest is Boruto."})
        window._on_event({"type": "playback_started"})
        window._on_event({"type": "playback_stopped"})
        window._on_event({"type": "response_done", "status": "completed"})
        APP.processEvents()
        self.assertTrue(window._trace_turn_closed)
        self.assertIs(window._active_trace, trace)
        self.assertTrue(trace.collapsed)
        traces = []
        for index in range(window.chat_layout.count()):
            item = window.chat_layout.itemAt(index)
            widget = item.widget() if item is not None else None
            if isinstance(widget, ActivityTraceWidget):
                traces.append(widget)
        self.assertEqual(traces, [trace])
        steps = steps_of(trace)
        self.assertFalse(
            any("tools matching" in step.tool_name for step in steps)
        )
        self.assertTrue(any(step.tool_name == "web_search" for step in steps))
        self.assertTrue(any(step.kind == "reviewing" for step in steps))
        summary = trace._summary_label.text()
        self.assertNotIn("tools matching", summary)
        self.assertIn("web_search", summary)

    def test_clear_trace_empties_the_page(self):
        window = self.window
        window._on_event({"type": "response_started"})
        window._on_event(
            {"type": "tool_call", "call_id": "c3", "name": "web_search", "arguments": MCPLINK_SEARCH}
        )
        self.assertEqual(len(self._rendered_rows()), 1)
        window._clear_trace()
        self.assertEqual(self._trace_items(), [])
        self.assertEqual(len(self._rendered_rows()), 0)
        # The empty-state label takes the page.
        self.assertEqual(window.trace_layout.count(), 1)


class DemoModuleTests(unittest.TestCase):
    def test_demo_builds_and_plays_through_the_adapter(self):
        from hippo_gui import demo_progress

        window = demo_progress.DemoWindow()
        window.show()
        # Drive the adapter directly with the demo's event shapes.
        tracker = window.tracker
        tracker.handle({"type": "speech_started"})
        tracker.handle({"type": "speech_stopped"})
        tracker.handle({"type": "user_transcript", "text": "hi"})
        tracker.handle({"type": "response_started"})
        tracker.handle(
            {"type": "tool_call", "name": "mcplink", "arguments": MCPLINK_SEARCH}
        )
        tracker.handle(
            {"type": "tool_result", "name": "mcplink", "ok": True, "status": "{}"}
        )
        tracker.handle({"type": "response_done", "status": "completed"})
        steps = steps_of(window.stack)
        self.assertEqual(
            [step.kind for step in steps],
            ["transcribing", "calling_tool"],
        )
        self.assertEqual(steps[-1].tool_name, "web_search")
        # Scheduled mock timers must be cancellable (no crash on close).
        window.play_multi_step()
        window.stream.stop()
        window.reset()
        window.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
