"""Progress-status UI: compact inline step rows for assistant work.

The component mirrors the "thinking / calling tools" dropdown pattern used by
modern assistants: a compact row appears while the assistant is working, shows
a live label + elapsed time, and can be expanded to reveal details.

Event model
-----------
The backend streams step events; the adapter (:class:`EngineStepTracker`) maps
the voice engine's event dicts onto the component:

    { "type": "step_start",  "id", "kind", "label", "detail"? }
    { "type": "step_update", "id", "detail"?, "progress"? }
    { "type": "step_end",    "id", "status": "ok"|"error"|"cancelled", "summary"? }

Supported kinds (see :data:`STEP_KINDS`): listening, transcribing, thinking,
retrieving, calling_tool, generating, speaking. Multiple steps can be active
or completed in one turn; they render as an ordered stack, newest at the
bottom.

Component API (:class:`StepStack`)
----------------------------------
Props (constructor keyword args, each also has a setter):

* ``auto_expand_while_running`` — expand a row while its step runs, then
  auto-collapse it when the step ends (default ``False``).
* ``show_completed`` — keep finished rows visible in a dimmed style
  (default ``True``).
* ``max_detail_height`` — pixel cap for the expanded detail area (default 180).
* ``collapse_when_done`` — collapse the finished stack into a single summary
  row ("3 steps · 4.1s") once every step has ended (default ``True``).
* ``stall_hint_s`` — seconds without updates before a subtle
  "still working…" hint appears (default 8.0; ``0`` disables).

Methods: ``step_start``, ``step_update``, ``step_end``, ``clear``,
``set_theme``, ``set_reduced_motion``. Signal: ``content_changed(bool)``.

Timing: the timer starts at ``step_start`` and freezes at ``step_end``; the
finished row keeps its final duration ("Thought for 2.3s", "Called
web_search (1.2s)"), and cancelled steps freeze and show "Cancelled".

Accessibility: rows are keyboard focusable through their chevron button
(Space/Enter toggles), carry accessible names/descriptions with the expanded
state, and animations are skipped when the platform reports reduced-motion
(or :meth:`StepStack.set_reduced_motion` is used). All colors come from the
shared theme tokens in :mod:`hippo_gui.theme` — nothing is hardcoded.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any

from PySide6.QtCore import (
    QAbstractAnimation,
    Property,
    QEasingCurve,
    QPointF,
    QPropertyAnimation,
    QRectF,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QIcon,
    QGuiApplication,
    QPainter,
    QPen,
    QTextCursor,
    QTransform,
)
from PySide6.QtWidgets import (
    QFrame,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from hippo_gui.theme import icon_pixmap, palette, qcolor

logger = logging.getLogger(__name__)

#: The single gateway tool the model sees; its arguments name the real tool.
MCP_LINK = "mcplink"

STEP_KINDS: tuple[str, ...] = (
    "listening",
    "transcribing",
    "thinking",
    "retrieving",
    "calling_tool",
    "generating",
    "speaking",
)

STEP_STATUSES: tuple[str, ...] = ("running", "ok", "error", "cancelled")

KIND_LABELS: dict[str, str] = {
    "listening": "Listening",
    "transcribing": "Transcribing audio",
    "thinking": "Thinking",
    "retrieving": "Retrieving context",
    "calling_tool": "Calling tool",
    "generating": "Generating response",
    "speaking": "Speaking",
}

# Completed-row wording; the duration is appended by the row itself.
_DONE_LABELS: dict[str, str] = {
    "listening": "Listened",
    "transcribing": "Transcribed audio",
    "thinking": "Thought",
    "retrieving": "Retrieved context",
    "calling_tool": "Called",
    "generating": "Generated response",
    "speaking": "Spoke",
}


def format_duration(seconds: float) -> str:
    """Format an elapsed time as "0.4s", "2.3s" or "1m 05s"."""
    value = max(0.0, float(seconds))
    if value < 60:
        return f"{value:.1f}s"
    minutes = int(value // 60)
    rest = int(value % 60)
    return f"{minutes}m {rest:02d}s"


def pretty_json(text: str) -> str:
    """Pretty-print a JSON string, falling back to the raw text when truncated."""
    raw = str(text or "").strip()
    if not raw:
        return ""
    try:
        data = json.loads(raw)
    except ValueError:
        return raw
    try:
        return json.dumps(data, indent=2, ensure_ascii=False)
    except (TypeError, ValueError):
        return raw


def friendly_tool_name(name: str, arguments: str) -> str:
    """Resolve the mcplink gateway to the tool the model actually targets.

    ``mcplink`` wraps every call: ``{"action": "execute", "name": "web_search",
    "arguments": {...}}``. The engine truncates argument previews, so a regex
    fallback scrapes the target name out of partial JSON.
    """
    name = str(name or "").strip() or "tool"
    if name != MCP_LINK:
        return name
    args = str(arguments or "")
    action = ""
    target = ""
    query = ""
    try:
        data = json.loads(args)
        if isinstance(data, dict):
            action = str(data.get("action") or "").strip().lower()
            target = str(data.get("name") or data.get("tool") or "").strip()
            query = str(data.get("query") or "").strip()
    except ValueError:
        # The engine truncates argument previews, so a value may be cut off
        # mid-string; the closing quote is therefore optional.
        match = re.search(r'"action"\s*:\s*"([^"]*)"?', args)
        action = (match.group(1) if match else "").strip().lower()
        match = re.search(r'"(?:name|tool)"\s*:\s*"([^"]*)"?', args)
        target = match.group(1).strip() if match else ""
        match = re.search(r'"query"\s*:\s*"([^"]*)"?', args)
        query = match.group(1).strip() if match else ""
    if action == "search":
        return f"tools matching “{query}”" if query else "tools"
    if action == "list":
        return "tool list"
    if action == "describe":
        return f"details of {target}" if target else "tool details"
    return target or "tool"


def prefers_reduced_motion() -> bool:
    """Best-effort platform reduced-motion check (Qt >= 6.8 exposes this)."""
    app = QGuiApplication.instance()
    hints = app.styleHints() if app is not None else None
    getter = getattr(hints, "prefersReducedMotion", None)
    if callable(getter):
        try:
            return bool(getter())
        except Exception:  # noqa: BLE001 - platform quirks must never break the UI
            return False
    return False


def _set_prop(widget: QWidget, name: str, value: str) -> None:
    widget.setProperty(name, value)
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)
    widget.update()


@dataclass
class Step:
    """One progress step: what is happening, since when, and how it ended."""

    id: str
    kind: str
    label: str
    detail: str = ""
    status: str = "running"
    summary: str = ""
    tool_name: str = ""
    started_at: float = field(default_factory=time.monotonic)
    ended_at: float | None = None
    last_update: float = field(default_factory=time.monotonic)

    @property
    def running(self) -> bool:
        return self.status == "running"

    @property
    def duration(self) -> float:
        end = self.ended_at if self.ended_at is not None else time.monotonic()
        return max(0.0, end - self.started_at)


class Spinner(QWidget):
    """Small status icon: spinning arc while running, check/alert/dash when done."""

    def __init__(self, theme: str = "dark", size: int = 14, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        self._size = size
        self.setFixedSize(size, size)
        self._mode = "spin"  # spin | ok | error | cancelled
        self._angle = 0.0
        self._reduced = prefers_reduced_motion()
        self._anim = QPropertyAnimation(self, b"angle", self)
        self._anim.setDuration(850)
        self._anim.setEasingCurve(QEasingCurve.Type.Linear)
        self._anim.setLoopCount(-1)

    def _get_angle(self) -> float:
        return self._angle

    def _set_angle(self, value: float) -> None:
        self._angle = float(value)
        self.update()

    angle = Property(float, _get_angle, _set_angle)

    def set_theme(self, theme: str) -> None:
        self._theme = theme
        self.update()

    def set_reduced_motion(self, reduced: bool) -> None:
        self._reduced = bool(reduced)
        if self._reduced:
            self._anim.stop()
        elif self._mode == "spin":
            self._anim.start()
        self.update()

    def set_mode(self, mode: str) -> None:
        if mode not in {"spin", "ok", "error", "cancelled"}:
            mode = "spin"
        self._mode = mode
        if mode == "spin" and not self._reduced:
            if self._anim.state() != QAbstractAnimation.State.Running:
                self._anim.start()
        else:
            self._anim.stop()
        self.update()

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        p = palette(self._theme)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w = float(self.width())
        if self._mode == "spin":
            pen = QPen(qcolor(p["accent"]))
            pen.setWidthF(1.8)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            rect = QRectF(1.5, 1.5, w - 3, w - 3)
            painter.drawArc(rect, int(self._angle * 16), 285 * 16)
        elif self._mode == "ok":
            pix = icon_pixmap("check", p["green"], self._size - 2)
            ratio = pix.devicePixelRatio() or 1.0
            pw, ph = pix.width() / ratio, pix.height() / ratio
            painter.drawPixmap(int(round((w - pw) / 2)), int(round((w - ph) / 2)), pix)
        elif self._mode == "error":
            pix = icon_pixmap("alert", p["red"], self._size - 2)
            ratio = pix.devicePixelRatio() or 1.0
            pw, ph = pix.width() / ratio, pix.height() / ratio
            painter.drawPixmap(int(round((w - pw) / 2)), int(round((w - ph) / 2)), pix)
        else:  # cancelled — a simple dash
            pen = QPen(qcolor(p["text_faint"]))
            pen.setWidthF(1.8)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            y = w / 2
            painter.drawLine(QPointF(w * 0.28, y), QPointF(w * 0.72, y))
        painter.end()


class StepRow(QFrame):
    """One compact step row with an expandable, live-updating detail area."""

    def __init__(self, step: Step, stack: "StepStack", *, theme: str = "dark") -> None:
        super().__init__(stack)
        self.setObjectName("stepRow")
        self._step = step
        self._stack = stack
        self._expanded = False
        self._auto_expanded = False
        self._stall_shown = False
        self._h_anim: QPropertyAnimation | None = None
        self._o_anim: QPropertyAnimation | None = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        header = QWidget(self)
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(10, 6, 6, 6)
        header_layout.setSpacing(8)
        self._spinner = Spinner(theme, 14, header)
        self._label = QLabel(self._running_text(), header)
        self._label.setObjectName("stepLabel")
        self._label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self._time = QLabel("", header)
        self._time.setObjectName("stepTime")
        self._toggle_btn = QPushButton(header)
        self._toggle_btn.setObjectName("stepToggle")
        self._toggle_btn.setFixedSize(22, 22)
        self._toggle_btn.setIconSize(QSize(11, 11))
        self._toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._toggle_btn.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._toggle_btn.setToolTip("Show details")
        self._toggle_btn.setIcon(
            QIcon(icon_pixmap("chevron", palette(theme)["text_faint"], 11))
        )
        self._toggle_btn.clicked.connect(self.toggle)
        header_layout.addWidget(self._spinner)
        header_layout.addWidget(self._label, 1)
        header_layout.addWidget(self._time)
        header_layout.addWidget(self._toggle_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        outer.addWidget(header)
        self._header = header

        self._detail_wrap = QWidget(self)
        wrap_layout = QVBoxLayout(self._detail_wrap)
        wrap_layout.setContentsMargins(30, 1, 8, 7)
        wrap_layout.setSpacing(0)
        self._detail = QPlainTextEdit(self._detail_wrap)
        self._detail.setObjectName("stepDetail")
        self._detail.setReadOnly(True)
        self._detail.setFrameShape(QFrame.Shape.NoFrame)
        self._detail.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self._detail.setMaximumHeight(stack.max_detail_height)
        if step.kind == "calling_tool":
            self._detail.setProperty("mono", "true")
        wrap_layout.addWidget(self._detail)
        outer.addWidget(self._detail_wrap)
        self._detail_wrap.setVisible(False)
        self._detail_wrap.setMaximumHeight(0)
        self._effect = QGraphicsOpacityEffect(self._detail_wrap)
        self._effect.setOpacity(1.0)
        self._detail_wrap.setGraphicsEffect(self._effect)

        self.apply_step()

    # -- state -------------------------------------------------------------
    @property
    def step(self) -> Step:
        return self._step

    @property
    def expanded(self) -> bool:
        return self._expanded

    def set_theme(self, theme: str) -> None:
        self._spinner.set_theme(theme)
        self._toggle_btn.setIcon(
            QIcon(icon_pixmap("chevron", palette(theme)["text_faint"], 11))
        )

    def set_reduced_motion(self, reduced: bool) -> None:
        self._spinner.set_reduced_motion(reduced)

    # -- rendering -----------------------------------------------------------
    def _running_text(self) -> str:
        step = self._step
        text = step.label or KIND_LABELS.get(step.kind, step.kind)
        if self._stall_shown:
            text += " · still working…"
        return text

    def _completed_text(self) -> str:
        step = self._step
        if step.status == "cancelled":
            return step.summary or "Cancelled"
        if step.summary:
            return step.summary
        duration = format_duration(step.duration)
        if step.kind == "thinking":
            return f"Thought for {duration}"
        if step.kind == "calling_tool":
            return f"Called {step.tool_name or 'tool'} ({duration})"
        base = _DONE_LABELS.get(step.kind, step.kind.replace("_", " ").capitalize())
        return f"{base} ({duration})"

    def apply_step(self) -> None:
        """Refresh the row from the current step state (label, icon, time)."""
        step = self._step
        if step.running:
            self._label.setText(self._running_text())
            self._time.setText(format_duration(step.duration))
            self._time.show()
            self._spinner.set_mode("spin")
            _set_prop(self, "status", "running")
        else:
            self._label.setText(self._completed_text())
            mode = {"ok": "ok", "error": "error", "cancelled": "cancelled"}.get(
                step.status, "ok"
            )
            self._spinner.set_mode(mode)
            if step.status == "ok":
                self._time.hide()
            else:
                self._time.setText(format_duration(step.duration))
                self._time.show()
            _set_prop(self, "status", step.status)
        self._detail.setPlainText(step.detail or "(no details)")
        self._update_a11y()

    def set_elapsed(self, seconds: float) -> None:
        if self._step.running:
            self._time.setText(format_duration(seconds))
            self._time.show()

    def set_detail(self, text: str, *, autoscroll: bool = True) -> None:
        bar = self._detail.verticalScrollBar()
        at_bottom = bar.value() >= bar.maximum() - 4
        self._step.detail = str(text)
        self._detail.setPlainText(str(text) or "(no details)")
        if self._expanded:
            self._resize_detail()
            if autoscroll and at_bottom:
                self._detail.moveCursor(QTextCursor.MoveOperation.End)

    def mark_updated(self) -> None:
        self._step.last_update = time.monotonic()
        if self._stall_shown:
            self._stall_shown = False
            if self._step.running:
                self._label.setText(self._running_text())

    def mark_stall(self) -> None:
        if self._step.running and not self._stall_shown:
            self._stall_shown = True
            self._label.setText(self._running_text())

    def collapse_if_auto(self) -> None:
        if self._auto_expanded:
            self._auto_expanded = False
            self.toggle(False)

    # -- expand / collapse ---------------------------------------------------
    def toggle(self, force: bool | None = None) -> None:
        target = (not self._expanded) if force is None else bool(force)
        if target == self._expanded:
            return
        self._expanded = target
        self._update_toggle_icon()
        self._update_a11y()
        if self._stack.reduced_motion:
            self._apply_detail_state(instant=True)
            return
        self._animate_detail()

    def _update_toggle_icon(self) -> None:
        p = palette(self._stack.theme)
        pix = icon_pixmap("chevron", p["text_faint"], 11)
        if self._expanded:
            pix = pix.transformed(QTransform().rotate(180))
        self._toggle_btn.setIcon(QIcon(pix))
        self._toggle_btn.setToolTip("Hide details" if self._expanded else "Show details")

    def _detail_height(self) -> int:
        doc_h = self._detail.document().documentLayout().documentSize().height()
        pad = 24  # editor padding + border + wrap margins
        return int(min(self._stack.max_detail_height + 2, doc_h + pad))

    def _resize_detail(self) -> None:
        self._detail_wrap.setMaximumHeight(self._detail_height())

    def _apply_detail_state(self, instant: bool) -> None:
        if instant:
            if self._h_anim is not None:
                self._h_anim.stop()
            if self._o_anim is not None:
                self._o_anim.stop()
            if self._expanded:
                self._detail_wrap.setVisible(True)
                self._resize_detail()
                self._effect.setOpacity(1.0)
            else:
                self._detail_wrap.setVisible(False)
                self._detail_wrap.setMaximumHeight(0)
                self._effect.setOpacity(1.0)
            return
        if self._h_anim is not None:
            self._h_anim.stop()
        if self._o_anim is not None:
            self._o_anim.stop()
        if self._expanded:
            self._detail_wrap.setVisible(True)
            self._resize_detail()
            target_h = max(1, self._detail_wrap.maximumHeight())
            self._detail_wrap.setMaximumHeight(0)
            self._effect.setOpacity(0.0)
            height_anim = QPropertyAnimation(self._detail_wrap, b"maximumHeight", self)
            height_anim.setDuration(150)
            height_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
            height_anim.setStartValue(0)
            height_anim.setEndValue(target_h)
            opacity_anim = QPropertyAnimation(self._effect, b"opacity", self)
            opacity_anim.setDuration(150)
            opacity_anim.setStartValue(0.0)
            opacity_anim.setEndValue(1.0)
            height_anim.start()
            opacity_anim.start()
            self._h_anim, self._o_anim = height_anim, opacity_anim
        else:
            self._effect.setOpacity(1.0)
            height_anim = QPropertyAnimation(self._detail_wrap, b"maximumHeight", self)
            height_anim.setDuration(150)
            height_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
            height_anim.setStartValue(self._detail_wrap.maximumHeight())
            height_anim.setEndValue(0)
            opacity_anim = QPropertyAnimation(self._effect, b"opacity", self)
            opacity_anim.setDuration(150)
            opacity_anim.setStartValue(1.0)
            opacity_anim.setEndValue(0.0)
            height_anim.finished.connect(self._on_collapse_finished)
            height_anim.start()
            opacity_anim.start()
            self._h_anim, self._o_anim = height_anim, opacity_anim

    def _on_collapse_finished(self) -> None:
        if not self._expanded:
            self._detail_wrap.setVisible(False)
            self._detail_wrap.setMaximumHeight(0)

    def _animate_detail(self) -> None:
        self._apply_detail_state(instant=False)

    # -- input / a11y ---------------------------------------------------------
    def mousePressEvent(self, event: Any) -> None:  # noqa: N802
        if (
            event.button() == Qt.MouseButton.LeftButton
            and self._header.geometry().contains(event.position().toPoint())
        ):
            self.toggle()
            event.accept()
            return
        super().mousePressEvent(event)

    def _update_a11y(self) -> None:
        step = self._step
        text = self._label.text()
        state = "running" if step.running else step.status
        suffix = "" if step.running else f", {format_duration(step.duration)}"
        self.setAccessibleName(text)
        self.setAccessibleDescription(f"Step {state}{suffix}")
        verb = "Collapse" if self._expanded else "Expand"
        self._toggle_btn.setAccessibleName(f"{verb} details — {text}")
        self._toggle_btn.setAccessibleDescription(
            "Toggles the detail area for this step"
        )


class _SummaryBar(QFrame):
    """The collapsed one-line summary ("3 steps · 4.1s"); click re-expands."""

    clicked = Signal()

    def mousePressEvent(self, event: Any) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
            event.accept()
            return
        super().mousePressEvent(event)


class StepStack(QWidget):
    """Ordered stack of compact progress rows for one assistant turn.

    Emits :attr:`content_changed` whenever the stack goes from empty to
    non-empty (or back) so the host can place/remove it in the chat flow.
    The host owns attachment: on ``True`` it should add the widget to its
    layout and ``show()`` it; on ``False`` it should hide/detach it.
    """

    content_changed = Signal(bool)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        theme: str = "dark",
        auto_expand_while_running: bool = False,
        show_completed: bool = True,
        max_detail_height: int = 180,
        collapse_when_done: bool = True,
        stall_hint_s: float = 8.0,
        summary_delay_s: float = 0.7,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("stepStack")
        self._theme = theme
        self.auto_expand_while_running = bool(auto_expand_while_running)
        self.show_completed = bool(show_completed)
        self.max_detail_height = int(max_detail_height)
        self.collapse_when_done = bool(collapse_when_done)
        self.stall_hint_s = float(stall_hint_s)
        self.summary_delay_s = float(summary_delay_s)
        self._reduced = prefers_reduced_motion()
        self._rows: dict[str, StepRow] = {}
        self._order: list[str] = []
        self._collapsed = False
        self._content_shown = False
        self._seq = 0

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        self._layout = layout

        # Summary row — shown when the finished stack collapses.
        self._summary = _SummaryBar(self)
        self._summary.setObjectName("stepSummary")
        summary_layout = QHBoxLayout(self._summary)
        summary_layout.setContentsMargins(9, 4, 6, 4)
        summary_layout.setSpacing(7)
        self._summary_spinner = Spinner(theme, 13, self._summary)
        self._summary_label = QLabel("", self._summary)
        self._summary_label.setObjectName("stepSummaryLabel")
        self._summary_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        self._summary_btn = QPushButton(self._summary)
        self._summary_btn.setObjectName("stepToggle")
        self._summary_btn.setFixedSize(22, 22)
        self._summary_btn.setIconSize(QSize(11, 11))
        self._summary_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._summary_btn.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._summary_btn.setToolTip("Show steps")
        self._summary_btn.setIcon(
            QIcon(icon_pixmap("chevron", palette(theme)["text_faint"], 11))
        )
        self._summary_btn.clicked.connect(lambda: self._set_collapsed(False))
        self._summary.clicked.connect(lambda: self._set_collapsed(False))
        summary_layout.addWidget(self._summary_spinner)
        summary_layout.addWidget(self._summary_label, 1)
        summary_layout.addWidget(self._summary_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self._summary)
        self._summary.setVisible(False)

        # One shared tick timer drives every live elapsed label (~10x/sec).
        self._tick_timer = QTimer(self)
        self._tick_timer.setInterval(100)
        self._tick_timer.timeout.connect(self._tick)
        self._collapse_timer = QTimer(self)
        self._collapse_timer.setSingleShot(True)
        self._collapse_timer.timeout.connect(self._auto_collapse)
        self.setVisible(False)

    # -- props ---------------------------------------------------------------
    @property
    def theme(self) -> str:
        return self._theme

    @property
    def reduced_motion(self) -> bool:
        return self._reduced

    @property
    def has_content(self) -> bool:
        return bool(self._order)

    @property
    def collapsed(self) -> bool:
        return self._collapsed

    def active_count(self) -> int:
        return sum(1 for sid in self._order if self._rows[sid].step.running)

    def set_theme(self, theme: str) -> None:
        self._theme = theme
        self._summary_spinner.set_theme(theme)
        self._summary_btn.setIcon(
            QIcon(icon_pixmap("chevron", palette(theme)["text_faint"], 11))
        )
        for row in self._rows.values():
            row.set_theme(theme)

    def set_reduced_motion(self, reduced: bool) -> None:
        self._reduced = bool(reduced)
        self._summary_spinner.set_reduced_motion(self._reduced)
        for row in self._rows.values():
            row.set_reduced_motion(self._reduced)

    def set_auto_expand_while_running(self, value: bool) -> None:
        self.auto_expand_while_running = bool(value)

    def set_show_completed(self, value: bool) -> None:
        self.show_completed = bool(value)
        self._update_visibility()

    def set_max_detail_height(self, value: int) -> None:
        self.max_detail_height = int(value)
        for row in self._rows.values():
            row._detail.setMaximumHeight(self.max_detail_height)
            if row.expanded:
                row._resize_detail()

    def set_collapse_when_done(self, value: bool) -> None:
        self.collapse_when_done = bool(value)

    def set_stall_hint_s(self, value: float) -> None:
        self.stall_hint_s = float(value)

    # -- step lifecycle --------------------------------------------------------
    def step_start(
        self,
        *,
        id: str | None = None,  # noqa: A002 - matches the event-model field name
        kind: str,
        label: str | None = None,
        detail: str = "",
        tool_name: str = "",
    ) -> str:
        """Start (or reopen) a step; returns its id."""
        kind = str(kind or "thinking")
        sid = str(id) if id else self._next_id()
        if sid in self._rows:
            # Rapid restart with the same id: reopen the existing row in place.
            row = self._rows[sid]
            step = row.step
            step.status = "running"
            step.ended_at = None
            step.started_at = time.monotonic()
            step.last_update = step.started_at
            step.kind = kind
            if label:
                step.label = str(label)
            if tool_name:
                step.tool_name = str(tool_name)
            if detail:
                row.set_detail(detail)
            row.apply_step()
        else:
            step = Step(
                id=sid,
                kind=kind,
                label=str(label) if label else KIND_LABELS.get(
                    kind, kind.replace("_", " ").capitalize()
                ),
                detail=str(detail or ""),
                tool_name=str(tool_name or ""),
            )
            row = StepRow(step, self, theme=self._theme)
            row.set_reduced_motion(self._reduced)
            self._rows[sid] = row
            self._order.append(sid)
            self._layout.insertWidget(self._layout.count() - 1, row)
        if self._collapsed:
            self._set_collapsed(False)
        row.setVisible(True)
        if self.auto_expand_while_running and not row.expanded:
            row.toggle(True)
            row._auto_expanded = True
        self._update_visibility()
        self._ensure_timer()
        return sid

    def step_update(self, id: str, *, detail: str | None = None, label: str | None = None) -> None:
        """Live-update a running step's detail text / label."""
        row = self._rows.get(str(id))
        if row is None:
            logger.debug("StepStack ignored update for unknown step %r", id)
            return
        if detail is not None:
            row.set_detail(str(detail))
        if label is not None:
            row._step.label = str(label)
            if row._step.running:
                row._label.setText(row._running_text())
        row.mark_updated()

    def step_end(
        self,
        id: str,
        *,
        status: str = "ok",
        summary: str | None = None,
        detail: str | None = None,
    ) -> None:
        """Finish a step: freeze the timer and switch to the completed style."""
        row = self._rows.get(str(id))
        if row is None:
            logger.debug("StepStack ignored end for unknown step %r", id)
            return
        step = row.step
        if not step.running:
            return  # out-of-order duplicate end — keep the first result
        if status not in {"ok", "error", "cancelled"}:
            status = "ok"
        step.status = str(status)
        step.ended_at = time.monotonic()
        step.last_update = step.ended_at
        if summary:
            step.summary = str(summary)
        if detail is not None:
            row.set_detail(str(detail))
        row.collapse_if_auto()
        row.apply_step()
        if not self.show_completed:
            row.setVisible(False)
        self._update_visibility()
        if self._any_running():
            self._ensure_timer()
        else:
            self._tick_timer.stop()
            self._schedule_collapse()
        self._update_summary()

    def clear(self) -> None:
        """Drop every row (new turn / session switch) and stop all timers."""
        for row in self._rows.values():
            row.setParent(None)
            row.deleteLater()
        self._rows.clear()
        self._order.clear()
        self._collapsed = False
        self._collapse_timer.stop()
        self._tick_timer.stop()
        self._summary.setVisible(False)
        self.hide()
        self._update_visibility()

    # -- internals ---------------------------------------------------------------
    def _next_id(self) -> str:
        while True:
            self._seq += 1
            sid = f"step-{self._seq}"
            if sid not in self._rows:
                return sid

    def _any_running(self) -> bool:
        return any(self._rows[sid].step.running for sid in self._order if sid in self._rows)

    def _ensure_timer(self) -> None:
        if self._any_running() and not self._tick_timer.isActive():
            self._tick_timer.start()

    def _tick(self) -> None:
        now = time.monotonic()
        any_running = False
        for sid in self._order:
            row = self._rows.get(sid)
            if row is None:
                continue
            step = row.step
            if not step.running:
                continue
            any_running = True
            row.set_elapsed(now - step.started_at)
            if self.stall_hint_s > 0 and (now - step.last_update) >= self.stall_hint_s:
                row.mark_stall()
        if not any_running:
            self._tick_timer.stop()

    def _schedule_collapse(self) -> None:
        if not (self.collapse_when_done and self._order and not self._any_running()):
            return
        if self._collapsed:
            return
        delay = 0 if self._reduced else int(self.summary_delay_s * 1000)
        if delay <= 0:
            self._auto_collapse()
        else:
            self._collapse_timer.start(delay)

    def _auto_collapse(self) -> None:
        if self._collapsed or not self._order or self._any_running():
            return
        # Never collapse while the user is inspecting an expanded row.
        if any(row.expanded for row in self._rows.values()):
            return
        self._set_collapsed(True)

    def _set_collapsed(self, collapsed: bool) -> None:
        self._collapsed = bool(collapsed)
        for sid in self._order:
            row = self._rows.get(sid)
            if row is not None:
                row.setVisible(not self._collapsed)
        self._summary.setVisible(self._collapsed)
        self._update_summary()

    def _update_summary(self) -> None:
        rows = [self._rows[sid] for sid in self._order if sid in self._rows]
        if not rows:
            return
        count = len(rows)
        running = any(row.step.running for row in rows)
        errors = any(row.step.status == "error" for row in rows)
        starts = [row.step.started_at for row in rows]
        ends = [row.step.ended_at if row.step.ended_at is not None else time.monotonic() for row in rows]
        wall = max(0.0, (max(ends) - min(starts)) if starts else 0.0)
        plural = "s" if count != 1 else ""
        self._summary_label.setText(
            f"{count} step{plural} · {format_duration(wall)}"
        )
        self._summary_spinner.set_mode(
            "spin" if running else ("error" if errors else "ok")
        )
        self._summary.setAccessibleName(
            f"{count} step{plural}, {'running' if running else 'finished'} in "
            f"{format_duration(wall)}"
        )
        self._summary.setAccessibleDescription("Summary of assistant work steps")

    def _update_visibility(self) -> None:
        has = bool(self._order)
        content = has and (self.show_completed or self._any_running())
        if not content:
            # Empty (or completed-only mode): hide; the host detaches us.
            self.hide()
        if content != self._content_shown:
            self._content_shown = content
            self.content_changed.emit(content)


class EngineStepTracker:
    """Maps voice-engine event dicts onto a :class:`StepStack`.

    Feed every event from ``Engine.event`` (or a mock stream with the same
    shape) via :meth:`handle`. The tracker keys steps by engine semantics:
    one "Thinking" row per response, one row per tool call (with the mcplink
    gateway resolved to the real tool name), plus transcription and speech
    rows. Stray, duplicate or out-of-order events are ignored.
    """

    def __init__(self, stack: StepStack) -> None:
        self._stack = stack
        self._thinking: str | None = None
        self._transcribing: str | None = None
        self._speaking: str | None = None
        self._tools: list[tuple[str, str, str]] = []  # (step id, target, raw name)
        self._tool_args: dict[str, str] = {}
        self._spoken_text = ""
        self._turn_open = False

    # -- turn lifecycle -----------------------------------------------------
    def reset(self) -> None:
        """Start a fresh turn: drop every row and forget open steps."""
        self._stack.clear()
        self._thinking = None
        self._transcribing = None
        self._speaking = None
        self._tools.clear()
        self._tool_args.clear()
        self._spoken_text = ""
        self._turn_open = False

    def abort_open(self) -> None:
        """Close whatever is running as *cancelled* (disconnect / restart)."""
        for sid in (self._thinking, self._transcribing, self._speaking):
            if sid is not None:
                self._stack.step_end(sid, status="cancelled")
        for sid, _target, _raw in self._tools:
            self._stack.step_end(sid, status="cancelled")
        self._thinking = None
        self._transcribing = None
        self._speaking = None
        self._tools.clear()
        self._tool_args.clear()
        self._turn_open = False

    # -- event dispatch ------------------------------------------------------
    def handle(self, event: dict[str, Any]) -> None:
        if not isinstance(event, dict):
            return
        kind = str(event.get("type") or "")
        if kind == "speech_started":
            # A new utterance (or barge-in): the previous turn's rows are done.
            self.reset()
        elif kind == "speech_stopped":
            if self._transcribing is None and not self._turn_open:
                self._transcribing = self._stack.step_start(kind="transcribing")
        elif kind == "user_transcript":
            text = str(event.get("text") or "").strip()
            if self._transcribing is not None:
                self._stack.step_end(
                    self._transcribing, status="ok", detail=text or None
                )
                self._transcribing = None
        elif kind == "response_started":
            self._close_transcribing()
            self._thinking = self._stack.step_start(kind="thinking")
            self._turn_open = True
        elif kind == "assistant_delta":
            self._close_transcribing()
            if self._thinking is not None:
                self._stack.step_end(self._thinking, status="ok")
                self._thinking = None
            self._turn_open = True
        elif kind == "assistant_text":
            self._spoken_text = str(event.get("text") or "")
            if self._speaking is not None:
                self._stack.step_update(self._speaking, detail=self._spoken_text)
        elif kind == "tool_call":
            if not self._turn_open:
                return  # stray call from an older turn
            self._close_transcribing()
            if self._thinking is not None:
                self._stack.step_end(self._thinking, status="ok")
                self._thinking = None
            raw_name = str(event.get("name") or "")
            arguments = str(event.get("arguments") or "")
            target = friendly_tool_name(raw_name, arguments)
            sid = self._stack.step_start(
                kind="calling_tool",
                label=f"Calling {target}",
                tool_name=target,
            )
            self._stack.step_update(sid, detail=self._call_detail(target, arguments))
            self._tool_args[sid] = arguments
            self._tools.append((sid, target, raw_name))
        elif kind == "tool_result":
            self._on_tool_result(event)
        elif kind == "playback_started":
            if self._speaking is None and self._turn_open:
                self._speaking = self._stack.step_start(
                    kind="speaking", detail=self._spoken_text or None
                )
        elif kind == "playback_stopped":
            if self._speaking is not None:
                self._stack.step_end(self._speaking, status="ok")
                self._speaking = None
        elif kind == "response_done":
            status = str(event.get("status") or "completed")
            end_status = "cancelled" if status == "cancelled" else "ok"
            if self._thinking is not None:
                self._stack.step_end(self._thinking, status=end_status)
                self._thinking = None
            if self._transcribing is not None:
                self._stack.step_end(self._transcribing, status=end_status)
                self._transcribing = None
            for sid, _target, _raw in self._tools:
                self._stack.step_end(sid, status=end_status)
            if self._speaking is not None:
                self._stack.step_end(self._speaking, status=end_status)
                self._speaking = None
            self._tools.clear()
            self._tool_args.clear()
            self._turn_open = False
        elif kind == "error":
            message = str(event.get("message") or "")
            if "transcription" in message.lower() and self._transcribing is not None:
                self._stack.step_end(
                    self._transcribing, status="error", detail=message
                )
                self._transcribing = None
        elif kind == "status":
            state = str(event.get("state") or "")
            if state in {"starting", "disconnected", "stopped"}:
                self.abort_open()

    # -- helpers -----------------------------------------------------------------
    def _close_transcribing(self) -> None:
        if self._transcribing is not None:
            self._stack.step_end(self._transcribing, status="ok")
            self._transcribing = None

    def _on_tool_result(self, event: dict[str, Any]) -> None:
        ok = bool(event.get("ok", False))
        preview = str(event.get("status") or "")
        raw_name = str(event.get("name") or "")
        match = self._pop_tool(raw_name)
        if match is None:
            logger.debug("Tool result ignored (no open step for %r)", raw_name)
            return
        sid, target, _raw = match
        arguments = self._tool_args.pop(sid, "")
        if ok:
            self._stack.step_end(
                sid, status="ok", detail=self._result_detail(target, arguments, preview)
            )
        else:
            self._stack.step_end(
                sid, status="error", detail=self._error_detail(target, arguments, preview)
            )

    def _pop_tool(self, raw_name: str) -> tuple[str, str, str] | None:
        for index, (sid, target, name) in enumerate(self._tools):
            if name == raw_name:
                return self._tools.pop(index)
        if len(self._tools) == 1:
            # Tolerate name mismatches (e.g. "<unnamed>") when one tool is open.
            return self._tools.pop(0)
        return None

    @staticmethod
    def _call_detail(target: str, arguments: str) -> str:
        body = pretty_json(arguments) or str(arguments or "").strip() or "(no arguments)"
        return f"Arguments\n{body}"

    @classmethod
    def _result_detail(cls, target: str, arguments: str, preview: str) -> str:
        base = cls._call_detail(target, arguments)
        preview = str(preview or "").strip()
        if preview:
            return f"{base}\n\nResult\n{preview}"
        return base

    @classmethod
    def _error_detail(cls, target: str, arguments: str, preview: str) -> str:
        base = cls._call_detail(target, arguments)
        message = str(preview or "").strip() or "The tool reported an error."
        return (
            f"{base}\n\nError\n{message}\n\n"
            "Hint: ask Hippo to retry, or rephrase the request."
        )
