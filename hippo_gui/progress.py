"""Activity trace UI: grouped, collapsible steps for one assistant turn.

The component mirrors the activity / thinking trace used by modern desktop
assistants: while the assistant works, one compact header row shows a live
status icon, the current step text and elapsed time. Clicking the header
expands a vertical list of indented step rows (with a subtle guide line).
When the turn completes the trace collapses to a single summary row, for
example ``Reviewed results · Called web_search · Spoke`` with the total time
at the right. One trace covers the whole user turn, including tool rounds;
internal gateway lookups (``mcplink`` search/list/describe) are not shown.

Event model
-----------
The backend streams step events; the adapter (:class:`EngineStepTracker`) maps
the voice engine's event dicts onto the component:

    { "type": "step_start",  "id", "kind", "label", "detail"? }
    { "type": "step_update", "id", "detail"?, "progress"? }
    { "type": "step_end",    "id", "status": "ok"|"error"|"cancelled", "summary"? }

Supported kinds (see :data:`STEP_KINDS`): listening, transcribing, thinking,
retrieving, calling_tool, generating, speaking. Multiple steps can be active
or completed in one turn; they render as an ordered list, newest at the
bottom.

Component API (:class:`ActivityTraceWidget` and :class:`ActivityStepRow`)
----------------------------------------------------------------------------
``ActivityTraceWidget`` methods:

* ``add_step(step_id, label, status="running") -> ActivityStepRow``
* ``update_step(step_id, status=None, duration=None, detail=None, label=None)``
* ``complete_turn(summary=None)`` — stops the spinner, marks running steps done,
  updates the summary header and collapses unless the user pinned it open.
* ``set_expanded(expanded, animate=True)`` — toggles the step body. The body
  is never given a fixed height: it uses visibility plus ``maximumHeight``
  animation, and resets to ``QWIDGETSIZE_MAX`` after expansion so nested
  detail boxes can grow.

Legacy step-lifecycle helpers (``step_start``, ``step_update``, ``step_end``,
``clear``) stay as thin wrappers for :class:`EngineStepTracker` and the demo.
``StepStack`` / ``StepRow`` remain as aliases for the activity widgets.

Props (constructor keyword args, each also has a setter):

* ``auto_expand_while_running`` — expand a step's detail while it runs, then
  auto-collapse it when the step ends (default ``False``).
* ``show_completed`` — keep finished rows visible (default ``True``).
* ``max_detail_height`` — pixel cap for an expanded detail area (default 180).
* ``collapse_when_done`` — collapse the finished stack into the summary
  header once every step has ended (default ``True``).
* ``stall_hint_s`` — seconds without updates before a subtle
  "still working…" hint appears (default 8.0; ``0`` disables).

Signal: ``content_changed(bool)`` — emitted when the trace goes from empty to
non-empty (or back) so the host can place/remove it in the chat flow.

Timing: the timer starts at ``step_start`` and freezes at ``step_end``; the
finished row keeps its final duration, and cancelled steps freeze and show
"Cancelled".

Accessibility: header and step chevrons are keyboard focusable buttons,
carry accessible names/descriptions with the expanded state, and animations
are skipped when the platform reports reduced-motion (or
:meth:`ActivityTraceWidget.set_reduced_motion` is used). All colors come from
the shared theme tokens in :mod:`hippo_gui.theme` — nothing is hardcoded.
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
    QIcon,
    QGuiApplication,
    QPainter,
    QPen,
    QTextCursor,
    QTransform,
)
from PySide6.QtWidgets import (
    QFrame,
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

#: ``QWidget`` maximum size; used to release the body height cap after animation.
QWIDGETSIZE_MAX = 16777215

STEP_KINDS: tuple[str, ...] = (
    "listening",
    "transcribing",
    "thinking",
    "retrieving",
    "reviewing",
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
    "reviewing": "Reviewing results",
    "calling_tool": "Calling tool",
    "generating": "Generating response",
    "speaking": "Speaking",
}

# Completed-row wording; the duration is shown in parentheses beside it.
_DONE_LABELS: dict[str, str] = {
    "listening": "Listened",
    "transcribing": "Transcribed audio",
    "thinking": "Thought for",
    "retrieving": "Retrieved context",
    "reviewing": "Reviewed results",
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


def _call_arguments(name: str, arguments: str) -> dict[str, Any]:
    """Return the innermost arguments object for a direct or mcplink call."""
    raw = str(arguments or "")
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    if name == MCP_LINK or ("action" in data and "arguments" in data):
        inner = data.get("arguments")
        if isinstance(inner, str):
            try:
                inner = json.loads(inner)
            except ValueError:
                inner = {}
        return inner if isinstance(inner, dict) else {}
    return data


def tool_action_label(name: str, arguments: str) -> str:
    """Human running label for a tool call, e.g. Searching web for “query”."""
    target = str(name or "").strip() or "tool"
    args = _call_arguments(target, arguments)
    if target == "web_search":
        query = str(args.get("query") or args.get("q") or "").strip()
        if query:
            shortened = query if len(query) <= 64 else query[:63].rstrip() + "…"
            return f"Searching web for “{shortened}”"
        return "Searching the web"
    labels = {
        "web_fetch": "Reading web page",
        "fs_read_file": "Reading a file",
        "fs_list_dir": "Listing files",
        "fs_search": "Searching files",
        "email_draft": "Drafting an email",
        "send_email": "Sending an email",
        "doc_build": "Writing a document",
        "kg_search": "Searching notes",
        "kg_ask": "Checking notes",
        "screen_ocr": "Looking at the screen",
    }
    if target in labels:
        return labels[target]
    if target.startswith("expense_"):
        return "Checking expenses"
    if target.startswith("job_"):
        return "Checking jobs"
    if target.startswith("browser_"):
        return "Using the browser"
    return f"Calling {target}"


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


class _ClickableFrame(QFrame):
    """Frame that emits ``clicked`` on a left-button press."""

    clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def mousePressEvent(self, event: Any) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
            event.accept()
            return
        super().mousePressEvent(event)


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


class ChevronButton(QPushButton):
    """Small chevron button whose icon rotates smoothly between states."""

    def __init__(
        self,
        theme: str = "dark",
        *,
        size: int = 18,
        icon_size: int = 12,
        tooltip: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ActivityChevron")
        self._theme = theme
        self._icon_size = int(icon_size)
        self._angle = 0.0
        self.setFixedSize(size, size)
        self.setIconSize(QSize(icon_size, icon_size))
        self.setFlat(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        if tooltip:
            self.setToolTip(tooltip)
        self._anim = QPropertyAnimation(self, b"angle", self)
        self._anim.setDuration(160)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._apply_icon()

    def _get_angle(self) -> float:
        return self._angle

    def _set_angle(self, value: float) -> None:
        self._angle = float(value)
        self._apply_icon()

    angle = Property(float, _get_angle, _set_angle)

    def set_theme(self, theme: str) -> None:
        self._theme = theme
        self._apply_icon()

    def set_rotated(self, rotated: bool, *, animate: bool = True) -> None:
        target = 180.0 if rotated else 0.0
        self._anim.stop()
        if not animate or prefers_reduced_motion():
            self._set_angle(target)
            return
        self._anim.setStartValue(self._angle)
        self._anim.setEndValue(target)
        self._anim.start()

    def _apply_icon(self) -> None:
        pix = icon_pixmap("chevron", palette(self._theme)["text_faint"], self._icon_size)
        if abs(self._angle) > 0.01:
            pix = pix.transformed(QTransform().rotate(self._angle))
        self.setIcon(QIcon(pix))


class ActivityStepRow(QWidget):
    """One compact activity step with an expandable detail payload."""

    def __init__(
        self,
        step_id: str,
        label: str,
        status: str = "running",
        duration_sec: float = 0.0,
        detail_text: str = "",
        *,
        kind: str = "thinking",
        tool_name: str = "",
        summary: str = "",
        theme: str = "dark",
        trace: "ActivityTraceWidget | None" = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent or trace)
        self.setObjectName("ActivityStepRow")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self._trace = trace
        status = str(status or "running")
        if status not in STEP_STATUSES:
            status = "running"
        now = time.monotonic()
        step = Step(
            id=str(step_id),
            kind=str(kind or "thinking"),
            label=str(label or KIND_LABELS.get(kind, kind or "Step")),
            detail=str(detail_text or ""),
            status=status,
            summary=str(summary or ""),
            tool_name=str(tool_name or ""),
            started_at=now,
            ended_at=(now + max(0.0, float(duration_sec))) if status != "running" else None,
        )
        self._step = step
        self._theme = theme
        self._expanded = False
        self._auto_expanded = False
        self._stall_shown = False
        self._detail_anim: QPropertyAnimation | None = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self._header = _ClickableFrame(self)
        self._header.setObjectName("ActivityStepHeader")
        header_layout = QHBoxLayout(self._header)
        header_layout.setContentsMargins(6, 4, 6, 4)
        header_layout.setSpacing(7)
        self._spinner = Spinner(theme, 14, self._header)
        self._label = QLabel("", self._header)
        self._label.setObjectName("ActivityStepLabel")
        self._label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self._time = QLabel("", self._header)
        self._time.setObjectName("ActivityStepDuration")
        self._chevron = ChevronButton(
            theme, size=16, icon_size=10, tooltip="Show details", parent=self._header
        )
        self._toggle_btn = self._chevron  # compatibility with older tests
        self._chevron.clicked.connect(lambda: self.toggle())
        header_layout.addWidget(self._spinner)
        header_layout.addWidget(self._label, 1)
        header_layout.addWidget(self._time)
        header_layout.addWidget(self._chevron, 0, Qt.AlignmentFlag.AlignVCenter)
        outer.addWidget(self._header)
        self._header.clicked.connect(self._on_header_clicked)

        self._detail_wrap = QWidget(self)
        self._detail_wrap.setObjectName("ActivityStepDetailWrap")
        wrap_layout = QVBoxLayout(self._detail_wrap)
        wrap_layout.setContentsMargins(24, 2, 4, 4)
        wrap_layout.setSpacing(0)
        self._detail = QPlainTextEdit(self._detail_wrap)
        self._detail.setObjectName("ActivityStepDetail")
        self._detail.setReadOnly(True)
        self._detail.setFrameShape(QFrame.Shape.NoFrame)
        self._detail.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        max_h = trace.max_detail_height if trace is not None else 180
        self._detail.setMaximumHeight(max_h)
        self._detail.setProperty("mono", "true" if step.kind == "calling_tool" else "false")
        wrap_layout.addWidget(self._detail)
        outer.addWidget(self._detail_wrap)
        self._detail_wrap.setVisible(False)
        self._detail_wrap.setMaximumHeight(0)

        self.refresh()

    # -- state -------------------------------------------------------------
    @property
    def step(self) -> Step:
        return self._step

    @property
    def step_id(self) -> str:
        return self._step.id

    @property
    def label(self) -> str:
        return self._step.label

    @property
    def status(self) -> str:
        return self._step.status

    @property
    def duration_sec(self) -> float:
        return self._step.duration

    @property
    def detail_text(self) -> str:
        return self._step.detail

    @property
    def has_detail(self) -> bool:
        return bool(str(self._step.detail or "").strip())

    @property
    def expanded(self) -> bool:
        return self._expanded

    def set_theme(self, theme: str) -> None:
        self._theme = theme
        self._spinner.set_theme(theme)
        self._chevron.set_theme(theme)

    def set_reduced_motion(self, reduced: bool) -> None:
        self._spinner.set_reduced_motion(reduced)

    # -- rendering -----------------------------------------------------------
    def _running_text(self) -> str:
        step = self._step
        text = step.label or KIND_LABELS.get(step.kind, step.kind)
        if not text.endswith("…"):
            text += "…"
        if self._stall_shown:
            text += " · still working…"
        return text

    def _completed_label(self) -> str:
        step = self._step
        if step.summary:
            return step.summary
        if step.status == "cancelled":
            return "Cancelled"
        if step.kind == "calling_tool":
            return f"Called {step.tool_name or 'tool'}"
        return _DONE_LABELS.get(step.kind, step.kind.replace("_", " ").capitalize())

    def refresh(self) -> None:
        """Refresh the row from the current step state (label, icon, time)."""
        step = self._step
        if step.running:
            self._label.setText(self._running_text())
            self._time.setText(f"({format_duration(step.duration)})")
            self._time.show()
            self._spinner.set_mode("spin")
            _set_prop(self._header, "status", "running")
        else:
            self._label.setText(self._completed_label())
            mode = {"ok": "ok", "error": "error", "cancelled": "cancelled"}.get(
                step.status, "ok"
            )
            self._spinner.set_mode(mode)
            if step.summary:
                self._time.setText("")
                self._time.hide()
            elif step.status != "cancelled" and step.duration < 0.05:
                # A zero-second duration adds no value; keep the row clean.
                self._time.setText("")
                self._time.hide()
            else:
                self._time.setText(f"({format_duration(step.duration)})")
                self._time.show()
            _set_prop(self._header, "status", step.status if step.status in STEP_STATUSES else "ok")
        self._detail.setPlainText(step.detail or "(no details)")
        has_detail = self.has_detail
        self._chevron.setVisible(has_detail)
        if not has_detail and self._expanded:
            self.toggle(False, animate=False)
        self._update_a11y()

    # Compatibility alias used by the old tracker/tests.
    def apply_step(self) -> None:
        self.refresh()

    def set_elapsed(self, seconds: float) -> None:
        if self._step.running:
            self._time.setText(f"({format_duration(seconds)})")
            self._time.show()

    def set_detail(self, text: str, *, autoscroll: bool = True) -> None:
        bar = self._detail.verticalScrollBar()
        at_bottom = bar.value() >= bar.maximum() - 4
        self._step.detail = str(text or "")
        self._detail.setPlainText(self._step.detail or "(no details)")
        has_detail = self.has_detail
        self._chevron.setVisible(has_detail)
        if not has_detail and self._expanded:
            self.toggle(False, animate=False)
            return
        if self._expanded:
            self._resize_detail()
            if autoscroll and at_bottom:
                self._detail.moveCursor(QTextCursor.MoveOperation.End)
        self._update_a11y()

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
            self.toggle(False, animate=False)

    # -- expand / collapse ---------------------------------------------------
    def _on_header_clicked(self) -> None:
        if self.has_detail:
            self.toggle()

    def toggle(self, force: bool | None = None, *, animate: bool = True) -> None:
        target = (not self._expanded) if force is None else bool(force)
        if target and not self.has_detail:
            return
        if target == self._expanded:
            return
        self._expanded = target
        reduced = self._trace.reduced_motion if self._trace is not None else prefers_reduced_motion()
        self._chevron.set_rotated(target, animate=animate and not reduced)
        self._chevron.setToolTip("Hide details" if target else "Show details")
        self._update_a11y()
        self._apply_detail_state(instant=(not animate) or reduced)
        if self._trace is not None:
            self._trace._on_row_expanded_changed()

    def _detail_height(self) -> int:
        # QPlainTextDocumentLayout reports its height in lines, not pixels.
        # Multiply by the line height and add the CSS padding, border and wrap
        # margins; otherwise a one-line detail box is only 25px and clips its
        # text away.
        lines = max(1, int(round(self._detail.document().size().height())))
        line_h = max(1, self._detail.fontMetrics().lineSpacing())
        pad = 32  # CSS padding 8+8, border 2, document margin, wrap margins
        max_h = self._trace.max_detail_height if self._trace is not None else 180
        return int(min(max_h + 2, lines * line_h + pad))

    def _resize_detail(self) -> None:
        self._detail_wrap.setMaximumHeight(self._detail_height())

    def _apply_detail_state(self, *, instant: bool) -> None:
        if self._detail_anim is not None:
            self._detail_anim.stop()
            self._detail_anim = None
        if instant:
            if self._expanded:
                self._detail_wrap.setVisible(True)
                self._detail_wrap.setMaximumHeight(QWIDGETSIZE_MAX)
                self._resize_detail()
            else:
                self._detail_wrap.setVisible(False)
                self._detail_wrap.setMaximumHeight(0)
            self._sync_geometry()
            return
        if self._expanded:
            self._detail_wrap.setVisible(True)
            self._detail_wrap.setMaximumHeight(QWIDGETSIZE_MAX)
            self._resize_detail()
            target_h = max(1, self._detail_wrap.maximumHeight())
            anim = QPropertyAnimation(self._detail_wrap, b"maximumHeight", self)
            anim.setDuration(150)
            anim.setEasingCurve(QEasingCurve.Type.OutCubic)
            anim.setStartValue(0)
            anim.setEndValue(target_h)
            anim.start()
            self._detail_anim = anim
        else:
            start = max(0, self._detail_wrap.height())
            anim = QPropertyAnimation(self._detail_wrap, b"maximumHeight", self)
            anim.setDuration(150)
            anim.setEasingCurve(QEasingCurve.Type.OutCubic)
            anim.setStartValue(start)
            anim.setEndValue(0)
            anim.finished.connect(self._on_detail_collapsed)
            anim.start()
            self._detail_anim = anim

    def _on_detail_collapsed(self) -> None:
        if not self._expanded:
            self._detail_wrap.setVisible(False)
            self._detail_wrap.setMaximumHeight(0)
            self._sync_geometry()

    def _sync_geometry(self) -> None:
        self.updateGeometry()
        layout = self.layout()
        if layout is not None:
            layout.activate()
        parent = self.parentWidget()
        if parent is not None and parent.layout() is not None:
            parent.layout().activate()

    # -- a11y ----------------------------------------------------------------
    def _update_a11y(self) -> None:
        step = self._step
        text = self._label.text()
        state = "running" if step.running else step.status
        suffix = "" if step.running else f", {format_duration(step.duration)}"
        self.setAccessibleName(text)
        self.setAccessibleDescription(f"Step {state}{suffix}")
        verb = "Collapse" if self._expanded else "Expand"
        self._chevron.setAccessibleName(f"{verb} details — {text}")
        self._chevron.setAccessibleDescription(
            "Toggles the detail area for this step"
        )


class ActivityTraceWidget(QWidget):
    """Grouped collapsible activity trace for one assistant turn.

    Emits :attr:`content_changed` whenever the trace goes from empty to
    non-empty (or back) so the host can place/remove it in the chat flow.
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
        defer_collapse: bool = False,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ActivityTrace")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self._theme = theme
        self.auto_expand_while_running = bool(auto_expand_while_running)
        self.show_completed = bool(show_completed)
        self.max_detail_height = int(max_detail_height)
        self.collapse_when_done = bool(collapse_when_done)
        self.defer_collapse = bool(defer_collapse)
        self.stall_hint_s = float(stall_hint_s)
        self.summary_delay_s = float(summary_delay_s)
        self._reduced = prefers_reduced_motion()
        self._rows: dict[str, ActivityStepRow] = {}
        self._order: list[str] = []
        self._expanded = True
        self._collapsed = False
        self._target_expanded = True
        self._user_pinned = False
        self._turn_complete = False
        self._completed_summary = ""
        self._content_shown = False
        self._seq = 0
        self._body_anim: QPropertyAnimation | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(2)
        self._layout = root

        # Header row — always visible once the trace has steps.
        self._header = _ClickableFrame(self)
        self._header.setObjectName("ActivityTraceHeader")
        header_layout = QHBoxLayout(self._header)
        header_layout.setContentsMargins(10, 6, 8, 6)
        header_layout.setSpacing(8)
        self._summary_spinner = Spinner(theme, 14, self._header)
        self._summary_label = QLabel("", self._header)
        self._summary_label.setObjectName("ActivitySummary")
        self._summary_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        self._duration_label = QLabel("", self._header)
        self._duration_label.setObjectName("ActivityDuration")
        self._header_toggle = ChevronButton(
            theme, size=18, icon_size=12, tooltip="Expand steps", parent=self._header
        )
        self._header_toggle.setAccessibleName("Expand activity steps")
        self._header_toggle.clicked.connect(self._on_header_clicked)
        self._summary_btn = self._header_toggle  # compatibility with older tests
        header_layout.addWidget(self._summary_spinner)
        header_layout.addWidget(self._summary_label, 1)
        header_layout.addWidget(self._duration_label)
        header_layout.addWidget(self._header_toggle, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addWidget(self._header)
        self._summary = self._header  # compatibility with older tests
        self._header.clicked.connect(self._on_header_clicked)

        # Body — indented step list with a subtle guide line.
        self._body = QWidget(self)
        self._body.setObjectName("ActivityBody")
        body_layout = QHBoxLayout(self._body)
        body_layout.setContentsMargins(14, 2, 4, 4)
        body_layout.setSpacing(8)
        guide = QFrame(self._body)
        guide.setObjectName("ActivityGuide")
        guide.setFixedWidth(1)
        guide.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        self._rows_host = QWidget(self._body)
        self._rows_host.setObjectName("ActivityRows")
        self._rows_host.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum
        )
        self._rows_layout = QVBoxLayout(self._rows_host)
        self._rows_layout.setContentsMargins(0, 0, 0, 0)
        self._rows_layout.setSpacing(4)
        body_layout.addWidget(guide, 0)
        body_layout.addWidget(self._rows_host, 1)
        root.addWidget(self._body)
        self._body.setMaximumHeight(QWIDGETSIZE_MAX)
        self._header_toggle.set_rotated(True, animate=False)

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

    @property
    def expanded(self) -> bool:
        return self._expanded

    def active_count(self) -> int:
        return sum(
            1 for sid in self._order if sid in self._rows and self._rows[sid].step.running
        )

    def set_theme(self, theme: str) -> None:
        self._theme = theme
        self._summary_spinner.set_theme(theme)
        self._header_toggle.set_theme(theme)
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

    # -- public contract -----------------------------------------------------
    def add_step(
        self,
        step_id: str,
        label: str,
        status: str = "running",
        *,
        kind: str = "thinking",
        detail: str = "",
        tool_name: str = "",
    ) -> ActivityStepRow:
        """Add (or reopen) a step and return its row widget."""
        sid = str(step_id or self._next_id())
        status = str(status or "running")
        if status not in STEP_STATUSES:
            status = "running"
        if sid in self._rows:
            row = self._rows[sid]
            step = row.step
            step.status = status
            step.started_at = time.monotonic()
            step.ended_at = None if status == "running" else step.started_at
            step.last_update = step.started_at
            step.kind = str(kind or step.kind)
            step.tool_name = str(tool_name or step.tool_name)
            step.summary = ""
            step.label = str(label or step.label)
            if detail:
                row.set_detail(detail)
            row._detail.setProperty("mono", "true" if step.kind == "calling_tool" else "false")
            row.refresh()
            if status != "running":
                row._step.ended_at = row._step.started_at
                row.refresh()
        else:
            row = ActivityStepRow(
                sid,
                str(label or KIND_LABELS.get(kind, kind or "Step")),
                status,
                0.0,
                str(detail or ""),
                kind=kind,
                tool_name=tool_name,
                theme=self._theme,
                trace=self,
            )
            row.set_reduced_motion(self._reduced)
            self._rows[sid] = row
            self._order.append(sid)
            self._rows_layout.addWidget(row)
        row.setVisible(True)
        self._turn_complete = False
        if self.auto_expand_while_running and not row.expanded and row.has_detail:
            row.toggle(True)
            row._auto_expanded = True
        self._show_content()
        self._update_header()
        self._ensure_timer()
        self.updateGeometry()
        return row

    def step_elapsed(self, step_id: str) -> float:
        """Elapsed seconds for one step (0 when the step is unknown)."""
        row = self._rows.get(str(step_id))
        return float(row.step.duration) if row is not None else 0.0

    def remove_step(self, step_id: str) -> None:
        """Drop one step row, e.g. an empty zero-second thinking phase."""
        sid = str(step_id)
        row = self._rows.pop(sid, None)
        if row is None:
            return
        if sid in self._order:
            self._order.remove(sid)
        # Hide before unparenting: a visible widget with no parent becomes a
        # top-level window and flashes on screen.
        row.hide()
        row.setParent(None)
        row.deleteLater()
        self._update_visibility()
        self._update_header()
        self.updateGeometry()

    def update_step(
        self,
        step_id: str,
        status: str | None = None,
        duration: float | None = None,
        detail: str | None = None,
        label: str | None = None,
    ) -> None:
        """Update one step's status, duration, detail text or label."""
        row = self._rows.get(str(step_id))
        if row is None:
            logger.debug("ActivityTraceWidget ignored update for unknown step %r", step_id)
            return
        step = row.step
        now = time.monotonic()
        if label is not None:
            step.label = str(label)
        if status is not None:
            new_status = str(status)
            if new_status not in STEP_STATUSES:
                new_status = "ok"
            step.status = new_status
            if new_status == "running":
                step.ended_at = None
                if duration is not None:
                    step.started_at = now - max(0.0, float(duration))
            else:
                step.ended_at = step.started_at + max(0.0, float(duration)) if duration is not None else now
        elif duration is not None:
            if step.running:
                step.started_at = now - max(0.0, float(duration))
            else:
                step.ended_at = step.started_at + max(0.0, float(duration))
        if detail is not None:
            row.set_detail(str(detail))
        if step.status != "running":
            row.collapse_if_auto()
        row.refresh()
        row.mark_updated()
        self._update_header()
        if not self._any_running():
            self._tick_timer.stop()
        else:
            self._ensure_timer()
        self.updateGeometry()

    def complete_turn(self, summary: str | None = None) -> None:
        """Finish the turn: stop spinners, refresh the header, auto-collapse."""
        self._collapse_timer.stop()
        if self._order:
            now = time.monotonic()
            for sid in self._order:
                row = self._rows.get(sid)
                if row is None:
                    continue
                if row.step.running:
                    row.step.status = "ok"
                    row.step.ended_at = now
                    row.collapse_if_auto()
                    row.refresh()
            self._turn_complete = True
            self._completed_summary = str(summary) if summary else ""
            self._tick_timer.stop()
            self._update_header()
        if self.collapse_when_done and not self._user_pinned:
            self.set_expanded(False, animate=not self._reduced)

    def set_expanded(self, expanded: bool, animate: bool = True) -> None:
        """Expand or collapse the step body without fixed heights."""
        expanded = bool(expanded)
        same_state = (
            expanded == self._expanded
            and self._body_anim is None
            and (self._body.isVisible() == expanded or not self.isVisible())
        )
        self._expanded = expanded
        self._collapsed = not expanded
        self._target_expanded = expanded
        self._header_toggle.set_rotated(expanded, animate=animate and not self._reduced)
        self._header_toggle.setToolTip("Hide steps" if expanded else "Show steps")
        self._header_toggle.setAccessibleName(
            "Collapse activity steps" if expanded else "Expand activity steps"
        )
        if same_state and expanded:
            return
        if self._body_anim is not None:
            self._body_anim.stop()
            self._body_anim = None
        if (not animate) or self._reduced:
            self._body.setMaximumHeight(QWIDGETSIZE_MAX if expanded else 0)
            self._body.setVisible(expanded)
            self._sync_geometry()
            return
        if expanded:
            self._body.setVisible(True)
            self._body.setMaximumHeight(QWIDGETSIZE_MAX)
            self._sync_geometry()
            target = max(1, self._body.sizeHint().height())
            layout = self._body.layout()
            if layout is not None:
                layout.activate()
                target = max(target, layout.sizeHint().height())
            self._body.setMaximumHeight(0)
            anim = QPropertyAnimation(self._body, b"maximumHeight", self)
            anim.setDuration(180)
            anim.setEasingCurve(QEasingCurve.Type.OutCubic)
            anim.setStartValue(0)
            anim.setEndValue(target)
            anim.finished.connect(self._on_body_expand_finished)
            self._body_anim = anim
            anim.start()
        else:
            start = max(0, self._body.height())
            anim = QPropertyAnimation(self._body, b"maximumHeight", self)
            anim.setDuration(160)
            anim.setEasingCurve(QEasingCurve.Type.OutCubic)
            anim.setStartValue(start)
            anim.setEndValue(0)
            anim.finished.connect(self._on_body_collapse_finished)
            self._body_anim = anim
            anim.start()

    # -- step lifecycle compatibility ---------------------------------------
    def step_start(
        self,
        *,
        id: str | None = None,  # noqa: A002 - matches the event-model field name
        kind: str,
        label: str | None = None,
        detail: str = "",
        tool_name: str = "",
    ) -> str:
        kind = str(kind or "thinking")
        sid = str(id) if id else self._next_id()
        text = str(label) if label else KIND_LABELS.get(
            kind, kind.replace("_", " ").capitalize()
        )
        self.add_step(
            sid,
            text,
            "running",
            kind=kind,
            detail=str(detail or ""),
            tool_name=str(tool_name or ""),
        )
        return sid

    def step_update(
        self, id: str, *, detail: str | None = None, label: str | None = None
    ) -> None:
        self.update_step(str(id), detail=detail, label=label)

    def step_end(
        self,
        id: str,
        *,
        status: str = "ok",
        summary: str | None = None,
        detail: str | None = None,
    ) -> None:
        row = self._rows.get(str(id))
        if row is None:
            logger.debug("ActivityTraceWidget ignored end for unknown step %r", id)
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
        row.refresh()
        if not self.show_completed:
            row.setVisible(False)
        self._update_visibility()
        if self._any_running():
            self._ensure_timer()
        else:
            self._tick_timer.stop()
            self._schedule_collapse()
        self._update_header()

    def clear(self) -> None:
        """Drop every row (new turn / session switch) and stop all timers."""
        for row in self._rows.values():
            row.hide()
            row.setParent(None)
            row.deleteLater()
        self._rows.clear()
        self._order.clear()
        self._collapse_timer.stop()
        self._tick_timer.stop()
        if self._body_anim is not None:
            self._body_anim.stop()
            self._body_anim = None
        self._turn_complete = False
        self._completed_summary = ""
        self._user_pinned = False
        self.set_expanded(True, animate=False)
        self._show_hidden()
        self._update_visibility()

    # -- internals -----------------------------------------------------------
    def _next_id(self) -> str:
        while True:
            self._seq += 1
            sid = f"step-{self._seq}"
            if sid not in self._rows:
                return sid

    def _any_running(self) -> bool:
        return any(
            self._rows[sid].step.running
            for sid in self._order
            if sid in self._rows
        )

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
        if any_running:
            self._update_header()
        else:
            self._tick_timer.stop()

    def _schedule_collapse(self) -> None:
        if self.defer_collapse:
            return  # the host marks the whole turn complete
        if not (self.collapse_when_done and self._order and not self._any_running()):
            return
        if not self._expanded or self._user_pinned:
            return
        delay = 0 if self._reduced else int(self.summary_delay_s * 1000)
        if delay <= 0:
            self._auto_collapse()
        else:
            self._collapse_timer.start(delay)

    def _auto_collapse(self) -> None:
        if self.defer_collapse:
            return
        if self._user_pinned or not self._order or self._any_running():
            return
        # Never collapse while the user is inspecting an expanded row.
        if any(row.expanded for row in self._rows.values()):
            return
        if not self._turn_complete:
            self.complete_turn()
        elif self._expanded:
            self.set_expanded(False, animate=not self._reduced)

    def _set_collapsed(self, collapsed: bool) -> None:
        self._user_pinned = not bool(collapsed)
        self.set_expanded(not bool(collapsed), animate=False)

    def _on_header_clicked(self) -> None:
        target = not self._expanded
        self._user_pinned = target
        self.set_expanded(target, animate=True)

    def _on_row_expanded_changed(self) -> None:
        self.updateGeometry()
        self._sync_geometry()

    def _step_summary(self, row: ActivityStepRow) -> str:
        step = row.step
        if step.summary:
            return step.summary
        if step.status == "cancelled":
            return "Cancelled"
        dur = format_duration(step.duration)
        if step.kind == "thinking":
            return f"Thought for {dur}"
        if step.kind == "calling_tool":
            name = step.tool_name or "tool"
            if step.status == "error":
                return f"{name} failed"
            return f"Called {name}"
        if step.kind == "reviewing":
            return "Reviewed results"
        if step.kind == "generating":
            return "Wrote answer"
        if step.kind == "speaking":
            return "Spoke"
        if step.kind == "transcribing":
            return "Heard you"
        base = _DONE_LABELS.get(step.kind, step.kind.replace("_", " ").capitalize())
        return base

    def _aggregate_summary(self, rows: list[ActivityStepRow]) -> str:
        # The user message is already on screen; keep the header to actions.
        parts = []
        for row in rows:
            if row.step.kind in {"transcribing", "reviewing"}:
                continue  # the message is on screen; rows show review phases
            parts.append(self._step_summary(row))
        if not parts:
            parts = [self._step_summary(row) for row in rows]
        return " · ".join(parts)

    def _update_header(self) -> None:
        rows = [self._rows[sid] for sid in self._order if sid in self._rows]
        if not rows:
            self._summary_label.setText("")
            self._duration_label.setText("")
            self._duration_label.hide()
            return
        running = [row for row in rows if row.step.running]
        errors = any(row.step.status == "error" for row in rows)
        starts = [row.step.started_at for row in rows]
        ends = [
            row.step.ended_at if row.step.ended_at is not None else time.monotonic()
            for row in rows
        ]
        wall = max(0.0, max(ends) - min(starts)) if starts else 0.0
        if running:
            text = running[-1]._running_text()
            duration = format_duration(wall)
            show_duration = True
            spinner_mode = "spin"
        elif self._turn_complete and self._completed_summary:
            text = self._completed_summary
            duration = format_duration(wall)
            show_duration = len(rows) > 1
            spinner_mode = "error" if errors else "ok"
        else:
            text = self._aggregate_summary(rows)
            duration = format_duration(wall)
            show_duration = len(rows) > 1
            spinner_mode = "error" if errors else "ok"
        if self._summary_label.text() != text:
            self._summary_label.setText(text)
        if self._duration_label.text() != duration:
            self._duration_label.setText(duration)
        self._duration_label.setVisible(show_duration)
        self._summary_spinner.set_mode(spinner_mode)
        state = "running" if running else "finished"
        self._header.setAccessibleName(f"{text}, {state} in {format_duration(wall)}")
        self._header.setAccessibleDescription("Summary of assistant activity steps")

    def _show_content(self) -> None:
        if self._content_shown:
            return
        self._content_shown = True
        self.show()
        self.content_changed.emit(True)

    def _show_hidden(self) -> None:
        if not self._content_shown:
            return
        self._content_shown = False
        self.hide()
        self.content_changed.emit(False)

    def _update_visibility(self) -> None:
        has = bool(self._order)
        content = has and (self.show_completed or self._any_running())
        if not content:
            self._show_hidden()
        elif not self._content_shown:
            self._show_content()

    def _sync_geometry(self) -> None:
        self.updateGeometry()
        layout = self.layout()
        if layout is not None:
            layout.activate()
        parent = self.parentWidget()
        if parent is not None and parent.layout() is not None:
            parent.layout().activate()

    def _on_body_expand_finished(self) -> None:
        if self._target_expanded:
            self._body.setMaximumHeight(QWIDGETSIZE_MAX)
        self._body_anim = None
        self._sync_geometry()

    def _on_body_collapse_finished(self) -> None:
        if not self._target_expanded:
            self._body.setVisible(False)
            self._body.setMaximumHeight(0)
        self._body_anim = None
        self._sync_geometry()


# Backwards-compatible names: older modules/tests import StepStack/StepRow.
StepStack = ActivityTraceWidget
StepRow = ActivityStepRow


class EngineStepTracker:
    """Maps voice-engine event dicts onto an :class:`ActivityTraceWidget`.

    Feed every event from ``Engine.event`` (or a mock stream with the same
    shape) via :meth:`handle`. The tracker keys steps by engine semantics:
    one row per visible action: transcription, initial thinking, each real
    tool call (with the mcplink gateway resolved to the target name), a
    "Reviewing results" row for later rounds, and speech. Internal gateway
    lookups (mcplink search/list/describe) and empty zero-second thinking
    phases are left out. Stray, duplicate or out-of-order events are ignored.
    """

    #: A thinking phase shorter than this with no detail adds no value.
    TRIVIAL_THINKING_S = 0.15

    def __init__(self, stack: ActivityTraceWidget) -> None:
        self._stack = stack
        self._thinking: str | None = None
        self._thinking_kind = "thinking"
        self._transcribing: str | None = None
        self._speaking: str | None = None
        # (step id, target, raw name, call id)
        self._tools: list[tuple[str, str, str, str]] = []
        self._tool_args: dict[str, str] = {}
        self._ignored_calls: set[str] = set()
        self._spoken_text = ""
        self._turn_open = False
        self._turn_had_tool = False
        self._round_had_tool = False
        #: True after a completed response that made a tool call: the model
        #: will answer again, so the trace must stay the same turn.
        self.awaiting_followup = False

    # -- turn lifecycle -----------------------------------------------------
    def reset(self) -> None:
        """Start a fresh turn: drop every row and forget open steps."""
        self._stack.clear()
        self._thinking = None
        self._transcribing = None
        self._speaking = None
        self._tools.clear()
        self._tool_args.clear()
        self._ignored_calls.clear()
        self._spoken_text = ""
        self._turn_open = False
        self._turn_had_tool = False
        self._round_had_tool = False
        self.awaiting_followup = False
        self._thinking_kind = "thinking"

    def abort_open(self) -> None:
        """Close whatever is running as *cancelled* (disconnect / restart)."""
        for sid in (self._thinking, self._transcribing, self._speaking):
            if sid is not None:
                self._stack.step_end(sid, status="cancelled")
        for sid, _target, _raw, _call_id in self._tools:
            self._stack.step_end(sid, status="cancelled")
        self._thinking = None
        self._transcribing = None
        self._speaking = None
        self._tools.clear()
        self._tool_args.clear()
        self._ignored_calls.clear()
        self._turn_open = False
        self._round_had_tool = False
        self.awaiting_followup = False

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
            self._round_had_tool = False
            self.awaiting_followup = False
            self._thinking_kind = "reviewing" if self._turn_had_tool else "thinking"
            self._thinking = self._stack.step_start(kind=self._thinking_kind)
            self._turn_open = True
        elif kind == "assistant_delta":
            self._close_transcribing()
            self._close_thinking("ok")
            self._turn_open = True
        elif kind == "assistant_text":
            self._spoken_text = str(event.get("text") or "")
            if self._speaking is not None:
                self._stack.step_update(self._speaking, detail=self._spoken_text)
        elif kind == "tool_call":
            if not self._turn_open:
                return  # stray call from an older turn
            self._close_transcribing()
            self._close_thinking("ok")
            raw_name = str(event.get("name") or "")
            arguments = str(event.get("arguments") or "")
            call_id = str(event.get("call_id") or "")
            # Hidden gateway lookups keep the follow-up in this turn, but only
            # a real tool call makes the next pass "reviewing results".
            self._round_had_tool = True
            action = self._mcplink_action(raw_name, arguments)
            if action in {"search", "list", "describe"}:
                # Internal tool lookup is plumbing, not a user-visible action.
                if call_id:
                    self._ignored_calls.add(call_id)
                return
            self._turn_had_tool = True
            target = friendly_tool_name(raw_name, arguments)
            sid = self._stack.step_start(
                kind="calling_tool",
                label=tool_action_label(target, arguments),
                tool_name=target,
            )
            self._stack.step_update(sid, detail=self._call_detail(target, arguments))
            self._tool_args[sid] = arguments
            self._tools.append((sid, target, raw_name, call_id))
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
            self._close_thinking(end_status)
            if self._transcribing is not None:
                self._stack.step_end(self._transcribing, status=end_status)
                self._transcribing = None
            if status == "completed":
                # A tool round ends before its tool result arrives. Keep the
                # tool rows open so their result and real duration show up.
                pass
            else:
                for sid, _target, _raw, _call_id in self._tools:
                    self._stack.step_end(sid, status=end_status)
                self._tools.clear()
                self._tool_args.clear()
            if self._speaking is not None:
                self._stack.step_end(self._speaking, status=end_status)
                self._speaking = None
            self.awaiting_followup = bool(status == "completed" and self._round_had_tool)
            self._turn_open = False
            if not self.awaiting_followup:
                self._round_had_tool = False
                self._turn_had_tool = False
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

    # -- helpers -------------------------------------------------------------
    def _close_transcribing(self) -> None:
        if self._transcribing is not None:
            self._stack.step_end(self._transcribing, status="ok")
            self._transcribing = None

    def _close_thinking(self, status: str = "ok") -> None:
        sid = self._thinking
        if sid is None:
            return
        kind = self._thinking_kind
        self._stack.step_end(sid, status=status)
        self._thinking = None
        if kind == "thinking" and status == "ok":
            if self._stack.step_elapsed(sid) < self.TRIVIAL_THINKING_S:
                self._stack.remove_step(sid)

    @staticmethod
    def _mcplink_action(raw_name: str, arguments: str) -> str:
        """Return the mcplink action (search/list/describe/execute), or ''."""
        if str(raw_name or "").strip() != MCP_LINK:
            return ""
        args = str(arguments or "")
        try:
            data = json.loads(args)
            if isinstance(data, dict):
                return str(data.get("action") or "").strip().lower()
        except ValueError:
            pass
        match = re.search(r'"action"\s*:\s*"([^"]*)"?', args)
        return (match.group(1) if match else "").strip().lower()

    def _on_tool_result(self, event: dict[str, Any]) -> None:
        ok = bool(event.get("ok", False))
        preview = str(event.get("status") or "")
        raw_name = str(event.get("name") or "")
        call_id = str(event.get("call_id") or "")
        if call_id and call_id in self._ignored_calls:
            self._ignored_calls.discard(call_id)
            return
        match = self._pop_tool(raw_name, call_id)
        if match is None:
            logger.debug("Tool result ignored (no open step for %r)", raw_name)
            return
        sid, target, _raw, _call_id = match
        arguments = self._tool_args.pop(sid, "")
        if ok:
            self._stack.step_end(
                sid, status="ok", detail=self._result_detail(target, arguments, preview)
            )
        else:
            self._stack.step_end(
                sid, status="error", detail=self._error_detail(target, arguments, preview)
            )

    def _pop_tool(
        self, raw_name: str, call_id: str = ""
    ) -> tuple[str, str, str, str] | None:
        if call_id:
            for index, entry in enumerate(self._tools):
                if entry[3] == call_id:
                    return self._tools.pop(index)
        for index, entry in enumerate(self._tools):
            if entry[2] == raw_name:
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
