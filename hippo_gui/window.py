"""Main PySide6 window for the Hippo desktop GUI (hippo.html styling)."""

from __future__ import annotations

import html
import json
import logging
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from PySide6.QtCore import QEvent, QPoint, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFontMetrics, QGuiApplication, QIcon, QKeySequence, QPainter, QPixmap, QShortcut, QTextOption
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractSpinBox,
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QGraphicsDropShadowEffect,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMainWindow,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizeGrip,
    QSizePolicy,
    QStackedWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from hippo_gui.attachments import (
    MAX_FILES,
    SUPPORTED_SUFFIXES,
    Attachment,
    AttachmentError,
    build_user_prompt,
    load_image_ocr,
    load_text,
    make_attachment,
    meta_label,
    public_meta,
)
from hippo_gui.backend import BackendError, LocalBackend
from hippo_gui.engine import Engine
from hippo_gui.settings import SettingsPage
from hippo_gui.theme import (
    build_stylesheet,
    icon,
    icon_pixmap,
    qcolor,
    mascot_pixmap,
    palette,
)
from hippo_gui.widgets import (
    ApprovalCard,
    Avatar,
    ChatInner,
    ClickableFrame,
    CodeHighlighter,
    ElidedLabel,
    FlowLayout,
    IconButton,
    MascotWidget,
    MiniWave,
    StatusBadge,
    ToastManager,
    ToggleSwitch,
    ToolbarButton,
    ThemedDialog,
    Veil,
    VoiceOrb,
    clear_layout,
    icon_label,
    set_label_icon,
)
from hippo_gui.progress import (
    ActivityTraceWidget,
    EngineStepTracker,
    friendly_tool_name,
    pretty_json,
)
from orchestrator.voice_tools import DENIED_APPROVAL_RESULTS

logger = logging.getLogger(__name__)

VERSION = "v1.4.0"

PIPE_DISPLAY = {
    "whisper-tiny.en": "Whisper-tiny",
    "parakeet-tdt": "Parakeet TDT",
    "parakeet-tdt-0.6b-v3-int8": "Parakeet TDT 0.6B",
    "llama3.2:3b": "Llama 3.2 (3B)",
    "local-qwen35-4b": "Qwen 3.5 4B",
    "piper-en-low": "Piper (en-low)",
    "goonj-1-82M": "Goonj 1 82M",
}

ENGINE_STATES: dict[str, tuple[str, str]] = {
    "starting": ("Starting voice server…", "busy"),
    "connecting": ("Connecting…", "busy"),
    "connected": ("Connected", "ok"),
    "reconnecting": ("Reconnecting…", "busy"),
    "disconnected": ("Disconnected", "bad"),
    "stopped": ("Stopped", "bad"),
}
RECOVERY_HINT = (
    "Run .\\scripts\\stop-all.ps1 then .\\scripts\\start-all.ps1, "
    "or press New chat to reconnect."
)


def _set_prop(widget: QWidget, name: str, value: str) -> None:
    widget.setProperty(name, value)
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)
    widget.update()


def _elide(text: str, font_metrics: QFontMetrics, max_width: int) -> str:
    clean = " ".join(str(text or "").split())
    return font_metrics.elidedText(clean, Qt.TextElideMode.ElideRight, max_width)


def _elide_chars(text: str, max_chars: int) -> str:
    """Backward-compatible char-count elision using the default app font."""
    clean = " ".join(str(text or "").split())
    fm = QFontMetrics(QApplication.font())
    # Approximate pixel budget from average glyph width.
    avg = max(4, fm.horizontalAdvance("x") or 6)
    return fm.elidedText(clean, Qt.TextElideMode.ElideRight, avg * max_chars)


def _format_size(size: int) -> str:
    value = float(max(0, int(size)))
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def _relative_time(value: Any) -> str:
    if not value:
        return "Just now"
    raw = str(value).strip()
    if not raw:
        return "Just now"
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (datetime.now(timezone.utc) - dt).total_seconds()
    except (TypeError, ValueError):
        return "Just now"
    if delta < 45:
        return "Just now"
    if delta < 3600:
        return f"{int(delta // 60)}m ago"
    if delta < 86400:
        return f"{int(delta // 3600)}h ago"
    if delta < 172800:
        return "Yesterday"
    return dt.strftime("%b %d")


class SearchInput(QLineEdit):
    focus_changed = Signal(bool)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFrame(False)

    def focusInEvent(self, event: Any) -> None:  # noqa: N802
        super().focusInEvent(event)
        self.focus_changed.emit(True)

    def focusOutEvent(self, event: Any) -> None:  # noqa: N802
        super().focusOutEvent(event)
        self.focus_changed.emit(False)


class MessageInput(QTextEdit):
    submitted = Signal()
    focus_changed = Signal(bool)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAcceptRichText(False)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.setTabChangesFocus(True)
        self.setFixedHeight(34)
        self.document().setDocumentMargin(2)
        self.textChanged.connect(self._autosize)

    def _autosize(self) -> None:
        doc_h = self.document().documentLayout().documentSize().height()
        height = int(max(34, min(140, doc_h + 12)))
        if height != self.height():
            self.setFixedHeight(height)

    def keyPressEvent(self, event: Any) -> None:  # noqa: N802
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if not (event.modifiers() & Qt.KeyboardModifier.ShiftModifier):
                self.submitted.emit()
                event.accept()
                return
        super().keyPressEvent(event)

    def focusInEvent(self, event: Any) -> None:  # noqa: N802
        super().focusInEvent(event)
        self.focus_changed.emit(True)

    def focusOutEvent(self, event: Any) -> None:  # noqa: N802
        super().focusOutEvent(event)
        self.focus_changed.emit(False)


def make_app_icon() -> QIcon:
    """App icon: the orange & white Hippo cat."""
    app_icon = QIcon()
    for size in (16, 24, 32, 48, 64, 128):
        app_icon.addPixmap(mascot_pixmap(size))
    return app_icon


class MainWindow(QMainWindow):
    """Frameless Hippo window matching hippo.html."""

    attachment_updated = Signal(str)

    def __init__(
        self,
        engine: Engine | None = None,
        backend: LocalBackend | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.engine = engine
        self.backend = backend if backend is not None else LocalBackend()
        self._owns_backend = backend is None

        self.theme = "light" if str(
            self.backend.get_gui_setting("theme", "dark")
        ).lower() == "light" else "dark"

        self.sessions: list[dict[str, Any]] = []
        self._messages: list[dict[str, Any]] = []
        self.active_session_id = ""
        self._sort_newest = True
        self._workspace_path = ""
        self._context_path = ""
        self._attachments: list[Attachment] = []
        self._panel_tab = "files"
        self._trace: dict[str, list[dict[str, Any]]] = {}
        self._trace_call_sessions: dict[str, str] = {}
        self._approvals: dict[str, dict[str, Any]] = {}

        raw_sidebar = self.backend.get_gui_setting("sidebar_open", True)
        if isinstance(raw_sidebar, bool):
            self._sidebar_open = raw_sidebar
        else:
            self._sidebar_open = str(raw_sidebar).strip().lower() not in {
                "0",
                "false",
                "no",
                "off",
                "",
            }
        self._voice_on = bool(self.backend.get_gui_setting("voice_on", True))
        self._auto_submit = bool(self.backend.get_gui_setting("auto_submit", True))
        self._stream_replies = bool(self.backend.get_gui_setting("stream_replies", True))
        self._mic_paused = False
        self._hearing = False
        self._engine_status_text = "Starting voice server…"
        self._engine_status_kind = "busy"
        self._banner_kind = ""
        self._session_seconds = 0
        self._state = "starting"
        self._ready = False
        self._speaking = False
        self._response_active = False
        self._pending_send = False
        self._restarting = False
        self._restart_ready = False
        self._restart_steps_done = False
        self._restart_state: dict[str, Any] | None = None
        self._restart_index = 0
        self._restart_steps: list[str] = []
        self._restart_durations: list[int] = []
        self._last_engine_error = ""
        self._assistant_text = ""
        # Duplicate-assistant guard (issue #32): the last assistant line this
        # response finalized, and whether the guard is still armed. A user
        # event or tool result disarms it so a genuine repeat still saves.
        self._last_finalized_assistant = ""
        self._finalized_guard_valid = False
        self._response_session_id: str | None = None
        self._stream_widget: QWidget | None = None
        self._stream_body: QVBoxLayout | None = None
        self._stream_label: QLabel | None = None
        self._stream_items: list[dict[str, Any]] = []
        self._stream_signature: list[tuple[str, str]] | None = None
        self._active_trace: ActivityTraceWidget | None = None
        self._active_tracker: EngineStepTracker | None = None
        self._trace_turn_closed = True
        self._trace_turn_complete = True
        self._follow_chat = True
        self._programmatic_scroll = False
        self._chat_scroll_positions: dict[str, int] = {}
        self._closing = False
        self._dragging = False
        self._drag_offset = QPoint()
        # Coalesce token deltas so the chat repaints at most ~30 times a second.
        self._stream_timer = QTimer(self)
        self._stream_timer.setSingleShot(True)
        self._stream_timer.setInterval(33)
        self._stream_timer.timeout.connect(self._render_streaming_assistant)

        self.setWindowTitle("Hippo")
        self.setWindowIcon(make_app_icon())
        self.setWindowFlags(
            Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setMinimumSize(920, 600)
        app = QApplication.instance()
        if app is not None:
            avail = app.primaryScreen().availableGeometry()
            w = min(1180, avail.width() - 80)
            h = min(800, avail.height() - 80)
            self.resize(w, h)
            self.move(
                max(0, avail.left() + (avail.width() - w) // 2),
                max(0, avail.top() + (avail.height() - h) // 2),
            )
        else:
            self.resize(1180, 800)

        self.attachment_updated.connect(self._on_attachment_updated)
        self._build_ui()
        self._connect_signals()
        self._load_initial_state()
        self._apply_theme(self.theme)
        self._apply_voice_state(emit_engine=False)
        self._update_engine_ui("Starting voice server…", "busy")

        self._rec_timer = QTimer(self)
        self._rec_timer.setInterval(1000)
        self._rec_timer.timeout.connect(self._tick_recording)
        self._restart_step_timer = QTimer(self)
        self._restart_step_timer.setInterval(550)
        self._restart_step_timer.timeout.connect(self._advance_restart_steps)
        self._restart_timeout = QTimer(self)
        self._restart_timeout.setSingleShot(True)
        self._restart_timeout.timeout.connect(self._restart_timed_out)

        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)
            self._shortcut_new = QShortcut(QKeySequence("Ctrl+N"), self)
            self._shortcut_new.activated.connect(self._new_session)
            self._shortcut_esc = QShortcut(QKeySequence("Escape"), self)
            self._shortcut_esc.activated.connect(self._on_escape)
            # Ctrl+F focuses the chat search; Ctrl+, opens Settings (P4 task 2).
            self._shortcut_search = QShortcut(QKeySequence("Ctrl+F"), self)
            self._shortcut_search.activated.connect(self._focus_search)
            self._shortcut_settings = QShortcut(QKeySequence("Ctrl+Comma"), self)
            self._shortcut_settings.activated.connect(self.open_settings)

        if self.engine is not None:
            self.engine.event.connect(self._on_event)

        self._apply_voice_controls()

    # ==================================================================
    # UI construction
    # ==================================================================
    def _build_ui(self) -> None:
        central = QWidget(self)
        central.setObjectName("centralBase")
        self.setCentralWidget(central)
        self._outer_layout = QVBoxLayout(central)
        self._outer_layout.setContentsMargins(8, 8, 8, 8)
        self._outer_layout.setSpacing(0)

        self.app_frame = QFrame(central)
        self.app_frame.setObjectName("appFrame")
        frame_layout = QVBoxLayout(self.app_frame)
        frame_layout.setContentsMargins(0, 0, 0, 0)
        frame_layout.setSpacing(0)
        self._outer_layout.addWidget(self.app_frame)

        # ---- title bar -------------------------------------------------
        self.titlebar = QFrame(self.app_frame)
        self.titlebar.setObjectName("titlebar")
        self.titlebar.setFixedHeight(42)
        self.titlebar.setCursor(Qt.CursorShape.ArrowCursor)
        self.titlebar.installEventFilter(self)
        tb_layout = QHBoxLayout(self.titlebar)
        tb_layout.setContentsMargins(12, 0, 8, 0)
        tb_layout.setSpacing(8)
        self.sidebar_btn = IconButton(
            "sidebar",
            size=28,
            icon_size=16,
            tooltip="Hide sidebar",
            parent=self.titlebar,
            theme=self.theme,
        )
        tb_layout.addWidget(self.sidebar_btn)
        self._title_mascot = MascotWidget(20, self.titlebar)
        self._title_mascot.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._title_mascot.hide()
        tb_layout.addWidget(self._title_mascot)
        self.title_brand = QLabel("Hippo", self.titlebar)
        self.title_brand.setObjectName("titleBrand")
        self.title_brand.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        tb_layout.addWidget(self.title_brand)
        self.title_sep = QLabel("/", self.titlebar)
        self.title_sep.setObjectName("titleSep")
        self.title_sep.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        tb_layout.addWidget(self.title_sep)
        self.title_crumb = QLabel("New chat", self.titlebar)
        self.title_crumb.setObjectName("titleCrumb")
        self.title_crumb.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        tb_layout.addWidget(self.title_crumb)
        tb_layout.addStretch(1)
        self.title_status = StatusBadge(
            "Starting…", "busy", self.titlebar, theme=self.theme, clickable=True, plain=True
        )
        tb_layout.addWidget(self.title_status, 0, Qt.AlignmentFlag.AlignVCenter)
        title_divider = QFrame(self.titlebar)
        title_divider.setObjectName("tbDivider")
        tb_layout.addWidget(title_divider, 0, Qt.AlignmentFlag.AlignVCenter)
        self._win_buttons: list[tuple[QPushButton, str]] = []
        self._min_btn = self._win_button("minimize", "winBtn", "Minimize", self.showMinimized)
        self._max_btn = self._win_button(
            "maximize", "winBtn", "Maximize", self._toggle_maximize
        )
        self._close_btn = self._win_button("close", "winClose", "Close", self.close)
        for button in (self._min_btn, self._max_btn, self._close_btn):
            tb_layout.addWidget(button)
        frame_layout.addWidget(self.titlebar)

        # ---- main area (sidebar + content, settings overlays it) ------
        self.main_area = QWidget(self.app_frame)
        self.main_area.setObjectName("mainArea")
        main_layout = QHBoxLayout(self.main_area)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)
        frame_layout.addWidget(self.main_area, 1)

        self._build_sidebar(main_layout)
        self._build_content(main_layout)

        self.settings_page = SettingsPage(self.backend, self.app_frame)
        self.settings_page.setGeometry(self.app_frame.rect())
        self.settings_page.hide()
        # Wire the live engine so the Engine page can show port/PID/paths/error.
        self.settings_page._engine_ref = self.engine

        self.veil = Veil(self.app_frame, self.theme)
        self.veil.setGeometry(self.app_frame.rect())
        self.veil.hide()

        self.toast_manager = ToastManager(self)

        self.grip = QSizeGrip(self.app_frame)
        self.grip.setStyleSheet("background: transparent; width: 16px; height: 16px;")
        self.grip.setFixedSize(16, 16)
        self.grip.raise_()

    def _win_button(
        self, icon_name: str, object_name: str, tooltip: str, slot: Any
    ) -> QPushButton:
        button = QPushButton(self.titlebar)
        button.setObjectName(object_name)
        button.setFixedSize(38, 28)
        button.setIconSize(QSize(11, 11))
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        button.setToolTip(tooltip)
        button.clicked.connect(slot)
        self._win_buttons.append((button, icon_name))
        return button

    def _build_sidebar(self, main_layout: QHBoxLayout) -> None:
        self._welcome_icons: list[tuple[QLabel, str, str, int]] = []
        sidebar = QFrame(self.main_area)
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(264)
        sidebar.setVisible(self._sidebar_open)
        self.sidebar = sidebar
        sidebar_layout = QVBoxLayout(sidebar)
        sidebar_layout.setContentsMargins(0, 0, 0, 0)
        sidebar_layout.setSpacing(0)

        # top block: brand, new chat, workspace, search
        top = QWidget(sidebar)
        top_layout = QVBoxLayout(top)
        top_layout.setContentsMargins(12, 12, 12, 8)
        top_layout.setSpacing(10)

        brand = QWidget(top)
        brand_layout = QHBoxLayout(brand)
        brand_layout.setContentsMargins(2, 0, 2, 2)
        brand_layout.setSpacing(10)
        brand_layout.addWidget(
            Avatar(30, 20, object_name="avatarLg", parent=brand),
            0,
            Qt.AlignmentFlag.AlignVCenter,
        )
        title_row = QHBoxLayout()
        title_row.setSpacing(5)
        title = QLabel("Hippo", brand)
        title.setObjectName("brandTitle")
        ver = QLabel(VERSION, brand)
        ver.setObjectName("brandVer")
        title_row.addWidget(title, 0, Qt.AlignmentFlag.AlignBaseline)
        title_row.addWidget(ver, 0, Qt.AlignmentFlag.AlignBaseline)
        title_row.addStretch(1)
        brand_layout.addLayout(title_row, 1)
        top_layout.addWidget(brand)

        self.new_session_btn = QPushButton(top)
        self.new_session_btn.setObjectName("newSession")
        self.new_session_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.new_session_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.new_session_btn.setToolTip("New chat (Ctrl+N)")
        btn_layout = QHBoxLayout(self.new_session_btn)
        btn_layout.setContentsMargins(12, 8, 10, 8)
        btn_layout.setSpacing(8)
        plus = icon_label("plus", self.theme, size=14, color_key="accent")
        plus.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._welcome_icons.append((plus, "plus", "accent", 14))
        btn_layout.addWidget(plus, 0, Qt.AlignmentFlag.AlignVCenter)
        btn_text = QLabel("New chat", self.new_session_btn)
        btn_text.setObjectName("newSessionText")
        btn_text.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        btn_layout.addWidget(btn_text, 0, Qt.AlignmentFlag.AlignVCenter)
        btn_layout.addStretch(1)
        kbd = QLabel("Ctrl N", self.new_session_btn)
        kbd.setObjectName("kbdChip")
        kbd.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        btn_layout.addWidget(kbd, 0, Qt.AlignmentFlag.AlignVCenter)
        top_layout.addWidget(self.new_session_btn)

        # workspace selector
        self.workspace_box = ClickableFrame(top)
        self.workspace_box.setObjectName("workspaceBox")
        wb_layout = QHBoxLayout(self.workspace_box)
        wb_layout.setContentsMargins(10, 7, 8, 7)
        wb_layout.setSpacing(8)
        self.workspace_icon = icon_label("folder_open", self.theme, size=13, color_key="text_faint")
        wb_layout.addWidget(self.workspace_icon, 0, Qt.AlignmentFlag.AlignVCenter)
        self.workspace_name = QLabel("No workspace", self.workspace_box)
        self.workspace_name.setObjectName("wsName")
        wb_layout.addWidget(self.workspace_name, 1, Qt.AlignmentFlag.AlignVCenter)
        self.workspace_sub = QLabel("", self.workspace_box)
        self.workspace_sub.setObjectName("wsSub")
        self.workspace_sub.hide()
        self.workspace_chevron = icon_label(
            "chevron", self.theme, size=11, color_key="text_faint"
        )
        wb_layout.addWidget(self.workspace_chevron, 0, Qt.AlignmentFlag.AlignVCenter)
        top_layout.addWidget(self.workspace_box)

        # search box
        self.search_box = QFrame(top)
        self.search_box.setObjectName("searchBox")
        sb_layout = QHBoxLayout(self.search_box)
        sb_layout.setContentsMargins(10, 7, 10, 7)
        sb_layout.setSpacing(7)
        sb_layout.addWidget(icon_label("search", self.theme, size=13, color_key="text_faint"))
        self.search_input = SearchInput(self.search_box)
        self.search_input.setObjectName("searchInput")
        self.search_input.setPlaceholderText("Search chats…")
        self.search_input.focus_changed.connect(
            lambda focused: _set_prop(self.search_box, "focused", "true" if focused else "false")
        )
        sb_layout.addWidget(self.search_input, 1)
        self.search_clear_btn = IconButton(
            "close",
            size=18,
            icon_size=9,
            tooltip="Clear search",
            parent=self.search_box,
            theme=self.theme,
        )
        self.search_clear_btn.hide()
        sb_layout.addWidget(self.search_clear_btn)
        top_layout.addWidget(self.search_box)

        # search scope + sort row
        scope_row = QWidget(top)
        scope_layout = QHBoxLayout(scope_row)
        scope_layout.setContentsMargins(2, 0, 2, 0)
        scope_layout.setSpacing(6)
        self.search_all_messages = QCheckBox("All messages", scope_row)
        self.search_all_messages.setObjectName("searchAll")
        self.search_all_messages.setToolTip(
            "Search the text of every chat message on this computer"
        )
        self.search_all_messages.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        scope_layout.addWidget(self.search_all_messages)
        scope_layout.addStretch(1)
        self.sort_btn = QPushButton("↕  Newest", scope_row)
        self.sort_btn.setObjectName("sortChip")
        self.sort_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.sort_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.sort_btn.setToolTip("Sort chats")
        scope_layout.addWidget(self.sort_btn)
        top_layout.addWidget(scope_row)
        sidebar_layout.addWidget(top)

        # session list
        self.session_scroll = QScrollArea(sidebar)
        self.session_scroll.setObjectName("sessionScroll")
        self.session_scroll.setWidgetResizable(True)
        self.session_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.session_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.session_inner = QWidget()
        self.session_inner.setObjectName("sessionInner")
        self.session_layout = QVBoxLayout(self.session_inner)
        self.session_layout.setContentsMargins(10, 2, 10, 10)
        self.session_layout.setSpacing(2)
        self.session_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.session_scroll.setWidget(self.session_inner)
        sidebar_layout.addWidget(self.session_scroll, 1)

        # active pipeline footer
        footer = QWidget(sidebar)
        footer_layout = QVBoxLayout(footer)
        footer_layout.setContentsMargins(0, 0, 0, 0)
        footer_layout.setSpacing(0)
        footer_sep = QFrame(footer)
        footer_sep.setObjectName("hsep")
        footer_sep.setFixedHeight(1)
        footer_layout.addWidget(footer_sep)
        pipe_wrap = QWidget(footer)
        pipe_wrap_layout = QVBoxLayout(pipe_wrap)
        pipe_wrap_layout.setContentsMargins(10, 10, 10, 10)
        pipe_wrap_layout.setSpacing(0)
        self.pipeline_box = ClickableFrame(pipe_wrap)
        self.pipeline_box.setObjectName("pipelineBox")
        self.pipeline_box.setToolTip("Open the Pipeline settings")
        pb_layout = QVBoxLayout(self.pipeline_box)
        pb_layout.setContentsMargins(10, 10, 10, 10)
        pb_layout.setSpacing(5)
        pb_head = QHBoxLayout()
        pb_head.setSpacing(6)
        pb_title = QLabel("ACTIVE PIPELINE", self.pipeline_box)
        pb_title.setObjectName("pbTitle")
        pb_head.addWidget(pb_title)
        pb_head.addStretch(1)
        self.pb_wave = MiniWave(self.pipeline_box, theme=self.theme)
        pb_head.addWidget(self.pb_wave, 0, Qt.AlignmentFlag.AlignVCenter)
        pb_layout.addLayout(pb_head)
        self.pb_line1 = ElidedLabel("—", self.pipeline_box)
        self.pb_line1.setObjectName("pbLine1")
        self.pb_line2 = ElidedLabel("—", self.pipeline_box)
        self.pb_line2.setObjectName("pbLine1")
        self.pb_line3 = ElidedLabel("—", self.pipeline_box)
        self.pb_line3.setObjectName("pbLine2")
        pb_layout.addWidget(self.pb_line1)
        pb_layout.addWidget(self.pb_line2)
        pb_layout.addWidget(self.pb_line3)
        self.pb_rows = {"stt": self.pb_line1, "llm": self.pb_line2, "tts": self.pb_line3}
        pipe_wrap_layout.addWidget(self.pipeline_box)
        footer_layout.addWidget(pipe_wrap)
        sidebar_layout.addWidget(footer)

        main_layout.addWidget(sidebar)

    def _build_content(self, main_layout: QHBoxLayout) -> None:
        content = QWidget(self.main_area)
        content.setObjectName("content")
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(0)
        main_layout.addWidget(content, 1)

        # ---- tab bar ---------------------------------------------------
        tabbar = QFrame(content)
        tabbar.setObjectName("tabbar")
        tabbar.setFixedHeight(46)
        tab_layout = QHBoxLayout(tabbar)
        tab_layout.setContentsMargins(12, 0, 12, 0)
        tab_layout.setSpacing(2)

        self.tabs_scroll = QScrollArea(tabbar)
        self.tabs_scroll.setObjectName("tabsScroll")
        self.tabs_scroll.setWidgetResizable(True)
        self.tabs_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.tabs_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.tabs_scroll.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.tabs_inner = QWidget()
        self.tabs_inner.setObjectName("tabsInner")
        self.tabs_layout = QHBoxLayout(self.tabs_inner)
        self.tabs_layout.setContentsMargins(0, 0, 0, 0)
        self.tabs_layout.setSpacing(4)
        self.tabs_layout.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )
        self.tabs_scroll.setWidget(self.tabs_inner)
        tab_layout.addWidget(self.tabs_scroll, 1)
        self.tabs_scroll.horizontalScrollBar().valueChanged.connect(
            lambda _v: self._update_tab_scroll_buttons()
        )
        self.tabs_scroll.viewport().installEventFilter(self)

        # Tab overflow scroll buttons (shown when tabs exceed the bar width).
        p0 = palette(self.theme)
        self.tab_scroll_left = QPushButton(tabbar)
        self.tab_scroll_left.setObjectName("tabScrollBtn")
        self.tab_scroll_left.setFixedSize(24, 28)
        self.tab_scroll_left.setIconSize(QSize(11, 11))
        self.tab_scroll_left.setIcon(icon("chevron_left", p0["text_faint"], 11))
        self.tab_scroll_left.setCursor(Qt.CursorShape.PointingHandCursor)
        self.tab_scroll_left.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.tab_scroll_left.setToolTip("Scroll tabs left")
        self.tab_scroll_left.clicked.connect(lambda: self._scroll_tabs(-1))
        self.tab_scroll_left.hide()
        self.tab_scroll_right = QPushButton(tabbar)
        self.tab_scroll_right.setObjectName("tabScrollBtn")
        self.tab_scroll_right.setFixedSize(24, 28)
        self.tab_scroll_right.setIconSize(QSize(11, 11))
        self.tab_scroll_right.setIcon(icon("chevron_right", p0["text_faint"], 11))
        self.tab_scroll_right.setCursor(Qt.CursorShape.PointingHandCursor)
        self.tab_scroll_right.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.tab_scroll_right.setToolTip("Scroll tabs right")
        self.tab_scroll_right.clicked.connect(lambda: self._scroll_tabs(1))
        self.tab_scroll_right.hide()
        tab_layout.addWidget(self.tab_scroll_left, 0, Qt.AlignmentFlag.AlignVCenter)
        tab_layout.addWidget(self.tab_scroll_right, 0, Qt.AlignmentFlag.AlignVCenter)

        tb_right = QFrame(tabbar)
        tb_right.setObjectName("tbRight")
        tb_right_layout = QHBoxLayout(tb_right)
        tb_right_layout.setContentsMargins(8, 0, 0, 0)
        tb_right_layout.setSpacing(2)
        tb_right_layout.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        self.trace_btn = ToolbarButton(
            "activity", "Trace", tooltip="Tool trace", parent=tb_right, theme=self.theme
        )
        self.files_btn = ToolbarButton(
            "folder_open", "Files", tooltip="Workspace files", parent=tb_right, theme=self.theme
        )
        self.ctx_panel_btn = ToolbarButton(
            "layers", "Context", tooltip="Chat context", parent=tb_right, theme=self.theme
        )
        tb_divider = QFrame(tb_right)
        tb_divider.setObjectName("tbDivider")
        self.settings_btn = IconButton(
            "gear", size=28, icon_size=16, tooltip="Open Settings", parent=tb_right, theme=self.theme
        )
        self.theme_btn = IconButton(
            "sun" if self.theme == "light" else "moon",
            size=28,
            icon_size=16,
            tooltip="Switch to dark theme" if self.theme == "light" else "Switch to light theme",
            parent=tb_right,
            theme=self.theme,
        )
        tb_right_layout.addWidget(self.trace_btn)
        tb_right_layout.addWidget(self.files_btn)
        tb_right_layout.addWidget(self.ctx_panel_btn)
        tb_right_layout.addSpacing(4)
        tb_right_layout.addWidget(tb_divider, 0, Qt.AlignmentFlag.AlignVCenter)
        tb_right_layout.addSpacing(4)
        tb_right_layout.addWidget(self.settings_btn)
        tb_right_layout.addWidget(self.theme_btn)
        self.new_tab_btn = IconButton(
            "plus",
            size=28,
            icon_size=14,
            tooltip="New chat tab (Ctrl+N)",
            parent=tabbar,
            theme=self.theme,
        )
        self.new_tab_btn.clicked.connect(self._new_session)
        tab_layout.addWidget(tb_right)
        content_layout.addWidget(tabbar)

        # Status banner: shows only when the engine stops or reconnects.
        self.status_banner = QFrame(content)
        self.status_banner.setObjectName("statusBanner")
        banner_layout = QHBoxLayout(self.status_banner)
        banner_layout.setContentsMargins(14, 8, 8, 8)
        banner_layout.setSpacing(9)
        self.status_banner_icon = icon_label(
            "alert", self.theme, size=14, color_key="red"
        )
        self.status_banner_icon.hide()
        banner_layout.addWidget(self.status_banner_icon, 0, Qt.AlignmentFlag.AlignVCenter)
        self.status_banner_label = QLabel("", self.status_banner)
        self.status_banner_label.setObjectName("statusBannerText")
        self.status_banner_label.setWordWrap(True)
        banner_layout.addWidget(self.status_banner_label, 1)
        self.status_banner_btn = QPushButton("Open Engine", self.status_banner)
        self.status_banner_btn.setObjectName("bannerLink")
        self.status_banner_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.status_banner_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.status_banner_btn.clicked.connect(lambda: self.open_settings("engine"))
        banner_layout.addWidget(self.status_banner_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self.status_banner_close_btn = IconButton(
            "close",
            size=24,
            icon_size=11,
            tooltip="Dismiss",
            parent=self.status_banner,
            theme=self.theme,
        )
        self.status_banner_close_btn.clicked.connect(self._hide_status_banner)
        banner_layout.addWidget(
            self.status_banner_close_btn, 0, Qt.AlignmentFlag.AlignVCenter
        )
        self.status_banner.hide()
        content_layout.addWidget(self.status_banner)

        # ---- body row (chat column + context panel) --------------------
        self.body_row = QWidget(content)
        body_layout = QHBoxLayout(self.body_row)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(0)
        self.chat_column = QWidget(self.body_row)
        self.chat_column.setObjectName("chatColumn")
        column_layout = QVBoxLayout(self.chat_column)
        column_layout.setContentsMargins(0, 0, 0, 0)
        column_layout.setSpacing(0)
        body_layout.addWidget(self.chat_column, 1)
        self.context_panel = self._build_context_panel(self.body_row)
        self.context_panel.hide()
        body_layout.addWidget(self.context_panel)
        content_layout.addWidget(self.body_row, 1)

        # ---- chat area -------------------------------------------------
        self.chat_stack = QStackedWidget(self.chat_column)
        self.chat_stack.setObjectName("chatStack")
        column_layout.addWidget(self.chat_stack, 1)

        self.empty_page = QWidget(self.chat_stack)
        self.empty_page.setObjectName("emptyPage")
        empty_layout = QVBoxLayout(self.empty_page)
        empty_layout.setContentsMargins(24, 24, 24, 28)
        empty_layout.setSpacing(0)
        empty_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_content = QWidget(self.empty_page)
        self.empty_content.setObjectName("emptyPage")
        self.empty_content.setMaximumWidth(720)
        welcome = QVBoxLayout(self.empty_content)
        welcome.setContentsMargins(0, 0, 0, 8)
        welcome.setSpacing(0)
        welcome.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        self.hero_orb = VoiceOrb(
            self.empty_content, size=124, theme=self.theme, state="connecting"
        )
        welcome.addWidget(self.hero_orb, 0, Qt.AlignmentFlag.AlignHCenter)
        welcome.addSpacing(6)
        self.empty_title = QLabel("How can I help?", self.empty_content)
        self.empty_title.setObjectName("welcomeTitle")
        self.empty_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        welcome.addWidget(self.empty_title, 0, Qt.AlignmentFlag.AlignHCenter)
        welcome.addSpacing(22)
        self._welcome_icons: list[tuple[QLabel, str, str, int]] = list(
            getattr(self, "_welcome_icons", [])
        )
        suggest_grid = QGridLayout()
        suggest_grid.setContentsMargins(0, 0, 0, 0)
        suggest_grid.setHorizontalSpacing(12)
        suggest_grid.setVerticalSpacing(12)
        self._suggest_cards: list[ClickableFrame] = []
        suggestions = (
            (
                "Summarize Q4 notes",
                "Search local FTS5 index & highlight key takeaways",
                "file_text",
                "Summarize my notes for Q4.",
            ),
            (
                "Draft email to Sam",
                "Review recipient and subject before sending",
                "mail",
                "Draft an email to Sam.",
            ),
            (
                "Check recent expenses",
                "Monthly local spending summary by category",
                "wallet",
                "Check my recent expenses.",
            ),
            (
                "Write a Python snippet",
                "Clean syntax-highlighted helper code block",
                "code",
                "Write a Python snippet.",
            ),
        )
        for index, (title, sub_text, icon_name, prompt) in enumerate(suggestions):
            card = ClickableFrame(self.empty_content)
            card.setObjectName("suggestCard")
            card.setMinimumHeight(74)
            card.setToolTip(prompt)
            card_layout = QVBoxLayout(card)
            card_layout.setContentsMargins(14, 12, 14, 12)
            card_layout.setSpacing(5)
            head_row = QHBoxLayout()
            head_row.setContentsMargins(0, 0, 0, 0)
            head_row.setSpacing(8)
            suggest_icon = icon_label(
                icon_name, self.theme, size=16, color_key="accent"
            )
            self._welcome_icons.append((suggest_icon, icon_name, "accent", 16))
            head_row.addWidget(suggest_icon, 0, Qt.AlignmentFlag.AlignVCenter)
            title_label = QLabel(title, card)
            title_label.setObjectName("suggestTitle")
            head_row.addWidget(title_label, 1, Qt.AlignmentFlag.AlignVCenter)
            card_layout.addLayout(head_row)
            sub_label = QLabel(sub_text, card)
            sub_label.setObjectName("suggestSub")
            sub_label.setWordWrap(True)
            card_layout.addWidget(sub_label)
            card.clicked.connect(lambda p=prompt: self._use_suggestion(p))
            suggest_grid.addWidget(card, index // 2, index % 2)
            self._suggest_cards.append(card)
        suggest_grid.setColumnStretch(0, 1)
        suggest_grid.setColumnStretch(1, 1)
        welcome.addLayout(suggest_grid)
        empty_layout.addWidget(self.empty_content, 0, Qt.AlignmentFlag.AlignHCenter)
        self.chat_stack.addWidget(self.empty_page)

        self.chat_scroll = QScrollArea(self.chat_stack)
        self.chat_scroll.setObjectName("chatScroll")
        self.chat_scroll.setWidgetResizable(True)
        self.chat_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.chat_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.chat_inner = ChatInner()
        self.chat_inner.setObjectName("chatInner")
        self.chat_layout = QVBoxLayout(self.chat_inner)
        self.chat_layout.setContentsMargins(24, 24, 24, 48)
        self.chat_layout.setSpacing(20)
        self.chat_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.chat_scroll.setWidget(self.chat_inner)
        self.chat_stack.addWidget(self.chat_scroll)
        self.chat_stack.setCurrentWidget(self.empty_page)
        # Floating button shown only when the user has scrolled away from the
        # bottom while new content is arriving.
        self.jump_btn = QPushButton("↓  Jump to latest", self.chat_scroll.viewport())
        self.jump_btn.setObjectName("jumpLatest")
        self.jump_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.jump_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.jump_btn.setToolTip("Scroll to the newest message")
        self.jump_btn.clicked.connect(self._jump_to_latest)
        self.jump_btn.hide()
        chat_bar = self.chat_scroll.verticalScrollBar()
        chat_bar.valueChanged.connect(self._on_chat_scroll_value)
        chat_bar.rangeChanged.connect(self._on_chat_range_changed)
        self.chat_scroll.viewport().installEventFilter(self)

        # ---- composer --------------------------------------------------
        self.input_zone = QFrame(self.chat_column)
        self.input_zone.setObjectName("inputZone")
        zone_layout = QVBoxLayout(self.input_zone)
        zone_layout.setContentsMargins(20, 8, 20, 12)
        zone_layout.setSpacing(0)

        comp_center = QWidget(self.input_zone)
        comp_center.setMaximumWidth(780)
        comp_center.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        comp_center_layout = QVBoxLayout(comp_center)
        comp_center_layout.setContentsMargins(0, 0, 0, 0)
        comp_center_layout.setSpacing(0)

        self.composer = QFrame(comp_center)
        self.composer.setObjectName("composer")
        self.composer.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        self._composer_shadow = QGraphicsDropShadowEffect(self.composer)
        self._composer_shadow.setBlurRadius(30)
        self._composer_shadow.setOffset(0, 10)
        self._composer_shadow.setColor(self._shadow_color(alpha_dark=110, alpha_light=40))
        self.composer.setGraphicsEffect(self._composer_shadow)
        comp_layout = QVBoxLayout(self.composer)
        comp_layout.setContentsMargins(10, 10, 10, 10)
        comp_layout.setSpacing(0)

        top_row = QHBoxLayout()
        top_row.setContentsMargins(2, 0, 2, 8)
        top_row.setSpacing(8)
        self.mic_btn = QPushButton(self.composer)
        self.mic_btn.setObjectName("micBtn")
        self.mic_btn.setFixedSize(30, 30)
        self.mic_btn.setIconSize(QSize(15, 15))
        self.mic_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.mic_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.mic_btn.setToolTip("Pause mic (Space)")
        top_row.addWidget(self.mic_btn)

        self.listen_pill = QFrame(self.composer)
        self.listen_pill.setObjectName("listenPill")
        pill_layout = QHBoxLayout(self.listen_pill)
        pill_layout.setContentsMargins(2, 0, 2, 0)
        pill_layout.setSpacing(7)
        self.composer_orb = VoiceOrb(
            self.listen_pill, size=18, theme=self.theme, state="connecting"
        )
        pill_layout.addWidget(self.composer_orb, 0, Qt.AlignmentFlag.AlignVCenter)
        self.listen_label = QLabel("Listening", self.listen_pill)
        self.listen_label.setObjectName("listenLabel")
        pill_layout.addWidget(self.listen_label)
        self.listen_time = QLabel("", self.listen_pill)
        self.listen_time.setObjectName("listenTime")
        self.listen_time.hide()
        pill_layout.addWidget(self.listen_time)
        top_row.addWidget(self.listen_pill)

        top_row.addStretch(1)
        self.bolt_icon = icon_label(
            "bolt", self.theme, size=12, color_key="accent", fill=True
        )
        self.bolt_icon.hide()
        top_row.addWidget(self.bolt_icon)
        self.auto_label = QLabel("Auto-Submit", self.composer)
        self.auto_label.setObjectName("autoLabel")
        top_row.addWidget(self.auto_label)
        self.auto_toggle = ToggleSwitch(
            self.composer, small=True, checked=self._auto_submit, theme=self.theme
        )
        top_row.addWidget(self.auto_toggle)
        comp_layout.addLayout(top_row)

        comp_sep = QFrame(self.composer)
        comp_sep.setObjectName("composerDivider")
        comp_sep.setFixedHeight(1)
        comp_layout.addWidget(comp_sep)

        self.attach_bar = QWidget(self.composer)
        self.attach_bar.setObjectName("attachBar")
        bar_policy = self.attach_bar.sizePolicy()
        bar_policy.setHeightForWidth(True)
        bar_policy.setVerticalPolicy(QSizePolicy.Policy.Minimum)
        self.attach_bar.setSizePolicy(bar_policy)
        self.attach_flow = FlowLayout(self.attach_bar, margin=0, spacing=6)
        self.attach_bar.hide()
        comp_layout.addWidget(self.attach_bar)

        input_row = QHBoxLayout()
        input_row.setContentsMargins(0, 8, 0, 0)
        input_row.setSpacing(6)
        self.attach_btn = IconButton(
            "attach", size=30, icon_size=17, tooltip="Attach file", parent=self.composer, theme=self.theme
        )
        input_row.addWidget(self.attach_btn, 0, Qt.AlignmentFlag.AlignBottom)
        self.msg_input = MessageInput(self.composer)
        self.msg_input.setObjectName("msgInput")
        self.msg_input.setPlaceholderText("Message Hippo or speak naturally…")
        self.msg_input.focus_changed.connect(
            lambda focused: _set_prop(self.composer, "focused", "true" if focused else "false")
        )
        input_row.addWidget(self.msg_input, 1, Qt.AlignmentFlag.AlignBottom)
        self.stop_btn = QPushButton(self.composer)
        self.stop_btn.setObjectName("stopBtn")
        self.stop_btn.setFixedSize(36, 36)
        self.stop_btn.setIconSize(QSize(14, 14))
        self.stop_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.stop_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.stop_btn.setToolTip("Stop generating")
        self.stop_btn.clicked.connect(self._cancel_current_response)
        self.stop_btn.hide()
        input_row.addWidget(self.stop_btn, 0, Qt.AlignmentFlag.AlignBottom)
        self.send_btn = QPushButton(self.composer)
        self.send_btn.setObjectName("sendBtn")
        self.send_btn.setFixedSize(36, 36)
        self.send_btn.setIconSize(QSize(17, 17))
        self.send_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.send_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.send_btn.setToolTip("Send message")
        input_row.addWidget(self.send_btn, 0, Qt.AlignmentFlag.AlignBottom)
        comp_layout.addLayout(input_row)

        comp_center_layout.addWidget(self.composer)

        hint_row = QWidget(comp_center)
        hint_layout = QHBoxLayout(hint_row)
        hint_layout.setContentsMargins(8, 8, 8, 0)
        hint_layout.setSpacing(8)
        self.input_hint = QLabel(
            "Enter to send · Shift+Enter newline · Space to pause mic",
            hint_row,
        )
        self.input_hint.setObjectName("inputHint")
        hint_layout.addWidget(self.input_hint)
        hint_layout.addStretch(1)
        self.input_hint_right = QLabel("Runs locally on this device", hint_row)
        self.input_hint_right.setObjectName("inputHint")
        hint_layout.addWidget(self.input_hint_right)
        comp_center_layout.addWidget(hint_row)

        zone_wrap = QHBoxLayout()
        zone_wrap.setContentsMargins(0, 0, 0, 0)
        zone_wrap.setSpacing(0)
        zone_wrap.addStretch(1)
        zone_wrap.addWidget(comp_center, 20)
        zone_wrap.addStretch(1)
        zone_layout.addLayout(zone_wrap)

        column_layout.addWidget(self.input_zone)

        # File drops work anywhere in the window (chat, composer, sidebar).
        self.setAcceptDrops(True)
        self.chat_scroll.viewport().setAcceptDrops(True)
        for target in (self.main_area, self.chat_column, self.composer, self.msg_input):
            target.setAcceptDrops(True)
            target.installEventFilter(self)

    def _build_context_panel(self, parent: QWidget) -> QFrame:
        """Right-side drawer with Files, Trace and Context tabs (mockup 320px)."""
        panel = QFrame(parent)
        panel.setObjectName("contextPanel")
        panel.setFixedWidth(320)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        head_wrap = QWidget(panel)
        head_wrap_layout = QHBoxLayout(head_wrap)
        head_wrap_layout.setContentsMargins(12, 10, 10, 10)
        head_wrap_layout.setSpacing(8)
        seg_tabs = QFrame(head_wrap)
        seg_tabs.setObjectName("segTabs")
        seg_layout = QHBoxLayout(seg_tabs)
        seg_layout.setContentsMargins(2, 2, 2, 2)
        seg_layout.setSpacing(2)
        self.ctx_tab_files = QPushButton("Files", seg_tabs)
        self.ctx_tab_files.setObjectName("ctxTab")
        self.ctx_tab_files.setIcon(icon("folder_open", palette(self.theme)["text_faint"], 13))
        self.ctx_tab_files.setIconSize(QSize(13, 13))
        self.ctx_tab_files.setCursor(Qt.CursorShape.PointingHandCursor)
        self.ctx_tab_files.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.ctx_tab_files.setProperty("active", "true")
        self.ctx_tab_trace = QPushButton("Trace", seg_tabs)
        self.ctx_tab_trace.setObjectName("ctxTab")
        self.ctx_tab_trace.setIcon(icon("activity", palette(self.theme)["text_faint"], 13))
        self.ctx_tab_trace.setIconSize(QSize(13, 13))
        self.ctx_tab_trace.setCursor(Qt.CursorShape.PointingHandCursor)
        self.ctx_tab_trace.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.ctx_tab_trace.setProperty("active", "false")
        self.ctx_tab_context = QPushButton("Context", seg_tabs)
        self.ctx_tab_context.setObjectName("ctxTab")
        self.ctx_tab_context.setIcon(icon("layers", palette(self.theme)["text_faint"], 13))
        self.ctx_tab_context.setIconSize(QSize(13, 13))
        self.ctx_tab_context.setCursor(Qt.CursorShape.PointingHandCursor)
        self.ctx_tab_context.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.ctx_tab_context.setProperty("active", "false")
        seg_layout.addWidget(self.ctx_tab_files, 1)
        seg_layout.addWidget(self.ctx_tab_trace, 1)
        seg_layout.addWidget(self.ctx_tab_context, 1)
        head_wrap_layout.addWidget(seg_tabs, 1)
        self.ctx_close_btn = IconButton(
            "close", size=26, icon_size=14, tooltip="Close drawer", parent=head_wrap, theme=self.theme
        )
        head_wrap_layout.addWidget(self.ctx_close_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(head_wrap)

        # -------- files page --------
        self.ctx_files_page = QWidget(panel)
        files_layout = QVBoxLayout(self.ctx_files_page)
        files_layout.setContentsMargins(14, 2, 14, 14)
        files_layout.setSpacing(8)
        files_head = QHBoxLayout()
        files_head.setSpacing(6)
        files_title = QLabel("WORKSPACE", self.ctx_files_page)
        files_title.setObjectName("ctxHeading")
        files_head.addWidget(files_title)
        files_head.addStretch(1)
        self.ctx_hippo_badge = QLabel("HIPPO.md", self.ctx_files_page)
        self.ctx_hippo_badge.setObjectName("hippoCardText")
        self.ctx_hippo_badge.hide()
        files_head.addWidget(self.ctx_hippo_badge)
        files_layout.addLayout(files_head)
        self.ctx_path_bar = QFrame(self.ctx_files_page)
        self.ctx_path_bar.setObjectName("ctxPathBar")
        path_bar_layout = QHBoxLayout(self.ctx_path_bar)
        path_bar_layout.setContentsMargins(4, 4, 8, 4)
        path_bar_layout.setSpacing(4)
        self.ctx_up_btn = IconButton(
            "corner_left_up", size=22, icon_size=13, tooltip="Up one folder", parent=self.ctx_path_bar, theme=self.theme
        )
        path_bar_layout.addWidget(self.ctx_up_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self.ctx_path = QLabel("No folder chosen", self.ctx_path_bar)
        self.ctx_path.setObjectName("ctxPath")
        self.ctx_path.setWordWrap(False)
        path_bar_layout.addWidget(self.ctx_path, 1, Qt.AlignmentFlag.AlignVCenter)
        files_layout.addWidget(self.ctx_path_bar)
        self.ctx_scroll = QScrollArea(self.ctx_files_page)
        self.ctx_scroll.setObjectName("ctxScroll")
        self.ctx_scroll.setWidgetResizable(True)
        self.ctx_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.ctx_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.ctx_inner = QWidget()
        self.ctx_inner.setObjectName("ctxInner")
        self.ctx_layout = QVBoxLayout(self.ctx_inner)
        self.ctx_layout.setContentsMargins(0, 2, 0, 2)
        self.ctx_layout.setSpacing(1)
        self.ctx_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.ctx_scroll.setWidget(self.ctx_inner)
        files_layout.addWidget(self.ctx_scroll, 1)
        footer = QHBoxLayout()
        footer.setSpacing(6)
        self.ctx_change_btn = QPushButton("Choose folder", self.ctx_files_page)
        self.ctx_change_btn.setObjectName("ctxBtn")
        self.ctx_change_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.ctx_change_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.ctx_clear_btn = QPushButton("Clear", self.ctx_files_page)
        self.ctx_clear_btn.setObjectName("ctxBtn")
        self.ctx_clear_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.ctx_clear_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.ctx_refresh_btn = IconButton(
            "refresh", size=26, icon_size=13, tooltip="Refresh files", parent=self.ctx_files_page, theme=self.theme
        )
        self.ctx_refresh_btn.hide()
        footer.addWidget(self.ctx_change_btn, 1)
        footer.addWidget(self.ctx_clear_btn)
        files_layout.addLayout(footer)
        layout.addWidget(self.ctx_files_page, 1)

        # -------- trace page --------
        self.ctx_trace_page = QWidget(panel)
        trace_page_layout = QVBoxLayout(self.ctx_trace_page)
        trace_page_layout.setContentsMargins(14, 2, 14, 14)
        trace_page_layout.setSpacing(8)
        trace_head = QHBoxLayout()
        trace_head.setSpacing(6)
        self.trace_heading = QLabel("TOOL TRACE (0)", self.ctx_trace_page)
        self.trace_heading.setObjectName("ctxHeading")
        trace_head.addWidget(self.trace_heading)
        trace_head.addStretch(1)
        self.trace_clear_btn = QPushButton("Clear", self.ctx_trace_page)
        self.trace_clear_btn.setObjectName("linkBtn")
        self.trace_clear_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.trace_clear_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        trace_head.addWidget(self.trace_clear_btn)
        trace_page_layout.addLayout(trace_head)
        self.trace_scroll = QScrollArea(self.ctx_trace_page)
        self.trace_scroll.setObjectName("ctxScroll")
        self.trace_scroll.setWidgetResizable(True)
        self.trace_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.trace_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.trace_inner = QWidget()
        self.trace_inner.setObjectName("ctxInner")
        self.trace_layout = QVBoxLayout(self.trace_inner)
        self.trace_layout.setContentsMargins(0, 2, 0, 2)
        self.trace_layout.setSpacing(8)
        self.trace_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.trace_scroll.setWidget(self.trace_inner)
        trace_page_layout.addWidget(self.trace_scroll, 1)
        layout.addWidget(self.ctx_trace_page, 1)
        self.ctx_trace_page.hide()

        # -------- context page --------
        self.ctx_context_page = QWidget(panel)
        context_layout = QVBoxLayout(self.ctx_context_page)
        context_layout.setContentsMargins(14, 2, 14, 14)
        context_layout.setSpacing(12)
        self.ctx_info_rows: list[QLabel] = []
        tiles = QGridLayout()
        tiles.setContentsMargins(0, 0, 0, 0)
        tiles.setHorizontalSpacing(8)
        tiles.setVerticalSpacing(8)
        for index, caption in enumerate(
            ("Messages", "≈ Tokens", "Since summary", "Last compacted")
        ):
            tile = QFrame(self.ctx_context_page)
            tile.setObjectName("metricTile")
            tile_layout = QVBoxLayout(tile)
            tile_layout.setContentsMargins(12, 10, 12, 10)
            tile_layout.setSpacing(3)
            cap_label = QLabel(caption, tile)
            cap_label.setObjectName("metricCaption")
            value_label = QLabel("—", tile)
            value_label.setObjectName("metricValue")
            value_label.setWordWrap(True)
            tile_layout.addWidget(cap_label)
            tile_layout.addWidget(value_label)
            tiles.addWidget(tile, index // 2, index % 2)
            self.ctx_info_rows.append(value_label)
        context_layout.addLayout(tiles)

        # prompt budget block
        budget_block = QWidget(self.ctx_context_page)
        budget_layout = QVBoxLayout(budget_block)
        budget_layout.setContentsMargins(0, 0, 0, 0)
        budget_layout.setSpacing(6)
        budget_head = QHBoxLayout()
        budget_head.setContentsMargins(0, 0, 0, 0)
        budget_head.setSpacing(6)
        budget_title = QLabel("Prompt budget", self.ctx_context_page)
        budget_title.setObjectName("srSub")
        budget_head.addWidget(budget_title)
        budget_head.addStretch(1)
        self.ctx_budget_value = QLabel("", self.ctx_context_page)
        self.ctx_budget_value.setObjectName("ctxMeta")
        budget_head.addWidget(self.ctx_budget_value)
        budget_layout.addLayout(budget_head)
        self.ctx_budget_bar = QProgressBar(self.ctx_context_page)
        self.ctx_budget_bar.setObjectName("budgetBar")
        self.ctx_budget_bar.setRange(0, 100)
        self.ctx_budget_bar.setValue(0)
        self.ctx_budget_bar.setTextVisible(False)
        self.ctx_budget_bar.setFixedHeight(6)
        budget_layout.addWidget(self.ctx_budget_bar)
        self.ctx_budget_note = QLabel(
            "Counts only: characters and estimated tokens per prompt block "
            "(about 4 chars per token). Everything stays on this device.",
            self.ctx_context_page,
        )
        self.ctx_budget_note.setObjectName("ctxMeta")
        self.ctx_budget_note.setWordWrap(True)
        budget_layout.addWidget(self.ctx_budget_note)
        context_layout.addWidget(budget_block)

        summary_title = QLabel("ROLLING SUMMARY", self.ctx_context_page)
        summary_title.setObjectName("ctxHeading")
        context_layout.addWidget(summary_title)
        self.ctx_summary_view = QPlainTextEdit(self.ctx_context_page)
        self.ctx_summary_view.setObjectName("bodyText")
        self.ctx_summary_view.setReadOnly(True)
        self.ctx_summary_view.setFixedHeight(92)
        self.ctx_summary_view.setPlainText("No summary yet.")
        context_layout.addWidget(self.ctx_summary_view)
        self.ctx_budget_view = QPlainTextEdit(self.ctx_context_page)
        self.ctx_budget_view.setObjectName("bodyText")
        self.ctx_budget_view.setReadOnly(True)
        self.ctx_budget_view.setFixedHeight(78)
        self.ctx_budget_view.setPlainText("No prompt blocks yet.")
        context_layout.addWidget(self.ctx_budget_view)
        context_layout.addStretch(1)
        context_footer = QHBoxLayout()
        context_footer.setSpacing(8)
        self.ctx_clear_summary_btn = QPushButton("Clear summary", self.ctx_context_page)
        self.ctx_clear_summary_btn.setObjectName("ctxBtn")
        self.ctx_clear_summary_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.ctx_clear_summary_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.ctx_forget_btn = QPushButton("Forget chat", self.ctx_context_page)
        self.ctx_forget_btn.setObjectName("ctxBtn")
        self.ctx_forget_btn.setProperty("danger", "true")
        self.ctx_forget_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.ctx_forget_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        context_footer.addWidget(self.ctx_clear_summary_btn, 1)
        context_footer.addWidget(self.ctx_forget_btn, 1)
        context_layout.addLayout(context_footer)
        layout.addWidget(self.ctx_context_page, 1)
        self.ctx_context_page.hide()
        return panel

    # ==================================================================
    # Signal wiring / initial state
    # ==================================================================
    def _connect_signals(self) -> None:
        self.search_input.textChanged.connect(lambda _text: self._render_sidebar())
        self.search_input.textChanged.connect(self._update_search_clear)
        self.search_clear_btn.clicked.connect(self.search_input.clear)
        self.search_all_messages.toggled.connect(lambda _checked: self._render_sidebar())
        self.sort_btn.clicked.connect(self._toggle_sort)
        self.sidebar_btn.clicked.connect(self._toggle_sidebar)
        self.title_status.clicked.connect(lambda: self.open_settings("engine"))
        self.pipeline_box.clicked.connect(lambda: self.open_settings("pipeline"))
        self.new_session_btn.clicked.connect(self._new_session)
        self.settings_btn.clicked.connect(lambda: self.open_settings())
        self.theme_btn.clicked.connect(self._toggle_theme)
        self.mic_btn.clicked.connect(self._toggle_mic)
        self.auto_toggle.toggled.connect(self._on_composer_auto_toggled)
        self.msg_input.submitted.connect(self._send_current)
        self.attach_btn.clicked.connect(self._choose_attachments)
        self.send_btn.clicked.connect(self._send_current)
        self.workspace_box.clicked.connect(self._choose_workspace)
        self.files_btn.clicked.connect(lambda: self._toggle_context_panel("files"))
        self.trace_btn.clicked.connect(lambda: self._toggle_context_panel("trace"))
        self.ctx_panel_btn.clicked.connect(lambda: self._toggle_context_panel("context"))
        self.ctx_tab_files.clicked.connect(lambda: self._set_context_tab("files"))
        self.ctx_tab_trace.clicked.connect(lambda: self._set_context_tab("trace"))
        self.ctx_tab_context.clicked.connect(lambda: self._set_context_tab("context"))
        self.trace_clear_btn.clicked.connect(self._clear_trace)
        self.ctx_up_btn.clicked.connect(self._context_go_up)
        self.ctx_refresh_btn.clicked.connect(self._refresh_context_tab)
        self.ctx_clear_summary_btn.clicked.connect(
            lambda _=False: self._clear_chat_summary()
        )
        self.ctx_forget_btn.clicked.connect(lambda _=False: self._forget_current_chat())
        self.ctx_close_btn.clicked.connect(lambda: self._set_context_open(False))
        self.ctx_change_btn.clicked.connect(self._choose_workspace)
        self.ctx_clear_btn.clicked.connect(self._clear_workspace)

        self.settings_page.close_requested.connect(self.close_settings)
        self.settings_page.theme_changed.connect(self._on_settings_theme)
        self.settings_page.pipeline_applied.connect(self._on_pipeline_applied)
        self.settings_page.engine_restart_requested.connect(self._on_engine_restart_requested)
        self.settings_page.voice_toggled.connect(self._on_settings_voice)
        self.settings_page.auto_submit_changed.connect(self._on_settings_auto)
        self.settings_page.stream_replies_changed.connect(self._on_settings_stream)
        self.settings_page.gpu_changed.connect(self._on_settings_gpu)
        self.settings_page.pipeline_preview_changed.connect(self._on_pipeline_preview)

    def _load_initial_state(self) -> None:
        self.sessions = self.backend.sessions()
        active = self.backend.ensure_session()
        self.active_session_id = str(active.get("id") or "")
        if not self.active_session_id and self.sessions:
            self.active_session_id = str(self.sessions[0].get("id") or "")
            self.backend.set_gui_setting("active_session", self.active_session_id)
        self._messages = self.backend.messages(self.active_session_id)
        try:
            self._update_pipeline_box(self.backend.pipeline_state())
        except BackendError as exc:
            logger.debug("Could not load pipeline state: %s", exc)
        self._render_sessions()
        self._render_chat()
        self._sync_workspace()
        self._update_search_clear()
        self._update_title_crumb()

    # ==================================================================
    # Frameless window mechanics
    # ==================================================================
    def dragEnterEvent(self, event: Any) -> None:  # noqa: N802
        if not self._handle_drop_event(event):
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event: Any) -> None:  # noqa: N802
        if not self._handle_drop_event(event):
            super().dragMoveEvent(event)

    def dragLeaveEvent(self, event: Any) -> None:  # noqa: N802
        self._clear_drag_state()
        super().dragLeaveEvent(event)

    def dropEvent(self, event: Any) -> None:  # noqa: N802
        if not self._handle_drop_event(event):
            super().dropEvent(event)

    def _toggle_maximize(self) -> None:
        if self.isMaximized():
            self.showNormal()
        else:
            self.showMaximized()

    def changeEvent(self, event: Any) -> None:  # noqa: N802
        if event.type() == QEvent.Type.WindowStateChange:
            maximized = self.isMaximized() or self.isFullScreen()
            margin = 0 if maximized else 8
            self._outer_layout.setContentsMargins(margin, margin, margin, margin)
            _set_prop(self.app_frame, "maximized", "true" if maximized else "false")
            self._update_maximize_icon()
            self._update_window_shadow()
            for orb in self.findChildren(VoiceOrb):
                try:
                    orb.set_suspended(self.isMinimized())
                except RuntimeError:
                    pass
        super().changeEvent(event)

    def _update_maximize_icon(self) -> None:
        """The maximize button shows a restore glyph while the window is maximized."""
        try:
            maximized = self.isMaximized()
            self._max_btn.setToolTip("Restore" if maximized else "Maximize")
            self._max_btn.setIcon(
                icon(
                    "restore" if maximized else "maximize",
                    palette(self.theme)["text_faint"],
                    11,
                )
            )
        except RuntimeError:
            pass

    def _update_chat_column_margins(self) -> None:
        """Keep the chat timeline in a centered 780px column inside the scroll area."""
        layout = getattr(self, "chat_layout", None)
        scroll = getattr(self, "chat_scroll", None)
        if layout is None or scroll is None:
            return
        try:
            width = scroll.viewport().width()
        except RuntimeError:
            return
        if width <= 0:
            return
        side = max(20, (width - 780) // 2)
        margins = layout.contentsMargins()
        if not (
            margins.left() == side
            and margins.right() == side
            and margins.top() == 24
            and margins.bottom() == 48
        ):
            layout.setContentsMargins(side, 24, side, 48)
        inner = getattr(self, "chat_inner", None)
        if isinstance(inner, ChatInner):
            inner.set_fit_width(width)

    def resizeEvent(self, event: Any) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._update_chat_column_margins()
        if hasattr(self, "settings_page"):
            try:
                self.settings_page.setGeometry(self.app_frame.rect())
                self.veil.setGeometry(self.app_frame.rect())
                self.grip.move(
                    max(0, self.app_frame.width() - 20),
                    max(0, self.app_frame.height() - 20),
                )
                self.grip.raise_()
                if self.toast_manager.toasts:
                    self.toast_manager._reposition()
            except RuntimeError:
                pass

    def eventFilter(self, watched: Any, event: Any) -> bool:  # noqa: N802
        event_type = event.type()
        if event_type in (QEvent.Type.Enter, QEvent.Type.Leave):
            btn = getattr(watched, "_hover_btn", None)
            if btn is not None:
                try:
                    if event_type == QEvent.Type.Enter:
                        btn.setVisible(True)
                    elif watched.property("active") != "true":
                        btn.setVisible(False)
                except RuntimeError:
                    pass
        if event_type in (
            QEvent.Type.DragEnter,
            QEvent.Type.DragMove,
            QEvent.Type.DragLeave,
            QEvent.Type.Drop,
        ):
            if self._handle_drop_event(event):
                return True
        chat_scroll = getattr(self, "chat_scroll", None)
        if (
            chat_scroll is not None
            and watched is chat_scroll.viewport()
            and event.type() == QEvent.Type.Resize
        ):
            self._update_chat_column_margins()
            self._position_jump_btn()
        if watched is self.titlebar:
            et = event.type()
            if et == QEvent.Type.MouseButtonDblClick and event.button() == Qt.MouseButton.LeftButton:
                self._toggle_maximize()
                return True
            if et == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                self._dragging = True
                self._drag_offset = (
                    event.globalPosition().toPoint() - self.frameGeometry().topLeft()
                )
                return False
            if et == QEvent.Type.MouseMove and self._dragging and (
                event.buttons() & Qt.MouseButton.LeftButton
            ):
                global_pos = event.globalPosition().toPoint()
                if self.isMaximized() or self.isFullScreen():
                    ratio = global_pos.x() / max(1, self.width())
                    self.showNormal()
                    target = QPoint(int(self.width() * ratio), 19)
                    self.move(global_pos - target)
                    self._drag_offset = target
                else:
                    self.move(global_pos - self._drag_offset)
                return True
            if et == QEvent.Type.MouseButtonRelease:
                self._dragging = False
            return super().eventFilter(watched, event)

        if event.type() == QEvent.Type.KeyPress:
            if (
                event.key() == Qt.Key.Key_Space
                and event.modifiers() == Qt.KeyboardModifier.NoModifier
                and not event.isAutoRepeat()
            ):
                if not self.isActiveWindow():
                    return False
                if QApplication.activeModalWidget() is not None:
                    return False
                if self.settings_page.isVisible():
                    return False
                focus = QApplication.focusWidget()
                if isinstance(
                    focus,
                    (
                        QTextEdit,
                        QPlainTextEdit,
                        QLineEdit,
                        QComboBox,
                        QAbstractSpinBox,
                        QAbstractButton,
                    ),
                ):
                    return False
                self._toggle_mic()
                return True
        if (
            watched is self.tabs_scroll.viewport()
            and event.type() == QEvent.Type.Wheel
        ):
            delta = event.angleDelta().y()
            self._scroll_tabs(-1 if delta > 0 else 1)
            return True
        return super().eventFilter(watched, event)

    # ==================================================================
    # Sessions, sidebar and tabs
    # ==================================================================
    def _active_session(self) -> dict[str, Any]:
        for session in self.sessions:
            if str(session.get("id")) == self.active_session_id:
                return session
        return {}

    def _session_type(self, session: dict[str, Any]) -> str:
        if str(session.get("id")) == self.active_session_id and self._voice_on:
            return "voice"
        title = str(session.get("title") or "").lower()
        if title.endswith(".wav"):
            return "audio" if "voice" in title else "file"
        return "text"

    def _ordered_sessions(self) -> list[dict[str, Any]]:
        def key(session: dict[str, Any]) -> str:
            return str(session.get("updated_at") or session.get("created_at") or "")

        ordered = sorted(self.sessions, key=key, reverse=self._sort_newest)
        # Starred chats always pin to the top of the list.
        favorites = [session for session in ordered if session.get("favorite")]
        rest = [session for session in ordered if not session.get("favorite")]
        return favorites + rest

    def _render_sessions(self) -> None:
        self._render_sidebar()
        self._render_tabs()
        self._update_title_crumb()
        # Every message and session change passes through here; keep the
        # context inspector fresh when its tab is the one on screen.
        self._refresh_context_inspector_if_visible()

    def _render_sidebar(self) -> None:
        clear_layout(self.session_layout)
        query = self.search_input.text().strip()
        all_messages = bool(self.search_all_messages.isChecked())
        if query and all_messages:
            filtered = self.backend.search_sessions(query, all_messages=True)
        else:
            needle = query.lower()
            filtered = [
                session
                for session in self._ordered_sessions()
                if not needle
                or needle in str(session.get("title") or "").lower()
                or needle in str(session.get("preview") or "").lower()
            ]
        if not filtered:
            where = " in message text" if query and all_messages else ""
            empty = QLabel(f"No chats match “{query}”{where}.", self.session_inner)
            empty.setObjectName("noResults")
            empty.setWordWrap(True)
            self.session_layout.addWidget(empty)
            return
        if query:
            groups: list[tuple[str | None, list[dict[str, Any]]]] = [(None, filtered)]
        else:
            pinned = [s for s in filtered if s.get("favorite")]
            recent = [s for s in filtered if not s.get("favorite")]
            groups = []
            if pinned:
                groups.append(("PINNED", pinned))
            if recent:
                groups.append(("RECENT", recent))
        for header, group in groups:
            if header:
                header_label = QLabel(header, self.session_inner)
                header_label.setObjectName("sectionHeader")
                self.session_layout.addWidget(header_label)
            for session in group:
                self._add_session_row(session)

    def _add_session_row(self, session: dict[str, Any]) -> None:
        sid = str(session.get("id") or "")
        active = sid == self.active_session_id
        title = str(session.get("title") or "New chat")
        favorite = bool(session.get("favorite"))
        item = ClickableFrame(self.session_inner)
        item.setObjectName("sessionItem")
        item.setProperty("active", "true" if active else "false")
        item.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        row = QHBoxLayout(item)
        row.setContentsMargins(10, 8, 8, 8)
        row.setSpacing(8)
        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(2)
        title_label = ElidedLabel(title, item)
        title_label.setObjectName("sTitle")
        title_label.setToolTip(title)
        snippet = str(session.get("snippet") or "").strip()
        preview = str(session.get("preview") or "").strip()
        updated = _relative_time(session.get("updated_at") or session.get("created_at"))
        if snippet:
            meta = snippet
        elif active:
            meta = "Active now"
        elif preview:
            meta = " ".join(preview.split())
        else:
            meta = updated
        meta_label = ElidedLabel(meta, item)
        meta_label.setObjectName("sMeta")
        if snippet or preview:
            meta_label.setToolTip(snippet or preview)
        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(4)
        title_row.addWidget(title_label, 1)
        if favorite:
            title_row.addWidget(
                icon_label("star", self.theme, size=10, color_key="accent"),
                0,
                Qt.AlignmentFlag.AlignVCenter,
            )
        title_row.addWidget(
            self._session_actions(item, sid, session, active=active),
            0,
            Qt.AlignmentFlag.AlignVCenter,
        )
        text_col.addLayout(title_row)
        bottom_row = QHBoxLayout()
        bottom_row.setContentsMargins(0, 0, 0, 0)
        bottom_row.setSpacing(6)
        bottom_row.addWidget(meta_label, 1)
        time_label = QLabel(updated, item)
        time_label.setObjectName("sTime")
        bottom_row.addWidget(time_label, 0, Qt.AlignmentFlag.AlignRight)
        text_col.addLayout(bottom_row)
        row.addLayout(text_col, 1)
        item.clicked.connect(lambda s=sid: self.switch_session(s))
        item.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        item.customContextMenuRequested.connect(
            lambda pos, w=item, s=sid, sess=session: self._show_session_menu(
                pos, w, s, sess
            )
        )
        self.session_layout.addWidget(item)

    def _render_tabs(self) -> None:
        new_tab = getattr(self, "new_tab_btn", None)
        if new_tab is not None:
            idx = self.tabs_layout.indexOf(new_tab)
            if idx >= 0:
                self.tabs_layout.takeAt(idx)
            new_tab.setParent(self.tabs_inner)
            new_tab.hide()
        clear_layout(self.tabs_layout)
        ordered = self._ordered_sessions()
        for session in ordered:
            sid = str(session.get("id") or "")
            active = sid == self.active_session_id
            title = str(session.get("title") or "New chat")
            container = QFrame(self.tabs_inner)
            container.setObjectName("tabPill")
            container.setProperty("active", "true" if active else "false")
            container.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
            container.setFixedHeight(30)
            row = QHBoxLayout(container)
            row.setContentsMargins(10, 0, 4, 0)
            row.setSpacing(2)
            tab_btn = QPushButton(container)
            tab_btn.setObjectName("tabBtn")
            tab_btn.setProperty("active", "true" if active else "false")
            tab_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            tab_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            tab_btn.setToolTip(title)
            tab_btn.setText(_elide(title, tab_btn.fontMetrics(), 150))
            tab_btn.clicked.connect(lambda _=False, s=sid: self.switch_session(s))
            close_btn = QPushButton("✕", container)
            close_btn.setObjectName("tabClose")
            close_btn.setFixedSize(20, 20)
            close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            close_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            close_btn.setToolTip("Close tab")
            close_btn.clicked.connect(lambda _=False, s=sid: self._close_session(s))
            row.addWidget(tab_btn)
            row.addWidget(close_btn, 0, Qt.AlignmentFlag.AlignVCenter)
            self.tabs_layout.addWidget(
                container, 0, Qt.AlignmentFlag.AlignVCenter
            )
        if new_tab is not None:
            new_tab.setParent(self.tabs_inner)
            self.tabs_layout.addWidget(
                new_tab, 0, Qt.AlignmentFlag.AlignVCenter
            )
            new_tab.show()
        self.tabs_layout.addStretch(1)
        self._update_tab_scroll_buttons()

    def _scroll_tabs(self, direction: int) -> None:
        bar = self.tabs_scroll.horizontalScrollBar()
        if bar is None:
            return
        step = 140
        bar.setValue(bar.value() + direction * step)

    def _update_tab_scroll_buttons(self) -> None:
        bar = self.tabs_scroll.horizontalScrollBar()
        if bar is None:
            self.tab_scroll_left.hide()
            self.tab_scroll_right.hide()
            return
        max_v = bar.maximum()
        self.tab_scroll_left.setVisible(max_v > 0 and bar.value() > 0)
        self.tab_scroll_right.setVisible(max_v > 0 and bar.value() < max_v)

    def _toggle_sort(self) -> None:
        self._sort_newest = not self._sort_newest
        self._update_sort_label()
        self._render_sessions()

    def _update_sort_label(self) -> None:
        button = getattr(self, "sort_btn", None)
        if button is None:
            return
        try:
            button.setText("↕  Newest" if self._sort_newest else "↕  Oldest")
        except RuntimeError:
            pass

    def switch_session(self, session_id: str) -> None:
        if not session_id or session_id == self.active_session_id:
            return
        session = self.backend.get_session(session_id)
        if session is None:
            return
        self._save_current_scroll()
        self.active_session_id = session_id
        self.backend.set_gui_setting("active_session", session_id)
        self._clear_attachments()
        self._messages = self.backend.messages(session_id)
        self._reset_stream_state()
        self._reset_steps()
        self._response_active = False
        self._pending_send = False
        self._session_seconds = 0
        self._render_sessions()
        self._sync_workspace()
        self._render_chat(restore_scroll=True)
        if self.engine is not None:
            self.engine.new_chat()

    def _focus_search(self) -> None:
        """Ctrl+F: jump to the chat search box (P4 task 2)."""
        if hasattr(self, "search_input"):
            self.search_input.setFocus()
            self.search_input.selectAll()

    def _new_session(self) -> None:
        if self._restarting:
            return
        try:
            session = self.backend.create_session("New chat")
        except Exception as exc:  # noqa: BLE001
            self.show_toast(str(exc), "err")
            return
        self.active_session_id = str(session.get("id") or "")
        self.sessions = self.backend.sessions()
        self._clear_attachments()
        self._messages = []
        self._reset_stream_state()
        self._reset_steps()
        self._response_active = False
        self._pending_send = False
        self._render_sessions()
        self._sync_workspace()
        self._render_chat(restore_scroll=True)
        if self.engine is not None:
            self.engine.new_chat()
        self.msg_input.setFocus()

    def _close_session(self, session_id: str) -> None:
        # Deleting a chat is destructive, so confirm first (issue: delete
        # without confirmation). Matches the _forget_current_chat pattern.
        if not ThemedDialog.confirm(
            self,
            "Delete chat",
            "Delete this chat and all of its messages? This cannot be undone.",
            confirm_label="Delete",
            cancel_label="Cancel",
            danger=True,
        ):
            return
        try:
            self.backend.delete_session(session_id)
        except BackendError as exc:
            self.show_toast(str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            self.show_toast(str(exc), "err")
            return
        self.sessions = self.backend.sessions()
        active = self.backend.ensure_session()
        new_active = str(active.get("id") or "")
        changed = new_active != self.active_session_id
        self.active_session_id = new_active
        self._messages = self.backend.messages(self.active_session_id)
        if changed:
            self._reset_stream_state()
            self._reset_steps()
            self._response_active = False
            self._pending_send = False
            if self.engine is not None:
                self.engine.new_chat()
        self._render_sessions()
        self._sync_workspace()
        if changed:
            self._render_chat(restore_scroll=True)
        self.show_toast("Chat deleted", "ok")

    def _session_actions(
        self,
        parent: QWidget,
        session_id: str,
        session: dict[str, Any],
        *,
        active: bool = False,
    ) -> QWidget:
        """Rename / favorite / delete actions on a sidebar chat row.

        Revealed on row hover so idle rows stay calm; right-click also works.
        """
        container = QWidget(parent)
        container.setFixedWidth(22)
        layout = QHBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        menu_btn = IconButton(
            "more",
            size=22,
            icon_size=13,
            tooltip="Chat actions",
            parent=container,
            theme=self.theme,
        )
        menu_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        menu_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        menu_btn.setVisible(active)
        parent._hover_btn = menu_btn  # type: ignore[attr-defined]

        def _show_menu() -> None:
            menu = QMenu(menu_btn)
            rename_action = menu.addAction("Rename chat…")
            favorite = bool(session.get("favorite"))
            menu.addAction(
                "Remove from favorites" if favorite else "Add to favorites"
            )
            menu.addSeparator()
            menu.addAction("Export chat…")
            menu.addAction("Forget this chat")
            menu.addSeparator()
            delete_action = menu.addAction("Delete chat")
            action = menu.exec(menu_btn.mapToGlobal(QPoint(0, menu_btn.height())))
            if action is None:
                return
            label = str(action.text())
            if label.startswith("Rename"):
                self._rename_session(session_id)
            elif label.startswith("Remove from favorites") or label.startswith(
                "Add to favorites"
            ):
                self._toggle_favorite(session_id)
            elif label.startswith("Export"):
                self._export_chat(session_id)
            elif label.startswith("Forget"):
                self._forget_current_chat(session_id)
            elif label.startswith("Delete"):
                self._close_session(session_id)

        menu_btn.clicked.connect(lambda _=False: _show_menu())
        layout.addWidget(menu_btn)
        return container

    def _show_session_menu(
        self, pos: QPoint, widget: QWidget, session_id: str, session: dict[str, Any]
    ) -> None:
        """Right-click menu for a sidebar chat row (P3 task 4).

        Surfaces export / forget / clear-summary / delete where the user
        already is, instead of hiding them in the Context-tab footer.
        """
        menu = QMenu(widget)
        rename_action = menu.addAction("Rename chat…")
        favorite = bool(session.get("favorite"))
        fav_action = menu.addAction(
            "Remove from favorites" if favorite else "Add to favorites"
        )
        menu.addSeparator()
        export_action = menu.addAction("Export chat…")
        forget_action = menu.addAction("Forget this chat")
        summary_action = menu.addAction("Clear summary")
        menu.addSeparator()
        delete_action = menu.addAction("Delete chat")
        chosen = menu.exec(widget.mapToGlobal(pos))
        if chosen is rename_action:
            self._rename_session(session_id)
        elif chosen is fav_action:
            self._toggle_favorite(session_id)
        elif chosen is export_action:
            self._export_chat(session_id)
        elif chosen is forget_action:
            self._forget_current_chat(session_id)
        elif chosen is summary_action:
            self._clear_chat_summary(session_id)
        elif chosen is delete_action:
            self._close_session(session_id)

    def _rename_session(self, session_id: str) -> None:
        session = self.backend.get_session(session_id) or {}
        current = str(session.get("title") or "")
        result = ThemedDialog.prompt(
            self,
            "Rename chat",
            "Chat name:",
            text=current,
            placeholder="Chat name",
            confirm_label="Save",
        )
        if result is None:
            return
        new_title = " ".join(str(result or "").split())
        if not new_title or new_title == current:
            return
        try:
            self.backend.rename_session(session_id, new_title)
        except BackendError as exc:
            self.show_toast(str(exc), "err")
            return
        self.sessions = self.backend.sessions()
        self._render_sessions()
        self.show_toast("Chat renamed ✓", "ok")

    def _toggle_favorite(self, session_id: str) -> None:
        try:
            now_favorite = self.backend.toggle_favorite(session_id)
        except Exception as exc:  # noqa: BLE001
            self.show_toast(str(exc), "err")
            return
        self.sessions = self.backend.sessions()
        self._render_sessions()
        self.show_toast(
            "Added to favorites ✓" if now_favorite else "Removed from favorites",
            "ok" if now_favorite else "",
        )

    # ==================================================================
    # Workspace and context panel
    # ==================================================================
    def _sync_workspace(self) -> None:
        try:
            self._workspace_path = self.backend.sync_active_workspace(self.active_session_id)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Could not sync workspace: %s", exc)
            self._workspace_path = ""
        self._context_path = self._workspace_path
        self._refresh_workspace_ui()
        if hasattr(self, "trace_layout"):
            self._render_trace()
            self._update_panel_buttons()
        self._refresh_context_inspector_if_visible()

    def _refresh_workspace_ui(self) -> None:
        path = self._workspace_path
        if path:
            self.workspace_name.setText(_elide_chars(Path(path).name or path, 24))
            self.workspace_sub.setText("Workspace · click to change")
            self.workspace_box.setToolTip(path)
            self.ctx_change_btn.setText("Change folder")
        else:
            self.workspace_name.setText("No workspace")
            self.workspace_sub.setText("Choose a folder")
            self.workspace_box.setToolTip("Choose a folder for this chat")
            self.ctx_change_btn.setText("Choose folder")
        self.ctx_clear_btn.setEnabled(bool(path))
        self._render_context_files()

    def _choose_workspace(self) -> None:
        if not self.active_session_id:
            return
        folder = QFileDialog.getExistingDirectory(
            self,
            "Choose workspace folder",
            self._workspace_path or "",
            QFileDialog.Option.ShowDirsOnly,
        )
        if not folder:
            return
        try:
            path = self.backend.set_workspace(self.active_session_id, folder)
        except Exception as exc:  # noqa: BLE001
            self.show_toast(str(exc), "err")
            return
        self._workspace_path = path
        self._context_path = path
        self.sessions = self.backend.sessions()
        self._render_sessions()
        self._refresh_workspace_ui()
        self.show_toast("Workspace set ✓", "ok")

    def _clear_workspace(self) -> None:
        if not self.active_session_id or not self._workspace_path:
            return
        try:
            self.backend.set_workspace(self.active_session_id, None)
        except Exception as exc:  # noqa: BLE001
            self.show_toast(str(exc), "err")
            return
        self._workspace_path = ""
        self._context_path = ""
        self.sessions = self.backend.sessions()
        self._render_sessions()
        self._refresh_workspace_ui()
        self.show_toast("Workspace cleared")

    def _toggle_context_panel(self, tab: str = "files") -> None:
        if self.context_panel.isVisible() and self._panel_tab == tab:
            self._set_context_open(False)
        else:
            self._set_context_open(True, tab)

    def _set_context_open(self, open_panel: bool, tab: str | None = None) -> None:
        self.context_panel.setVisible(open_panel)
        if open_panel:
            # _set_context_tab refreshes the toolbar buttons at the end.
            self._set_context_tab(tab or self._panel_tab)
        else:
            self._update_panel_buttons()

    def _set_context_tab(self, tab: str) -> None:
        self._panel_tab = tab if tab in {"files", "trace", "context"} else "files"
        show_files = self._panel_tab == "files"
        show_context = self._panel_tab == "context"
        # The page widgets live inside their pages, so hiding a page hides them.
        self.ctx_files_page.setVisible(show_files)
        self.ctx_trace_page.setVisible(self._panel_tab == "trace")
        self.ctx_context_page.setVisible(show_context)
        _set_prop(self.ctx_tab_files, "active", "true" if show_files else "false")
        _set_prop(self.ctx_tab_trace, "active", "true" if self._panel_tab == "trace" else "false")
        _set_prop(self.ctx_tab_context, "active", "true" if show_context else "false")
        self.ctx_up_btn.setVisible(show_files)
        self.ctx_refresh_btn.setVisible(False)
        if show_files:
            if not self._context_path:
                self._context_path = self._workspace_path
            self._refresh_workspace_ui()
        elif show_context:
            self._render_context_inspector()
        else:
            self._render_trace()
        self._update_panel_buttons()

    def _refresh_context_tab(self) -> None:
        """The panel refresh button, per active tab."""
        if self._panel_tab == "context":
            self._render_context_inspector()
        elif self._panel_tab == "trace":
            self._render_trace()
        else:
            self._render_context_files()

    def _update_panel_buttons(self) -> None:
        if not hasattr(self, "files_btn"):
            return
        open_panel = self.context_panel.isVisible()
        for button, tab in (
            (self.files_btn, "files"),
            (self.trace_btn, "trace"),
            (self.ctx_panel_btn, "context"),
        ):
            button.set_color_override(None)
            button.set_active(open_panel and self._panel_tab == tab)

    def _clear_trace(self) -> None:
        if not self.active_session_id:
            return
        self._trace.pop(self.active_session_id, None)
        self._render_trace()

    # -- context inspector (Phase 6) ---------------------------------------
    def _refresh_context_inspector_if_visible(self) -> None:
        """Cheap hook after a message lands: only when the tab is on screen."""
        if (
            hasattr(self, "ctx_info_rows")
            and self.context_panel.isVisible()
            and self._panel_tab == "context"
        ):
            self._render_context_inspector()

    def _render_context_inspector(self) -> None:
        if not hasattr(self, "ctx_info_rows"):
            return
        sid = str(self.active_session_id or "")
        if not sid:
            return
        try:
            info = self.backend.context_info(sid)
        except BackendError as exc:
            for label in self.ctx_info_rows:
                label.setText("—")
            self.ctx_summary_view.setPlainText(str(exc))
            if hasattr(self, "ctx_budget_view"):
                self.ctx_budget_view.setPlainText("—")
            if hasattr(self, "ctx_budget_value"):
                self.ctx_budget_value.setText("—")
            return
        tokens = int(info.get("token_estimate") or 0)
        compacted = str(info.get("last_compacted_at") or "")
        values = (
            str(info.get("message_count") or 0),
            f"{tokens:,}",
            str(info.get("since_summary") or 0),
            compacted.replace("T", " ").replace("Z", "") if compacted else "Never",
        )
        for label, value in zip(self.ctx_info_rows, values):
            label.setText(value)
        lines = [str(line) for line in (info.get("summary_lines") or [])]
        if lines:
            self.ctx_summary_view.setPlainText("\n".join(lines))
        else:
            self.ctx_summary_view.setPlainText(
                "No summary yet. When this chat grows long, older turns are "
                "folded into a short structured summary automatically."
            )
        if hasattr(self, "ctx_budget_view"):
            budget = info.get("prompt_budget") or {}
            budget_lines = [
                f"{str(item.get('block') or '?')}: "
                f"{int(item.get('chars') or 0):,} chars ≈ {int(item.get('tokens') or 0):,} tokens"
                for item in (budget.get("blocks") or [])
                if isinstance(item, dict)
            ]
            total_tokens = int(budget.get("total_tokens") or 0)
            ceiling = int(budget.get("ceiling_tokens") or 0)
            if budget_lines:
                over = " (over budget)" if budget.get("over_budget") else ""
                budget_lines.append(f"Total: {total_tokens:,} / {ceiling:,} tokens{over}")
            else:
                budget_lines = ["No prompt blocks yet."]
            self.ctx_budget_view.setPlainText("\n".join(budget_lines))
            if hasattr(self, "ctx_budget_bar"):
                if ceiling > 0:
                    pct = max(0, min(100, int(round(total_tokens * 100 / ceiling))))
                    self.ctx_budget_bar.setValue(pct)
                else:
                    self.ctx_budget_bar.setValue(0)
                self.ctx_budget_bar.setTextVisible(False)
                _set_prop(
                    self.ctx_budget_bar,
                    "over",
                    "true" if budget.get("over_budget") else "false",
                )
            if hasattr(self, "ctx_budget_value"):
                if ceiling > 0:
                    self.ctx_budget_value.setText(
                        f"{total_tokens:,} / {ceiling:,} tokens"
                    )
                else:
                    self.ctx_budget_value.setText("No budget data")
        has_summary = bool(info.get("has_summary"))
        self.ctx_clear_summary_btn.setEnabled(has_summary)
        self.ctx_clear_summary_btn.setToolTip(
            "Drop the stored summary; the transcript stays"
            if has_summary
            else "This chat has no summary"
        )

    def _clear_chat_summary(self, session_id: str | None = None) -> None:
        sid = str(session_id or self.active_session_id or "")
        if not sid:
            return
        if not ThemedDialog.confirm(
            self,
            "Clear summary",
            "Drop the rolling summary of this chat? The transcript stays; "
            "the model will rely on the recent messages again.",
            confirm_label="Clear",
            cancel_label="Cancel",
            danger=False,
        ):
            return
        try:
            self.backend.clear_summary(sid)
        except BackendError as exc:
            self.show_toast(str(exc), "err")
            return
        if sid == self.active_session_id:
            self._render_context_inspector()
        self.show_toast("Summary cleared", "ok")

    def _export_chat(self, session_id: str) -> None:
        """Save this chat's transcript to a local file (Markdown or text)."""
        session = self.backend.get_session(session_id) or {}
        title = " ".join(str(session.get("title") or "chat").split()) or "chat"
        safe = "".join(c if c.isalnum() or c in " -_" else "_" for c in title)
        safe = safe.strip().replace(" ", "_")[:40] or "chat"
        path, _selected = QFileDialog.getSaveFileName(
            self,
            "Export chat",
            f"{safe}.md",
            "Markdown (*.md);;Text (*.txt)",
        )
        if not path:
            return
        fmt = "text" if str(path).lower().endswith(".txt") else "markdown"
        try:
            content = self.backend.export_chat(session_id, fmt)
            Path(path).write_text(content, encoding="utf-8")
        except BackendError as exc:
            self.show_toast(str(exc), "err")
            return
        except OSError as exc:  # noqa: BLE001
            self.show_toast(f"Could not save the export: {exc}", "err")
            return
        self.show_toast("Chat exported", "ok")

    def _forget_current_chat(self, session_id: str | None = None) -> None:
        sid = str(session_id or self.active_session_id or "")
        if not sid:
            return
        if not ThemedDialog.confirm(
            self,
            "Forget this chat",
            "Delete every message in this chat and reset its context? The "
            "chat stays in the sidebar, but Hippo will not remember any of "
            "it. This cannot be undone.",
            confirm_label="Forget",
            cancel_label="Cancel",
            danger=True,
        ):
            return
        try:
            self.backend.forget_chat(sid)
        except BackendError as exc:
            self.show_toast(str(exc), "err")
            return
        try:
            self.sessions = self.backend.sessions()
        except Exception:  # noqa: BLE001
            pass
        self._render_sessions()
        if sid == self.active_session_id:
            self._messages = []
            self._trace.pop(sid, None)
            self._reset_stream_state()
            self._reset_steps()
            self._response_active = False
            self._pending_send = False
            self._render_chat()
            if self.engine is not None:
                # A fresh voice session drops the model-side context with it.
                self.engine.new_chat()
            self._render_context_inspector()
        self.show_toast("Chat forgotten", "ok")

    def _render_trace(self) -> None:
        if not hasattr(self, "trace_layout"):
            return
        clear_layout(self.trace_layout)
        items = list(self._trace.get(self.active_session_id, []))
        try:
            self.trace_heading.setText(f"TOOL TRACE ({len(items)})")
        except (AttributeError, RuntimeError):
            pass
        if not items:
            empty = QLabel(
                "No tool calls in this chat yet.\nTool calls show here as they run.",
                self.trace_inner,
            )
            empty.setObjectName("ctxEmpty")
            empty.setWordWrap(True)
            self.trace_layout.addWidget(empty)
            return
        for item in reversed(items[-60:]):
            row = ClickableFrame(self.trace_inner)
            row.setObjectName("traceRow")
            row.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
            status = str(item.get("status") or "running")
            row.setProperty("status", status)
            body = QVBoxLayout(row)
            body.setContentsMargins(9, 7, 9, 7)
            body.setSpacing(4)
            head = QHBoxLayout()
            head.setSpacing(6)
            icon_name = {"ok": "check_circle", "error": "x_circle", "denied": "x_circle"}.get(status, "wrench")
            color_key = {"running": "accent", "ok": "green", "error": "red", "denied": "red"}.get(status, "text_faint")
            head.addWidget(icon_label(icon_name, self.theme, size=12, color_key=color_key))
            name = str(item.get("name") or "tool")
            arguments = str(item.get("arguments") or "{}").strip() or "{}"
            friendly = friendly_tool_name(name, arguments)
            name_label = QLabel(_elide_chars(friendly, 22), row)
            name_label.setObjectName("traceName")
            name_label.setToolTip(friendly)
            head.addWidget(name_label, 1)
            status_text = {"running": "Running", "ok": "Done", "error": "Failed", "denied": "Denied"}.get(status, status)
            badge = QLabel(status_text, row)
            badge.setObjectName("traceStatus")
            badge.setProperty("status", status)
            head.addWidget(badge, 0, Qt.AlignmentFlag.AlignVCenter)
            duration = item.get("duration_ms")
            if isinstance(duration, (int, float)):
                ms = int(duration)
                text = f"{ms / 1000:.2f} s" if ms >= 1000 else f"{ms} ms"
                time_label = QLabel(text, row)
                time_label.setObjectName("traceTime")
                head.addWidget(time_label)
            body.addLayout(head)
            args_pretty = pretty_json(arguments) or arguments
            args_first = " ".join(args_pretty.split())
            args_label = QLabel(_elide_chars(args_first, 58), row)
            args_label.setObjectName("traceArgs")
            args_label.setToolTip(args_pretty[:1200])
            body.addWidget(args_label)
            result = str(item.get("result") or "").strip()
            if result:
                result_label = QLabel("→ " + _elide_chars(" ".join(result.split()), 180), row)
                result_label.setObjectName("traceResult")
                result_label.setWordWrap(True)
                result_label.setToolTip(result)
                body.addWidget(result_label)
            detail_parts = ["Arguments", args_pretty]
            if result:
                detail_parts.extend(["", "Result", result])
            detail_label = QLabel("\n".join(detail_parts), row)
            detail_label.setObjectName("traceDetail")
            detail_label.setWordWrap(True)
            detail_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            detail_label.hide()
            body.addWidget(detail_label)
            row.clicked.connect(lambda d=detail_label: d.setVisible(not d.isVisible()))
            self.trace_layout.addWidget(row)

    def _add_hippo_indicator(self, current: Path, root: Path) -> None:
        """A small line when the viewed folder has a HIPPO.md context file."""
        try:
            info = self.backend.workspace_context_info(self.active_session_id or "")
        except Exception:  # noqa: BLE001 - a hint must never break the list
            return
        if not info.get("exists"):
            return
        # Only for the workspace root the chat actually uses; browsing into a
        # subfolder that happens to hold a HIPPO.md is not workspace context.
        if current != root:
            return
        chars = int(info.get("chars") or 0)
        tokens = max(1, (chars + 3) // 4)
        suffix = " · trimmed to fit" if info.get("truncated") else ""
        card = QFrame(self.ctx_inner)
        card.setObjectName("hippoCard")
        card_layout = QHBoxLayout(card)
        card_layout.setContentsMargins(9, 7, 9, 7)
        card_layout.setSpacing(7)
        card_layout.addWidget(
            icon_label("file", self.theme, size=13, color_key="accent"),
            0,
            Qt.AlignmentFlag.AlignTop,
        )
        label = QLabel(
            f"HIPPO.md joins every prompt here (≈{tokens} tokens){suffix}",
            card,
        )
        label.setObjectName("hippoCardText")
        label.setWordWrap(True)
        card_layout.addWidget(label, 1)
        self.ctx_layout.addWidget(card)

    def _render_context_files(self) -> None:
        if not hasattr(self, "ctx_layout"):
            return
        clear_layout(self.ctx_layout)
        path = self._context_path
        if not path:
            self.ctx_up_btn.setEnabled(False)
            self.ctx_path.setText("No folder chosen")
            self.ctx_path.setToolTip("")
            empty = QLabel(
                "No workspace folder for this chat yet.\n"
                "Choose a folder to show its files here.",
                self.ctx_inner,
            )
            empty.setObjectName("ctxEmpty")
            empty.setWordWrap(True)
            self.ctx_layout.addWidget(empty)
            return
        root = Path(self._workspace_path).resolve() if self._workspace_path else Path(path)
        try:
            current = Path(path).resolve()
        except OSError:
            current = root
        self.ctx_path.setText(_elide_chars(str(current), 38))
        self.ctx_path.setToolTip(str(current))
        self.ctx_up_btn.setEnabled(current != root)
        self._add_hippo_indicator(current, root)
        try:
            entries = self.backend.workspace_entries(str(current))
        except Exception as exc:  # noqa: BLE001
            error = QLabel(str(exc), self.ctx_inner)
            error.setObjectName("ctxEmpty")
            error.setWordWrap(True)
            self.ctx_layout.addWidget(error)
            return
        if not entries:
            empty = QLabel("This folder is empty.", self.ctx_inner)
            empty.setObjectName("ctxEmpty")
            empty.setWordWrap(True)
            self.ctx_layout.addWidget(empty)
            return
        for entry in entries:
            row = ClickableFrame(self.ctx_inner)
            row.setObjectName("ctxRow")
            h = QHBoxLayout(row)
            h.setContentsMargins(7, 5, 7, 5)
            h.setSpacing(8)
            is_dir = bool(entry.get("is_dir"))
            name = str(entry.get("name") or "")
            h.addWidget(
                icon_label(
                    "folder_open" if is_dir else self._file_icon_name(name),
                    self.theme,
                    size=13,
                    color_key="accent" if is_dir else "text_faint",
                )
            )
            name_label = QLabel(_elide_chars(name, 26), row)
            name_label.setObjectName("ctxName")
            name_label.setToolTip(name)
            h.addWidget(name_label, 1)
            if is_dir:
                folder_path = str(current / name)
                row.clicked.connect(
                    lambda p=folder_path: self._open_context_folder(p)
                )
            else:
                row.setCursor(Qt.CursorShape.ArrowCursor)
                meta = QLabel(_format_size(int(entry.get("size") or 0)), row)
                meta.setObjectName("ctxMeta")
                h.addWidget(meta)
            self.ctx_layout.addWidget(row)

    def _open_context_folder(self, folder: str) -> None:
        self._context_path = folder
        self._render_context_files()

    def _context_go_up(self) -> None:
        if not self._workspace_path or not self._context_path:
            return
        try:
            root = Path(self._workspace_path).resolve()
            current = Path(self._context_path).resolve()
        except OSError:
            return
        if current == root:
            return
        parent = current.parent
        try:
            parent.relative_to(root)
        except ValueError:
            return
        self._context_path = str(parent)
        self._render_context_files()

    def _on_tool_call(self, event: dict[str, Any]) -> None:
        sid = str(self._response_session_id or self.active_session_id or "")
        if not sid:
            return
        items = self._trace.setdefault(sid, [])
        call_id = str(event.get("call_id") or "") or f"local-{len(items) + 1}"
        self._trace_call_sessions[call_id] = sid
        if any(str(existing.get("call_id")) == call_id for existing in items):
            return
        items.append(
            {
                "call_id": call_id,
                "name": str(event.get("name") or "tool"),
                "arguments": str(event.get("arguments") or ""),
                "status": "running",
                "result": "",
                "duration_ms": None,
            }
        )
        if len(items) > 100:
            del items[:-100]
        if sid == self.active_session_id:
            self._render_trace()

    def _on_tool_result(self, event: dict[str, Any]) -> None:
        # The model continues after a tool with a genuinely new message: disarm
        # the duplicate-assistant guard (issue #32).
        self._finalized_guard_valid = False
        call_id = str(event.get("call_id") or "")
        sid = self._trace_call_sessions.get(call_id) or str(
            self._response_session_id or self.active_session_id or ""
        )
        if not sid:
            return
        items = self._trace.setdefault(sid, [])
        target = None
        if call_id:
            target = next((it for it in reversed(items) if str(it.get("call_id")) == call_id), None)
        name = str(event.get("name") or "tool")
        if target is None:
            target = next(
                (it for it in reversed(items) if it.get("status") == "running" and it.get("name") == name),
                None,
            )
        if target is None:
            target = {
                "call_id": call_id or f"local-{len(items) + 1}",
                "name": name,
                "arguments": "",
                "status": "running",
                "result": "",
                "duration_ms": None,
            }
            items.append(target)
        status_text = str(event.get("status") or "")
        denied = status_text.strip().startswith(DENIED_APPROVAL_RESULTS)
        ok = bool(event.get("ok"))
        target["status"] = "denied" if denied else ("ok" if ok else "error")
        target["result"] = status_text[:400]
        duration = event.get("duration_ms")
        if isinstance(duration, (int, float)):
            target["duration_ms"] = int(duration)
        if sid == self.active_session_id:
            self._render_trace()

    # ---- permission cards --------------------------------------------
    def _insert_approval_card(self, card: ApprovalCard) -> None:
        try:
            if card.parent() is None:
                card.setParent(self.chat_inner)
            if self.chat_layout.indexOf(card) < 0:
                count = self.chat_layout.count()
                self.chat_layout.insertWidget(max(0, count - 1), card)
        except RuntimeError:
            pass

    def _detach_approval_cards(self) -> None:
        for entry in self._approvals.values():
            card = entry.get("widget")
            if card is None:
                continue
            try:
                self.chat_layout.removeWidget(card)
                card.hide()
                card.setParent(None)
            except RuntimeError:
                pass

    def _active_approval_cards(self) -> list[ApprovalCard]:
        cards: list[ApprovalCard] = []
        for entry in self._approvals.values():
            if entry.get("session_id") != self.active_session_id:
                continue
            card = entry.get("widget")
            if card is not None:
                cards.append(card)
        return cards

    def _trim_approvals(self) -> None:
        if len(self._approvals) <= 30:
            return
        for approval_id, entry in list(self._approvals.items()):
            if len(self._approvals) <= 30:
                break
            if not entry.get("resolved"):
                continue
            card = entry.get("widget")
            if card is not None:
                try:
                    card.stop_timer()
                    card.hide()
                    card.setParent(None)
                    card.deleteLater()
                except RuntimeError:
                    pass
            self._approvals.pop(approval_id, None)

    def _on_approval_requested(self, event: dict[str, Any]) -> None:
        approval_id = str(event.get("approval_id") or "")
        if not approval_id:
            return
        sid = str(self._response_session_id or self.active_session_id or "")
        tool_name = str(event.get("tool_name") or "tool")
        prompt_text = str(event.get("prompt") or "Allow this tool to run?")
        raw_args = event.get("arguments")
        if isinstance(raw_args, dict):
            try:
                arguments_text = json.dumps(raw_args, ensure_ascii=False, indent=2)
            except (TypeError, ValueError):
                arguments_text = str(raw_args)
        elif raw_args:
            arguments_text = str(raw_args)
        else:
            arguments_text = ""
        if len(arguments_text) > 1200:
            arguments_text = arguments_text[:1190].rstrip() + "\n…"
        mandatory = bool(event.get("mandatory"))
        try:
            ttl = max(1, int(event.get("ttl_seconds") or 120))
        except (TypeError, ValueError):
            ttl = 120
        card = ApprovalCard(
            approval_id,
            tool_name,
            prompt_text,
            arguments_text,
            mandatory=mandatory,
            ttl_seconds=ttl,
            theme=self.theme,
            parent=self.chat_inner,
        )
        card.decided.connect(
            lambda decision, aid=approval_id: self._on_approval_decided(aid, decision)
        )
        self._approvals[approval_id] = {
            "approval_id": approval_id,
            "session_id": sid,
            "tool_name": tool_name,
            "prompt": prompt_text,
            "mandatory": mandatory,
            "widget": card,
            "resolved": False,
            "decision": "",
            "audited": False,
        }
        self._trim_approvals()
        if sid == self.active_session_id:
            self.chat_stack.setCurrentWidget(self.chat_scroll)
            self._insert_approval_card(card)
            self._scroll_to_bottom(force=True)

    def _on_approval_decided(self, approval_id: str, decision: str) -> None:
        entry = self._approvals.get(approval_id)
        if not entry or entry.get("resolved"):
            return
        entry["resolved"] = True
        entry["decision"] = decision
        if self.engine is not None:
            try:
                self.engine.resolve_approval(approval_id, decision)
            except Exception:  # noqa: BLE001
                logger.debug("Could not send the approval decision", exc_info=True)
        self._audit_approval(entry, decision)

    def _on_approval_resolved(self, event: dict[str, Any]) -> None:
        approval_id = str(event.get("approval_id") or "")
        entry = self._approvals.get(approval_id)
        if not entry:
            return
        decision = str(event.get("decision") or "deny")
        if decision not in {"allow_once", "allow_session", "deny", "expired", "cancelled"}:
            decision = "deny"
        if entry.get("resolved"):
            return
        entry["resolved"] = True
        entry["decision"] = decision
        card = entry.get("widget")
        if card is not None:
            try:
                card.settle(decision)
            except RuntimeError:
                pass
        if not entry.get("audited"):
            audit_decision = "deny" if decision == "cancelled" else decision
            self._audit_approval(entry, audit_decision)

    def _audit_approval(self, entry: dict[str, Any], decision: str) -> None:
        if entry.get("audited"):
            return
        entry["audited"] = True
        sid = str(entry.get("session_id") or "")
        if not sid:
            return
        try:
            self.backend.record_approval_decision(
                sid,
                str(entry.get("tool_name") or "tool"),
                decision,
                approval_id=str(entry.get("approval_id") or ""),
                mandatory=bool(entry.get("mandatory")),
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("Could not audit the approval decision: %s", exc)

    def _save_current_scroll(self) -> None:
        if not self.active_session_id:
            return
        try:
            bar = self.chat_scroll.verticalScrollBar()
            value = -1 if self._follow_chat else int(bar.value())
        except RuntimeError:
            return
        self._chat_scroll_positions[self.active_session_id] = value

    # ==================================================================
    # Chat rendering
    # ==================================================================
    def _label(
        self,
        text: str,
        object_name: str,
        *,
        wrap: bool = False,
        rich: bool = False,
        selectable: bool = False,
    ) -> QLabel:
        label = QLabel(text)
        label.setObjectName(object_name)
        if wrap:
            label.setWordWrap(True)
        if rich:
            label.setTextFormat(Qt.TextFormat.RichText)
        if selectable:
            label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        return label

    def _render_chat(self, *, restore_scroll: bool = False) -> None:
        try:
            bar = self.chat_scroll.verticalScrollBar()
            previous_follow = self._follow_chat
            previous_value = int(bar.value())
        except RuntimeError:
            previous_follow, previous_value = True, 0
        self._detach_approval_cards()
        trace = self._detach_active_trace()
        self._update_chat_column_margins()
        clear_layout(self.chat_layout)
        session = self._active_session()
        title = str(session.get("title") or "New chat")
        approval_cards = self._active_approval_cards()
        if not self._messages and not approval_cards:
            self.empty_title.setToolTip(f"Current chat: {_elide_chars(title, 80)}")
            self.chat_stack.setCurrentWidget(self.empty_page)
            self.chat_layout.addStretch(1)
            self._follow_chat = True
            self._update_jump_btn()
            return
        self.chat_stack.setCurrentWidget(self.chat_scroll)
        last_assistant_widget: QWidget | None = None
        for msg in self._messages:
            widget = self._make_message_widget(msg)
            if widget is not None:
                self.chat_layout.addWidget(widget)
                if str(msg.get("role") or "").lower() == "assistant":
                    last_assistant_widget = widget
        for card in approval_cards:
            self.chat_layout.addWidget(card)
        if trace is not None and trace.has_content:
            if (
                self._trace_turn_complete
                and last_assistant_widget is not None
                and self.chat_layout.indexOf(last_assistant_widget) >= 0
            ):
                index = self.chat_layout.indexOf(last_assistant_widget)
                self.chat_layout.insertWidget(index, trace, 0, Qt.AlignmentFlag.AlignLeft)
            else:
                self.chat_layout.addWidget(trace, 0, Qt.AlignmentFlag.AlignLeft)
            trace.show()
        self.chat_layout.addStretch(1)
        if restore_scroll:
            saved = self._chat_scroll_positions.get(self.active_session_id)
            if saved is None or saved < 0:
                self._restore_chat_scroll(True, None)
            else:
                self._restore_chat_scroll(False, saved)
        else:
            self._restore_chat_scroll(
                previous_follow, None if previous_follow else previous_value
            )

    def _append_chat_widget(self, widget: QWidget) -> None:
        count = self.chat_layout.count()
        self.chat_layout.insertWidget(max(0, count - 1), widget)
        self.chat_stack.setCurrentWidget(self.chat_scroll)
        self._scroll_to_bottom()

    def _restore_chat_scroll(self, follow: bool, value: int | None) -> None:
        self._follow_chat = follow
        if follow:
            QTimer.singleShot(0, self._scroll_now)
            self._update_jump_btn()
            return

        def apply() -> None:
            try:
                bar = self.chat_scroll.verticalScrollBar()
                self._programmatic_scroll = True
                bar.setValue(min(int(value or 0), bar.maximum()))
                self._programmatic_scroll = False
            except RuntimeError:
                return
            self._update_jump_btn()

        QTimer.singleShot(0, apply)
        self._update_jump_btn()

    def _scroll_to_bottom(self, force: bool = False) -> None:
        """Follow new content only when the user is at the bottom, or on force."""
        if force:
            self._follow_chat = True
        if not self._follow_chat:
            self._update_jump_btn()
            return
        QTimer.singleShot(0, self._scroll_now)

    def _scroll_now(self) -> None:
        try:
            bar = self.chat_scroll.verticalScrollBar()
            self._programmatic_scroll = True
            bar.setValue(bar.maximum())
            self._programmatic_scroll = False
        except RuntimeError:
            return
        self._update_jump_btn()

    def _on_chat_scroll_value(self, value: int) -> None:
        if self._programmatic_scroll:
            return
        try:
            bar = self.chat_scroll.verticalScrollBar()
        except RuntimeError:
            return
        if bar.maximum() <= 0 or value >= bar.maximum() - 32:
            self._follow_chat = True
            self._update_jump_btn()
            return
        self._follow_chat = False
        self._update_jump_btn()

    def _on_chat_range_changed(self, minimum: int, maximum: int) -> None:
        if self._programmatic_scroll:
            return
        try:
            bar = self.chat_scroll.verticalScrollBar()
        except RuntimeError:
            return
        if self._follow_chat:
            if bar.maximum() != bar.value():
                self._scroll_now()
            return
        if bar.maximum() <= 0:
            self._follow_chat = True
            self._update_jump_btn()
            return
        self._update_jump_btn()

    def _jump_to_latest(self) -> None:
        self._follow_chat = True
        self._scroll_now()

    def _position_jump_btn(self) -> None:
        btn = getattr(self, "jump_btn", None)
        if btn is None:
            return
        try:
            viewport = self.chat_scroll.viewport()
            btn.adjustSize()
            x = max(12, viewport.width() - btn.width() - 22)
            y = max(12, viewport.height() - btn.height() - 16)
            btn.move(x, y)
        except RuntimeError:
            pass

    def _update_jump_btn(self) -> None:
        btn = getattr(self, "jump_btn", None)
        if btn is None:
            return
        try:
            bar = self.chat_scroll.verticalScrollBar()
            show = (
                not self._follow_chat
                and self.chat_stack.currentWidget() is self.chat_scroll
                and bar.maximum() - bar.value() > 32
            )
            if show:
                self._position_jump_btn()
                btn.show()
                btn.raise_()
            else:
                btn.hide()
        except RuntimeError:
            pass

    def _make_message_widget(self, msg: dict[str, Any]) -> QWidget | None:
        role = str(msg.get("role") or "assistant").lower()
        text = str(msg.get("text") or "")
        attachments = [
            item for item in (msg.get("attachments") or []) if isinstance(item, dict)
        ]
        if not text and not (role == "user" and attachments):
            return None
        if role == "user":
            return self._make_user_widget(text, attachments)
        if role == "assistant":
            created = msg.get("created_at")
            return self._make_assistant_widget(
                text, _relative_time(created) if created else "Just now"
            )
        if role == "tool":
            # Legacy tool records render as a small dim line, never as a
            # centered monospace JSON pill.
            return self._make_tool_row(text)
        return self._make_system_pill(text)

    def _make_assistant_widget(self, text: str, time_text: str = "Just now") -> QWidget:
        row, body_layout = self._build_assistant_shell(time_text, text)
        self._render_assistant_body(body_layout, text)
        return row

    def _make_user_widget(
        self, text: str, attachments: list[dict[str, Any]] | None = None
    ) -> QWidget:
        row = QWidget()
        outer = QVBoxLayout(row)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(6)
        bubble_row = QHBoxLayout()
        bubble_row.setContentsMargins(0, 0, 0, 0)
        bubble_row.setSpacing(0)
        bubble_row.addStretch(1)
        bubble = QFrame(row)
        bubble.setObjectName("userBubble")
        bubble.setMaximumWidth(600)
        bubble_layout = QVBoxLayout(bubble)
        bubble_layout.setContentsMargins(16, 12, 16, 12)
        bubble_layout.setSpacing(0)
        label = QLabel(text, bubble)
        label.setObjectName("userText")
        label.setWordWrap(True)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        bubble_layout.addWidget(label)
        bubble_row.addWidget(bubble, 0, Qt.AlignmentFlag.AlignTop)
        outer.addLayout(bubble_row)
        if attachments:
            chips_row = QHBoxLayout()
            chips_row.setContentsMargins(0, 0, 0, 0)
            chips_row.setSpacing(6)
            chips_row.addStretch(1)
            for meta in attachments:
                chip = self._make_message_attach_chip(meta, row)
                chips_row.addWidget(chip, 0, Qt.AlignmentFlag.AlignTop)
            outer.addLayout(chips_row)
        return row

    def _make_message_attach_chip(
        self, meta: dict[str, Any], parent: QWidget
    ) -> QFrame:
        card = QFrame(parent)
        card.setObjectName("msgAttach")
        layout = QHBoxLayout(card)
        layout.setContentsMargins(9, 4, 10, 4)
        layout.setSpacing(6)
        kind = str(meta.get("kind") or "text")
        icon_name = "image" if kind == "image" else "file"
        layout.addWidget(
            icon_label(icon_name, self.theme, size=12, color_key="accent" if kind != "image" else "text_dim")
        )
        name = str(meta.get("name") or "file")
        name_label = QLabel(_elide_chars(name, 28), card)
        name_label.setObjectName("msgAttachName")
        name_label.setToolTip(name)
        layout.addWidget(name_label)
        meta_label_widget = QLabel("· " + meta_label(meta), card)
        meta_label_widget.setObjectName("msgAttachMeta")
        error = str(meta.get("error") or "")
        if error:
            card.setToolTip(error)
            meta_label_widget.setToolTip(error)
        layout.addWidget(meta_label_widget)
        card.setMaximumWidth(360)
        return card

    def _make_system_pill(self, text: str) -> QWidget:
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 2, 0, 2)
        layout.setSpacing(12)
        layout.addStretch(0)
        left = QFrame(row)
        left.setObjectName("sysLine")
        left.setFixedHeight(1)
        left.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        layout.addWidget(left, 1, Qt.AlignmentFlag.AlignVCenter)
        label = QLabel(text, row)
        label.setObjectName("sysPill")
        label.setWordWrap(True)
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        label.setMaximumWidth(440)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(label, 0, Qt.AlignmentFlag.AlignVCenter)
        right = QFrame(row)
        right.setObjectName("sysLine")
        right.setFixedHeight(1)
        right.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        layout.addWidget(right, 1, Qt.AlignmentFlag.AlignVCenter)
        return row

    def _make_tool_row(self, text: str) -> QWidget:
        """Compact left-aligned dim line for a recorded tool activity."""
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        layout.addWidget(
            icon_label("wrench", self.theme, size=11, color_key="text_faint")
        )
        label = QLabel(text, row)
        label.setObjectName("toolMsg")
        label.setWordWrap(True)
        label.setMaximumWidth(640)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(label, 0, Qt.AlignmentFlag.AlignTop)
        layout.addStretch(1)
        return row

    def _build_assistant_shell(
        self, time_text: str, body_text: str | None = None
    ) -> tuple[QWidget, QVBoxLayout]:
        row = QWidget()
        row.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(14)
        layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        layout.addWidget(
            Avatar(30, 20, object_name="avatarMsg", parent=row),
            0,
            Qt.AlignmentFlag.AlignTop,
        )
        col = QWidget(row)
        col.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        col_layout = QVBoxLayout(col)
        col_layout.setContentsMargins(0, 0, 0, 0)
        col_layout.setSpacing(1)
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(5)
        name = QLabel("Hippo", col)
        name.setObjectName("aName")
        sep = QLabel("·", col)
        sep.setObjectName("aTime")
        time_label = QLabel(time_text, col)
        time_label.setObjectName("aTime")
        header.addWidget(name)
        header.addWidget(sep)
        header.addWidget(time_label)
        header.addStretch(1)
        if body_text is not None:
            copy_btn = IconButton(
                "copy",
                size=22,
                icon_size=12,
                tooltip="Copy message",
                parent=col,
                theme=self.theme,
            )
            copy_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            copy_btn.clicked.connect(
                lambda _=False, t=body_text: self._copy_message(t)
            )
            copy_btn.hide()
            row._hover_btn = copy_btn  # type: ignore[attr-defined]
            # Keep a reserved 22px slot so showing the copy button on hover
            # never changes the header height or moves the message text.
            copy_slot = QWidget(col)
            copy_slot.setFixedSize(22, 22)
            slot_layout = QVBoxLayout(copy_slot)
            slot_layout.setContentsMargins(0, 0, 0, 0)
            slot_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
            slot_layout.addWidget(copy_btn)
            header.addWidget(copy_slot, 0, Qt.AlignmentFlag.AlignVCenter)
        col_layout.addLayout(header)
        body_wrap = QWidget(col)
        body_layout = QVBoxLayout(body_wrap)
        body_layout.setContentsMargins(0, 6, 0, 0)
        body_layout.setSpacing(0)
        col_layout.addWidget(body_wrap)
        layout.addWidget(col, 1)
        return row, body_layout

    def _md_html(self, text: str) -> str:
        p = palette(self.theme)
        escaped = html.escape(text)
        code_style = (
            f"font-family:'JetBrains Mono','Cascadia Code',Consolas,monospace; "
            f"font-size:92%; color:{p['text']}; background-color:{p['panel_2']};"
        )
        escaped = re.sub(
            r"`([^`\n]+)`",
            lambda m: f'<span style="{code_style}">{m.group(1)}</span>',
            escaped,
        )
        escaped = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", escaped)
        escaped = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<i>\1</i>", escaped)
        parts: list[str] = []
        for para in re.split(r"\n{2,}", escaped):
            part = para.strip()
            if not part:
                continue
            chunks: list[tuple[str, str]] = []
            for line in part.split("\n"):
                heading = re.match(r"^(#{1,6})\s+(.+)$", line)
                if heading:
                    size = 17 if len(heading.group(1)) <= 2 else 15
                    chunks.append(
                        (
                            "block",
                            f'<div style="font-size:{size}px;font-weight:600;'
                            f'line-height:140%;margin:12px 0 6px 0;">{heading.group(2)}</div>',
                        )
                    )
                    continue
                quote = re.match(r"^\s*&gt;\s?(.*)$", line)
                if quote:
                    chunks.append(
                        (
                            "block",
                            f'<div style="margin:4px 0 4px 8px;line-height:165%;'
                            f'color:{p["text_dim"]};">&#9615;&nbsp; {quote.group(1)}</div>',
                        )
                    )
                    continue
                bullet = re.match(r"^\s*[-*•]\s+(.+)$", line)
                if bullet:
                    chunks.append(
                        (
                            "block",
                            f'<div style="margin:3px 0 3px 18px;line-height:165%;">&bull;&nbsp; '
                            f"{bullet.group(1)}</div>",
                        )
                    )
                    continue
                numbered = re.match(r"^\s*(\d+)[.)]\s+(.+)$", line)
                if numbered:
                    chunks.append(
                        (
                            "block",
                            f'<div style="margin:3px 0 3px 18px;line-height:165%;">'
                            f"{numbered.group(1)}.&nbsp; {numbered.group(2)}</div>",
                        )
                    )
                    continue
                chunks.append(("text", line))
            pieces: list[str] = []
            pending: list[str] = []
            for chunk_kind, content in chunks:
                if chunk_kind == "text":
                    pending.append(content)
                    continue
                if pending:
                    pieces.append("<br>".join(pending))
                    pending = []
                pieces.append(content)
            if pending:
                pieces.append("<br>".join(pending))
            body = "".join(pieces).strip()
            if body:
                parts.append(
                    f'<div style="margin:0 0 10px 0;line-height:165%;">{body}</div>'
                )
        return "".join(parts) or '<div style="margin:0;line-height:155%;">&nbsp;</div>'

    def _with_caret(self, body: str, color: str) -> str:
        caret = f'<span style="color:{color};">▍</span>'
        if body.endswith("</div>"):
            return body[: -len("</div>")] + caret + "</div>"
        return body + caret

    def _markdown_segments(self, text: str) -> list[tuple[str, ...]]:
        pattern = re.compile(r"```([^\n`]*)\n?(.*?)(?:```|$)", re.S)
        segments: list[tuple[str, ...]] = []
        pos = 0
        for match in pattern.finditer(text):
            before = text[pos : match.start()]
            if before.strip():
                segments.append(("text", before.strip()))
            lang = match.group(1).strip()
            code = match.group(2).rstrip("\n")
            segments.append(("code", lang, code))
            pos = match.end()
        tail = text[pos:]
        if tail.strip():
            segments.append(("text", tail.strip()))
        if not segments and text.strip():
            segments.append(("text", text.strip()))
        return segments

    def _copy_code(self, code: str, button: QPushButton | None = None) -> None:
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(code)
        if button is not None:
            try:
                button.setText("Copied")
                button.setEnabled(False)
                QTimer.singleShot(
                    1400, lambda b=button: self._restore_copy_button(b)
                )
            except RuntimeError:
                pass
        self.show_toast("Code copied to clipboard ✓", "ok")

    def _restore_copy_button(self, button: QPushButton) -> None:
        try:
            button.setText("Copy")
            button.setEnabled(True)
        except RuntimeError:
            pass

    def _copy_message(self, text: str) -> None:
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(str(text or ""))
        self.show_toast("Message copied to clipboard ✓", "ok")

    def _make_code_block(self, lang: str, code: str) -> QFrame:
        p = palette(self.theme)
        frame = QFrame()
        frame.setObjectName("codeBlock")
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        head = QFrame(frame)
        head.setObjectName("codeHead")
        head_layout = QHBoxLayout(head)
        head_layout.setContentsMargins(12, 6, 12, 6)
        head_layout.setSpacing(6)
        lang_label = QLabel((lang or "text").strip().lower(), head)
        lang_label.setObjectName("codeLang")
        head_layout.addWidget(lang_label)
        head_layout.addStretch(1)
        copy_btn = QPushButton("Copy", head)
        copy_btn.setObjectName("copyBtn")
        copy_btn.setIcon(icon("copy", p["text_faint"], 11))
        copy_btn.setIconSize(QSize(11, 11))
        copy_btn.setText("Copy")
        copy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        copy_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        copy_btn.setToolTip("Copy code")
        head_layout.addWidget(copy_btn)
        layout.addWidget(head)
        editor = QPlainTextEdit(frame)
        editor.setObjectName("codeText")
        copy_btn.clicked.connect(
            lambda _=False, e=editor, b=copy_btn: self._copy_code(e.toPlainText(), b)
        )
        editor.setReadOnly(True)
        editor.setFrameShape(QFrame.Shape.NoFrame)
        highlighter = CodeHighlighter(
            editor.document(), language=lang or "text", theme=self.theme
        )
        editor._highlighter = highlighter  # type: ignore[attr-defined]
        frame._highlighter = highlighter  # type: ignore[attr-defined]
        editor.setPlainText(code)
        editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        editor.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        editor.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        lines = max(1, code.count("\n") + 1)
        editor.setFixedHeight(min(340, 28 + lines * 20))
        layout.addWidget(editor)
        return frame

    def _render_assistant_body(self, layout: QVBoxLayout, text: str) -> None:
        clear_layout(layout)
        layout.setContentsMargins(0, 2, 0, 0)
        layout.setSpacing(0)
        segments = self._markdown_segments(text)
        if not segments:
            segments = [("text", "")]
        last_index = len(segments) - 1
        for index, segment in enumerate(segments):
            if segment[0] == "code":
                frame = self._make_code_block(segment[1], segment[2])
                layout.addWidget(frame)
            else:
                label = self._label(
                    "", "aBody", wrap=True, rich=True, selectable=True
                )
                label.setText(self._md_html(segment[1]))
                layout.addWidget(label)
            if index < last_index:
                layout.addSpacing(10)

    # ==================================================================
    # Theme, voice and composer state
    # ==================================================================
    def _apply_theme(self, theme: str) -> None:
        self.theme = "light" if str(theme).lower() == "light" else "dark"
        p = palette(self.theme)
        app = QApplication.instance()
        if app is not None:
            app.setStyleSheet(build_stylesheet(self.theme))

        for button, icon_name in getattr(self, "_win_buttons", []):
            try:
                button.setIcon(icon(icon_name, p["text_faint"], 11))
            except RuntimeError:
                pass
        self._update_maximize_icon()
        self._update_window_shadow()
        if hasattr(self, "composer"):
            try:
                self._composer_shadow.setColor(
                    self._shadow_color(alpha_dark=95, alpha_light=55)
                )
            except RuntimeError:
                pass
        if hasattr(self, "settings_btn"):
            for button in self.findChildren(IconButton):
                try:
                    button.set_theme(self.theme)
                except RuntimeError:
                    pass
            for orb in self.findChildren(VoiceOrb):
                try:
                    orb.set_theme(self.theme)
                except RuntimeError:
                    pass
            for btn in self.findChildren(ToolbarButton):
                try:
                    btn.set_theme(self.theme)
                except RuntimeError:
                    pass
            for trace_widget in self.findChildren(ActivityTraceWidget):
                try:
                    trace_widget.set_theme(self.theme)
                except RuntimeError:
                    pass
            if self._active_trace is not None:
                try:
                    self._active_trace.set_theme(self.theme)
                except RuntimeError:
                    pass
            for entry in self._approvals.values():
                card = entry.get("widget")
                if card is not None:
                    try:
                        card.set_theme(self.theme)
                    except RuntimeError:
                        pass
            set_label_icon(
                self.workspace_icon, "folder_open", self.theme, size=13, color_key="text_faint"
            )
            try:
                set_label_icon(
                    self.workspace_chevron,
                    "chevron",
                    self.theme,
                    size=11,
                    color_key="text_faint",
                )
            except RuntimeError:
                pass
            self.auto_toggle.set_theme(self.theme)
            self.theme_btn.set_icon_name(
                "sun" if self.theme == "light" else "moon",
                "Switch to dark theme"
                if self.theme == "light"
                else "Switch to light theme",
            )
            if hasattr(self, "bolt_icon"):
                try:
                    set_label_icon(
                        self.bolt_icon,
                        "bolt",
                        self.theme,
                        size=12,
                        color_key="accent",
                        fill=True,
                    )
                except RuntimeError:
                    pass
            try:
                self.tab_scroll_left.setIcon(icon("chevron_left", p["text_faint"], 11))
                self.tab_scroll_right.setIcon(icon("chevron_right", p["text_faint"], 11))
            except RuntimeError:
                pass
            if getattr(self, "_banner_kind", ""):
                try:
                    set_label_icon(
                        self.status_banner_icon,
                        "alert" if self._banner_kind == "bad" else "clock",
                        self.theme,
                        size=14,
                        color_key="red" if self._banner_kind == "bad" else "accent",
                    )
                except RuntimeError:
                    pass
            for entry in getattr(self, "_welcome_icons", []):
                label, icon_name, color_key = entry[0], entry[1], entry[2]
                size = entry[3] if len(entry) > 3 else 14
                try:
                    set_label_icon(
                        label, icon_name, self.theme, size=size, color_key=color_key
                    )
                except RuntimeError:
                    pass
            for tab_btn, icon_name in (
                (getattr(self, "ctx_tab_files", None), "folder_open"),
                (getattr(self, "ctx_tab_trace", None), "activity"),
                (getattr(self, "ctx_tab_context", None), "layers"),
            ):
                if tab_btn is None:
                    continue
                try:
                    active = tab_btn.property("active") == "true"
                    color = p["accent_text"] if active else p["text_faint"]
                    tab_btn.setIcon(icon(icon_name, color, 13))
                except RuntimeError:
                    pass
            try:
                self.pb_wave.set_theme(self.theme)
            except (AttributeError, RuntimeError):
                pass
            self._refresh_send_icon()
            self.send_btn.setIconSize(QSize(17, 17))
            if hasattr(self, "stop_btn"):
                self.stop_btn.setIcon(QIcon(icon_pixmap("stop", "#ffffff", 12, fill=True)))
                self.stop_btn.setIconSize(QSize(14, 14))
            self.veil.set_theme(self.theme)
            self.toast_manager.set_theme(self.theme)
            self.settings_page.apply_theme(self.theme)
            self._apply_voice_controls()
            if self.app_frame is not None:
                self.settings_page.setGeometry(self.app_frame.rect())
            was_streaming = self._stream_widget is not None
            if was_streaming:
                self._stream_widget = None
                self._stream_body = None
                self._stream_label = None
                self._stream_items = []
                self._stream_signature = None
            for editor in self.findChildren(QPlainTextEdit, "codeText"):
                highlighter = getattr(editor, "_highlighter", None)
                if highlighter is not None:
                    try:
                        highlighter.set_theme(self.theme)
                    except RuntimeError:
                        pass
            self._render_sessions()
            self._refresh_workspace_ui()
            self._render_attachments()
            self._update_panel_buttons()
            self._render_trace()
            if self._messages:
                self._render_chat()
            if (
                was_streaming
                and self._stream_replies
                and self._assistant_text
                and self._response_session_id == self.active_session_id
            ):
                self._render_streaming_assistant()
            self._update_title_status(
                self._engine_status_text, self._engine_status_kind
            )

    def _toggle_theme(self) -> None:
        new_theme = "light" if self.theme == "dark" else "dark"
        try:
            self.backend.set_gui_setting("theme", new_theme)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Could not persist theme: %s", exc)
        self._apply_theme(new_theme)

    def _apply_voice_state(self, emit_engine: bool = False) -> None:
        if self.engine is not None:
            self.engine.set_muted(not self._voice_on or self._mic_paused)
        self._apply_voice_controls()
        if hasattr(self, "session_layout"):
            self._render_sessions()

    def _apply_voice_controls(self) -> None:
        if not hasattr(self, "mic_btn"):
            return
        p = palette(self.theme)
        _set_prop(self.mic_btn, "paused", "true" if (self._mic_paused or not self._voice_on) else "false")
        _set_prop(self.mic_btn, "muted", "true" if not self._voice_on else "false")
        self.mic_btn.setEnabled(self._voice_on and not self._restarting)
        icon_color = p["accent_text"] if self._voice_on else p["text_faint"]
        self.mic_btn.setIcon(icon("mic", icon_color, 15))
        self.mic_btn.setIconSize(QSize(15, 15))
        if not self._voice_on:
            tip = "Voice input off — enable it in Settings"
        elif self._mic_paused:
            tip = "Resume mic (Space)"
        else:
            tip = "Pause mic (Space)"
        self.mic_btn.setToolTip(tip)
        self.listen_pill.setVisible(self._voice_on or not self._ready)
        timer = getattr(self, "_rec_timer", None)
        if not self._ready:
            _set_prop(self.listen_pill, "paused", "false")
            _set_prop(self.listen_pill, "connecting", "true")
            state = self._state
            if state == "reconnecting":
                label = "Reconnecting…"
            elif state in {"disconnected", "stopped"}:
                label = "Offline"
            elif state == "starting":
                label = "Starting…"
            else:
                label = "Connecting…"
            self.listen_label.setText(label)
            self.listen_time.setText("")
            if timer is not None and timer.isActive():
                timer.stop()
            self._sync_orb_states()
            return
        _set_prop(self.listen_pill, "connecting", "false")
        _set_prop(
            self.listen_pill,
            "paused",
            "true" if (self._mic_paused or not self._voice_on) else "false",
        )
        if not self._voice_on:
            text = "Mic paused"
        elif self._mic_paused:
            text = "Mic paused"
        elif self._speaking:
            text = "Speaking"
        elif self._hearing:
            text = "Hearing you…"
        elif self._response_active or self._pending_send:
            text = "Thinking…"
        else:
            text = "Listening"
        self.listen_label.setText(text)
        if self._voice_on and not self._mic_paused:
            self.listen_time.setText(self._format_seconds(self._session_seconds))
        else:
            self.listen_time.setText("")
        if timer is not None:
            if self._voice_on and not self._mic_paused and not self._restarting:
                if not timer.isActive():
                    timer.start()
            else:
                timer.stop()
        self._sync_orb_states()

    @staticmethod
    def _format_seconds(seconds: int) -> str:
        total = max(0, int(seconds))
        return f"{total // 60:02d}:{total % 60:02d}"

    def _toggle_mic(self) -> None:
        if not self._voice_on or self._restarting:
            return
        self._mic_paused = not self._mic_paused
        self._apply_voice_state()
        self._render_sessions()

    def _tick_recording(self) -> None:
        if not self._voice_on or self._mic_paused or self._restarting:
            return
        self._session_seconds += 1
        self.listen_time.setText(self._format_seconds(self._session_seconds))

    def _refresh_send_icon(self) -> None:
        """The send icon follows the button state: the palette ``send_text``
        token on the orange gradient, ``text_faint`` once disabled so it stays
        readable over the ``card`` background in the light theme (issue #21-era
        wash-out). Replaces the old hardcoded white."""
        if not hasattr(self, "send_btn"):
            return
        p = palette(self.theme)
        color = p["send_text"] if self.send_btn.isEnabled() else p["text_faint"]
        self.send_btn.setIcon(icon("arrow_up", color, 17))

    def _update_composer_state(self) -> None:
        if not hasattr(self, "send_btn"):
            return
        can_send = (
            self._ready
            and not self._restarting
            and not self._response_active
            and not self._pending_send
        )
        self.send_btn.setEnabled(can_send)
        self._refresh_send_icon()
        busy = self._response_active or self._pending_send or self._speaking
        show_stop = busy and not self._restarting
        self.stop_btn.setVisible(show_stop)
        self.send_btn.setVisible(not show_stop)
        self.stop_btn.setEnabled(
            show_stop and self.engine is not None and not self._restarting
        )
        try:
            self.stop_btn.setIcon(QIcon(icon_pixmap("stop", "#ffffff", 12, fill=True)))
            self.stop_btn.setIconSize(QSize(14, 14))
        except RuntimeError:
            pass
        self.msg_input.setEnabled(not self._restarting)
        self.auto_toggle.setEnabled(not self._restarting)
        self.attach_btn.setEnabled(not self._restarting)
        self.new_session_btn.setEnabled(not self._restarting)
        self.settings_btn.setEnabled(not self._restarting)
        self._apply_voice_controls()

    def _on_composer_auto_toggled(self, checked: bool) -> None:
        self._auto_submit = bool(checked)
        try:
            self.backend.set_gui_setting("auto_submit", self._auto_submit)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Could not save auto_submit: %s", exc)
        self.settings_page.set_auto_submit_silent(self._auto_submit)

    # ==================================================================
    # Engine status and health
    # ==================================================================
    def _update_engine_ui(self, text: str, kind: str = "ok") -> None:
        self._engine_status_text = str(text or "")
        self._engine_status_kind = str(kind or "ok")
        try:
            self.settings_page.set_engine_state(text, kind)
        except RuntimeError:
            pass
        self._update_title_status(self._engine_status_text, self._engine_status_kind)

    def _show_status_banner(self, message: str, kind: str = "bad") -> None:
        clean = " ".join(str(message or "").split())[:400]
        if not clean:
            return
        self._banner_kind = kind or "bad"
        try:
            self.status_banner_label.setText(clean)
            _set_prop(self.status_banner, "kind", kind)
            set_label_icon(
                self.status_banner_icon,
                "alert" if kind == "bad" else "clock",
                self.theme,
                size=14,
                color_key="red" if kind == "bad" else "accent",
            )
            self.status_banner.setVisible(True)
        except RuntimeError:
            pass
        logger.info("Engine status banner: %s", clean)

    def _hide_status_banner(self) -> None:
        try:
            self.status_banner.hide()
        except RuntimeError:
            pass

    # ==================================================================
    # Engine events
    # ==================================================================
    def _reset_stream_state(self) -> None:
        self._stream_timer.stop()
        self._assistant_text = ""
        self._stream_widget = None
        self._stream_body = None
        self._stream_label = None
        self._stream_items = []
        self._stream_signature = None
        self._response_session_id = None

    def _ensure_stream_widget(self) -> None:
        if self._stream_widget is not None:
            return
        row, body_layout = self._build_assistant_shell("Just now")
        self._stream_widget = row
        self._stream_body = body_layout
        if self._response_session_id is None:
            self._response_session_id = self.active_session_id
        self._ensure_active_trace_in_layout()
        self._append_chat_widget(row)

    def _request_stream_render(self) -> None:
        if not self._stream_timer.isActive():
            self._stream_timer.start()

    def _render_streaming_assistant(self) -> None:
        if self._closing or self._response_session_id != self.active_session_id:
            return
        self._ensure_stream_widget()
        if self._stream_body is None:
            return
        segments = self._markdown_segments(self._assistant_text)
        if not segments:
            segments = [("text", "")]
        signature = [
            (segment[0], segment[1] if segment[0] == "code" else "") for segment in segments
        ]
        if signature != self._stream_signature or len(self._stream_items) != len(segments):
            self._rebuild_stream_body(segments)
            self._stream_signature = signature
        else:
            self._update_stream_body(segments)
        self._scroll_to_bottom()

    def _rebuild_stream_body(self, segments: list[tuple[str, ...]]) -> None:
        """Create the streaming widgets once per structure change."""
        if self._stream_body is None:
            return
        clear_layout(self._stream_body)
        self._stream_body.setContentsMargins(0, 2, 0, 0)
        self._stream_body.setSpacing(0)
        self._stream_items = []
        last_index = len(segments) - 1
        for index, segment in enumerate(segments):
            if segment[0] == "code":
                frame = self._make_code_block(segment[1], segment[2])
                editor = frame.findChild(QPlainTextEdit, "codeText")
                self._stream_items.append({"kind": "code", "editor": editor})
                self._stream_body.addWidget(frame)
            else:
                label = self._label("", "aBody", wrap=True, rich=True, selectable=True)
                self._stream_items.append({"kind": "text", "label": label})
                self._stream_body.addWidget(label)
            if index < last_index:
                self._stream_body.addSpacing(10)
        self._update_stream_body(segments)

    def _update_stream_body(self, segments: list[tuple[str, ...]]) -> None:
        """Update existing streaming widgets in place, without a layout rebuild."""
        p = palette(self.theme)
        last_index = len(segments) - 1
        for index, (segment, item) in enumerate(zip(segments, self._stream_items)):
            if segment[0] == "code":
                editor = item.get("editor")
                if editor is None:
                    continue
                code = segment[2]
                if editor.toPlainText() != code:
                    editor.setPlainText(code)
                lines = max(1, code.count("\n") + 1)
                editor.setFixedHeight(min(340, 28 + lines * 20))
            else:
                label = item.get("label")
                if label is None:
                    continue
                body = self._md_html(segment[1])
                if index == last_index:
                    body = self._with_caret(body, p["accent"])
                label.setText(body)

    def _finalize_assistant(self, text: str | None = None) -> None:
        final_text = self._assistant_text if text is None else str(text)
        final_text = str(final_text or "")
        old_widget = self._stream_widget
        target_session = self._response_session_id or self.active_session_id
        self._stream_timer.stop()
        self._assistant_text = ""
        self._stream_widget = None
        self._stream_body = None
        self._stream_label = None
        self._stream_items = []
        self._stream_signature = None
        if target_session and final_text.strip():
            if (
                self._finalized_guard_valid
                and final_text == self._last_finalized_assistant
            ):
                # Issue #32: one LLM round finalizes the pre-tool line twice —
                # the tool_call event persists it, then the transcript.done at
                # response end carries the identical text. Persist and render
                # it once. A user event or tool result in between disarms the
                # guard, so a genuine repeat still saves.
                return
            try:
                self.backend.append_message(target_session, "assistant", final_text)
            except Exception as exc:  # noqa: BLE001
                logger.exception("Could not save assistant message: %s", exc)
            self._last_finalized_assistant = final_text
            self._finalized_guard_valid = True
            try:
                self.sessions = self.backend.sessions()
            except Exception:  # noqa: BLE001
                pass
            if target_session == self.active_session_id and not self._closing:
                self._messages = self.backend.messages(self.active_session_id)
                self._render_sessions()
                if old_widget is not None and old_widget.parent() is not None:
                    index = self.chat_layout.indexOf(old_widget)
                    if index >= 0:
                        # Swap the live widget for the final one in place so the
                        # chat does not rebuild and the scroll position stays.
                        replacement = self._make_assistant_widget(final_text, "Just now")
                        self.chat_layout.insertWidget(index, replacement)
                        self.chat_layout.removeWidget(old_widget)
                        old_widget.hide()
                        old_widget.setParent(None)
                        old_widget.deleteLater()
                        self._scroll_to_bottom()
                        self._update_jump_btn()
                        return
                self.chat_stack.setCurrentWidget(self.chat_scroll)
                self._ensure_active_trace_in_layout()
                widget = self._make_assistant_widget(final_text, "Just now")
                self._append_chat_widget(widget)
                self._scroll_to_bottom()
            else:
                self._render_sessions()
        elif old_widget is not None and target_session == self.active_session_id and not self._closing:
            index = self.chat_layout.indexOf(old_widget)
            if index >= 0:
                self.chat_layout.removeWidget(old_widget)
            old_widget.hide()
            old_widget.setParent(None)
            old_widget.deleteLater()
            if not self._messages:
                self._render_chat()
            self._update_jump_btn()

    def _finalize_assistant_if_needed(self) -> None:
        if self._stream_widget is not None or self._assistant_text.strip():
            self._finalize_assistant()

    def _persist_and_render_message(
        self, role: str, text: str, attachments: list[dict[str, Any]] | None = None
    ) -> None:
        clean = str(text or "").strip()
        if (not clean and not attachments) or not self.active_session_id:
            return
        if role == "user":
            # A new user turn starts a fresh context: disarm the
            # duplicate-assistant guard (issue #32).
            self._finalized_guard_valid = False
        try:
            self.backend.append_message(
                self.active_session_id, role, clean, attachments=attachments
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("Could not save message: %s", exc)
            return
        previous_count = len(self._messages)
        self._messages = self.backend.messages(self.active_session_id)
        self.sessions = self.backend.sessions()
        self._render_sessions()
        if len(self._messages) == previous_count + 1:
            # Append only the new message instead of rebuilding the chat.
            self.chat_stack.setCurrentWidget(self.chat_scroll)
            widget = self._make_message_widget(self._messages[-1])
            if widget is not None:
                self._append_chat_widget(widget)
            if role == "user":
                self._position_active_trace_end()
                self._scroll_to_bottom(force=True)
            return
        self._render_chat()

    def _append_transient_pill(self, text: str) -> None:
        if not str(text or "").strip():
            return
        widget = self._make_system_pill(str(text))
        self._append_chat_widget(widget)

    def _on_event(self, event: dict[str, Any]) -> None:
        if self._closing or not isinstance(event, dict):
            return
        kind = str(event.get("type") or "")
        try:
            self._handle_trace_event(kind, event)
        except Exception:  # noqa: BLE001 - progress UI must never break the turn
            logger.debug("Step tracker failed on %s", kind, exc_info=True)
        if kind == "status":
            state = str(event.get("state") or "")
            self._state = state
            if state in {"starting", "connecting", "reconnecting"}:
                self._ready = False
                self._speaking = False
                self._hearing = False
                attempt = int(event.get("attempt") or 0)
                total = int(event.get("max") or 0)
                if state == "reconnecting":
                    detail = self._last_engine_error or "The voice server did not answer."
                    if attempt > 0 and total > 0:
                        # Bounded auto-reconnect is running; the New-chat hint
                        # would be noise while Hippo retries on its own.
                        self._show_status_banner(
                            f"Reconnecting to the voice server (attempt {attempt}/{total}) — {detail}",
                            "busy",
                        )
                    else:
                        self._show_status_banner(
                            f"Reconnecting to the voice server — {detail} {RECOVERY_HINT}",
                            "busy",
                        )
                if state in {"starting"}:
                    self._response_active = False
                    self._pending_send = False
                    self._finalize_assistant_if_needed()
                    self._reset_stream_state()
                if not self._restarting:
                    if state == "reconnecting" and attempt > 0 and total > 0:
                        self._update_engine_ui(f"Reconnecting… ({attempt}/{total})", "busy")
                    else:
                        text, k = ENGINE_STATES.get(state, (state.capitalize(), "busy"))
                        self._update_engine_ui(text, k)
                self._update_composer_state()
            elif state == "connected":
                self._speaking = False
                self._hearing = False
                self._last_engine_error = ""
                self._hide_status_banner()
                if self._restarting:
                    self._restart_ready = True
                    if self._restart_steps_done:
                        self._finish_restart(True)
                else:
                    self._update_engine_ui(
                        *ENGINE_STATES.get("connected", ("Connected", "ok"))
                    )
                self._update_composer_state()
            elif state in {"disconnected", "stopped"}:
                self._ready = False
                self._speaking = False
                self._hearing = False
                detail = self._last_engine_error or (
                    "The voice server stopped." if state == "stopped" else "The voice connection closed."
                )
                self._show_status_banner(f"{detail} {RECOVERY_HINT}", "bad")
                self._finalize_assistant_if_needed()
                self._response_active = False
                self._pending_send = False
                self._reset_stream_state()
                if self._restarting:
                    # The engine reported a failure while applying a pipeline.
                    if state == "stopped" or not self._restart_ready:
                        self._finish_restart(
                            False,
                            "Engine stopped while restarting — check the Engine tab.",
                        )
                else:
                    text, k = ENGINE_STATES.get(state, (state.capitalize(), "bad"))
                    self._update_engine_ui(text, k)
                self._update_composer_state()
        elif kind == "listening":
            self._ready = True
            self._last_engine_error = ""
            self._session_seconds = 0
            self._hide_status_banner()
            if self._state not in {"connected"}:
                self._state = "connected"
            if self._restarting:
                self._restart_ready = True
                if self._restart_steps_done:
                    self._finish_restart(True)
            else:
                self._update_engine_ui("Connected", "ok")
            self._apply_voice_controls()
            self._update_composer_state()
        elif kind == "speech_started":
            self._hearing = True
            self._apply_voice_controls()
        elif kind == "speech_stopped":
            self._hearing = False
            self._apply_voice_controls()
        elif kind == "user_transcript":
            text = str(event.get("text") or "").strip()
            if not text:
                return
            self._hearing = False
            self._finalize_assistant_if_needed()
            self._reset_stream_state()
            self._persist_and_render_message("user", text)
            self._response_session_id = self.active_session_id
            self._pending_send = True
            self._update_composer_state()
        elif kind == "response_started":
            self._finalize_assistant_if_needed()
            # A new response starts a fresh context: reset the duplicate-assistant
            # guard so only the tool_call → transcript.done repeat inside one
            # response is suppressed (issue #32).
            self._finalized_guard_valid = False
            self._response_active = True
            self._pending_send = False
            if self._response_session_id is None:
                self._response_session_id = self.active_session_id
            self._update_composer_state()
        elif kind == "assistant_delta":
            if self._response_session_id is None:
                return
            delta = str(event.get("delta") or "")
            if not delta:
                return
            if self._response_session_id != self.active_session_id:
                # Response belongs to a session the user switched away from.
                self._assistant_text += delta
                return
            self._assistant_text += delta
            if self._stream_replies and not self._restarting:
                self._request_stream_render()
        elif kind == "assistant_text":
            if self._response_session_id is None:
                return
            text = str(event.get("text") or "")
            if self._response_session_id != self.active_session_id:
                self._finalize_assistant(text if text else self._assistant_text)
                return
            self._finalize_assistant(text if text else self._assistant_text)
        elif kind == "response_done":
            if self._assistant_text.strip() or self._stream_widget is not None:
                self._finalize_assistant()
            self._response_active = False
            self._pending_send = False
            self._response_session_id = None
            self._update_composer_state()
        elif kind == "playback_started":
            self._speaking = True
            self._update_composer_state()
        elif kind == "playback_stopped":
            self._speaking = False
            self._update_composer_state()
        elif kind == "tool_call":
            self._on_tool_call(event)
            self._finalize_assistant_if_needed()
        elif kind == "tool_result":
            self._on_tool_result(event)
            self._finalize_assistant_if_needed()
        elif kind == "approval_requested":
            self._on_approval_requested(event)
        elif kind == "approval_resolved":
            self._on_approval_resolved(event)
        elif kind == "error":
            message = str(event.get("message") or "Unknown engine error").strip()
            self._last_engine_error = " ".join(message.split())[:300]
            self._show_status_banner(f"{self._last_engine_error} {RECOVERY_HINT}", "bad")
            self._pending_send = False
            if self._restarting and "could not reload" in message.lower():
                self._finish_restart(False, message)
                return
            if self._restarting and self._restart_steps_done and not self._restart_ready:
                self._finish_restart(False, message)
                return
            self._update_composer_state()

    # ==================================================================
    # Attachments
    # ==================================================================
    def _handle_drop_event(self, event: Any) -> bool:
        event_type = event.type()
        if event_type in (QEvent.Type.DragEnter, QEvent.Type.DragMove):
            mime = event.mimeData()
            if not mime.hasUrls():
                return False
            paths = [
                url.toLocalFile()
                for url in mime.urls()
                if url.isLocalFile() and url.toLocalFile()
            ]
            if not paths:
                return False
            event.acceptProposedAction()
            if not self._restarting:
                _set_prop(self.composer, "dragging", "true")
            return True
        if event_type == QEvent.Type.DragLeave:
            self._clear_drag_state()
            return True
        if event_type == QEvent.Type.Drop:
            self._clear_drag_state()
            mime = event.mimeData()
            if not mime.hasUrls():
                return False
            paths = [
                url.toLocalFile()
                for url in mime.urls()
                if url.isLocalFile() and url.toLocalFile()
            ]
            if not paths:
                return False
            event.acceptProposedAction()
            self._add_attachment_paths(paths)
            return True
        return False

    def _clear_drag_state(self) -> None:
        composer = getattr(self, "composer", None)
        if composer is None:
            return
        try:
            if composer.property("dragging") == "true":
                _set_prop(composer, "dragging", "false")
        except RuntimeError:
            pass

    def _choose_attachments(self) -> None:
        if self._restarting:
            return
        patterns = " ".join(f"*{suffix}" for suffix in sorted(SUPPORTED_SUFFIXES))
        files, _ = QFileDialog.getOpenFileNames(
            self,
            "Attach files",
            self._workspace_path or "",
            f"Supported files ({patterns});;All files (*)",
        )
        if files:
            self._add_attachment_paths(list(files))

    def _add_attachment_paths(self, paths: list[str]) -> None:
        if self._restarting:
            return
        added = 0
        for raw in paths:
            if len(self._attachments) >= MAX_FILES:
                self.show_toast(
                    f"You can attach up to {MAX_FILES} files to one message.", "err"
                )
                break
            try:
                attachment = make_attachment(raw)
            except AttachmentError as exc:
                self.show_toast(str(exc), "err")
                continue
            if any(
                existing.path.lower() == attachment.path.lower()
                for existing in self._attachments
            ):
                continue
            self._attachments.append(attachment)
            added += 1
            if attachment.status == "loading":
                self._start_attachment_worker(attachment.id, load_text)
        if added:
            self._render_attachments()

    def _start_attachment_worker(self, attachment_id: str, loader: Any) -> None:
        def run() -> None:
            target = next(
                (item for item in list(self._attachments) if item.id == attachment_id),
                None,
            )
            if target is None:
                return
            loader(target)
            try:
                self.attachment_updated.emit(attachment_id)
            except RuntimeError:
                pass

        threading.Thread(target=run, name="hippo-attachment", daemon=True).start()

    def _on_attachment_updated(self, attachment_id: str) -> None:
        if self._closing:
            return
        target = next(
            (item for item in self._attachments if item.id == attachment_id), None
        )
        if target is None:
            return
        self._render_attachments()
        if target.display_error:
            self.show_toast(f"{target.name}: {target.display_error}", "err")

    def _start_ocr(self, attachment_id: str) -> None:
        target = next(
            (item for item in self._attachments if item.id == attachment_id), None
        )
        if target is None or target.kind != "image" or target.busy:
            return
        target.error = ""
        target.status = "ocr"
        self._render_attachments()
        self._start_attachment_worker(attachment_id, load_image_ocr)

    def _remove_attachment(self, attachment_id: str) -> None:
        self._attachments = [
            item for item in self._attachments if item.id != attachment_id
        ]
        self._render_attachments()

    def _clear_attachments(self) -> None:
        if not self._attachments:
            return
        self._attachments = []
        if hasattr(self, "attach_flow"):
            self._render_attachments()

    def _render_attachments(self) -> None:
        if not hasattr(self, "attach_flow"):
            return
        clear_layout(self.attach_flow)
        if not self._attachments:
            self.attach_bar.hide()
            return
        for attachment in self._attachments:
            self.attach_flow.addWidget(self._make_attach_chip(attachment))
        self.attach_bar.show()

    @staticmethod
    def _attachment_status_text(attachment: Attachment) -> str:
        if attachment.status == "loading":
            return "Reading…"
        if attachment.status == "ocr":
            return "Reading text…"
        if attachment.kind == "image":
            if attachment.ocr and attachment.text:
                return f"{len(attachment.text)} chars"
            if attachment.error:
                return "OCR failed"
            return "Image"
        if attachment.status == "error" or attachment.error:
            return "Could not read"
        return f"{len(attachment.text)} chars"

    def _attachment_icon(self, attachment: Attachment, size: int = 22) -> QLabel:
        if attachment.kind == "image":
            label = QLabel()
            label.setFixedSize(size, size)
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            label.setStyleSheet("background: transparent; border: none;")
            pix = QPixmap(attachment.path)
            if not pix.isNull():
                label.setPixmap(
                    pix.scaled(
                        size,
                        size,
                        Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation,
                    )
                )
            else:
                set_label_icon(
                    label, "image", self.theme, size=13, color_key="text_faint"
                )
            return label
        return icon_label(
            "file",
            self.theme,
            size=13,
            color_key="accent" if attachment.kind == "document" else "text_dim",
        )

    def _make_attach_chip(self, attachment: Attachment) -> QFrame:
        chip = QFrame(self.attach_bar)
        chip.setObjectName("attachChip")
        chip.setProperty("status", "error" if attachment.display_error else "ready")
        tooltip = attachment.path
        if attachment.display_error:
            tooltip = f"{attachment.path}\n{attachment.display_error}"
        chip.setToolTip(tooltip)
        row = QHBoxLayout(chip)
        row.setContentsMargins(7, 5, 5, 5)
        row.setSpacing(6)
        row.addWidget(self._attachment_icon(attachment, 22))
        name = QLabel(_elide_chars(attachment.name, 24), chip)
        name.setObjectName("attachName")
        name.setToolTip(attachment.path)
        row.addWidget(name)
        status = QLabel(self._attachment_status_text(attachment), chip)
        status.setObjectName("attachMeta")
        row.addWidget(status)
        if attachment.kind == "image":
            action = QPushButton(chip)
            action.setObjectName("attachAction")
            action.setCursor(Qt.CursorShape.PointingHandCursor)
            action.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            if attachment.status == "ocr":
                action.setText("Reading…")
                action.setEnabled(False)
            elif attachment.ocr:
                action.setText("Text read")
                action.setEnabled(False)
                action.setToolTip("Text was read from this image and will be sent.")
            else:
                action.setText("Read text")
                action.setToolTip("Read the text in this image with local OCR")
                action.clicked.connect(
                    lambda _=False, aid=attachment.id: self._start_ocr(aid)
                )
            row.addWidget(action)
        remove = IconButton(
            "close",
            size=20,
            icon_size=10,
            tooltip="Remove attachment",
            parent=chip,
            theme=self.theme,
        )
        remove.clicked.connect(
            lambda _=False, aid=attachment.id: self._remove_attachment(aid)
        )
        row.addWidget(remove)
        return chip

    # ==================================================================
    # Sending messages
    # ==================================================================
    def _pending_approval_card(self) -> dict[str, Any] | None:
        """An unresolved approval card for the active chat, if any."""
        sid = str(self.active_session_id or "")
        for entry in self._approvals.values():
            if not entry.get("resolved") and str(entry.get("session_id") or "") == sid:
                return entry
        return None

    def _send_current(self) -> None:
        if self._restarting:
            return
        text = self.msg_input.toPlainText().strip()
        attachments = list(self._attachments)
        if not text and not attachments:
            return
        if any(attachment.busy for attachment in attachments):
            self.show_toast("Wait for the attachment to finish loading.")
            return
        pending_card = self._pending_approval_card()
        if pending_card is not None:
            # While the card waits, the tool call is pending on the voice
            # server: a typed message cannot start a response there and the
            # server rejects it (function_call_output_pending, measured
            # 2026-12-20). Point the user at the card instead.
            self.show_toast(
                "A tool is waiting for your answer — "
                "use Allow or Deny on the approval card.",
                "err",
            )
            return
        if self.engine is None or not self._ready:
            self.show_toast("Voice engine is not connected yet — wait for Listening.", "err")
            return
        if self._response_active or self._pending_send:
            self.show_toast("Wait for the current reply to finish.")
            return
        self.msg_input.clear()
        self._attachments = []
        self._render_attachments()
        self._finalize_assistant_if_needed()
        self._reset_stream_state()
        meta = [public_meta(attachment) for attachment in attachments]
        self._persist_and_render_message("user", text, meta)
        self._response_session_id = self.active_session_id
        self._pending_send = True
        self._update_composer_state()
        self.engine.send_text(build_user_prompt(text, attachments))

    def _on_escape(self) -> None:
        if self._closing:
            return
        if QApplication.activeModalWidget() is not None:
            return
        if self.settings_page.isVisible():
            self.close_settings()
            return
        if self._response_active and self.engine is not None and not self._restarting:
            self.engine.cancel_response()

    # ==================================================================
    # Settings overlay and pipeline restart
    # ==================================================================
    def open_settings(self, section: str | None = None) -> None:
        if section is not None:
            self.settings_page.show_section(section)
        else:
            self.settings_page.show_section(self.settings_page.current_section())
        self.settings_page.setGeometry(self.app_frame.rect())
        self.settings_page.show()
        self.settings_page.raise_()

    def _on_settings_theme(self, theme: str) -> None:
        try:
            self.backend.set_gui_setting("theme", theme)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Could not persist theme: %s", exc)
        self._apply_theme(theme)

    def close_settings(self) -> None:
        self.settings_page.hide()
        self.msg_input.setFocus()

    def _on_settings_voice(self, checked: bool) -> None:
        self._voice_on = bool(checked)
        if self._voice_on:
            self._mic_paused = False
        else:
            self._mic_paused = False
        self._apply_voice_state()
        self._render_sessions()

    def _on_settings_auto(self, checked: bool) -> None:
        self._auto_submit = bool(checked)
        self.auto_toggle.blockSignals(True)
        self.auto_toggle.setChecked(self._auto_submit)
        self.auto_toggle.blockSignals(False)

    def _on_settings_stream(self, checked: bool) -> None:
        self._stream_replies = bool(checked)

    def _on_settings_gpu(self, checked: bool) -> None:
        try:
            self.backend.set_gui_setting("gpu", bool(checked))
        except Exception as exc:  # noqa: BLE001
            logger.debug("Could not save gpu setting: %s", exc)

    def _update_pipeline_box(self, state: dict[str, Any]) -> None:
        if not state or not hasattr(self, "pb_line1"):
            return
        names: dict[str, str] = {}
        tips: list[str] = []
        for key, prefix, state_key in (
            ("stt", "STT", "stt_model"),
            ("llm", "LLM", "llm_model"),
            ("tts", "TTS", "tts_model"),
        ):
            raw = str(state.get(state_key) or "").strip()
            if raw:
                names[key] = PIPE_DISPLAY.get(raw, raw)
                tips.append(f"{prefix}: {raw}")
            else:
                names[key] = "—"
        cue = state.get("cue")
        if isinstance(cue, dict):
            enabled = cue.get("enabled", True) is not False
            device = "CUDA" if str(cue.get("device") or "").lower().startswith("cuda") else "CPU"
            cue_text = device if enabled else "Off"
            if cue.get("device"):
                tips.append(f"Cue: {cue.get('device')}")
        else:
            cue_text = "Off"
        self.pb_line1.setText(f"STT: {names['stt']}")
        self.pb_line2.setText(f"LLM: {names['llm']}")
        self.pb_line3.setText(f"TTS: {names['tts']} · Cue {cue_text}")
        tip = " · ".join(tips)
        self.pb_line1.setToolTip(tip)
        self.pb_line2.setToolTip(tip)
        self.pb_line3.setToolTip(tip)

    def _on_pipeline_preview(self, state: dict[str, Any]) -> None:
        if isinstance(state, dict):
            self._update_pipeline_box(state)

    def _on_pipeline_applied(self, state: dict[str, Any]) -> None:
        if isinstance(state, dict):
            self._update_pipeline_box(state)
        self._begin_restart(state if isinstance(state, dict) else None)

    def _on_engine_restart_requested(self) -> None:
        if self._restarting:
            return
        raw = self.settings_page.pipe_code.toPlainText()
        try:
            saved = self.backend.apply_pipeline_text(raw)
        except BackendError as exc:
            self.show_toast("Pipeline config is invalid — " + str(exc), "err")
            self.settings_page.show_section("pipeline")
            return
        self.settings_page.refresh_pipeline()
        self._update_pipeline_box(saved)
        self._begin_restart(saved)

    def _restart_steps_for(self, state: dict[str, Any] | None) -> tuple[list[str], list[int]]:
        data = state or self._restart_state or {}
        if not data:
            try:
                data = self.backend.pipeline_state()
            except Exception:  # noqa: BLE001
                data = {}
        stt = str(data.get("stt_model") or "…")
        llm = str(data.get("llm_model") or "…")
        tts = str(data.get("tts_model") or "…")
        cue = data.get("cue") if isinstance(data.get("cue"), dict) else {}
        if cue.get("enabled", True):
            cue_step = f"Starting Cue gate · {cue.get('device') or 'cuda'}"
        else:
            cue_step = "Cue gate disabled — skipping"
        steps = [
            "Stopping engine",
            "Loading VAD · silero",
            f"Loading ASR · {stt}",
            f"Loading LLM · {llm}",
            f"Loading TTS · {tts}",
            cue_step,
            "Warming up chat services",
        ]
        durations = [900, 700, 850, 850, 850, 600, 600]
        return steps, durations

    def _begin_restart(self, state: dict[str, Any] | None) -> None:
        if self._restarting:
            return
        self._restarting = True
        self._restart_ready = False
        self._restart_steps_done = False
        self._restart_state = state if isinstance(state, dict) else None
        self._restart_index = 0
        steps, durations = self._restart_steps_for(self._restart_state)
        self._restart_steps = steps
        self._restart_durations = durations
        self._update_engine_ui("Restarting…", "busy")
        self.settings_page.set_restarting(True)
        self.veil.setGeometry(self.app_frame.rect())
        self.veil.set_theme(self.theme)
        self.veil.begin(steps)
        self.veil.raise_()
        self._restart_step_timer.setInterval(durations[0] if durations else 600)
        self._restart_step_timer.start()
        self._restart_timeout.start(60000)
        self._apply_voice_controls()
        self._update_composer_state()
        self.show_toast("Pipeline update applied — the engine is restarting…")
        if self.engine is not None:
            self.engine.restart_server()
        else:
            self._finish_restart(True)

    def _advance_restart_steps(self) -> None:
        if not self._restarting:
            self._restart_step_timer.stop()
            return
        if self._restart_index < len(self._restart_steps):
            self.veil.mark_done(self._restart_index)
            self._restart_index += 1
        if self._restart_index >= len(self._restart_steps):
            self._restart_step_timer.stop()
            self._restart_steps_done = True
            if self.engine is None or self._restart_ready:
                self._finish_restart(True)
            return
        duration = (
            self._restart_durations[self._restart_index]
            if self._restart_index < len(self._restart_durations)
            else 600
        )
        self._restart_step_timer.setInterval(duration)

    def _restart_timed_out(self) -> None:
        if not self._restarting:
            return
        self._finish_restart(
            False, "Engine restart timed out — check the Engine tab."
        )

    def _finish_restart(self, success: bool, error: str | None = None) -> None:
        if not self._restarting:
            return
        self._restart_step_timer.stop()
        self._restart_timeout.stop()
        self._restarting = False
        self._restart_ready = False
        self._restart_steps_done = False
        self.veil.hide()
        self.settings_page.set_restarting(False)
        state = self._restart_state or {}
        if success:
            stt = str(state.get("stt_model") or "…")
            llm = str(state.get("llm_model") or "…")
            tts = str(state.get("tts_model") or "…")
            message = f"⚙ Pipeline restarted — {stt} → {llm} → {tts}"
            self._persist_and_render_message("system", message)
            self._update_pipeline_box(state)
            self.show_toast("Pipeline restarted and ready ✓", "ok")
        else:
            if error:
                self._show_status_banner(f"Pipeline restart failed — {error}", "bad")
        text, kind = ENGINE_STATES.get(
            self._state, ("Connected" if self._state == "connected" else "Disconnected", "ok" if self._state == "connected" else "bad")
        )
        if self._state in {"disconnected", "stopped"}:
            kind = "bad"
        self._update_engine_ui(text, kind)
        self._apply_voice_controls()
        self._update_composer_state()

    # ==================================================================
    # Misc UI helpers / shutdown
    # ==================================================================
    def _shadow_color(
        self, *, alpha_dark: int = 120, alpha_light: int = 65
    ) -> QColor:
        color = QColor(palette(self.theme)["shadow_color"])
        color.setAlpha(alpha_dark if self.theme == "dark" else alpha_light)
        return color

    def _update_window_shadow(self) -> None:
        frame = getattr(self, "app_frame", None)
        if frame is None:
            return
        try:
            if self.isMaximized() or self.isFullScreen():
                frame.setGraphicsEffect(None)
                self._frame_shadow = None
                return
            shadow = getattr(self, "_frame_shadow", None)
            if shadow is None:
                shadow = QGraphicsDropShadowEffect(frame)
                shadow.setBlurRadius(26)
                shadow.setOffset(0, 6)
                frame.setGraphicsEffect(shadow)
                self._frame_shadow = shadow
            shadow.setColor(self._shadow_color(alpha_dark=120, alpha_light=70))
        except RuntimeError:
            pass

    def _update_title_status(self, text: str, kind: str = "ok") -> None:
        badge = getattr(self, "title_status", None)
        if badge is None:
            return
        clean = " ".join(str(text or "").split())
        low = clean.lower()
        if kind == "ok" or low.startswith("connected"):
            state, label = "ready", "Engine ready"
        elif kind == "bad" or low.startswith(("disconnected", "stopped", "offline")):
            state = "offline"
            label = clean.rstrip("…").strip() or "Offline"
        elif low.startswith("reconnecting"):
            state = "busy"
            if "(" in clean and ")" in clean:
                label = "Reconnecting " + clean[clean.find("(") + 1 : clean.rfind(")")]
            else:
                label = "Reconnecting…"
        elif low.startswith("restarting"):
            state, label = "busy", "Restarting…"
        elif low.startswith("starting"):
            state, label = "busy", "Starting…"
        elif low.startswith("connecting"):
            state, label = "busy", "Connecting…"
        else:
            state, label = "neutral", clean or "Local"
        try:
            badge.set_state(state)
            badge.set_text(label)
        except RuntimeError:
            pass

    def _update_title_crumb(self) -> None:
        crumb = getattr(self, "title_crumb", None)
        if crumb is None:
            return
        sidebar_open = bool(getattr(self, "_sidebar_open", True))
        for widget in (
            getattr(self, "title_brand", None),
            getattr(self, "title_sep", None),
            getattr(self, "_title_mascot", None),
        ):
            if widget is not None:
                try:
                    widget.setVisible(not sidebar_open)
                except RuntimeError:
                    pass
        session = self._active_session()
        title = str(session.get("title") or "New chat") or "New chat"
        crumb.setToolTip(title)
        crumb.setText(_elide(title, crumb.fontMetrics(), 460))

    def _toggle_sidebar(self) -> None:
        self._sidebar_open = not self._sidebar_open
        try:
            self.sidebar.setVisible(self._sidebar_open)
            self.sidebar_btn.set_active(False)
            self.sidebar_btn.setToolTip(
                "Hide sidebar" if self._sidebar_open else "Show sidebar"
            )
            self._update_title_crumb()
            self.backend.set_gui_setting("sidebar_open", bool(self._sidebar_open))
        except Exception as exc:  # noqa: BLE001
            logger.debug("Could not toggle sidebar: %s", exc)
        QTimer.singleShot(0, self._update_tab_scroll_buttons)

    def _update_search_clear(self) -> None:
        button = getattr(self, "search_clear_btn", None)
        if button is None:
            return
        try:
            button.setVisible(bool(self.search_input.text().strip()))
        except RuntimeError:
            pass

    def _orb_state(self) -> str:
        if self._restarting:
            return "connecting"
        if not self._ready:
            if self._state in {"disconnected", "stopped"}:
                return "offline"
            return "connecting"
        if not self._voice_on or self._mic_paused:
            return "paused"
        if self._speaking:
            return "speaking"
        if self._hearing:
            return "hearing"
        if self._response_active or self._pending_send:
            return "thinking"
        return "listening"

    def _sync_orb_states(self) -> None:
        state = self._orb_state()
        for orb in self.findChildren(VoiceOrb):
            try:
                orb.set_state(state)
            except RuntimeError:
                pass
        wave = getattr(self, "pb_wave", None)
        if wave is not None:
            try:
                wave.set_active(state in {"listening", "hearing", "speaking"})
            except RuntimeError:
                pass

    def _use_suggestion(self, prompt: str) -> None:
        if self._restarting:
            return
        self.msg_input.setPlainText(prompt)
        self.msg_input.setFocus()
        if (
            self._ready
            and self.engine is not None
            and not self._response_active
            and not self._pending_send
        ):
            self._send_current()

    def _cancel_current_response(self) -> None:
        if self.engine is None or self._restarting:
            return
        if not (self._response_active or self._pending_send or self._speaking):
            return
        try:
            self.engine.cancel_response()
        except Exception as exc:  # noqa: BLE001
            logger.debug("cancel_response failed: %s", exc)
        self._pending_send = False
        self._update_composer_state()

    # ==================================================================
    # Per-turn activity trace
    # ==================================================================
    def _start_trace(self) -> ActivityTraceWidget:
        trace = ActivityTraceWidget(
            theme=self.theme,
            auto_expand_while_running=False,
            show_completed=True,
            collapse_when_done=True,
            summary_delay_s=0.9,
            defer_collapse=True,
        )
        trace.content_changed.connect(
            lambda visible, t=trace: self._on_trace_content(t, visible)
        )
        tracker = EngineStepTracker(trace)
        self._active_trace = trace
        self._active_tracker = tracker
        self._trace_turn_closed = False
        self._trace_turn_complete = False
        return trace

    def _finish_active_trace(self, *, cancel: bool = False) -> None:
        trace = self._active_trace
        tracker = self._active_tracker
        if tracker is not None and cancel:
            try:
                tracker.abort_open()
            except RuntimeError:
                pass
        if trace is not None and not self._trace_turn_closed:
            try:
                trace.complete_turn()
            except RuntimeError:
                pass
        self._trace_turn_closed = True
        self._trace_turn_complete = True

    def _handle_trace_event(self, kind: str, event: dict[str, Any]) -> None:
        if kind == "speech_started":
            self._finish_active_trace(cancel=True)
            self._start_trace()
        elif kind == "response_started":
            if self._active_trace is None or self._trace_turn_closed:
                self._start_trace()
        elif kind in {"speech_stopped", "user_transcript"}:
            if self._active_trace is None or self._trace_turn_closed:
                self._start_trace()
        if self._active_tracker is not None:
            self._active_tracker.handle(event)
        trace = self._active_trace
        if trace is None:
            return
        if kind == "response_done":
            awaiting = bool(
                self._active_tracker is not None
                and getattr(self._active_tracker, "awaiting_followup", False)
            )
            if awaiting:
                # A tool round ended; the model will continue in the same turn.
                return
            if self._order_has_steps(trace):
                trace.complete_turn()
            self._trace_turn_complete = True
            self._trace_turn_closed = True

    @staticmethod
    def _order_has_steps(trace: ActivityTraceWidget) -> bool:
        return bool(getattr(trace, "_order", None))

    def _trace_take(self, trace: ActivityTraceWidget) -> None:
        layout = getattr(self, "chat_layout", None)
        if layout is None:
            return
        try:
            index = layout.indexOf(trace)
            if index >= 0:
                layout.takeAt(index)
        except RuntimeError:
            pass

    def _insert_trace_before_stretch(self, trace: ActivityTraceWidget) -> None:
        layout = getattr(self, "chat_layout", None)
        if layout is None:
            return
        try:
            self._trace_take(trace)
            count = layout.count()
            insert_at = count
            if count:
                last = layout.itemAt(count - 1)
                if last is not None and last.spacerItem() is not None:
                    insert_at = count - 1
            layout.insertWidget(insert_at, trace, 0, Qt.AlignmentFlag.AlignLeft)
            trace.show()
        except RuntimeError:
            pass

    def _position_active_trace_end(self) -> None:
        trace = self._active_trace
        if trace is None or self._trace_turn_closed or not trace.has_content:
            return
        try:
            self._insert_trace_before_stretch(trace)
        except RuntimeError:
            pass

    def _ensure_active_trace_in_layout(self) -> None:
        trace = self._active_trace
        if trace is None or not trace.has_content:
            return
        layout = getattr(self, "chat_layout", None)
        if layout is None:
            return
        try:
            if layout.indexOf(trace) < 0:
                self._insert_trace_before_stretch(trace)
            else:
                trace.show()
        except RuntimeError:
            pass

    def _on_trace_content(self, trace: ActivityTraceWidget, visible: bool) -> None:
        if trace is not self._active_trace or not visible:
            return
        try:
            self._ensure_active_trace_in_layout()
            self._scroll_to_bottom()
        except RuntimeError:
            pass

    def _detach_active_trace(self) -> ActivityTraceWidget | None:
        trace = getattr(self, "_active_trace", None)
        if trace is None:
            return None
        try:
            self._trace_take(trace)
            trace.hide()
            trace.setParent(None)
        except RuntimeError:
            pass
        return trace

    def _reset_steps(self) -> None:
        trace = getattr(self, "_active_trace", None)
        if trace is not None:
            try:
                self._trace_take(trace)
                trace.hide()
                trace.setParent(None)
                trace.deleteLater()
            except RuntimeError:
                pass
        self._active_trace = None
        self._active_tracker = None
        self._trace_turn_closed = True
        self._trace_turn_complete = True
        self._steps_visible = False

    @staticmethod
    def _file_icon_name(name: str) -> str:
        suffix = Path(str(name)).suffix.lower()
        if suffix in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg"}:
            return "image"
        if suffix in {".wav", ".mp3", ".ogg", ".flac", ".m4a"}:
            return "audio"
        if suffix in {
            ".py",
            ".js",
            ".ts",
            ".json",
            ".yaml",
            ".yml",
            ".toml",
            ".sh",
            ".ps1",
            ".sql",
            ".html",
            ".css",
        }:
            return "terminal"
        if suffix in {".md", ".txt"}:
            return "text"
        return "file"

    def show_toast(self, message: str, kind: str = "") -> None:
        if self._closing:
            return
        try:
            self.toast_manager.show(str(message), kind)
        except RuntimeError:
            pass

    def closeEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        if self._closing:
            super().closeEvent(event)
            return
        self._closing = True
        try:
            self._reset_steps()
        except RuntimeError:
            pass
        for orb in self.findChildren(VoiceOrb):
            try:
                orb.set_suspended(True)
            except RuntimeError:
                pass
        for name in ("_rec_timer", "_restart_step_timer", "_restart_timeout"):
            timer = getattr(self, name, None)
            if timer is not None:
                try:
                    timer.stop()
                except RuntimeError:
                    pass
        for entry in self._approvals.values():
            card = entry.get("widget")
            if card is not None:
                try:
                    card.stop_timer()
                except RuntimeError:
                    pass
        try:
            self.settings_page.shutdown()
        except RuntimeError:
            pass
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)
        if self.engine is not None:
            try:
                self.engine.stop()
            except Exception:  # noqa: BLE001
                logger.debug("Engine stop failed", exc_info=True)
        if self._owns_backend:
            try:
                self.backend.close()
            except Exception:  # noqa: BLE001
                logger.debug("Backend close failed", exc_info=True)
        super().closeEvent(event)
