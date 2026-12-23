"""Mock-stream demo for the progress-status component (hippo_gui.progress).

Run:  .venv\\Scripts\\python.exe -m hippo_gui.demo_progress

The demo replays scripted event streams through the *real* adapter wiring
(``EngineStepTracker`` → ``StepStack``) so every state can be exercised
without a voice server:

* **Multi-step turn** — transcription → thinking → tool call (mcplink resolved
  to ``web_search``, with arguments + result preview) → second thinking pass →
  speaking → summary collapse.
* **Tool error** — a failing tool call with the error detail + retry hint.
* **Cancellation** — an in-flight turn cancelled mid-tool (``response_done``
  with ``status: cancelled``).
* **Component API tour** — direct ``StepStack`` calls for the kinds the voice
  engine does not emit (listening, retrieving, generating) plus streamed
  thinking detail, rapid start/end pairs and out-of-order events.
* **Stall hint** — a step that receives no updates shows "still working…".
"""

from __future__ import annotations

import sys
from typing import Any, Callable

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from hippo_gui.progress import EngineStepTracker, StepStack
from hippo_gui.theme import build_stylesheet


class MockStream:
    """Replays a scripted timeline of ``(delay_seconds, callable)`` steps.

    Mirrors how the voice engine pushes events into the tracker: the demo
    never touches widget internals, it only fires events/callables on a
    timeline exactly like ``Engine.event`` would.
    """

    def __init__(self, tracker: EngineStepTracker, stack: StepStack) -> None:
        self.tracker = tracker
        self.stack = stack
        self._queue: list[tuple[float, Callable[[], None]]] = []
        self._timers: list[QTimer] = []

    def at(self, delay: float, fn: Callable[[], None]) -> "MockStream":
        self._queue.append((max(0.0, float(delay)), fn))
        return self

    def event(self, delay: float, payload: dict[str, Any]) -> "MockStream":
        return self.at(delay, lambda payload=payload: self.tracker.handle(payload))

    def play(self) -> None:
        self.stop()
        now = 0.0
        for delay, fn in self._queue:
            now += delay
            self.later(now, fn)
        self._queue.clear()

    def later(self, at_seconds: float, fn: Callable[[], None]) -> QTimer:
        """Schedule ``fn`` ``at_seconds`` from now, tracked for stop()."""
        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(fn)
        timer.start(int(max(0.0, at_seconds) * 1000))
        self._timers.append(timer)
        return timer

    def stop(self) -> None:
        for timer in self._timers:
            timer.stop()
        self._timers.clear()
        self._queue.clear()


class DemoWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Hippo — progress component demo")
        self.resize(760, 640)

        central = QWidget(self)
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(24, 20, 24, 16)
        root.setSpacing(12)

        title = QLabel("Progress-status component")
        title.setObjectName("paneTitle")
        sub = QLabel(
            "Scripted engine events → EngineStepTracker → StepStack. "
            "No voice server required."
        )
        sub.setObjectName("paneDesc")
        sub.setWordWrap(True)
        root.addWidget(title)
        root.addWidget(sub)

        scroll = QScrollArea(central)
        scroll.setObjectName("spContentScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        inner = QWidget()
        column = QVBoxLayout(inner)
        column.setContentsMargins(4, 4, 4, 4)
        column.setSpacing(0)
        column.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.stack = StepStack(theme="dark", stall_hint_s=8.0)
        column.addWidget(self.stack)
        column.addStretch(1)
        scroll.setWidget(inner)
        root.addWidget(scroll, 1)

        self.tracker = EngineStepTracker(self.stack)
        self.stream = MockStream(self.tracker, self.stack)

        controls = QFrame(central)
        controls.setObjectName("spCard")
        row = QHBoxLayout(controls)
        row.setContentsMargins(12, 10, 12, 10)
        row.setSpacing(8)
        for label, slot in (
            ("Multi-step turn", self.play_multi_step),
            ("Tool error", self.play_tool_error),
            ("Cancellation", self.play_cancelled),
            ("API tour", self.play_api_tour),
            ("Stall hint", self.play_stall),
            ("Play all", self.play_all),
            ("Reset", self.reset),
        ):
            button = QPushButton(label, controls)
            button.setObjectName("reloadBtn")
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.clicked.connect(slot)
            row.addWidget(button)
        row.addStretch(1)
        self.theme_btn = QPushButton("Theme: dark", controls)
        self.theme_btn.setObjectName("reloadBtn")
        self.theme_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.theme_btn.clicked.connect(self.toggle_theme)
        row.addWidget(self.theme_btn)
        root.addWidget(controls)

        self._theme = "dark"

    # -- scenarios -----------------------------------------------------------
    def play_multi_step(self) -> None:
        """A full voice turn: transcribe → think → tool → think → speak."""
        s = self.stream
        s.event(0.0, {"type": "speech_started"})
        s.event(0.05, {"type": "speech_stopped"})
        s.event(0.9, {"type": "user_transcript", "text": "Search for climate news and summarize."})
        s.event(0.2, {"type": "response_started"})
        s.event(
            1.3,
            {
                "type": "tool_call",
                "name": "mcplink",
                "arguments": (
                    '{"action": "execute", "name": "web_search", '
                    '"arguments": {"query": "climate news today"}}'
                ),
            },
        )
        s.event(
            1.1,
            {
                "type": "tool_result",
                "name": "mcplink",
                "ok": True,
                "status": '{"results": [{"title": "Heat record broken in…", "url": "https://example.com"}]}',
            },
        )
        s.event(0.5, {"type": "response_started"})  # model continues after the tool
        s.event(0.8, {"type": "assistant_text", "text": "Here's what I found about climate news…"})
        s.event(0.2, {"type": "playback_started"})
        s.event(2.0, {"type": "playback_stopped"})
        s.event(0.1, {"type": "response_done", "status": "completed"})
        s.play()

    def play_tool_error(self) -> None:
        s = self.stream
        s.event(0.0, {"type": "speech_started"})
        s.event(0.05, {"type": "speech_stopped"})
        s.event(0.7, {"type": "user_transcript", "text": "Email Sam the report."})
        s.event(0.2, {"type": "response_started"})
        s.event(
            0.9,
            {
                "type": "tool_call",
                "name": "mcplink",
                "arguments": (
                    '{"action": "execute", "name": "send_email", '
                    '"arguments": {"to": "sam@example.com"}}'
                ),
            },
        )
        s.event(
            1.2,
            {
                "type": "tool_result",
                "name": "mcplink",
                "ok": False,
                "status": "SMTPError: the relay refused the connection",
            },
        )
        s.event(0.3, {"type": "response_done", "status": "completed"})
        s.play()

    def play_cancelled(self) -> None:
        s = self.stream
        s.event(0.0, {"type": "speech_started"})
        s.event(0.05, {"type": "speech_stopped"})
        s.event(0.7, {"type": "user_transcript", "text": "What's on my calendar?"})
        s.event(0.2, {"type": "response_started"})
        s.event(
            0.8,
            {
                "type": "tool_call",
                "name": "mcplink",
                "arguments": '{"action": "execute", "name": "calendar_list", "arguments": {}}',
            },
        )
        s.event(0.9, {"type": "response_done", "status": "cancelled"})
        s.play()

    def play_api_tour(self) -> None:
        """Direct StepStack API: kinds the engine doesn't emit + edge cases."""
        stack = self.stack
        stack.clear()
        self.stream.stop()

        listen = stack.step_start(kind="listening", label="Listening")
        stack.step_update(listen, detail="Microphone open — speak when ready.")
        stack.step_end(listen, status="ok")

        think = stack.step_start(kind="thinking")
        stack.step_update(think, detail="Weighing the user's request…")
        stack.step_update(think, detail="Weighing the user's request… planning a search.")

        retrieve = stack.step_start(kind="retrieving", label="Retrieving context")
        stack.step_update(retrieve, detail="Scanning notes and knowledge base…")
        stack.step_end(retrieve, status="ok", detail="Matched 3 notes.")

        tool = stack.step_start(
            kind="calling_tool", label="Calling web_search", tool_name="web_search"
        )
        stack.step_update(tool, detail='Arguments\n{\n  "query": "climate news today"\n}')
        stack.step_end(
            tool,
            status="ok",
            detail=(
                'Arguments\n{\n  "query": "climate news today"\n}\n\n'
                'Result\n{"hits": 12}'
            ),
        )

        generate = stack.step_start(kind="generating")
        stack.step_update(generate, detail="Drafting the summary…")
        stack.step_end(generate, status="ok")

        speak = stack.step_start(kind="speaking")
        stack.step_update(speak, detail="Here's what I found about climate news…")
        stack.step_end(speak, status="ok")

        # Rapid start/end pair keyed by id.
        rapid = stack.step_start(id="rapid-1", kind="retrieving", label="Cache probe")
        stack.step_end(rapid, status="ok", summary="Cache probe (0.0s)")
        # Out-of-order events must be ignored gracefully.
        stack.step_update("does-not-exist", detail="ignored")
        stack.step_end("does-not-exist", status="ok")
        stack.step_end("does-not-exist", status="error")

    def play_stall(self) -> None:
        """A step with no updates shows the subtle 'still working…' hint."""
        stack = self.stack
        stack.clear()
        self.stream.stop()
        stack.set_stall_hint_s(2.0)
        slow = stack.step_start(kind="thinking", label="Thinking")
        self.stream.later(3.5, lambda: stack.step_end(slow, status="ok"))
        self.stream.later(3.6, lambda: stack.set_stall_hint_s(8.0))

    def play_all(self) -> None:
        self.stream.stop()
        self.stack.clear()
        self.play_multi_step()
        # Queue the remaining scenarios after the first turn completes.
        for delay, fn in (
            (8.0, self.play_tool_error),
            (14.5, self.play_cancelled),
            (19.0, self.play_api_tour),
            (22.5, self.play_stall),
        ):
            self.stream.later(delay, fn)

    def reset(self) -> None:
        self.stream.stop()
        self.tracker.reset()

    def toggle_theme(self) -> None:
        self._theme = "light" if self._theme == "dark" else "dark"
        app = QApplication.instance()
        if app is not None:
            app.setStyleSheet(build_stylesheet(self._theme))
        self.stack.set_theme(self._theme)
        self.theme_btn.setText(f"Theme: {self._theme}")


def main() -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setStyleSheet(build_stylesheet("dark"))
    window = DemoWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
