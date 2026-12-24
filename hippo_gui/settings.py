"""Settings pages (General, Models, Pipeline, Tools, Skills, Memory, System, Integrations, Engine, About) and model modal."""

from __future__ import annotations

import copy
import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import QObject, QPoint, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QTextOption
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGraphicsDropShadowEffect,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from hippo_gui import backend as backend_mod
from hippo_gui.backend import BackendError, CUE_FIELDS, VAD_FIELDS
from hippo_gui.theme import icon, palette
from hippo_gui.widgets import (
    ClickableFrame,
    CodeHighlighter,
    CollapsibleSection,
    DropdownButton,
    FlowLayout,
    IconButton,
    MascotWidget,
    MiniWave,
    StatusBadge,
    ToggleSwitch,
    ThemedDialog,
    clear_layout,
    icon_label,
    set_label_icon,
)

logger = logging.getLogger(__name__)

SECTIONS = [
    ("general", "General", "sliders"),
    ("models", "Models", "chip"),
    ("pipeline", "Pipeline", "pipeline"),
    ("tools", "Tools", "wrench"),
    ("skills", "Skills", "book"),
    ("memory", "Memory", "brain"),
    ("system", "System", "monitor"),
    ("integrations", "Integrations", "plug"),
    ("engine", "Engine", "engine"),
    ("about", "About", "info"),
]

NEW_SKILL_TEMPLATE = """---
name: new-skill
description: What this skill does
triggers: ["word", "trigger"]
tools: []
enabled: true
---

# New skill

Describe the workflow here, step by step. Enabled skills join every new chat
as short guidance; they never run tools by themselves.
"""

TAG_POOL = ["quick", "reasoning", "online", "local", "realtime", "batch"]
STAGE_TYPES = {
    "stt": ("stt", "ASR"),
    "llm": ("text-to-text", "LLM"),
    "tts": ("tts", "TTS"),
}
EP_FIELDS = [
    {"k": "stt", "t": "text", "sub": "STT server (OpenAI-compatible)"},
    {"k": "llm", "t": "text", "sub": "LLM server (Responses API)"},
    {"k": "tts", "t": "text", "sub": "TTS server (OpenAI-compatible)"},
]
TYPE_LABELS = {
    "text-to-text": "Text-to-Text (LLM)",
    "stt": "STT (Speech-to-Text)",
    "tts": "TTS (Text-to-Speech)",
}
TYPE_SHORT = {
    "text-to-text": "LLM",
    "stt": "STT",
    "tts": "TTS",
}
MODEL_DISPLAY = {
    "whisper-tiny.en": "Whisper-tiny",
    "parakeet-tdt": "Parakeet TDT",
    "parakeet-tdt-0.6b-v3-int8": "Parakeet TDT 0.6B",
    "llama3.2:3b": "Llama 3.2 (3B)",
    "local-qwen35-4b": "Qwen 3.5 4B",
    "piper-en-low": "Piper (en-low)",
    "goonj-1-82M": "Goonj 1 82M",
}
VAD_LABELS = {
    "thresh": "Speech threshold (0–1)",
    "min_silence_ms": "Silence to end turn (ms)",
    "min_speech_ms": "Minimum speech length (ms)",
    "min_speech_continuation_ms": "Mid-sentence pause tolerance (ms)",
    "interrupt_min_speech_ms": "Speech to interrupt (ms)",
    "interrupt_min_level_dbfs": "Interrupt loudness (dBFS)",
    "speculative_reopen_ms": "Reopen window after barge-in (ms)",
    "smart_turn": "Smart turn detection",
    "smart_turn_max_wait_ms": "Smart-turn max wait (ms)",
    "smart_turn_incomplete_delay_ms": "Incomplete-speech extra delay (ms)",
    "smart_turn_cpu_count": "Smart-turn CPU threads",
}
CUE_LABELS = {
    "enabled": "Enable Cue interruption detection",
    "device": "Cue device",
    "model_dir": "Cue model folder",
    "stop_p": "Stop confidence (0.5–0.99)",
    "hold": "Confirmations before stop",
    "cooldown_ms": "Gap between checks (ms)",
    "pause_auto_resume_ms": "Pause auto-resume (ms)",
    "false_stop_ms": "False-stop window (ms)",
    "pause_fade_ms": "Pause fade (ms)",
    "pause_stt_url": "Pause-resume STT URL",
    "pause_stt_model": "Pause-resume STT model",
}
FIELD_LABELS = {
    "endpoints": {
        "stt": "STT server URL",
        "llm": "LLM server URL",
        "tts": "TTS server URL",
    },
    "vad": VAD_LABELS,
    "cue": CUE_LABELS,
}


def _set_prop(widget: QWidget, name: str, value: str) -> None:
    widget.setProperty(name, value)
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)
    widget.update()


def _hsep() -> QFrame:
    line = QFrame()
    line.setObjectName("hsep")
    line.setFixedHeight(1)
    return line


def _label(text: str, object_name: str, *, wrap: bool = False, rich: bool = False) -> QLabel:
    label = QLabel(text)
    label.setObjectName(object_name)
    if wrap:
        label.setWordWrap(True)
    if rich:
        label.setTextFormat(Qt.TextFormat.RichText)
    return label


def _make_card(
    title: str,
    *,
    title_extra: QWidget | None = None,
    desc: str = "",
    rich_desc: bool = False,
    icon_name: str | None = None,
) -> tuple[QFrame, QVBoxLayout, QHBoxLayout]:
    card = QFrame()
    card.setObjectName("spCard")
    layout = QVBoxLayout(card)
    layout.setContentsMargins(16, 14, 16, 14)
    layout.setSpacing(4)
    head = QHBoxLayout()
    head.setSpacing(9)
    if icon_name:
        badge = QLabel()
        badge.setObjectName("cardIcon")
        badge.setFixedSize(26, 26)
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        badge.setProperty("iconName", icon_name)
        head.addWidget(badge)
    title_label = _label(title, "cardTitle")
    head.addWidget(title_label)
    if title_extra is not None:
        head.addWidget(title_extra)
    head.addStretch(1)
    layout.addLayout(head)
    if desc:
        desc_label = _label(desc, "paneDesc", wrap=True, rich=rich_desc)
        desc_label.setContentsMargins(0, 2, 0, 10)
        layout.addWidget(desc_label)
    return card, layout, head


def _set_row(title: str, sub: str, control: QWidget) -> QWidget:
    row = QWidget()
    layout = QHBoxLayout(row)
    layout.setContentsMargins(0, 10, 0, 10)
    layout.setSpacing(12)
    text_col = QVBoxLayout()
    text_col.setSpacing(2)
    title_label = _label(title, "srLabel")
    sub_label = _label(sub, "srSub", wrap=True)
    text_col.addWidget(title_label)
    text_col.addWidget(sub_label)
    layout.addLayout(text_col, 1)
    layout.addWidget(control, 0, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight)
    return row


class WorkerSignals(QObject):
    tools_ready = Signal(object)
    tools_error = Signal(str)
    test_ready = Signal(object)
    integrations_ready = Signal(object)
    integrations_error = Signal(str)
    integration_tested = Signal(object)


class ModelModal(QDialog):
    """Add / edit dialog for a model connection."""

    test_finished = Signal(object)

    def __init__(
        self,
        parent: QWidget,
        backend: backend_mod.LocalBackend,
        model: dict[str, Any] | None,
        all_models: list[dict[str, Any]],
        theme: str,
        toast: Callable[[str, str], None],
    ) -> None:
        super().__init__(parent)
        self.backend = backend
        self.model = model
        self.all_models = all_models
        self.theme = theme
        self.toast = toast
        self.changed = False
        self.tags: list[str] = list(model.get("tags") or []) if model else []
        self.tag_pool = list(TAG_POOL)
        for item in all_models:
            for tag in item.get("tags") or []:
                if tag not in self.tag_pool:
                    self.tag_pool.append(tag)
        self.setModal(True)
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Dialog)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setObjectName("overlayDialog")

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.backdrop = QFrame()
        self.backdrop.setObjectName("modalBackdrop")
        outer.addWidget(self.backdrop)
        backdrop_layout = QVBoxLayout(self.backdrop)
        backdrop_layout.setContentsMargins(20, 20, 20, 20)
        backdrop_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        card = QFrame()
        card.setObjectName("modal")
        card.setFixedWidth(430)
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(24, 22, 24, 20)
        card_layout.setSpacing(4)
        backdrop_layout.addWidget(card, 0, Qt.AlignmentFlag.AlignCenter)
        shadow = QGraphicsDropShadowEffect(card)
        shadow.setBlurRadius(40)
        shadow.setOffset(0, 12)
        shadow_color = QColor(palette(theme)["shadow_color"])
        shadow_color.setAlpha(130)
        shadow.setColor(shadow_color)
        card.setGraphicsEffect(shadow)

        self.title = _label("Edit Model" if model else "Add Model", "modalTitle")
        card_layout.addWidget(self.title)
        card_layout.addSpacing(8)

        def field_label(text: str) -> QLabel:
            label = _label(text, "modalLabel")
            label.setContentsMargins(0, 8, 0, 2)
            return label

        card_layout.addWidget(field_label("MODEL NAME"))
        self.name_input = QLineEdit()
        self.name_input.setPlaceholderText("e.g. qwen2.5:7b")
        if model:
            self.name_input.setText(str(model.get("label") or model.get("model_name") or ""))
        card_layout.addWidget(self.name_input)

        card_layout.addWidget(field_label("MODEL ID (served name)"))
        self.id_input = QLineEdit()
        self.id_input.setPlaceholderText("defaults to model name")
        if model:
            self.id_input.setText(str(model.get("model_name") or ""))
        card_layout.addWidget(self.id_input)

        card_layout.addWidget(field_label("MODEL TYPE (pipeline stage)"))
        self.type_combo = QComboBox()
        for key in ("text-to-text", "stt", "tts"):
            self.type_combo.addItem(TYPE_LABELS[key], key)
        if model:
            index = self.type_combo.findData(str(model.get("type") or "text-to-text"))
            self.type_combo.setCurrentIndex(max(0, index))
        card_layout.addWidget(self.type_combo)

        card_layout.addWidget(field_label("TAGS"))
        self.tag_btn = DropdownButton(theme=theme)
        self.tag_btn.setObjectName("ddBtn")
        self.tag_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.tag_btn.clicked.connect(self._pick_tags)
        card_layout.addWidget(self.tag_btn)
        self._update_tag_text()

        card_layout.addWidget(field_label("ENDPOINT"))
        self.endpoint_input = QLineEdit()
        self.endpoint_input.setObjectName("cfgInput")
        self.endpoint_input.setPlaceholderText("http://127.0.0.1:8080/v1")
        if model:
            self.endpoint_input.setText(str(model.get("base_url") or ""))
        card_layout.addWidget(self.endpoint_input)

        card_layout.addWidget(field_label("API KEY (optional)"))
        self.key_input = QLineEdit()
        self.key_input.setEchoMode(QLineEdit.EchoMode.Password)
        if model and model.get("has_api_key"):
            self.key_input.setPlaceholderText("Saved key — leave blank to keep")
        else:
            self.key_input.setPlaceholderText("sk-…")
        card_layout.addWidget(self.key_input)

        test_row = QHBoxLayout()
        test_row.setSpacing(8)
        self.test_btn = QPushButton("Test connection")
        self.test_btn.setObjectName("reloadBtn")
        self.test_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.test_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.test_btn.setEnabled(model is not None)
        if model is None:
            self.test_btn.setToolTip("Save the model first, then test it.")
        self.test_btn.clicked.connect(self._test)
        self.test_label = _label("", "srSub", wrap=True)
        test_row.addWidget(self.test_btn)
        test_row.addWidget(self.test_label, 1)
        card_layout.addSpacing(8)
        card_layout.addLayout(test_row)

        actions = QHBoxLayout()
        actions.setSpacing(9)
        actions.setContentsMargins(0, 12, 0, 0)
        self.remove_btn = QPushButton("Remove")
        self.remove_btn.setObjectName("dangerBtn")
        self.remove_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.remove_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.remove_btn.setVisible(model is not None)
        self.remove_btn.clicked.connect(self._remove)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.setObjectName("cancelBtn")
        cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        cancel_btn.clicked.connect(self.reject)
        self.save_btn = QPushButton("Save Changes" if model else "Add Model")
        self.save_btn.setObjectName("modalPrimary")
        self.save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.save_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.save_btn.clicked.connect(self._save)
        actions.addWidget(self.remove_btn)
        actions.addStretch(1)
        actions.addWidget(cancel_btn)
        actions.addWidget(self.save_btn)
        card_layout.addLayout(actions)
        self.test_finished.connect(self._on_test_finished)
        QTimer.singleShot(0, self.name_input.setFocus)

    def showEvent(self, event: Any) -> None:  # noqa: N802
        parent = self.parentWidget()
        if parent is not None:
            window = parent.window()
            if window is not None:
                self.setGeometry(window.frameGeometry())
        super().showEvent(event)

    def mousePressEvent(self, event: Any) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            child = self.childAt(event.position().toPoint())
            if child is self or child is self.backdrop:
                self.reject()
                return
        super().mousePressEvent(event)

    def _update_tag_text(self) -> None:
        if self.tags:
            self.tag_btn.setText(", ".join(self.tags))
        else:
            self.tag_btn.setText("Select tags…")

    def _pick_tags(self) -> None:
        menu = QMenu(self)
        for tag in self.tag_pool:
            mark = "✓ " if tag in self.tags else "   "
            action = menu.addAction(mark + tag)
            action.triggered.connect(lambda _checked=False, t=tag: self._toggle_tag(t))
        menu.addSeparator()
        add_action = menu.addAction("+ New tag…")
        add_action.triggered.connect(self._new_tag)
        menu.exec(self.tag_btn.mapToGlobal(QPoint(0, self.tag_btn.height())))

    def _toggle_tag(self, tag: str) -> None:
        if tag in self.tags:
            self.tags = [item for item in self.tags if item != tag]
        else:
            self.tags.append(tag)
        self._update_tag_text()

    def _new_tag(self) -> None:
        result = ThemedDialog.prompt(
            self, "New tag", "Tag name:", text="", placeholder="e.g. quick",
            confirm_label="Add",
        )
        if result is None:
            return
        tag = "-".join(str(result or "").strip().lower().split())
        if not tag:
            return
        if tag not in self.tag_pool:
            self.tag_pool.append(tag)
        if tag not in self.tags:
            self.tags.append(tag)
        self._update_tag_text()

    def _save(self) -> None:
        name = self.name_input.text().strip()
        if not name:
            self.toast("Model name is required", "err")
            return
        current_id = str(self.model.get("id")) if self.model else None
        for other in self.all_models:
            if current_id and str(other.get("id")) == current_id:
                continue
            if str(other.get("label") or "").strip().lower() == name.lower():
                self.toast("A model with that name already exists", "err")
                return
        payload: dict[str, Any] = {
            "name": name,
            "label": name,
            "type": self.type_combo.currentData(),
            "tags": list(self.tags),
            "endpoint": self.endpoint_input.text().strip(),
        }
        model_id = self.id_input.text().strip()
        if model_id:
            payload["model_name"] = model_id
        elif not self.model:
            payload["model_name"] = name
        key = self.key_input.text().strip()
        if key:
            payload["api_key"] = key
        try:
            if self.model:
                self.backend.update_model(str(self.model["id"]), payload)
            else:
                self.backend.add_model(payload)
        except BackendError as exc:
            self.toast(str(exc), "err")
            return
        self.changed = True
        self.accept()

    def _remove(self) -> None:
        if not self.model:
            return
        try:
            self.backend.delete_model(str(self.model["id"]))
        except BackendError as exc:
            self.toast(str(exc), "err")
            return
        self.changed = True
        self.accept()

    def _test(self) -> None:
        if not self.model:
            return
        connection_id = str(self.model["id"])
        self.test_btn.setEnabled(False)
        self.test_btn.setText("Testing…")
        self.test_label.setText("")

        def worker() -> None:
            try:
                result = self.backend.test_model(connection_id)
            except Exception as exc:  # noqa: BLE001 - report to the dialog
                result = {"ok": False, "error": str(exc) or type(exc).__name__}
            try:
                self.test_finished.emit(result)
            except RuntimeError:
                pass

        threading.Thread(target=worker, name="hippo-model-test", daemon=True).start()

    def _on_test_finished(self, result: object) -> None:
        also = _safe_dict(result)
        p = palette(self.theme)
        try:
            self.test_btn.setEnabled(True)
            self.test_btn.setText("Test connection")
            if also.get("ok"):
                models = also.get("models") or []
                suffix = f" · {len(models)} models" if models else ""
                self.test_label.setText("✓ Connected" + suffix)
                self.test_label.setStyleSheet(f"color: {p['green']}; background: transparent;")
            else:
                self.test_label.setText("✗ " + str(also.get("error") or "Connection failed"))
                self.test_label.setStyleSheet(f"color: {p['red']}; background: transparent;")
        except RuntimeError:
            pass


def _safe_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


class SettingsPage(QWidget):
    """The in-app settings overlay, matching hippo.html's .sp panels."""

    close_requested = Signal()
    theme_changed = Signal(str)
    pipeline_applied = Signal(dict)
    engine_restart_requested = Signal()
    voice_toggled = Signal(bool)
    filler_toggled = Signal(bool)
    auto_submit_changed = Signal(bool)
    stream_replies_changed = Signal(bool)
    gpu_changed = Signal(bool)
    pipeline_preview_changed = Signal(dict)

    def __init__(self, backend: backend_mod.LocalBackend, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.backend = backend
        self.theme = "dark"
        self._section = "general"
        self._restarting = False
        self._closing = False
        self._tools_poll = QTimer(self)
        self._tools_poll.setInterval(650)
        self._tools_poll.timeout.connect(self._poll_tools)
        self._started_at = time.monotonic()

        self.models: list[dict[str, Any]] = []
        self.base_model_id: str | None = None
        self.pipe_state: dict[str, Any] = {}
        self._pipe_dirty = False
        self._pipe_changed = False
        self._setting_raw = False
        self._stage_buttons: dict[str, QPushButton] = {}
        self._cfg_controls: dict[tuple[str, str], tuple[str, Any]] = {}
        self._stages_model_label: dict[str, QLabel] = {}
        self._nav_buttons: dict[str, QPushButton] = {}
        self._nav_icons: list[tuple[QPushButton, str]] = []
        self._reload_icons: list[tuple[QPushButton, str]] = []
        self._btn_icons: list[tuple[QPushButton, str]] = []
        self._about_icons: list[tuple[QLabel, str, str]] = []
        self._pipe_highlighter: CodeHighlighter | None = None
        self._skill_highlighter: CodeHighlighter | None = None
        self._skill_preview_highlighter: CodeHighlighter | None = None
        self._tools_data: dict[str, Any] = {}
        self._tool_rows: dict[str, tuple[Any, ...]] = {}
        self._tools_loading = False
        self._engine_state_text = "Connecting…"
        self._engine_state_kind = "busy"
        self._engine_ref = None
        self._skills: list[dict[str, Any]] = []
        self._skill_selected = ""
        self._skill_mode = "none"  # "none" | "edit" | "preview"
        self._skill_edit_name = ""
        self._skill_delete_pending = ""
        # Memory page (Phase 6): facts stay masked until a per-row Reveal.
        self._memory_facts: dict[str, str] = {}
        self._memory_revealed: set[str] = set()
        self._memory_editing = ""
        self._memory_delete_pending = ""
        self._memory_notes: dict[str, Any] = {"notes": [], "graph": {}}
        # System page and Integrations page (Phase 3).
        self._system_prompt: dict[str, Any] = {}
        self._integrations: list[dict[str, Any]] = []
        self._integrations_loading = False
        self._integration_results: dict[str, dict[str, Any]] = {}
        self._integration_labels: dict[str, QLabel] = {}
        self._integration_buttons: dict[str, QPushButton] = {}

        self._signals = WorkerSignals(self)
        self._signals.tools_ready.connect(self._on_tools_ready)
        self._signals.tools_error.connect(self._on_tools_error)
        self._signals.integrations_ready.connect(self._on_integrations_ready)
        self._signals.integrations_error.connect(self._on_integrations_error)
        self._signals.integration_tested.connect(self._on_integration_tested)

        self._build()
        self._load_preferences()
        self.refresh_models()
        self.refresh_pipeline()
        # Tools and health start lazily when the Settings overlay is opened.
        # Starting them at construction spawned 16 MCP servers and ran health
        # probes while the user was only using the chat.

    def showEvent(self, event: Any) -> None:  # noqa: N802
        super().showEvent(event)
        if self._closing:
            return
        if self._section == "tools":
            self._ensure_tools_started()
        if self._section == "skills":
            # A skill saved from chat since the page was built must show up.
            self.refresh_skills()
        if self._section == "memory":
            # Facts and the note index also change from chat (preference_save,
            # kb_search indexing) while the GUI is running.
            self.refresh_memory()
        if self._section == "system":
            self.refresh_system()
        if self._section == "integrations":
            self.refresh_integrations()

    def hideEvent(self, event: Any) -> None:  # noqa: N802
        self._tools_poll.stop()
        self._engine_timer.stop()
        super().hideEvent(event)

    def _ensure_tools_started(self) -> None:
        if not self.backend.tools_ready() and not self.backend.tools_starting():
            self._refresh_tools_start()
            return
        self._tools_poll.start()
        self._poll_tools()

    # -- construction -----------------------------------------------------
    def resizeEvent(self, event: Any) -> None:  # noqa: N802
        super().resizeEvent(event)
        card = getattr(self, "_card", None)
        if card is not None:
            try:
                width = max(520, min(1040, self.width() - 48))
                height = max(400, min(740, self.height() - 48))
                card.setFixedSize(width, height)
            except RuntimeError:
                pass

    def mouseReleaseEvent(self, event: Any) -> None:  # noqa: N802
        card = getattr(self, "_card", None)
        if card is not None and event.button() == Qt.MouseButton.LeftButton:
            try:
                if not card.geometry().contains(event.position().toPoint()):
                    self.close_requested.emit()
                    return
            except RuntimeError:
                pass
        super().mouseReleaseEvent(event)

    def _build(self) -> None:
        self.setObjectName("settingsOverlay")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 24, 24, 24)
        root.setSpacing(0)
        root.setAlignment(Qt.AlignmentFlag.AlignCenter)

        card = QFrame(self)
        card.setObjectName("settingsCard")
        card.setFixedSize(1040, 740)
        self._card = card
        shadow = QGraphicsDropShadowEffect(card)
        shadow.setBlurRadius(50)
        shadow.setOffset(0, 16)
        shadow.setColor(QColor(0, 0, 0, 140))
        card.setGraphicsEffect(shadow)
        card_layout = QHBoxLayout(card)
        card_layout.setContentsMargins(0, 0, 0, 0)
        card_layout.setSpacing(0)

        nav = QFrame(card)
        nav.setObjectName("spNav")
        nav.setFixedWidth(216)
        nav_layout = QVBoxLayout(nav)
        nav_layout.setContentsMargins(12, 12, 12, 12)
        nav_layout.setSpacing(3)
        nav_title = _label("Settings", "spNavTitle")
        nav_title.setContentsMargins(10, 4, 0, 10)
        nav_layout.addWidget(nav_title)

        display_labels: dict[str, str] = {}
        nav_groups = (
            ("APPEARANCE", ("general",)),
            ("AI & VOICE", ("models", "pipeline")),
            ("CAPABILITIES", ("tools", "skills", "memory", "system", "integrations")),
            ("RUNTIME", ("engine", "about")),
        )
        section_info = {key: (label, icon_name) for key, label, icon_name in SECTIONS}
        for group_title, keys in nav_groups:
            group_label = _label(group_title, "spNavGroup")
            group_label.setContentsMargins(10, 10, 0, 4)
            nav_layout.addWidget(group_label)
            for key in keys:
                label_text, icon_name = section_info[key]
                button = QPushButton(display_labels.get(key, label_text))
                button.setObjectName("spNavBtn")
                button.setCursor(Qt.CursorShape.PointingHandCursor)
                button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
                button.setFixedHeight(32)
                button.setIconSize(QSize(15, 15))
                button.clicked.connect(lambda _checked=False, s=key: self.show_section(s))
                nav_layout.addWidget(button)
                self._nav_buttons[key] = button
                self._nav_icons.append((button, icon_name))
        nav_layout.addStretch(1)
        back_btn = QPushButton("←  Back to Chat")
        back_btn.setObjectName("spBackBtn")
        back_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        back_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        back_btn.clicked.connect(self.close_requested.emit)
        back_btn.setProperty("role", "back")
        nav_layout.addWidget(back_btn)
        self._back_btn = back_btn
        card_layout.addWidget(nav)

        right = QWidget(card)
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(0)
        close_row = QHBoxLayout()
        close_row.setContentsMargins(0, 14, 14, 0)
        close_row.setSpacing(0)
        close_row.addStretch(1)
        self.close_btn = IconButton(
            "close",
            size=30,
            icon_size=16,
            tooltip="Close settings",
            parent=right,
            theme=self.theme,
        )
        self.close_btn.setObjectName("settingsClose")
        self.close_btn.clicked.connect(self.close_requested.emit)
        close_row.addWidget(self.close_btn)
        right_layout.addLayout(close_row)

        self.scroll = QScrollArea(right)
        self.scroll.setObjectName("spContentScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.content_inner = QWidget()
        self.content_inner.setObjectName("spContentInner")
        self.content_layout = QVBoxLayout(self.content_inner)
        self.content_layout.setContentsMargins(28, 2, 28, 28)
        self.content_layout.setSpacing(0)
        self.content_layout.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        self.panes: dict[str, QWidget] = {}
        builders = {
            "general": self._build_general,
            "models": self._build_models,
            "pipeline": self._build_pipeline,
            "tools": self._build_tools,
            "skills": self._build_skills,
            "memory": self._build_memory,
            "system": self._build_system,
            "integrations": self._build_integrations,
            "engine": self._build_engine,
            "about": self._build_about,
        }
        for key, _label_text, _icon_name in SECTIONS:
            pane = builders[key]()
            pane.setObjectName("spPane")
            pane.setMaximumWidth(780 if key == "skills" else 760)
            pane.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
            self.panes[key] = pane
            self.content_layout.addWidget(pane)
        self.scroll.setWidget(self.content_inner)
        right_layout.addWidget(self.scroll, 1)
        card_layout.addWidget(right, 1)
        root.addWidget(card, 0, Qt.AlignmentFlag.AlignCenter)
        self.show_section("general")
        self.apply_theme(self.theme)

    def _pane_header(
        self,
        layout: QVBoxLayout,
        title: str,
        desc: str,
        action: QWidget | None = None,
    ) -> None:
        row = QWidget()
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.setSpacing(12)
        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(4)
        title_label = _label(title, "paneTitle")
        text_col.addWidget(title_label)
        desc_label = _label(desc, "paneDesc", wrap=True, rich=True)
        text_col.addWidget(desc_label)
        row_layout.addLayout(text_col, 1)
        if action is not None:
            row_layout.addWidget(action, 0, Qt.AlignmentFlag.AlignTop)
        layout.addWidget(row)
        sep = QFrame()
        sep.setObjectName("paneHeaderSep")
        sep.setFixedHeight(1)
        layout.addSpacing(14)
        layout.addWidget(sep)
        layout.addSpacing(18)

    def _build_general(self) -> QWidget:
        pane = QWidget()
        layout = QVBoxLayout(pane)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(18)
        self._pane_header(
            layout,
            "General",
            "Appearance, reading density, and voice submission defaults.",
        )

        theme_block = QWidget(pane)
        theme_layout = QVBoxLayout(theme_block)
        theme_layout.setContentsMargins(0, 0, 0, 0)
        theme_layout.setSpacing(8)
        theme_layout.addWidget(_label("Theme", "srLabel"))
        cards_row = QHBoxLayout()
        cards_row.setContentsMargins(0, 0, 0, 0)
        cards_row.setSpacing(12)
        self._theme_cards: dict[str, ClickableFrame] = {}
        for mode, title, sub_text in (
            ("dark", "Obsidian Warm Dark", "Deep espresso surfaces with amber accent"),
            ("light", "Alabaster Warm Light", "Crisp paper canvas for bright daylight"),
        ):
            card = ClickableFrame(theme_block)
            card.setObjectName("themeCard")
            card.setProperty("active", "true" if mode == self.theme else "false")
            card.setCursor(Qt.CursorShape.PointingHandCursor)
            card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            card_layout = QVBoxLayout(card)
            card_layout.setContentsMargins(14, 12, 14, 12)
            card_layout.setSpacing(3)
            card_layout.addWidget(_label(title, "themeCardTitle"))
            card_layout.addWidget(_label(sub_text, "themeCardSub", wrap=True))
            card.clicked.connect(lambda m=mode: self._request_theme(m))
            cards_row.addWidget(card, 1)
            self._theme_cards[mode] = card
        theme_layout.addLayout(cards_row)
        layout.addWidget(theme_block)

        card, card_layout, _ = _make_card("Chat & Voice")
        card_layout.setContentsMargins(16, 4, 16, 4)
        self.voice_toggle = ToggleSwitch(theme=self.theme)
        self.filler_toggle = ToggleSwitch(theme=self.theme)
        self.auto_toggle = ToggleSwitch(theme=self.theme)
        self.stream_toggle = ToggleSwitch(theme=self.theme)
        self._add_rows(
            card_layout,
            [
                _set_row(
                    "Spoken thinking cues",
                    "Play short cached cues like \"One moment\" while a tool or model is working.",
                    self.filler_toggle,
                ),
                _set_row(
                    "Auto-submit voice transcripts",
                    "Send detected speech to the LLM automatically when you finish speaking.",
                    self.auto_toggle,
                ),
                _set_row(
                    "Stream replies",
                    "Type out assistant answers token-by-token instead of all at once.",
                    self.stream_toggle,
                ),
                _set_row(
                    "Voice Input",
                    "Capture microphone audio and transcribe it locally with the configured STT model.",
                    self.voice_toggle,
                ),
                _set_row(
                    "Keyboard shortcuts",
                    "Ctrl+N new chat · Ctrl+F search · Ctrl+, settings · Space pause mic",
                    _label("On-device", "hintLabel"),
                ),
            ],
        )
        layout.addWidget(card)
        layout.addStretch(1)

        self.voice_toggle.toggled.connect(self._on_voice_toggle)
        self.filler_toggle.toggled.connect(self._on_filler_toggle)
        self.auto_toggle.toggled.connect(self._on_auto_toggle)
        self.stream_toggle.toggled.connect(self._on_stream_toggle)
        return pane

    def _request_theme(self, mode: str) -> None:
        mode = "light" if str(mode).lower() == "light" else "dark"
        if mode == self.theme:
            return
        self.theme = mode
        self.apply_theme(mode)
        self.theme_changed.emit(mode)

    def _update_theme_cards(self) -> None:
        for mode, card in getattr(self, "_theme_cards", {}).items():
            try:
                _set_prop(card, "active", "true" if mode == self.theme else "false")
            except RuntimeError:
                pass

    @staticmethod
    def _add_rows(card_layout: QVBoxLayout, rows: list[QWidget]) -> None:
        for index, row in enumerate(rows):
            if index:
                card_layout.addWidget(_hsep())
            card_layout.addWidget(row)

    def _build_models(self) -> QWidget:
        pane = QWidget()
        layout = QVBoxLayout(pane)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        add_btn = QPushButton("  Add Model")
        add_btn.setObjectName("addModel")
        add_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        add_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        add_btn.setIcon(icon("plus", palette(self.theme)["send_text"], 13))
        add_btn.setIconSize(QSize(13, 13))
        add_btn.clicked.connect(lambda: self._open_model_modal(None))
        self._reload_icons.append((add_btn, "plus"))
        self.add_model_btn = add_btn
        self._pane_header(
            layout,
            "Models",
            "Local OpenAI-compatible connections for LLM, speech-to-text, and text-to-speech.",
            action=add_btn,
        )

        self.model_dd_btn = DropdownButton(theme=self.theme)
        self.model_dd_btn.hide()
        self.models_list = QWidget(pane)
        self.models_list_layout = QVBoxLayout(self.models_list)
        self.models_list_layout.setContentsMargins(0, 0, 0, 0)
        self.models_list_layout.setSpacing(10)
        layout.addWidget(self.models_list)
        self.model_count = _label("0 installed", "countPill")
        self.model_count.hide()
        self.gpu_toggle = ToggleSwitch(theme=self.theme)
        self.gpu_block = QWidget(pane)
        gpu_layout = QHBoxLayout(self.gpu_block)
        gpu_layout.setContentsMargins(0, 4, 0, 0)
        gpu_layout.setSpacing(10)
        gpu_layout.addWidget(
            _label(
                "GPU Acceleration (CUDA) — offload inference to the GPU for faster generation.",
                "srSub",
            ),
            1,
        )
        gpu_layout.addWidget(self.gpu_toggle, 0, Qt.AlignmentFlag.AlignRight)
        self.gpu_block.hide()
        layout.addWidget(self.gpu_block)
        self.gpu_toggle.toggled.connect(self._on_gpu_toggle)
        layout.addStretch(1)
        return pane

    def _test_model_connection(self, model_id: str) -> None:
        model = self._find_model(model_id) or {}
        label = str(model.get("label") or model.get("model_name") or "Connection")
        try:
            result = self.backend.test_model(model_id)
        except Exception as exc:  # noqa: BLE001
            self._toast(f"Connection “{label}” failed — {exc}", "err")
            return
        if isinstance(result, dict) and result.get("ok"):
            latency = result.get("latency_ms") or result.get("duration_ms") or 0
            try:
                latency_text = f" in {int(latency)}ms"
            except (TypeError, ValueError):
                latency_text = ""
            self._toast(f"Connection “{label}” responded{latency_text}.", "ok")
        else:
            detail = str((result or {}).get("error") or "no response")
            self._toast(f"Connection “{label}” failed — {detail}", "err")

    def _delete_model_row(self, model_id: str) -> None:
        model = self._find_model(model_id) or {}
        label = str(model.get("label") or model.get("model_name") or "Model")
        if not ThemedDialog.confirm(
            self,
            "Remove model",
            f"Remove “{label}” from Hippo? Its connection settings are deleted from this device.",
            confirm_label="Remove",
            cancel_label="Cancel",
            danger=True,
        ):
            return
        try:
            self.backend.delete_model(model_id)
        except BackendError as exc:
            self._toast(str(exc), "err")
            return
        self.refresh_models()
        self.refresh_pipeline()
        self._toast("Model removed", "ok")

    def _build_pipeline(self) -> QWidget:
        pane = QWidget()
        layout = QVBoxLayout(pane)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(16)
        self._pane_header(
            layout,
            "Voice Pipeline",
            "Configure your local audio chain, turn-taking sensitivity, and barge-in cue gate.",
        )

        self.flow_card = QFrame()
        self.flow_card.setObjectName("flowCard")
        flow_layout = QHBoxLayout(self.flow_card)
        flow_layout.setContentsMargins(14, 12, 14, 12)
        flow_layout.setSpacing(8)
        self._flow_nodes: dict[str, tuple[QFrame, QLabel]] = {}
        flow_stages = (
            ("vad", "VAD"),
            ("stt", "STT"),
            ("llm", "LLM"),
            ("tts", "TTS"),
            ("cue", "Cue"),
        )
        for index, (key, caption) in enumerate(flow_stages):
            node = QFrame(self.flow_card)
            node.setObjectName("flowNode")
            node.setProperty("active", "true" if key != "cue" else "false")
            node_layout = QVBoxLayout(node)
            node_layout.setContentsMargins(10, 8, 10, 8)
            node_layout.setSpacing(2)
            node_layout.addWidget(_label(caption, "flowStage"))
            value_label = _label("—", "flowValue")
            value_label.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
            node_layout.addWidget(value_label)
            flow_layout.addWidget(node, 1)
            self._flow_nodes[key] = (node, value_label)
            if index < len(flow_stages) - 1:
                arrow = _label("→", "flowArrow")
                arrow.setAlignment(Qt.AlignmentFlag.AlignCenter)
                flow_layout.addWidget(arrow, 0)
        layout.addWidget(self.flow_card)

        # primary stage selectors: 3 columns
        stages_wrap = QWidget(pane)
        stages_layout = QHBoxLayout(stages_wrap)
        stages_layout.setContentsMargins(0, 0, 0, 0)
        stages_layout.setSpacing(12)
        stage_titles = {"stt": "STT Model", "llm": "LLM Model", "tts": "TTS Voice"}
        for stage in ("stt", "llm", "tts"):
            col_widget = QWidget(stages_wrap)
            col_layout = QVBoxLayout(col_widget)
            col_layout.setContentsMargins(0, 0, 0, 0)
            col_layout.setSpacing(6)
            col_layout.addWidget(_label(stage_titles[stage], "stageSelectLabel"))
            button = DropdownButton(theme=self.theme)
            button.setObjectName("ddBtn")
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            button.clicked.connect(lambda _checked=False, s=stage: self._show_stage_menu(s))
            col_layout.addWidget(button)
            stages_layout.addWidget(col_widget, 1)
            self._stage_buttons[stage] = button
        layout.addWidget(stages_wrap)

        stream_row = QHBoxLayout()
        stream_row.setContentsMargins(0, 0, 0, 0)
        stream_row.setSpacing(10)
        stream_row.addWidget(_label("Stream output", "srLabel"))
        stream_row.addWidget(_label("responses_api_stream", "hintLabel"))
        stream_row.addStretch(1)
        self.stream_pipe_toggle = ToggleSwitch(theme=self.theme, small=True)
        stream_row.addWidget(self.stream_pipe_toggle)
        layout.addLayout(stream_row)

        ep_block = QWidget(pane)
        ep_layout = QVBoxLayout(ep_block)
        ep_layout.setContentsMargins(0, 0, 0, 0)
        ep_layout.setSpacing(6)
        ep_layout.addWidget(_label("Stage endpoints — where each model is served from.", "srSub"))
        self.ep_grid = QGridLayout()
        self.ep_grid.setContentsMargins(0, 2, 0, 0)
        self.ep_grid.setHorizontalSpacing(14)
        self.ep_grid.setVerticalSpacing(10)
        self.ep_grid.setColumnStretch(0, 1)
        self.ep_grid.setColumnStretch(1, 1)
        ep_layout.addLayout(self.ep_grid)
        layout.addWidget(ep_block)

        vad_title = _label("Voice Activity & Interrupts", "paneSubTitle")
        layout.addWidget(vad_title)
        self.vad_grid = QGridLayout()
        self.vad_grid.setContentsMargins(0, 0, 0, 0)
        self.vad_grid.setHorizontalSpacing(14)
        self.vad_grid.setVerticalSpacing(10)
        self.vad_grid.setColumnStretch(0, 1)
        self.vad_grid.setColumnStretch(1, 1)
        layout.addLayout(self.vad_grid)

        layout.addWidget(_label("Cue — Interruption Detection", "paneSubTitle"))
        self.cue_grid = QGridLayout()
        self.cue_grid.setContentsMargins(0, 0, 0, 0)
        self.cue_grid.setHorizontalSpacing(14)
        self.cue_grid.setVerticalSpacing(10)
        self.cue_grid.setColumnStretch(0, 1)
        self.cue_grid.setColumnStretch(1, 1)
        layout.addLayout(self.cue_grid)

        self.pipe_section = CollapsibleSection(
            "Advanced — Raw Config (hippo.yaml)",
            theme=self.theme,
            expanded=False,
        )
        raw_desc = _label(
            "The same pipeline as editable text — stages, endpoints, vad.* and "
            "cue.* keys. Invalid settings are rejected before the engine stops.",
            "paneDesc",
            wrap=True,
        )
        raw_desc.setContentsMargins(2, 0, 2, 4)
        self.pipe_section.body_layout.addWidget(raw_desc)
        self.pipe_code = QPlainTextEdit()
        self.pipe_code.setObjectName("pipeCode")
        self.pipe_code.setFixedHeight(252)
        self.pipe_code.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self._pipe_highlighter = CodeHighlighter(
            self.pipe_code.document(), language="yaml", theme=self.theme
        )
        self.pipe_code._highlighter = self._pipe_highlighter
        self.pipe_section.body_layout.addWidget(self.pipe_code)
        layout.addWidget(self.pipe_section)
        pipe_actions = QHBoxLayout()
        pipe_actions.setContentsMargins(0, 4, 0, 0)
        pipe_actions.setSpacing(10)
        self.valid_badge = _label("✓ Valid", "validBadge")
        pipe_actions.addStretch(1)
        pipe_actions.addWidget(self.valid_badge)
        self.apply_btn = QPushButton("Apply & Restart")
        self.apply_btn.setObjectName("modalPrimary")
        self.apply_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.apply_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.apply_btn.setIcon(icon("refresh", palette(self.theme)["send_text"], 14))
        self.apply_btn.setIconSize(QSize(14, 14))
        self.apply_btn.clicked.connect(self._apply_pipeline)
        self._reload_icons.append((self.apply_btn, "refresh"))
        pipe_actions.addWidget(self.apply_btn)
        layout.addLayout(pipe_actions)
        layout.addStretch(1)

        self.pipe_code.textChanged.connect(self._on_raw_changed)
        self.stream_pipe_toggle.toggled.connect(self._on_stream_pipe_toggled)
        return pane

    def _build_tools(self) -> QWidget:
        pane = QWidget()
        layout = QVBoxLayout(pane)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        self._pane_header(
            layout,
            "Tools",
            "Capabilities Hippo may use while answering — toggle on/off, changes apply immediately.",
        )
        self.tool_count = _label("Loading…", "countPill")
        card, card_layout, _ = _make_card(
            "Capabilities", title_extra=self.tool_count, icon_name="wrench"
        )
        master_row = QWidget()
        master_layout = QHBoxLayout(master_row)
        master_layout.setContentsMargins(0, 4, 0, 10)
        master_layout.setSpacing(10)
        text_col = QVBoxLayout()
        text_col.setSpacing(2)
        text_col.addWidget(_label("Tools enabled", "srLabel"))
        text_col.addWidget(
            _label(
                "Master switch for tool use in voice conversations. Individual "
                "capabilities can also be toggled below.",
                "srSub",
                wrap=True,
            )
        )
        master_layout.addLayout(text_col, 1)
        self.tools_master_toggle = ToggleSwitch(theme=self.theme)
        master_layout.addWidget(self.tools_master_toggle)
        card_layout.addWidget(master_row)
        card_layout.addWidget(_hsep())
        self.tools_status = _label("Starting MCP servers…", "srSub", wrap=True)
        self.tools_status.setContentsMargins(0, 10, 0, 8)
        card_layout.addWidget(self.tools_status)
        server_head = QHBoxLayout()
        server_head.setContentsMargins(0, 2, 0, 4)
        server_head.setSpacing(8)
        server_head.addWidget(_label("MCP servers", "cfgLabel"))
        server_head.addStretch(1)
        self.tools_reload_btn = QPushButton("Refresh catalogue")
        self.tools_reload_btn.setObjectName("reloadBtn")
        self.tools_reload_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.tools_reload_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.tools_reload_btn.setIconSize(QSize(13, 13))
        self.tools_reload_btn.clicked.connect(self._reload_tools_async)
        self._reload_icons.append((self.tools_reload_btn, "refresh"))
        server_head.addWidget(self.tools_reload_btn)
        card_layout.addLayout(server_head)
        self.servers_list = QWidget()
        self.servers_layout = QVBoxLayout(self.servers_list)
        self.servers_layout.setContentsMargins(0, 0, 0, 0)
        self.servers_layout.setSpacing(0)
        card_layout.addWidget(self.servers_list)
        card_layout.addWidget(_hsep())
        self.tools_list = QWidget()
        self.tools_list_layout = QVBoxLayout(self.tools_list)
        self.tools_list_layout.setContentsMargins(0, 0, 0, 0)
        self.tools_list_layout.setSpacing(0)
        card_layout.addWidget(self.tools_list)
        self.tools_retry_btn = QPushButton("Retry")
        self.tools_retry_btn.setObjectName("reloadBtn")
        self.tools_retry_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.tools_retry_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.tools_retry_btn.setVisible(False)
        self.tools_retry_btn.clicked.connect(self._retry_tools)
        card_layout.addWidget(self.tools_retry_btn, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(card)
        layout.addStretch(1)
        self.tools_master_toggle.toggled.connect(self._on_tools_master_toggled)
        return pane

    # -- skills -------------------------------------------------------------
    # Master–detail layout: the skills menu on the left, and the selected
    # skill's editor / preview opening side by side on the right (separate
    # Edit and Preview buttons), never stacked below the list.
    def _skill_button(
        self, text: str, object_name: str, icon_name: str | None = None
    ) -> QPushButton:
        button = QPushButton(text)
        button.setObjectName(object_name)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        if icon_name:
            button.setIconSize(QSize(12, 12))
            self._btn_icons.append((button, icon_name))
        return button

    def _build_skills(self) -> QWidget:
        pane = QWidget()
        layout = QVBoxLayout(pane)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self._pane_header(
            layout,
            "Skills",
            "Reusable skill packages — enabled skills join every new chat as guidance and never bypass approvals.",
        )

        split = QHBoxLayout()
        split.setContentsMargins(0, 0, 0, 0)
        split.setSpacing(14)

        # Left column: the skills menu.
        menu_card, menu_layout, _ = _make_card("Installed skills", icon_name="book")
        menu_card.setFixedWidth(292)
        head_row = QHBoxLayout()
        head_row.setContentsMargins(0, 2, 0, 8)
        head_row.setSpacing(8)
        self.skills_new_btn = self._skill_button("New skill", "modalPrimary", "plus")
        self.skills_new_btn.clicked.connect(lambda: self._open_skill_editor(""))
        head_row.addWidget(self.skills_new_btn)
        self.skills_import_btn = self._skill_button("Import…", "reloadBtn", "external")
        self.skills_import_btn.clicked.connect(self._on_skill_import)
        head_row.addWidget(self.skills_import_btn)
        self.skills_refresh_btn = self._skill_button("Refresh", "reloadBtn", "refresh")
        self.skills_refresh_btn.clicked.connect(self.refresh_skills)
        head_row.addWidget(self.skills_refresh_btn)
        head_row.addStretch(1)
        menu_layout.addLayout(head_row)
        self.skills_status = _label("", "srSub", wrap=True)
        menu_layout.addWidget(self.skills_status)
        self.skills_rows = QWidget()
        self.skills_rows_layout = QVBoxLayout(self.skills_rows)
        self.skills_rows_layout.setContentsMargins(0, 4, 0, 0)
        self.skills_rows_layout.setSpacing(2)
        menu_layout.addWidget(self.skills_rows)
        menu_layout.addStretch(1)
        split.addWidget(menu_card, 0)

        # Right column: the selected skill's detail — Edit and Preview open
        # separate views here, side by side with the menu.
        detail_card, detail_layout, _ = _make_card("Skill detail", icon_name="file")
        header_row = QHBoxLayout()
        header_row.setContentsMargins(0, 2, 0, 8)
        header_row.setSpacing(8)
        self.skill_detail_title = _label("No skill selected", "srLabel")
        header_row.addWidget(self.skill_detail_title, 1)
        self.skill_edit_btn = self._skill_button("Edit", "reloadBtn", "pencil")
        self.skill_edit_btn.clicked.connect(
            lambda: self._open_skill_editor(self._skill_selected)
        )
        header_row.addWidget(self.skill_edit_btn)
        self.skill_preview_btn = self._skill_button("Preview", "reloadBtn", "eye")
        self.skill_preview_btn.clicked.connect(
            lambda: self._show_skill_preview(self._skill_selected)
        )
        header_row.addWidget(self.skill_preview_btn)
        self.skill_export_btn = self._skill_button("Export…", "reloadBtn", "external")
        self.skill_export_btn.clicked.connect(self._on_skill_export)
        header_row.addWidget(self.skill_export_btn)
        self.skill_delete_btn = self._skill_button("Delete", "reloadBtn", "trash_sm")
        self.skill_delete_btn.clicked.connect(
            lambda: self._on_skill_delete(self._skill_selected, self.skill_delete_btn)
        )
        header_row.addWidget(self.skill_delete_btn)
        detail_layout.addLayout(header_row)

        self.skill_empty_label = _label(
            "Select a skill on the left, or create a new one.", "srSub", wrap=True
        )
        detail_layout.addWidget(self.skill_empty_label)

        self.skill_editor = QPlainTextEdit()
        self.skill_editor.setObjectName("pipeCode")
        self.skill_editor.setFixedHeight(300)
        self.skill_editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.skill_editor.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.skill_editor.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._skill_highlighter = CodeHighlighter(
            self.skill_editor.document(), language="markdown", theme=self.theme
        )
        self.skill_editor.setVisible(False)
        detail_layout.addWidget(self.skill_editor)
        self.skill_validation = _label("", "validBadge", wrap=True)
        self.skill_validation.setVisible(False)
        detail_layout.addWidget(self.skill_validation)
        save_row = QHBoxLayout()
        save_row.setContentsMargins(0, 6, 0, 0)
        save_row.setSpacing(8)
        self.skill_save_btn = self._skill_button("Save", "modalPrimary", "check")
        self.skill_save_btn.clicked.connect(self._on_skill_save)
        save_row.addWidget(self.skill_save_btn)
        self.skill_cancel_btn = self._skill_button("Cancel", "cancelBtn", "close")
        self.skill_cancel_btn.clicked.connect(lambda: self._select_skill(self._skill_selected))
        save_row.addWidget(self.skill_cancel_btn)
        save_row.addStretch(1)
        self.skill_save_row = QWidget()
        self.skill_save_row.setLayout(save_row)
        self.skill_save_row.setVisible(False)
        detail_layout.addWidget(self.skill_save_row)

        self.skill_preview_text = QPlainTextEdit()
        self.skill_preview_text.setObjectName("pipeCode")
        self.skill_preview_text.setFixedHeight(240)
        self.skill_preview_text.setReadOnly(True)
        self._skill_preview_highlighter = CodeHighlighter(
            self.skill_preview_text.document(), language="markdown", theme=self.theme
        )
        self.skill_preview_text.setVisible(False)
        detail_layout.addWidget(self.skill_preview_text)
        detail_layout.addStretch(1)
        split.addWidget(detail_card, 1)

        layout.addLayout(split)
        layout.addStretch(1)
        self.skill_editor.textChanged.connect(self._on_skill_text_changed)
        self.refresh_skills()
        return pane

    def refresh_skills(self) -> None:
        try:
            self._skills = self.backend.skills_list()
        except BackendError as exc:
            self._toast(str(exc), "err")
            self._skills = []
        self._render_skills()

    def _render_skills(self) -> None:
        clear_layout(self.skills_rows_layout)
        items = self._skills
        names = {str(item.get("name") or "") for item in items}
        if self._skill_selected and self._skill_selected not in names:
            self._skill_selected = ""
            self._skill_mode = "none"
            self._skill_edit_name = ""
        on_count = sum(1 for item in items if item.get("enabled") and item.get("valid"))
        problems = sum(1 for item in items if not item.get("valid"))
        if items:
            skill_word = "skill" if len(items) == 1 else "skills"
            status = f"{len(items)} {skill_word} · {on_count} on"
            if problems:
                status += f" · {problems} with a problem"
        else:
            status = "No skills installed yet — create one or import a SKILL.md."
        self.skills_status.setText(status)
        # Auto-select the first skill when none is selected.
        if not self._skill_selected and items:
            self._skill_selected = str(items[0].get("name") or "")
        for item in items:
            name = str(item.get("name") or "")
            valid = bool(item.get("valid"))
            row = ClickableFrame()
            row.setObjectName("skillRow")
            _set_prop(
                row, "active", "true" if name == self._skill_selected else "false"
            )
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(8, 7, 8, 7)
            row_layout.setSpacing(8)
            text_col = QVBoxLayout()
            text_col.setSpacing(1)
            text_col.addWidget(_label(name if valid else f"{name}  ✗", "srLabel"))
            if valid:
                sub_text = str(item.get("description") or "")
                triggers = item.get("triggers") or []
                if triggers:
                    sub_text += ("  ·  " if sub_text else "") + "triggers: " + ", ".join(triggers)
            else:
                sub_text = str(item.get("error") or "This skill could not be read.")
            text_col.addWidget(_label(sub_text, "srSub", wrap=True))
            row_layout.addLayout(text_col, 1)
            toggle = ToggleSwitch(theme=self.theme)
            toggle.setChecked(valid and bool(item.get("enabled")))
            toggle.setEnabled(valid)
            toggle.toggled.connect(lambda checked, n=name: self._on_skill_toggled(n, checked))
            row_layout.addWidget(toggle)
            row.clicked.connect(lambda n=name: self._select_skill(n))
            self.skills_rows_layout.addWidget(row)
        self._render_skill_detail()

    def _render_skill_detail(self) -> None:
        selected = self._skill_selected
        mode = self._skill_mode
        self.skill_detail_title.setText(
            f"Skill: {selected}" if selected else "No skill selected"
        )
        has_selection = bool(selected)
        self.skill_edit_btn.setEnabled(has_selection or mode == "edit")
        self.skill_preview_btn.setEnabled(has_selection)
        self.skill_export_btn.setEnabled(has_selection)
        self.skill_delete_btn.setEnabled(has_selection)
        if not has_selection and mode != "edit":
            self.skill_delete_btn.setText("Delete")
            self._skill_delete_pending = ""
        self.skill_empty_label.setVisible(mode == "none")
        editing = mode == "edit"
        self.skill_editor.setVisible(editing)
        self.skill_validation.setVisible(editing)
        self.skill_save_row.setVisible(editing)
        self.skill_preview_text.setVisible(mode == "preview")
        if mode == "none":
            self.skill_empty_label.setText(
                "Select a skill on the left, or create a new one."
            )

    def _select_skill(self, name: str) -> None:
        self._skill_selected = str(name or "")
        self._skill_mode = "none"
        self._skill_edit_name = ""
        self._skill_delete_pending = ""
        self._render_skills()

    def _on_skill_toggled(self, name: str, enabled: bool) -> None:
        try:
            self.backend.skill_set_enabled(name, enabled)
        except BackendError as exc:
            self._toast(str(exc), "err")
            self.refresh_skills()
            return
        self.refresh_skills()
        self._toast(f"The skill {name} is now {'on' if enabled else 'off'}", "ok")

    def _open_skill_editor(self, name: str) -> None:
        name = str(name or "")
        if name:
            try:
                text = self.backend.skill_text(name)
            except BackendError as exc:
                self._toast(str(exc), "err")
                return
        else:
            text = NEW_SKILL_TEMPLATE
        self._skill_selected = name or self._skill_selected
        self._skill_edit_name = name
        self._skill_mode = "edit"
        self.skill_editor.setPlainText(text)
        self._on_skill_text_changed()
        self._render_skill_detail()
        QTimer.singleShot(0, self.skill_editor.setFocus)

    def _show_skill_preview(self, name: str) -> None:
        name = str(name or "")
        if not name:
            return
        try:
            text = self.backend.skill_text(name)
        except BackendError as exc:
            self._toast(str(exc), "err")
            return
        result = self.backend.skills_validate(text)
        self._skill_selected = name
        self._skill_mode = "preview"
        if result.get("valid"):
            self.skill_preview_text.setPlainText(str(result.get("preview") or ""))
        else:
            self.skill_preview_text.setPlainText(
                "✗ " + str(result.get("error") or "This skill is not valid yet.")
            )
        self._render_skill_detail()

    def _on_skill_text_changed(self) -> None:
        if self._skill_mode != "edit":
            return
        result = self.backend.skills_validate(self.skill_editor.toPlainText())
        if result.get("valid"):
            self.skill_validation.setText(
                f"✓ Valid — saves as '{result.get('name') or '?'}'"
            )
            _set_prop(self.skill_validation, "bad", "false")
            _set_prop(self.skill_validation, "warn", "false")
        else:
            self.skill_validation.setText(
                "✗ " + str(result.get("error") or "This skill is not valid yet.")
            )
            _set_prop(self.skill_validation, "bad", "true")

    def _on_skill_save(self) -> None:
        text = self.skill_editor.toPlainText()
        try:
            saved = self.backend.skill_save_text(self._skill_edit_name, text)
        except BackendError as exc:
            self._toast(str(exc), "err")
            return
        name = str(saved.get("name") or "")
        self._skill_edit_name = name
        self._skill_selected = name
        self.refresh_skills()
        try:
            self.skill_editor.setPlainText(self.backend.skill_text(name))
        except BackendError:
            pass
        self._toast(f"Saved the skill {name} ✓", "ok")

    def _on_skill_export(self) -> None:
        name = self._skill_selected
        if not name:
            return
        try:
            text = self.backend.skill_text(name)
        except BackendError as exc:
            self._toast(str(exc), "err")
            return
        path, _filter = QFileDialog.getSaveFileName(
            self, "Export skill", name + ".md", "Skill files (*.md);;All files (*)"
        )
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
        except OSError as exc:
            self._toast(f"Could not write that file: {exc}", "err")
            return
        self._toast("Exported the skill ✓", "ok")

    def _on_skill_import(self) -> None:
        path, _filter = QFileDialog.getOpenFileName(
            self, "Import skill", "", "Skill files (*.md);;All files (*)"
        )
        if not path:
            return
        try:
            with open(path, encoding="utf-8") as handle:
                text = handle.read()
        except OSError as exc:
            self._toast(f"Could not read that file: {exc}", "err")
            return
        try:
            saved = self.backend.skill_import_text(text)
        except BackendError as exc:
            self._toast(str(exc), "err")
            return
        name = str(saved.get("name") or "")
        self.refresh_skills()
        self._select_skill(name)
        self._toast(f"Imported the skill {name} ✓", "ok")

    def _on_skill_delete(self, name: str, button: QPushButton) -> None:
        name = str(name or "")
        if not name:
            return
        if self._skill_delete_pending != name:
            self._skill_delete_pending = name
            button.setText("Sure?")
            QTimer.singleShot(
                3000, lambda b=button, n=name: self._reset_skill_delete_label(b, n)
            )
            return
        self._skill_delete_pending = ""
        try:
            self.backend.skill_delete(name)
        except BackendError as exc:
            self._toast(str(exc), "err")
            return
        self._skill_selected = ""
        self._skill_mode = "none"
        self._skill_edit_name = ""
        self.refresh_skills()
        self._toast(f"Deleted the skill {name}", "ok")

    def _reset_skill_delete_label(self, button: QPushButton, name: str) -> None:
        if self._skill_delete_pending == name:
            self._skill_delete_pending = ""
        try:
            if button.text() == "Sure?":
                button.setText("Delete")
        except RuntimeError:
            pass  # the button was rebuilt; it is gone

    # -- memory -------------------------------------------------------------
    # What Hippo remembers: pinned facts (DPAPI-sealed at rest, shown masked
    # until a per-row Reveal) and the recent note index. Read/write helpers
    # live in orchestrator/preferences.py and knowledge_server.
    def _build_memory(self) -> QWidget:
        pane = QWidget()
        layout = QVBoxLayout(pane)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self._pane_header(
            layout,
            "Memory",
            "Pinned facts and searchable notes — sealed with DPAPI at rest, masked until revealed.",
        )

        # Pinned facts card.
        facts_card, facts_layout, facts_head = _make_card(
            "Pinned facts", icon_name="brain"
        )
        self.memory_refresh_btn = self._skill_button("Refresh", "reloadBtn", "refresh")
        self.memory_refresh_btn.clicked.connect(self.refresh_memory)
        facts_head.addWidget(self.memory_refresh_btn)
        self.memory_status = _label("", "srSub", wrap=True)
        facts_layout.addWidget(self.memory_status)

        add_row = QHBoxLayout()
        add_row.setContentsMargins(0, 6, 0, 0)
        add_row.setSpacing(6)
        self.memory_new_key = QLineEdit()
        self.memory_new_key.setObjectName("monoInput")
        self.memory_new_key.setPlaceholderText("name of the fact")
        self.memory_new_key.setFixedWidth(150)
        self.memory_new_value = QLineEdit()
        self.memory_new_value.setObjectName("monoInput")
        self.memory_new_value.setPlaceholderText("what to remember")
        add_row.addWidget(self.memory_new_key)
        add_row.addWidget(self.memory_new_value, 1)
        self.memory_add_btn = self._skill_button("Add fact", "modalPrimary", "plus")
        self.memory_add_btn.clicked.connect(self._on_memory_add)
        add_row.addWidget(self.memory_add_btn)
        facts_layout.addLayout(add_row)

        self.memory_rows = QWidget()
        self.memory_rows_layout = QVBoxLayout(self.memory_rows)
        self.memory_rows_layout.setContentsMargins(0, 6, 0, 0)
        self.memory_rows_layout.setSpacing(2)
        facts_layout.addWidget(self.memory_rows)
        facts_layout.addStretch(1)
        layout.addWidget(facts_card)
        layout.addSpacing(12)

        # Knowledge notes card (read-only view of the local index).
        notes_card, notes_layout, notes_head = _make_card(
            "Knowledge notes", icon_name="database"
        )
        self.memory_notes_refresh_btn = self._skill_button(
            "Refresh", "reloadBtn", "refresh"
        )
        self.memory_notes_refresh_btn.clicked.connect(self.refresh_memory)
        notes_head.addWidget(self.memory_notes_refresh_btn)
        self.memory_notes_status = _label("", "srSub", wrap=True)
        notes_layout.addWidget(self.memory_notes_status)
        self.memory_notes_rows = QWidget()
        self.memory_notes_layout = QVBoxLayout(self.memory_notes_rows)
        self.memory_notes_layout.setContentsMargins(0, 6, 0, 0)
        self.memory_notes_layout.setSpacing(2)
        notes_layout.addWidget(self.memory_notes_rows)
        notes_tip = _label(
            "Indexed from the folders under tools.knowledge in configs/hippo.yaml. "
            "Hippo searches them with kb_search; the files themselves stay yours.",
            "srSub",
            wrap=True,
        )
        notes_layout.addWidget(notes_tip)
        layout.addWidget(notes_card)
        layout.addStretch(1)

        self.memory_new_value.returnPressed.connect(self._on_memory_add)
        self.refresh_memory()
        return pane

    def refresh_memory(self) -> None:
        try:
            self._memory_facts = self.backend.memory_facts()
        except BackendError as exc:
            self._toast(str(exc), "err")
            self._memory_facts = {}
        self._memory_revealed &= set(self._memory_facts)
        if self._memory_editing and self._memory_editing not in self._memory_facts:
            self._memory_editing = ""
        if self._memory_delete_pending and self._memory_delete_pending not in self._memory_facts:
            self._memory_delete_pending = ""
        try:
            self._memory_notes = self.backend.memory_notes()
        except BackendError as exc:
            self._toast(str(exc), "err")
            self._memory_notes = {"notes": [], "graph": {}}
        self._render_memory_facts()
        self._render_memory_notes()

    def _render_memory_facts(self) -> None:
        clear_layout(self.memory_rows_layout)
        facts = self._memory_facts
        count = len(facts)
        self.memory_status.setText(
            f"{count} fact(s) pinned" if count else "No pinned facts yet — add one above."
        )
        for key, value in facts.items():
            row = QFrame()
            row.setObjectName("spRow")
            h = QHBoxLayout(row)
            h.setContentsMargins(10, 7, 10, 7)
            h.setSpacing(8)
            if self._memory_editing == key:
                editor = QLineEdit(value)
                editor.setObjectName("monoInput")
                h.addWidget(_label(key, "srLabel"))
                h.addWidget(editor, 1)

                def save(k: str = key, widget: QLineEdit = editor) -> None:
                    self._on_memory_edit_save(k, widget)

                def cancel() -> None:
                    self._memory_editing = ""
                    self._render_memory_facts()

                save_btn = self._skill_button("Save", "modalPrimary", "check")
                save_btn.clicked.connect(save)
                cancel_btn = self._skill_button("Cancel", "cancelBtn", "close")
                cancel_btn.clicked.connect(cancel)
                h.addWidget(save_btn)
                h.addWidget(cancel_btn)
                editor.returnPressed.connect(lambda k=key, w=editor: self._on_memory_edit_save(k, w))
            else:
                revealed = key in self._memory_revealed
                shown = value if revealed else "•" * min(len(value), 20)
                text_col = QVBoxLayout()
                text_col.setSpacing(1)
                text_col.addWidget(_label(key, "srLabel"))
                value_label = _label(shown, "srSub", wrap=True)
                value_label.setToolTip(value if revealed else "Reveal to read")
                text_col.addWidget(value_label)
                h.addLayout(text_col, 1)
                reveal_btn = self._skill_button(
                    "Hide" if revealed else "Reveal",
                    "reloadBtn",
                    "eye_off" if revealed else "eye",
                )
                reveal_btn.clicked.connect(
                    lambda k=key: self._on_memory_reveal(k)
                )
                edit_btn = self._skill_button("Edit", "reloadBtn", "pencil")
                edit_btn.clicked.connect(lambda k=key: self._on_memory_edit(k))
                delete_btn = self._skill_button(
                    "Sure?" if self._memory_delete_pending == key else "Delete",
                    "reloadBtn",
                    "trash_sm",
                )
                delete_btn.clicked.connect(
                    lambda k=key, b=delete_btn: self._on_memory_delete(k, b)
                )
                for button in (reveal_btn, edit_btn, delete_btn):
                    h.addWidget(button)
            self.memory_rows_layout.addWidget(row)

    def _render_memory_notes(self) -> None:
        clear_layout(self.memory_notes_layout)
        notes = [item for item in (self._memory_notes.get("notes") or []) if isinstance(item, dict)]
        graph = self._memory_notes.get("graph") or {}
        built_at = str(graph.get("built_at") or "")
        status = f"{len(notes)} recently indexed note(s)"
        if built_at:
            status += f" · graph built {built_at}"
        else:
            status += " · graph not built yet"
        self.memory_notes_status.setText(status)
        if not notes:
            empty = _label(
                "Nothing indexed yet. Hippo indexes notes when a chat searches "
                "them (kb_search).",
                "srSub",
                wrap=True,
            )
            self.memory_notes_layout.addWidget(empty)
            return
        for item in notes:
            path = str(item.get("path") or "")
            if not path:
                continue
            row = QFrame()
            row.setObjectName("spRow")
            h = QHBoxLayout(row)
            h.setContentsMargins(10, 6, 10, 6)
            h.setSpacing(8)
            name = Path(path).name or path
            h.addWidget(_label(name, "srLabel"))
            sub = _label(str(Path(path).parent), "srSub", wrap=True)
            sub.setToolTip(path)
            h.addWidget(sub, 1)
            indexed = str(item.get("last_indexed") or "")
            if indexed:
                h.addWidget(_label(indexed, "srSub"))
            self.memory_notes_layout.addWidget(row)

    def _on_memory_add(self) -> None:
        key = self.memory_new_key.text().strip()
        value = self.memory_new_value.text().strip()
        if not key or not value:
            self._toast("Give the fact a name and a value.", "err")
            return
        try:
            self._memory_facts = self.backend.memory_save_fact(key, value)
        except BackendError as exc:
            self._toast(str(exc), "err")
            return
        self.memory_new_key.clear()
        self.memory_new_value.clear()
        self.refresh_memory()
        self._toast(f"Remembered “{key}”", "ok")

    def _on_memory_reveal(self, key: str) -> None:
        if key in self._memory_revealed:
            self._memory_revealed.discard(key)
        else:
            self._memory_revealed.add(key)
        self._render_memory_facts()

    def _on_memory_edit(self, key: str) -> None:
        self._memory_editing = key
        self._memory_delete_pending = ""
        self._render_memory_facts()

    def _on_memory_edit_save(self, key: str, widget: QLineEdit) -> None:
        value = widget.text().strip()
        if not value:
            self._toast("The fact needs a value.", "err")
            return
        try:
            self._memory_facts = self.backend.memory_save_fact(key, value)
        except BackendError as exc:
            self._toast(str(exc), "err")
            return
        self._memory_editing = ""
        self._memory_revealed.add(key)
        self.refresh_memory()

    def _on_memory_delete(self, key: str, button: QPushButton) -> None:
        if self._memory_delete_pending != key:
            self._memory_delete_pending = key
            button.setText("Sure?")
            QTimer.singleShot(
                3000, lambda b=button, k=key: self._reset_memory_delete_label(b, k)
            )
            return
        self._memory_delete_pending = ""
        try:
            self._memory_facts = self.backend.memory_delete_fact(key)
        except BackendError as exc:
            self._toast(str(exc), "err")
            return
        self._memory_revealed.discard(key)
        self.refresh_memory()
        self._toast(f"Forgot “{key}”", "ok")

    def _reset_memory_delete_label(self, button: QPushButton, key: str) -> None:
        if self._memory_delete_pending == key:
            self._memory_delete_pending = ""
        try:
            if button.text() == "Sure?":
                button.setText("Delete")
        except RuntimeError:
            pass  # the button was rebuilt; it is gone

    # -- system prompt ------------------------------------------------------
    def _build_system(self) -> QWidget:
        pane = QWidget()
        layout = QVBoxLayout(pane)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self._pane_header(
            layout,
            "System prompt",
            "Edit workbench prompt (saved in Hippo's local database) and voice prompt (saved in configs/hippo.yaml, comments kept).",
        )

        wb_card, wb_layout, _ = _make_card("Workbench prompt", icon_name="monitor")
        self.system_workbench_text = QPlainTextEdit()
        self.system_workbench_text.setObjectName("promptEdit")
        self.system_workbench_text.setFixedHeight(200)
        self.system_workbench_text.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.system_workbench_text.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.system_workbench_text.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        wb_layout.addWidget(self.system_workbench_text)
        self.system_workbench_count = _label("", "hintLabel")
        self.system_workbench_count.setContentsMargins(2, 4, 0, 0)
        wb_layout.addWidget(self.system_workbench_count)
        wb_actions = QHBoxLayout()
        wb_actions.setContentsMargins(0, 8, 0, 0)
        wb_actions.setSpacing(8)
        self.system_workbench_save = self._skill_button("Save", "modalPrimary")
        self.system_workbench_save.clicked.connect(self._on_system_workbench_save)
        self.system_workbench_reset = self._skill_button("Reset to default", "reloadBtn")
        self.system_workbench_reset.clicked.connect(self._on_system_workbench_reset)
        self.system_workbench_status = _label("", "srSub", wrap=True)
        wb_actions.addWidget(self.system_workbench_save)
        wb_actions.addWidget(self.system_workbench_reset)
        wb_actions.addWidget(self.system_workbench_status, 1)
        wb_layout.addLayout(wb_actions)
        layout.addWidget(wb_card)
        layout.addSpacing(12)

        voice_card, voice_layout, _ = _make_card("Voice prompt", icon_name="mic")
        self.system_voice_text = QPlainTextEdit()
        self.system_voice_text.setObjectName("promptEdit")
        self.system_voice_text.setFixedHeight(240)
        self.system_voice_text.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.system_voice_text.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.system_voice_text.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        voice_layout.addWidget(self.system_voice_text)
        self.system_voice_count = _label("", "hintLabel")
        self.system_voice_count.setContentsMargins(2, 4, 0, 0)
        voice_layout.addWidget(self.system_voice_count)
        voice_actions = QHBoxLayout()
        voice_actions.setContentsMargins(0, 8, 0, 0)
        voice_actions.setSpacing(8)
        self.system_voice_save = self._skill_button(
            "Save and restart voice server", "modalPrimary"
        )
        self.system_voice_save.clicked.connect(self._on_system_voice_save)
        self.system_voice_status = _label("", "srSub", wrap=True)
        voice_actions.addWidget(self.system_voice_save)
        voice_actions.addWidget(self.system_voice_status, 1)
        voice_layout.addLayout(voice_actions)
        layout.addWidget(voice_card)
        layout.addStretch(1)
        self.system_workbench_text.textChanged.connect(self._update_system_counters)
        self.system_voice_text.textChanged.connect(self._update_system_counters)
        return pane

    @staticmethod
    def _counter_text(text: str) -> str:
        chars = len(text or "")
        tokens = max(1, (chars + 3) // 4) if chars else 0
        return f"{chars:,} characters · ≈ {tokens:,} tokens"

    def _update_system_counters(self) -> None:
        try:
            wb_text = self.system_workbench_text.toPlainText()
            voice_text = self.system_voice_text.toPlainText()
            self.system_workbench_count.setText(self._counter_text(wb_text))
            self.system_voice_count.setText(self._counter_text(voice_text))
            self.system_workbench_save.setEnabled(
                wb_text != getattr(self, "_wb_saved_text", wb_text)
            )
            self.system_voice_save.setEnabled(
                voice_text != getattr(self, "_voice_saved_text", voice_text)
            )
        except RuntimeError:
            pass

    def refresh_system(self) -> None:
        try:
            info = self.backend.system_prompt_info()
        except BackendError as exc:
            self._toast(str(exc), "err")
            return
        self._system_prompt = info if isinstance(info, dict) else {}
        workbench = self._system_prompt.get("workbench") or {}
        voice = self._system_prompt.get("voice") or {}
        self.system_workbench_text.setPlainText(str(workbench.get("text") or ""))
        self.system_workbench_status.setText(
            "Custom prompt saved." if workbench.get("custom") else "Using the built-in prompt."
        )
        self.system_voice_text.setPlainText(str(voice.get("text") or ""))
        self.system_voice_status.setText(
            f"From configs/{voice.get('config_file') or 'hippo.yaml'}"
        )
        self._wb_saved_text = str(workbench.get("text") or "")
        self._voice_saved_text = str(voice.get("text") or "")
        self._update_system_counters()

    def _on_system_workbench_save(self) -> None:
        try:
            self.backend.save_system_prompt(
                workbench=self.system_workbench_text.toPlainText()
            )
        except BackendError as exc:
            self._toast(str(exc), "err")
            return
        self.refresh_system()
        self._toast("Workbench prompt saved ✓", "ok")

    def _on_system_workbench_reset(self) -> None:
        try:
            self.backend.save_system_prompt(workbench="")
        except BackendError as exc:
            self._toast(str(exc), "err")
            return
        self.refresh_system()
        self._toast("Workbench prompt reset to default ✓", "ok")

    def _on_system_voice_save(self) -> None:
        try:
            self.backend.save_voice_prompt(self.system_voice_text.toPlainText())
        except BackendError as exc:
            self._toast(str(exc), "err")
            return
        self.refresh_system()
        self.refresh_pipeline()
        self._toast("Voice prompt saved — restarting the voice server…", "ok")
        self.pipeline_applied.emit(self.current_pipeline_state())

    # -- integrations / health ---------------------------------------------
    def _build_integrations(self) -> QWidget:
        pane = QWidget()
        layout = QVBoxLayout(pane)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self._pane_header(
            layout,
            "Integrations",
            "Health cards for local services and MCP servers — status and setup hints only, no secrets.",
        )

        card, card_layout, head = _make_card("Services & tools", icon_name="plug")
        self.integrations_refresh_btn = self._skill_button(
            "Refresh", "reloadBtn", "refresh"
        )
        self.integrations_refresh_btn.clicked.connect(self.refresh_integrations)
        head.addWidget(self.integrations_refresh_btn)
        self.integrations_status = _label(
            "Open this page to check the local services.", "srSub", wrap=True
        )
        card_layout.addWidget(self.integrations_status)
        self.integrations_rows = QWidget()
        self.integrations_rows_layout = QVBoxLayout(self.integrations_rows)
        self.integrations_rows_layout.setContentsMargins(0, 4, 0, 0)
        self.integrations_rows_layout.setSpacing(6)
        card_layout.addWidget(self.integrations_rows)
        layout.addWidget(card)
        layout.addStretch(1)
        return pane

    def refresh_integrations(self) -> None:
        if self._integrations_loading:
            return
        self._integrations_loading = True
        self.integrations_refresh_btn.setEnabled(False)
        self.integrations_refresh_btn.setText("Checking…")
        self.integrations_status.setText("Checking local services…")

        def worker() -> None:
            try:
                cards = self.backend.integrations_snapshot()
            except Exception as exc:  # noqa: BLE001 - report on the page
                try:
                    self._signals.integrations_error.emit(str(exc) or type(exc).__name__)
                except RuntimeError:
                    pass
                return
            try:
                self._signals.integrations_ready.emit(cards)
            except RuntimeError:
                pass

        threading.Thread(target=worker, name="hippo-integrations", daemon=True).start()

    def _on_integrations_ready(self, payload: object) -> None:
        self._integrations_loading = False
        try:
            self.integrations_refresh_btn.setEnabled(True)
            self.integrations_refresh_btn.setText("Refresh")
        except RuntimeError:
            pass
        self._integrations = [item for item in (payload or []) if isinstance(item, dict)] if isinstance(payload, list) else []
        problems = sum(
            1 for item in self._integrations if item.get("status") in {"offline", "attention"}
        )
        total = len(self._integrations)
        self.integrations_status.setText(
            f"{total} card(s) checked" + (f" · {problems} need attention" if problems else "")
        )
        self._render_integrations()

    def _on_integrations_error(self, error: str) -> None:
        self._integrations_loading = False
        try:
            self.integrations_refresh_btn.setEnabled(True)
            self.integrations_refresh_btn.setText("Refresh")
        except RuntimeError:
            pass
        self.integrations_status.setText(f"Could not read integrations: {error}")

    def _render_integrations(self) -> None:
        clear_layout(self.integrations_rows_layout)
        self._integration_labels = {}
        self._integration_buttons = {}
        if not self._integrations:
            self.integrations_rows_layout.addWidget(
                _label("No integration cards reported yet.", "srSub", wrap=True)
            )
            return

        # Group cards by kind; each group is one card with flat spRow items.
        groups: dict[str, list[dict[str, Any]]] = {}
        for card in self._integrations:
            groups.setdefault(str(card.get("kind") or "service"), []).append(card)
        group_titles = {
            "service": "Local services",
            "mcp_server": "MCP servers",
            "feature": "Features",
        }
        group_order = ["service", "mcp_server", "feature"]

        for kind in group_order:
            cards = groups.get(kind)
            if not cards:
                continue
            ready = sum(1 for c in cards if str(c.get("status")) == "ready")
            offline = sum(
                1 for c in cards if str(c.get("status")) in {"offline", "attention"}
            )
            group_card = QFrame()
            group_card.setObjectName("spCard")
            group_layout = QVBoxLayout(group_card)
            group_layout.setContentsMargins(12, 10, 12, 10)
            group_layout.setSpacing(6)
            header = _label(
                f"{group_titles.get(kind, kind.title())}  —  {ready} ready · {offline} offline",
                "srLabel",
            )
            group_layout.addWidget(header)

            for index, card in enumerate(cards):
                if index:
                    group_layout.addWidget(_hsep())
                card_id = str(card.get("id") or "")
                row = QFrame()
                row.setObjectName("spRow")
                box = QVBoxLayout(row)
                box.setContentsMargins(10, 8, 10, 8)
                box.setSpacing(3)
                top = QHBoxLayout()
                top.setSpacing(8)
                top.addWidget(_label(str(card.get("name") or card_id), "srLabel"), 1)
                status = str(card.get("status") or "unknown")
                badge_state = {
                    "ready": "ready",
                    "offline": "offline",
                    "attention": "attention",
                }.get(status, "neutral")
                badge_text = {
                    "ready": "Ready",
                    "offline": "Offline",
                    "attention": "Attention",
                }.get(status, status.capitalize())
                top.addWidget(
                    StatusBadge(badge_text, badge_state, row, theme=self.theme),
                    0,
                    Qt.AlignmentFlag.AlignVCenter,
                )
                box.addLayout(top)
                detail = str(card.get("detail") or "").strip()
                if detail:
                    box.addWidget(_label(detail, "srSub", wrap=True))
                # Setup hint only for offline / attention cards.
                if status in {"offline", "attention"}:
                    hint = str(card.get("hint") or "").strip()
                    if hint:
                        box.addWidget(_label("Setup: " + hint, "srSub", wrap=True))
                if card.get("testable"):
                    test_row = QHBoxLayout()
                    test_row.setSpacing(8)
                    button = self._skill_button("Test", "reloadBtn")
                    button.clicked.connect(
                        lambda _checked=False, cid=card_id, btn=button: self._test_integration(cid, btn)
                    )
                    test_row.addWidget(button)
                    result_label = _label("", "srSub", wrap=True)
                    test_row.addWidget(result_label, 1)
                    box.addLayout(test_row)
                    self._integration_buttons[card_id] = button
                    self._integration_labels[card_id] = result_label
                    self._apply_integration_result(card_id)
                group_layout.addWidget(row)
            self.integrations_rows_layout.addWidget(group_card)

    def _test_integration(self, integration_id: str, button: QPushButton) -> None:
        button.setEnabled(False)
        button.setText("Testing…")
        label = self._integration_labels.get(integration_id)
        if label is not None:
            label.setText("")

        def worker() -> None:
            try:
                result = self.backend.test_integration(integration_id)
            except Exception as exc:  # noqa: BLE001 - report on the card
                result = {"ok": False, "error": str(exc) or type(exc).__name__}
            try:
                self._signals.integration_tested.emit(
                    {"id": integration_id, "result": result}
                )
            except RuntimeError:
                pass

        threading.Thread(target=worker, name="hippo-integration-test", daemon=True).start()

    def _on_integration_tested(self, payload: object) -> None:
        data = payload if isinstance(payload, dict) else {}
        integration_id = str(data.get("id") or "")
        result = data.get("result") if isinstance(data.get("result"), dict) else {}
        self._integration_results[integration_id] = result
        button = self._integration_buttons.get(integration_id)
        if button is not None:
            try:
                button.setEnabled(True)
                button.setText("Test")
            except RuntimeError:
                pass
        self._apply_integration_result(integration_id)

    def _apply_integration_result(self, integration_id: str) -> None:
        label = self._integration_labels.get(integration_id)
        result = self._integration_results.get(integration_id)
        if label is None or result is None:
            return
        try:
            if result.get("ok"):
                label.setText("✓ " + str(result.get("detail") or "Ready"))
            else:
                text = str(result.get("error") or result.get("detail") or "Not ready")
                hint = str(result.get("hint") or "").strip()
                label.setText("✗ " + text + ((" · " + hint) if hint else ""))
        except RuntimeError:
            pass

    def _build_engine(self) -> QWidget:
        pane = QWidget()
        layout = QVBoxLayout(pane)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        self._pane_header(
            layout,
            "Engine",
            "Live status of the local voice engine.",
        )

        hero = QFrame()
        hero.setObjectName("engineHero")
        hero_layout = QHBoxLayout(hero)
        hero_layout.setContentsMargins(16, 14, 16, 14)
        hero_layout.setSpacing(12)
        status_col = QVBoxLayout()
        status_col.setSpacing(3)
        status_row = QHBoxLayout()
        status_row.setSpacing(8)
        self.engine_dot = QLabel()
        self.engine_dot.setObjectName("engineStatusDot")
        self.engine_dot.setFixedSize(10, 10)
        status_row.addWidget(self.engine_dot, 0, Qt.AlignmentFlag.AlignVCenter)
        self.engine_title = _label("Engine — Connecting…", "cardTitle")
        status_row.addWidget(self.engine_title)
        self.engine_badge = StatusBadge(
            "Connecting…", "busy", hero, theme=self.theme
        )
        status_row.addWidget(self.engine_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        status_row.addStretch(1)
        status_col.addLayout(status_row)
        self.engine_sub = _label("hippo pipeline · starting…", "srSub", wrap=True)
        status_col.addWidget(self.engine_sub)
        hero_layout.addLayout(status_col, 1)
        uptime_col = QVBoxLayout()
        uptime_col.setSpacing(1)
        uptime_key = _label("UPTIME", "engineUptimeKey")
        uptime_key.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.engine_uptime = _label("—", "engineUptimeValue")
        self.engine_uptime.setAlignment(Qt.AlignmentFlag.AlignRight)
        uptime_col.addWidget(uptime_key)
        uptime_col.addWidget(self.engine_uptime)
        hero_layout.addLayout(uptime_col)
        self.engine_restart_btn = QPushButton("Restart engine")
        self.engine_restart_btn.setObjectName("reloadBtn")
        self.engine_restart_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.engine_restart_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.engine_restart_btn.setIconSize(QSize(13, 13))
        self.engine_restart_btn.clicked.connect(self._on_restart_clicked)
        self._reload_icons.append((self.engine_restart_btn, "refresh"))
        hero_layout.addWidget(
            self.engine_restart_btn, 0, Qt.AlignmentFlag.AlignTop
        )
        layout.addWidget(hero)

        meta_grid = QGridLayout()
        meta_grid.setContentsMargins(0, 0, 0, 0)
        meta_grid.setHorizontalSpacing(8)
        meta_grid.setVerticalSpacing(8)
        tiles = (
            ("PORT", "engine_port", "Copy port"),
            ("PID", "engine_pid", "Copy PID"),
            ("CONFIG PATH", "engine_config", "Copy config path"),
            ("LOGS FOLDER", "engine_log", "Copy logs path"),
        )
        for index, (caption, attr, tooltip) in enumerate(tiles):
            tile = QFrame()
            tile.setObjectName("metaTile")
            tile_layout = QVBoxLayout(tile)
            tile_layout.setContentsMargins(10, 8, 10, 8)
            tile_layout.setSpacing(3)
            top_row = QHBoxLayout()
            top_row.setSpacing(4)
            top_row.addWidget(_label(caption, "engineMetaKey"))
            top_row.addStretch(1)
            copy_btn = IconButton(
                "copy",
                size=20,
                icon_size=11,
                tooltip=tooltip,
                parent=tile,
                theme=self.theme,
            )
            top_row.addWidget(copy_btn)
            tile_layout.addLayout(top_row)
            value_label = _label("—", "engineMetaValue", wrap=True)
            value_label.setTextInteractionFlags(
                Qt.TextInteractionFlag.TextSelectableByMouse
            )
            setattr(self, attr, value_label)
            copy_btn.clicked.connect(
                lambda _=False, lbl=value_label, cap=caption: self._copy_label_text(
                    lbl, cap
                )
            )
            tile_layout.addWidget(value_label)
            meta_grid.addWidget(tile, index // 2, index % 2)
            meta_grid.setColumnStretch(index % 2, 1)
        layout.addLayout(meta_grid)

        self.engine_logs_btn = QPushButton("Open Logs Folder")
        self.engine_logs_btn.setObjectName("reloadBtn")
        self.engine_logs_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.engine_logs_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.engine_logs_btn.setIconSize(QSize(12, 12))
        self.engine_logs_btn.clicked.connect(self._open_logs_folder)
        self._btn_icons.append((self.engine_logs_btn, "folder_open"))
        layout.addWidget(self.engine_logs_btn, 0, Qt.AlignmentFlag.AlignLeft)

        self.engine_error_callout = QFrame()
        self.engine_error_callout.setObjectName("errorCallout")
        callout_layout = QHBoxLayout(self.engine_error_callout)
        callout_layout.setContentsMargins(10, 8, 10, 8)
        callout_layout.setSpacing(8)
        callout_layout.addWidget(
            icon_label("alert", self.theme, size=14, color_key="red"),
            0,
            Qt.AlignmentFlag.AlignTop,
        )
        self.engine_error = _label("", "srSub", wrap=True)
        callout_layout.addWidget(self.engine_error, 1)
        self.engine_error_callout.hide()
        layout.addWidget(self.engine_error_callout)
        layout.addStretch(1)

        # Refresh engine details while the page is visible.
        self._engine_timer = QTimer(self)
        self._engine_timer.setInterval(1000)
        self._engine_timer.timeout.connect(self._refresh_engine_details)
        return pane

    def _build_about(self) -> QWidget:
        pane = QWidget()
        layout = QVBoxLayout(pane)
        layout.setContentsMargins(0, 10, 0, 20)
        layout.setSpacing(12)
        layout.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)

        hero = QFrame()
        hero.setObjectName("aboutHero")
        hero.setFixedWidth(560)
        hero_layout = QVBoxLayout(hero)
        hero_layout.setContentsMargins(28, 24, 28, 24)
        hero_layout.setSpacing(0)
        hero_layout.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        hero_layout.addWidget(MascotWidget(84), 0, Qt.AlignmentFlag.AlignHCenter)
        title = _label("Hippo", "aboutTitle")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title.setContentsMargins(0, 12, 0, 0)
        hero_layout.addWidget(title)
        ver = _label("v1.4.0 — Local AI Assistant", "aboutVer")
        ver.setAlignment(Qt.AlignmentFlag.AlignCenter)
        ver.setContentsMargins(0, 4, 0, 0)
        hero_layout.addWidget(ver)
        body = _label(
            "Hippo is an orange & white cat who lives entirely on your machine. "
            "Voice capture, transcription, inference and speech all run on-device — "
            "nothing you say or see ever leaves your computer.",
            "aboutBody",
            wrap=True,
        )
        body.setAlignment(Qt.AlignmentFlag.AlignCenter)
        body.setMaximumWidth(440)
        body.setContentsMargins(0, 12, 0, 0)
        hero_layout.addWidget(body, 0, Qt.AlignmentFlag.AlignHCenter)

        tags_wrap = QWidget()
        tags_layout = QVBoxLayout(tags_wrap)
        tags_layout.setContentsMargins(0, 16, 0, 0)
        tags_layout.setSpacing(8)
        row1 = QHBoxLayout()
        row1.setSpacing(8)
        row1.addStretch(1)
        row1.addWidget(self._about_tag("100% local", "shield", "green"))
        row1.addWidget(self._about_tag("Voice-first", "mic", "accent"))
        row1.addStretch(1)
        row2 = QHBoxLayout()
        row2.setSpacing(8)
        row2.addStretch(1)
        row2.addWidget(self._about_tag("Offline ready", "cpu", "text_dim"))
        row2.addWidget(self._about_tag("Orange & white", "heart", "accent"))
        row2.addStretch(1)
        tags_layout.addLayout(row1)
        tags_layout.addLayout(row2)
        hero_layout.addWidget(tags_wrap, 0, Qt.AlignmentFlag.AlignHCenter)
        layout.addWidget(hero, 0, Qt.AlignmentFlag.AlignHCenter)

        paths_card = QFrame()
        paths_card.setObjectName("aboutPaths")
        paths_card.setFixedWidth(560)
        paths_layout = QVBoxLayout(paths_card)
        paths_layout.setContentsMargins(18, 13, 18, 13)
        paths_layout.setSpacing(7)
        paths_layout.addWidget(_label("Data & configuration", "aboutShortcutsTitle"))
        for caption, value in (
            ("DATA", str(self.backend.root / "data")),
            ("CONFIG", str(self.backend.config_path)),
            ("LOGS", str(self.backend.root / "logs")),
        ):
            row = QHBoxLayout()
            row.setSpacing(8)
            key_label = _label(caption, "aboutPathKey")
            key_label.setFixedWidth(56)
            row.addWidget(key_label)
            value_label = _label(value, "aboutPathValue", wrap=True)
            value_label.setTextInteractionFlags(
                Qt.TextInteractionFlag.TextSelectableByMouse
            )
            row.addWidget(value_label, 1)
            copy_btn = IconButton(
                "copy",
                size=22,
                icon_size=11,
                tooltip=f"Copy {caption.lower()} path",
                parent=paths_card,
                theme=self.theme,
            )
            copy_btn.clicked.connect(
                lambda _=False, v=value, c=caption: self._copy_to_clipboard(
                    v, c.title()
                )
            )
            row.addWidget(copy_btn, 0, Qt.AlignmentFlag.AlignVCenter)
            paths_layout.addLayout(row)
        layout.addWidget(paths_card, 0, Qt.AlignmentFlag.AlignHCenter)

        # Keyboard shortcuts cheat-sheet (P4 task 2).
        sc_card = QFrame()
        sc_card.setObjectName("aboutShortcuts")
        sc_card.setFixedWidth(560)
        sc_layout = QVBoxLayout(sc_card)
        sc_layout.setContentsMargins(20, 13, 20, 15)
        sc_layout.setSpacing(8)
        sc_title = _label("Keyboard shortcuts", "aboutShortcutsTitle")
        sc_layout.addWidget(sc_title)
        for keys, action in (
            ("Ctrl+N", "New chat"),
            ("Ctrl+F", "Search chats"),
            ("Ctrl+,", "Open settings"),
            ("Esc", "Stop / dismiss"),
            ("Space", "Pause / resume mic"),
        ):
            row = QHBoxLayout()
            row.setSpacing(12)
            key_label = _label(keys, "aboutShortcutKey")
            key_label.setFixedWidth(64)
            key_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            row.addWidget(key_label)
            row.addWidget(_label(action, "aboutShortcutAction"))
            row.addStretch(1)
            sc_layout.addLayout(row)
        layout.addWidget(sc_card, 0, Qt.AlignmentFlag.AlignHCenter)
        layout.addStretch(1)
        return pane

    def _about_tag(
        self, text: str, icon_name: str = "shield", color_key: str = "accent"
    ) -> QFrame:
        frame = QFrame()
        frame.setObjectName("aboutTag")
        layout = QHBoxLayout(frame)
        layout.setContentsMargins(11, 5, 11, 5)
        layout.setSpacing(6)
        icon = icon_label(icon_name, self.theme, size=12, color_key=color_key)
        self._about_icons.append((icon, icon_name, color_key))
        layout.addWidget(icon)
        label = QLabel(text)
        label.setObjectName("aboutTagText")
        label.setStyleSheet("background: transparent; border: none;")
        layout.addWidget(label)
        return frame

    # -- theme / navigation ----------------------------------------------
    def apply_theme(self, theme: str) -> None:
        self.theme = "light" if str(theme).lower() == "light" else "dark"
        p = palette(self.theme)
        for button, icon_name in self._nav_icons:
            try:
                active = str(button.property("active") or "") == "true"
                color = p["accent_text"] if active else p["text_dim"]
                button.setIcon(icon(icon_name, color, 15))
            except RuntimeError:
                pass
        for button, icon_name in self._reload_icons:
            try:
                primary = button.objectName() in {"sendBtn", "modalPrimary", "addModel"}
                color = p["send_text"] if primary else p["text_dim"]
                size = 14 if button.objectName() in {"modalPrimary", "addModel"} else 13
                button.setIcon(icon(icon_name, color, size))
            except RuntimeError:
                pass
        for button, icon_name in self._btn_icons:
            try:
                name = button.objectName()
                if name in {"sendBtn", "modalPrimary"}:
                    color = p["send_text"]
                elif name == "dangerBtn":
                    color = p["red"]
                else:
                    color = p["text_dim"]
                button.setIcon(icon(icon_name, color, 12))
            except RuntimeError:
                pass
        for badge in self.findChildren(QLabel, "cardIcon"):
            try:
                name = str(badge.property("iconName") or "gear")
                set_label_icon(badge, name, self.theme, size=14, color_key="accent")
            except RuntimeError:
                pass
        for label, icon_name, color_key in self._about_icons:
            try:
                set_label_icon(
                    label, icon_name, self.theme, size=12, color_key=color_key
                )
            except RuntimeError:
                pass
        for widget in self.findChildren(ToggleSwitch):
            widget.set_theme(self.theme)
        for widget in self.findChildren(MiniWave):
            widget.set_theme(self.theme)
        for widget in self.findChildren(DropdownButton):
            widget.set_theme(self.theme)
        for widget in self.findChildren(IconButton):
            widget.set_theme(self.theme)
        for widget in self.findChildren(CollapsibleSection):
            widget.set_theme(self.theme)
        for widget in self.findChildren(StatusBadge):
            widget.set_theme(self.theme)
        highlighters = [
            self._pipe_highlighter,
            self._skill_highlighter,
            self._skill_preview_highlighter,
        ]
        for editor in self.findChildren(QPlainTextEdit):
            highlighter = getattr(editor, "_highlighter", None)
            if highlighter is not None:
                highlighters.append(highlighter)
        seen: set[int] = set()
        for highlighter in highlighters:
            if highlighter is None or id(highlighter) in seen:
                continue
            seen.add(id(highlighter))
            try:
                highlighter.set_theme(self.theme)
            except RuntimeError:
                pass
        self._update_theme_cards()
        # Recoloured model row tags / component dots get re-rendered next refresh.
        if self.models:
            self._render_models()
        if self.pipe_state:
            self._update_flow_header(self.pipe_state)

    def show_section(self, section: str) -> None:
        if section not in self.panes:
            section = "general"
        self._section = section
        p = palette(self.theme)
        for key, button in self._nav_buttons.items():
            active = key == section
            _set_prop(button, "active", "true" if active else "false")
            icon_name = next(name for k, _t, name in SECTIONS if k == key)
            button.setIcon(icon(icon_name, p["accent_text"] if active else p["text_dim"], 15))
        for key, pane in self.panes.items():
            pane.setVisible(key == section)
        self.content_layout.invalidate()
        self.scroll.verticalScrollBar().setValue(0)
        if section == "tools":
            self._ensure_tools_started()
        if section == "skills":
            # Re-read data/skills every time the page is opened: skills are
            # often saved from chat (approval-gated) while the GUI is running.
            self.refresh_skills()
        if section == "memory":
            self.refresh_memory()
        if section == "system":
            self.refresh_system()
        if section == "integrations":
            self.refresh_integrations()
        if section == "models":
            self.refresh_models()
        if section == "engine":
            self._refresh_engine_details()
            self._engine_timer.start()

    def current_section(self) -> str:
        return self._section

    # -- preferences ------------------------------------------------------
    def _load_preferences(self) -> None:
        saved_theme = str(self.backend.get_gui_setting("theme", self.theme) or self.theme).lower()
        if saved_theme in {"dark", "light"}:
            self.apply_theme(saved_theme)
        voice = bool(self.backend.get_gui_setting("voice_on", True))
        filler_getter = getattr(self.backend, "filler_enabled", None)
        filler = bool(filler_getter()) if callable(filler_getter) else True
        auto = bool(self.backend.get_gui_setting("auto_submit", True))
        stream = bool(self.backend.get_gui_setting("stream_replies", True))
        gpu = bool(self.backend.get_gui_setting("gpu", True))
        for toggle, value in (
            (self.voice_toggle, voice),
            (self.filler_toggle, filler),
            (self.auto_toggle, auto),
            (self.stream_toggle, stream),
            (self.gpu_toggle, gpu),
        ):
            toggle.blockSignals(True)
            toggle.setChecked(value)
            toggle.blockSignals(False)

    def set_auto_submit_silent(self, value: bool) -> None:
        self.auto_toggle.blockSignals(True)
        self.auto_toggle.setChecked(bool(value))
        self.auto_toggle.blockSignals(False)

    def _on_voice_toggle(self, checked: bool) -> None:
        self.backend.set_gui_setting("voice_on", bool(checked))
        self.voice_toggled.emit(bool(checked))

    def _on_filler_toggle(self, checked: bool) -> None:
        setter = getattr(self.backend, "set_filler_enabled", None)
        if callable(setter):
            setter(bool(checked))
        self.filler_toggled.emit(bool(checked))

    def _on_auto_toggle(self, checked: bool) -> None:
        self.backend.set_gui_setting("auto_submit", bool(checked))
        self.auto_submit_changed.emit(bool(checked))

    def _on_stream_toggle(self, checked: bool) -> None:
        self.backend.set_gui_setting("stream_replies", bool(checked))
        self.stream_replies_changed.emit(bool(checked))

    def _on_gpu_toggle(self, checked: bool) -> None:
        self.backend.set_gui_setting("gpu", bool(checked))
        self.gpu_changed.emit(bool(checked))

    # -- models -----------------------------------------------------------
    def refresh_models(self) -> None:
        try:
            data = self.backend.list_models()
        except Exception as exc:  # noqa: BLE001
            logger.exception("Could not load models")
            self.models = []
            self.base_model_id = None
            self._render_models()
            return
        self.models = list(data.get("connections") or [])
        self.base_model_id = data.get("base_model_id")
        self._render_models()
        self._refresh_stage_options()

    def _base_model(self) -> dict[str, Any] | None:
        for item in self.models:
            if str(item.get("id")) == str(self.base_model_id):
                return item
        return self.models[0] if self.models else None

    def _render_models(self) -> None:
        base = self._base_model()
        if base:
            base_type = str(base.get("type") or "text-to-text")
            self.model_dd_btn.setText(
                f"{base.get('label') or base.get('model_name')}   ·   "
                f"{TYPE_LABELS.get(base_type, base_type)}"
            )
        else:
            self.model_dd_btn.setText("No models — add one")
        clear_layout(self.models_list_layout)
        self.model_count.setText(f"{len(self.models)} installed")
        if not self.models:
            self.models_list_layout.addWidget(_label("No models installed.", "srSub"))
            return
        base_id = str(base.get("id")) if base else ""
        for model in self.models:
            model_id = str(model.get("id"))
            is_base = model_id == base_id
            row = ClickableFrame()
            row.setObjectName("modelRow")
            _set_prop(row, "active", "true" if is_base else "false")
            row.setToolTip(
                f"Model ID: {model.get('model_name')}\nEndpoint: {model.get('base_url')}"
            )
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(16, 12, 14, 12)
            row_layout.setSpacing(10)
            name_col = QVBoxLayout()
            name_col.setSpacing(3)
            title_row = QHBoxLayout()
            title_row.setContentsMargins(0, 0, 0, 0)
            title_row.setSpacing(6)
            name_label = _label(
                str(model.get("label") or model.get("model_name") or "Model"), "modelName"
            )
            name_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            title_row.addWidget(name_label)
            dot = _label("·", "modelDot")
            dot.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            title_row.addWidget(dot)
            raw_type = str(model.get("type") or "text-to-text")
            type_label = _label(TYPE_SHORT.get(raw_type, raw_type.upper()), "modelType")
            type_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            title_row.addWidget(type_label)
            if is_base:
                mark = _label("Active", "modelActiveMark")
                mark.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
                title_row.addWidget(mark)
            title_row.addStretch(1)
            name_col.addLayout(title_row)
            model_line = _label(
                f"{str(model.get('model_name') or '')} — {str(model.get('base_url') or '')}",
                "modelEndpoint",
            )
            model_line.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            name_col.addWidget(model_line)
            tags = [str(tag) for tag in (model.get("tags") or [])]
            if tags:
                tags_line = _label(" · ".join(tags), "modelTags")
                tags_line.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
                name_col.addWidget(tags_line)
            row_layout.addLayout(name_col, 1)
            buttons = QHBoxLayout()
            buttons.setContentsMargins(0, 0, 0, 0)
            buttons.setSpacing(6)
            if not is_base:
                use_btn = QPushButton("Use")
                use_btn.setObjectName("editBtn")
                use_btn.setCursor(Qt.CursorShape.PointingHandCursor)
                use_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
                use_btn.setToolTip("Make this the active model")
                use_btn.clicked.connect(
                    lambda _checked=False, mid=model_id: self._select_model(mid)
                )
                buttons.addWidget(use_btn)
            test_btn = QPushButton("Test")
            test_btn.setObjectName("testBtn")
            test_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            test_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            test_btn.setToolTip("Test this connection")
            test_btn.clicked.connect(
                lambda _checked=False, mid=model_id: self._test_model_connection(mid)
            )
            buttons.addWidget(test_btn)
            trash_btn = QPushButton()
            trash_btn.setObjectName("trashBtn")
            trash_btn.setFixedSize(28, 28)
            trash_btn.setIcon(icon("trash", palette(self.theme)["text_faint"], 14))
            trash_btn.setIconSize(QSize(14, 14))
            trash_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            trash_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            trash_btn.setToolTip("Remove model")
            trash_btn.clicked.connect(
                lambda _checked=False, mid=model_id: self._delete_model_row(mid)
            )
            buttons.addWidget(trash_btn)
            row_layout.addLayout(buttons)
            row.clicked.connect(lambda mid=model_id: self._open_model_modal(mid))
            self.models_list_layout.addWidget(row)

    def _show_model_menu(self) -> None:
        menu = QMenu(self)
        base = self._base_model()
        base_id = str(base.get("id")) if base else ""
        for model in self.models:
            mark = "✓ " if str(model.get("id")) == base_id else "   "
            label = str(model.get("label") or model.get("model_name"))
            action = menu.addAction(
                f"{mark}{label}  ·  {model.get('type') or 'text-to-text'}"
            )
            action.triggered.connect(
                lambda _checked=False, mid=str(model.get("id")): self._select_model(mid)
            )
        if self.models:
            menu.addSeparator()
        add_action = menu.addAction("+ Add Model…")
        add_action.triggered.connect(lambda: self._open_model_modal(None))
        menu.exec(self.model_dd_btn.mapToGlobal(QPoint(0, self.model_dd_btn.height())))

    def _select_model(self, connection_id: str) -> None:
        try:
            self.backend.select_base_model(connection_id)
        except BackendError as exc:
            self._toast(str(exc), "err")
            return
        self.base_model_id = connection_id
        self._render_models()
        self._toast("Active model updated ✓", "ok")

    def _find_model(self, model_id: str) -> dict[str, Any] | None:
        return next((item for item in self.models if str(item.get("id")) == model_id), None)

    def _open_model_modal(self, model_id: str | None) -> None:
        model = self._find_model(model_id) if model_id else None
        dialog = ModelModal(
            self,
            self.backend,
            model,
            self.models,
            self.theme,
            self._toast,
        )
        dialog.exec()
        if dialog.changed:
            self.refresh_models()
            self.refresh_pipeline()
        dialog.deleteLater()

    # -- pipeline ---------------------------------------------------------
    def refresh_pipeline(self) -> None:
        try:
            state = self.backend.pipeline_state()
        except BackendError as exc:
            self._toast(str(exc), "err")
            state = {}
        self.pipe_state = state
        self._pipe_dirty = False
        self._pipe_changed = False
        self._render_pipeline(force_raw=True)

    @staticmethod
    def _copy_state(state: dict[str, Any]) -> dict[str, Any]:
        return copy.deepcopy(state)

    def _render_pipeline(self, *, force_raw: bool = False) -> None:
        state = self.pipe_state
        if not state:
            return
        for stage, button in self._stage_buttons.items():
            key = {"stt": "stt_model", "llm": "llm_model", "tts": "tts_model"}[stage]
            button.setText(str(state.get(key) or ""))
        self.stream_pipe_toggle.blockSignals(True)
        self.stream_pipe_toggle.setChecked(bool(state.get("stream", True)))
        self.stream_pipe_toggle.blockSignals(False)
        self._populate_grid(self.ep_grid, "endpoints", EP_FIELDS)
        self._populate_grid(self.vad_grid, "vad", VAD_FIELDS)
        self._populate_grid(self.cue_grid, "cue", CUE_FIELDS)
        if force_raw or not self._pipe_dirty:
            raw = str(state.get("raw") or self.backend.pipeline_text(state))
            self._setting_raw = True
            self.pipe_code.setPlainText(raw)
            self._setting_raw = False
            self._pipe_dirty = False
        self._update_badge()
        self._update_flow_header(state)
        self.pipeline_preview_changed.emit(state)

    def _refresh_stage_options(self) -> None:
        # Menus are rebuilt on demand; just keep labels synced.
        if self.pipe_state:
            self._render_pipeline(force_raw=False)

    def _show_stage_menu(self, stage: str) -> None:
        if self._restarting:
            return
        button = self._stage_buttons[stage]
        wanted_type = STAGE_TYPES[stage][0]
        key = {"stt": "stt_model", "llm": "llm_model", "tts": "tts_model"}[stage]
        current = str(self.pipe_state.get(key) or "")
        menu = QMenu(self)
        candidates: list[str] = []
        for model in self.models:
            if str(model.get("type") or "text-to-text") != wanted_type:
                continue
            name = str(model.get("model_name") or model.get("label") or "")
            if name and name not in candidates:
                candidates.append(name)
        if current and current not in candidates:
            candidates.insert(0, current)
        if not candidates:
            action = menu.addAction(f"No {wanted_type} models installed")
            action.setEnabled(False)
        for name in candidates:
            mark = "✓ " if name == current else "   "
            action = menu.addAction(mark + name)
            action.triggered.connect(
                lambda _checked=False, n=name, k=key: self._set_stage_model(k, n)
            )
        menu.exec(button.mapToGlobal(QPoint(0, button.height())))

    def _set_stage_model(self, key: str, name: str) -> None:
        if not self._sync_raw_if_dirty():
            return
        self.pipe_state[key] = name
        self._pipe_changed = True
        self._pipe_dirty = False
        self._render_pipeline(force_raw=True)

    def _populate_grid(self, grid: QGridLayout, section: str, fields: list[dict[str, Any]]) -> None:
        clear_layout(grid)
        for key in list(self._cfg_controls):
            if key[0] == section:
                self._cfg_controls.pop(key, None)
        row = 0
        col = 0
        for field in fields:
            widget = self._build_cfg_field(section, field)
            wide = bool(field.get("wide"))
            if wide:
                if col != 0:
                    row += 1
                    col = 0
                grid.addWidget(widget, row, 0, 1, 2)
                row += 1
                col = 0
            else:
                grid.addWidget(widget, row, col)
                col += 1
                if col >= 2:
                    col = 0
                    row += 1

    def _cfg_value(self, section: str, key: str) -> Any:
        state = self.pipe_state
        if section == "endpoints":
            return (state.get("endpoints") or {}).get(key, "")
        return (state.get(section) or {}).get(key)

    @staticmethod
    def _cfg_caption(section: str, key: str) -> str:
        return FIELD_LABELS.get(section, {}).get(key, key)

    def _build_cfg_field(self, section: str, field: dict[str, Any]) -> QWidget:
        key = field["k"]
        kind = field["t"]
        caption = self._cfg_caption(section, key)
        value = self._cfg_value(section, key)
        wrap = QWidget()
        layout = QVBoxLayout(wrap)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        sub = field.get("sub")
        if kind == "bool":
            row = QHBoxLayout()
            row.setSpacing(9)
            toggle = ToggleSwitch(theme=self.theme, small=True, checked=bool(value))
            toggle.toggled.connect(
                lambda checked, s=section, k=key: self._on_cfg_changed(s, k, bool(checked))
            )
            row.addWidget(toggle)
            caption_label = _label(caption, "cfgLabel")
            caption_label.setToolTip(key)
            row.addWidget(caption_label)
            row.addStretch(1)
            layout.addLayout(row)
            self._cfg_controls[(section, key)] = ("bool", toggle)
        elif kind == "select":
            caption_label = _label(caption, "cfgLabel")
            caption_label.setToolTip(key)
            layout.addWidget(caption_label)
            combo = QComboBox()
            combo.setObjectName("monoCombo")
            for option in field.get("opts") or []:
                combo.addItem(str(option))
            index = combo.findText(str(value))
            if index >= 0:
                combo.setCurrentIndex(index)
            combo.currentTextChanged.connect(
                lambda text, s=section, k=key: self._on_cfg_changed(s, k, text)
            )
            layout.addWidget(combo)
            self._cfg_controls[(section, key)] = ("select", combo)
        else:
            caption_label = _label(caption, "cfgLabel")
            caption_label.setToolTip(key)
            layout.addWidget(caption_label)
            edit = QLineEdit()
            edit.setObjectName("cfgInput")
            edit.setText("" if value is None else str(value))
            edit.editingFinished.connect(
                lambda s=section, k=key, f=field, e=edit: self._on_cfg_text_done(s, k, f, e)
            )
            layout.addWidget(edit)
            self._cfg_controls[(section, key)] = ("text", edit)
        if sub:
            sub_label = _label(str(sub), "cfgSub", wrap=True)
            layout.addWidget(sub_label)
        return wrap

    def _on_cfg_text_done(self, section: str, key: str, field: dict[str, Any], edit: QLineEdit) -> None:
        raw = edit.text().strip()
        kind = field["t"]
        value: Any = raw
        if kind == "int":
            try:
                value = int(raw)
            except ValueError:
                self._toast(f"{key} must be a whole number", "err")
                self._render_pipeline(force_raw=False)
                return
        elif kind == "num":
            try:
                value = float(raw)
            except ValueError:
                self._toast(f"{key} must be a number", "err")
                self._render_pipeline(force_raw=False)
                return
        self._on_cfg_changed(section, key, value)

    def _on_cfg_changed(self, section: str, key: str, value: Any) -> None:
        if self._restarting or not self.pipe_state:
            return
        if not self._sync_raw_if_dirty():
            self._render_pipeline(force_raw=True)
            return
        if section == "endpoints":
            self.pipe_state.setdefault("endpoints", {})[key] = value
        elif section == "vad":
            self.pipe_state.setdefault("vad", {})[key] = value
        elif section == "cue":
            self.pipe_state.setdefault("cue", {})[key] = value
        errors = self._validate_state(self.pipe_state)
        if errors:
            self._toast(errors[0], "err")
            self._render_pipeline(force_raw=True)
            return
        self._pipe_changed = True
        self._pipe_dirty = False
        self._render_pipeline(force_raw=True)

    def _on_stream_pipe_toggled(self, checked: bool) -> None:
        if self._restarting or not self.pipe_state:
            return
        if not self._sync_raw_if_dirty():
            self._render_pipeline(force_raw=True)
            return
        self.pipe_state["stream"] = bool(checked)
        self._pipe_changed = True
        self._pipe_dirty = False
        self._render_pipeline(force_raw=True)

    def _on_raw_changed(self) -> None:
        if self._setting_raw or self._restarting:
            return
        text = self.pipe_code.toPlainText()
        self._pipe_dirty = True
        self._pipe_changed = True
        try:
            parsed = self.backend.state_from_pipeline_text(text)
        except BackendError as exc:
            self._set_badge("✗ " + str(exc), "bad")
            self.apply_btn.setEnabled(False)
            return
        self.pipe_state = parsed
        self._update_badge()
        # Keep stage labels and sidebar preview loosely in sync while typing.
        for stage, button in self._stage_buttons.items():
            key = {"stt": "stt_model", "llm": "llm_model", "tts": "tts_model"}[stage]
            button.setText(str(parsed.get(key) or ""))
        self._update_flow_header(parsed)
        self.pipeline_preview_changed.emit(parsed)

    def _update_flow_header(self, state: dict[str, Any]) -> None:
        nodes = getattr(self, "_flow_nodes", None)
        if not nodes or not isinstance(state, dict):
            return
        cue = state.get("cue") if isinstance(state.get("cue"), dict) else {}
        values = {
            "vad": "silero",
            "stt": str(state.get("stt_model") or ""),
            "llm": str(state.get("llm_model") or ""),
            "tts": str(state.get("tts_model") or ""),
            "cue": "off" if cue.get("enabled") is False else str(cue.get("device") or "on"),
        }
        for key, (node, value_label) in nodes.items():
            raw = values.get(key) or "—"
            display = MODEL_DISPLAY.get(raw, raw) if key in {"stt", "llm", "tts"} else raw
            clean = " ".join(display.split())
            if len(clean) > 18:
                clean = clean[:17].rstrip() + "…"
            value_label.setText(clean)
            value_label.setToolTip(raw)
            active = raw not in {"", "—", "off"}
            _set_prop(node, "active", "true" if active else "false")

    def _sync_raw_if_dirty(self) -> bool:
        if not self._pipe_dirty:
            return True
        try:
            self.pipe_state = self.backend.state_from_pipeline_text(
                self.pipe_code.toPlainText()
            )
        except BackendError as exc:
            self._toast(str(exc), "err")
            return False
        self._pipe_dirty = False
        return True

    def _validate_state(self, state: dict[str, Any]) -> list[str]:
        try:
            return self.backend.validate_pipeline_state(state)
        except Exception as exc:  # noqa: BLE001
            return [str(exc) or type(exc).__name__]

    def _set_badge(self, text: str, kind: str) -> None:
        self.valid_badge.setText(text)
        _set_prop(self.valid_badge, "warn", "true" if kind == "warn" else "false")
        _set_prop(self.valid_badge, "bad", "true" if kind == "bad" else "false")

    def _update_badge(self) -> None:
        if self._restarting:
            self._set_badge("⟳ Restarting…", "warn")
            self.apply_btn.setEnabled(False)
            return
        if self._pipe_changed:
            errors = self._validate_state(self.pipe_state)
            if errors:
                self._set_badge("✗ " + errors[0], "bad")
                self.apply_btn.setEnabled(False)
            else:
                self._set_badge("● Unapplied changes", "warn")
                self.apply_btn.setEnabled(True)
            return
        errors = self._validate_state(self.pipe_state)
        if errors:
            self._set_badge("✗ " + errors[0], "bad")
            self.apply_btn.setEnabled(False)
        else:
            self._set_badge("✓ Valid", "")
            self.apply_btn.setEnabled(True)

    def _apply_pipeline(self) -> None:
        if self._restarting:
            return
        raw = self.pipe_code.toPlainText()
        try:
            self.backend.state_from_pipeline_text(raw)
            saved = self.backend.apply_pipeline_text(raw)
        except BackendError as exc:
            self._set_badge("✗ " + str(exc), "bad")
            self._toast("Pipeline config is invalid — " + str(exc), "err")
            return
        self.pipe_state = saved
        self._pipe_dirty = False
        self._pipe_changed = False
        self._render_pipeline(force_raw=True)
        self.pipeline_applied.emit(saved)

    def _on_restart_clicked(self) -> None:
        if self._restarting:
            return
        if not self._sync_raw_if_dirty():
            self._toast("Pipeline config is invalid — fix it in the Pipeline tab.", "err")
            self.show_section("pipeline")
            return
        errors = self._validate_state(self.pipe_state)
        if errors:
            self._toast("Pipeline config is invalid — " + errors[0], "err")
            self.show_section("pipeline")
            return
        self.engine_restart_requested.emit()

    def set_restarting(self, restarting: bool) -> None:
        self._restarting = bool(restarting)
        self.engine_restart_btn.setEnabled(not restarting)
        self.apply_btn.setEnabled(not restarting)
        if restarting:
            self._set_badge("⟳ Restarting…", "warn")
        else:
            self._update_badge()

    def current_pipeline_state(self) -> dict[str, Any]:
        return self._copy_state(self.pipe_state)

    # -- tools ------------------------------------------------------------
    def _refresh_tools_start(self) -> None:
        try:
            self.backend.start_tools_async()
        except Exception as exc:  # noqa: BLE001
            self._show_tools_error(str(exc))
            return
        self._tools_poll.start()
        self._poll_tools()

    def _retry_tools(self) -> None:
        self.tools_status.setText("Starting MCP servers…")
        self.tools_status.setVisible(True)
        self.tools_retry_btn.setVisible(False)
        self.backend.start_tools_async()
        self._tools_poll.start()
        self._poll_tools()

    def _poll_tools(self) -> None:
        if self._closing:
            return
        try:
            snapshot = self.backend.tools_snapshot(None)
        except Exception as exc:  # noqa: BLE001
            self._show_tools_error(str(exc))
            return
        if snapshot.get("ready"):
            self._tools_poll.stop()
            self._on_tools_ready(snapshot)
            return
        error = str(snapshot.get("error") or "")
        if error:
            self._show_tools_error(error)
            return
        self.tool_count.setText("Loading…")
        self.tools_status.setText(
            "Starting configured MCP servers… this can take a few seconds the first time."
        )
        self.tools_status.setVisible(True)

    def _show_tools_error(self, error: str) -> None:
        self._tools_loading = False
        self._tools_poll.stop()
        self.tool_count.setText("Unavailable")
        self.tools_reload_btn.setEnabled(True)
        self.tools_reload_btn.setText("Refresh catalogue")
        self.tools_status.setText(f"Could not start tools: {error}")
        self.tools_status.setVisible(True)
        self.tools_retry_btn.setVisible(True)

    def _on_tools_ready(self, snapshot: object) -> None:
        data = _safe_dict(snapshot)
        self._tools_data = data
        self._tools_loading = False
        self.tools_reload_btn.setEnabled(True)
        self.tools_reload_btn.setText("Refresh catalogue")
        self.tools_status.setVisible(False)
        self.tools_retry_btn.setVisible(False)
        master = bool(data.get("master_enabled", True))
        self.tools_master_toggle.blockSignals(True)
        self.tools_master_toggle.setChecked(master)
        self.tools_master_toggle.blockSignals(False)
        self._render_servers(data.get("servers") or [])
        self._render_tools()

    def _on_tools_error(self, error: str) -> None:
        self._show_tools_error(str(error))

    def _render_servers(self, servers: list[dict[str, Any]]) -> None:
        clear_layout(self.servers_layout)
        if not servers:
            empty = _label(
                "No MCP servers configured in configs/hippo.yaml.",
                "srSub",
                wrap=True,
            )
            empty.setContentsMargins(0, 4, 0, 8)
            self.servers_layout.addWidget(empty)
            return
        for index, server in enumerate(servers):
            name = str(server.get("name") or "")
            if not name:
                continue
            row = QWidget()
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(0, 7, 0, 7)
            row_layout.setSpacing(10)
            col = QVBoxLayout()
            col.setSpacing(1)
            top_row = QHBoxLayout()
            top_row.setSpacing(8)
            top_row.addWidget(_label(name, "srLabel"), 1)
            status = str(server.get("status") or ("running" if server.get("running") else "stopped"))
            lowered = status.lower()
            if lowered in {"running", "ready", "connected", "online", "ok"}:
                status_state = "ready"
            elif lowered in {"stopped", "error", "failed", "offline"}:
                status_state = "offline"
            else:
                status_state = "neutral"
            top_row.addWidget(
                StatusBadge(status.capitalize(), status_state, row, theme=self.theme),
                0,
                Qt.AlignmentFlag.AlignVCenter,
            )
            col.addLayout(top_row)
            count = int(server.get("tool_count") or 0)
            detail = str(server.get("detail") or "").strip()
            meta = f"{count} tool{'s' if count != 1 else ''}"
            if detail:
                meta += f" · {detail}"
            col.addWidget(_label(meta, "srSub", wrap=True))
            row_layout.addLayout(col, 1)
            toggle = ToggleSwitch(
                theme=self.theme,
                small=True,
                checked=bool(server.get("enabled", True)),
            )
            toggle.toggled.connect(
                lambda checked, n=name: self._on_server_toggled(n, bool(checked))
            )
            row_layout.addWidget(toggle)
            self.servers_layout.addWidget(row)
            if index < len(servers) - 1:
                self.servers_layout.addWidget(_hsep())

    def _on_server_toggled(self, server_name: str, enabled: bool) -> None:
        try:
            self.backend.set_server_enabled(server_name, bool(enabled))
        except Exception as exc:  # noqa: BLE001
            self._toast(str(exc), "err")
            self._render_servers(self._tools_data.get("servers") or [])
            return
        self._toast(
            f"MCP server {server_name} {'enabled' if enabled else 'disabled'} — reloading…",
            "ok",
        )
        self._reload_tools_async()

    def _reload_tools_async(self) -> None:
        if self._closing or self._tools_loading:
            return
        self._tools_loading = True
        self.tools_reload_btn.setEnabled(False)
        self.tools_reload_btn.setText("Reloading…")
        self.tools_status.setText("Reloading MCP servers…")
        self.tools_status.setVisible(True)

        def worker() -> None:
            try:
                snapshot = self.backend.restart_tools()
            except Exception as exc:  # noqa: BLE001
                try:
                    self._signals.tools_error.emit(str(exc) or type(exc).__name__)
                except RuntimeError:
                    pass
                return
            try:
                self._signals.tools_ready.emit(snapshot)
            except RuntimeError:
                pass

        threading.Thread(target=worker, name="hippo-tools-reload", daemon=True).start()

    def _tool_icon(self, tool: dict[str, Any]) -> str:
        name = str(tool.get("name") or "").lower()
        category = str(tool.get("category") or "").lower()
        if "web" in name or "search" in name or "browser" in name:
            return "globe"
        if "file" in name or "fs" in name or "read" in name or "write" in name:
            return "folder_open"
        if "macro" in name or "run" in name or "shell" in name or "code" in name:
            return "terminal"
        if "mail" in name or "job" in name:
            return "mail"
        if "knowledge" in name or "memory" in name:
            return "database"
        if "mcp" in name or category == "mcp":
            return "wrench"
        return "gear"

    def _render_tools(self) -> None:
        clear_layout(self.tools_list_layout)
        self._tool_rows.clear()
        tools = list(self._tools_data.get("tools") or [])
        enabled_count = sum(1 for tool in tools if tool.get("enabled"))
        self.tool_count.setText(f"{enabled_count} / {len(tools)} enabled")
        master_on = bool(self._tools_data.get("master_enabled", True))
        if not tools:
            self.tools_status.setText(
                "No tools are connected. Check configs/hippo.yaml mcp_servers or enable MCP servers."
            )
            self.tools_status.setVisible(True)
            return
        for index, tool in enumerate(tools):
            name = str(tool.get("name") or "")
            enabled = bool(tool.get("enabled"))
            row = QWidget()
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(4, 10, 4, 10)
            row_layout.setSpacing(12)
            icon_name = self._tool_icon(tool)
            icon_wrap = QFrame()
            icon_wrap.setObjectName("toolIcon")
            icon_wrap.setFixedSize(34, 34)
            _set_prop(icon_wrap, "off", "false" if enabled else "true")
            _set_prop(icon_wrap, "dim", "true" if not master_on else "false")
            wrap_layout = QVBoxLayout(icon_wrap)
            wrap_layout.setContentsMargins(0, 0, 0, 0)
            wrap_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
            glyph = icon_label(
                icon_name,
                self.theme,
                size=16,
                color_key="accent" if (enabled and master_on) else "text_faint",
            )
            glyph.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            wrap_layout.addWidget(glyph, 0, Qt.AlignmentFlag.AlignCenter)
            row_layout.addWidget(icon_wrap)
            text_col = QVBoxLayout()
            text_col.setSpacing(2)
            name_label = _label(name, "toolName")
            desc_label = _label(str(tool.get("description") or ""), "toolDesc", wrap=True)
            server = str(tool.get("server") or "")
            if server:
                desc_label.setToolTip(f"Server: {server}")
            text_col.addWidget(name_label)
            text_col.addWidget(desc_label)
            row_layout.addLayout(text_col, 1)
            state_text = "Enabled" if enabled else "Off"
            if not master_on:
                state_text = "Blocked by master switch"
            state_label = _label(state_text, "toolState")
            _set_prop(state_label, "off", "false" if enabled else "true")
            if not master_on:
                _set_prop(state_label, "dim", "true")
            _set_prop(name_label, "dim", "true" if not master_on else "false")
            _set_prop(desc_label, "dim", "true" if not master_on else "false")
            row_layout.addWidget(state_label)
            toggle = ToggleSwitch(theme=self.theme, small=True, checked=enabled)
            toggle.setEnabled(master_on)
            toggle.toggled.connect(
                lambda checked, n=name: self._on_tool_toggled(n, bool(checked))
            )
            row_layout.addWidget(toggle)
            self._tool_rows[name] = (state_label, toggle, icon_wrap, glyph, icon_name)
            self.tools_list_layout.addWidget(row)
            if index < len(tools) - 1:
                self.tools_list_layout.addWidget(_hsep())

    def _on_tools_master_toggled(self, checked: bool) -> None:
        try:
            self.backend.set_tools_master(bool(checked))
        except Exception as exc:  # noqa: BLE001
            self._toast(str(exc), "err")
            self.tools_master_toggle.blockSignals(True)
            self.tools_master_toggle.setChecked(not bool(checked))
            self.tools_master_toggle.blockSignals(False)
            return
        # Re-render so per-tool rows dim/annotate under the master switch.
        data = self._tools_data
        data["master_enabled"] = bool(checked)
        self._render_tools()

    def _on_tool_toggled(self, tool_name: str, enabled: bool) -> None:
        try:
            self.backend.set_tool_enabled(tool_name, bool(enabled))
        except BackendError as exc:
            self._toast(str(exc), "err")
            row = self._tool_rows.get(tool_name)
            if row:
                toggle = row[1]
                toggle.blockSignals(True)
                toggle.setChecked(not bool(enabled))
                toggle.blockSignals(False)
            return
        data = self._tools_data
        for tool in data.get("tools") or []:
            if str(tool.get("name")) == tool_name:
                tool["enabled"] = bool(enabled)
        row = self._tool_rows.get(tool_name)
        if row:
            state_label, _toggle, icon_wrap, glyph, icon_name = row
            state_label.setText("Enabled" if enabled else "Off")
            _set_prop(state_label, "off", "false" if enabled else "true")
            _set_prop(icon_wrap, "off", "false" if enabled else "true")
            master_on = bool(data.get("master_enabled", True))
            try:
                set_label_icon(
                    glyph,
                    icon_name,
                    self.theme,
                    size=16,
                    color_key="accent" if (enabled and master_on) else "text_faint",
                )
            except RuntimeError:
                pass
        tools = list(data.get("tools") or [])
        enabled_count = sum(1 for tool in tools if tool.get("enabled"))
        self.tool_count.setText(f"{enabled_count} / {len(tools)} enabled")
        self._toast(
            f"{tool_name} {'enabled' if enabled else 'disabled'} ✓", "ok"
        )

    # -- engine / health --------------------------------------------------
    def set_engine_state(self, text: str, kind: str = "ok") -> None:
        self._engine_state_text = text
        self._engine_state_kind = kind
        try:
            self.engine_title.setText(f"Engine — {text}")
            _set_prop(self.engine_dot, "busy", "true" if kind == "busy" else "false")
            _set_prop(self.engine_dot, "bad", "true" if kind == "bad" else "false")
            badge_state = {
                "ok": "ready",
                "bad": "offline",
                "busy": "busy",
            }.get(kind, "neutral")
            self.engine_badge.set_state(badge_state)
            self.engine_badge.set_text(str(text or ""))
            self._update_engine_sub()
        except RuntimeError:
            pass

    def _update_engine_sub(self) -> None:
        engine = getattr(self, "_engine_ref", None)
        error = None
        if engine is not None:
            getter = getattr(engine, "last_error", None)
            if callable(getter):
                try:
                    error = getter()
                except Exception:  # noqa: BLE001
                    error = None
        try:
            if error:
                self.engine_error.setText(str(error))
                self.engine_error_callout.show()
            else:
                self.engine_error.setText("")
                self.engine_error_callout.hide()
        except RuntimeError:
            pass
        if self._engine_state_kind == "busy":
            self.engine_sub.setText("Applying pipeline changes — components are reloading")
            try:
                self.engine_uptime.setText("—")
            except RuntimeError:
                pass
            return
        started = None
        if engine is not None:
            getter = getattr(engine, "server_started_at", None)
            if callable(getter):
                try:
                    started = getter()
                except Exception:  # noqa: BLE001
                    started = None
        if started is not None:
            seconds = max(0, int(time.monotonic() - started))
            hours, minutes = divmod(seconds // 60, 60)
            if hours:
                uptime = f"up {hours}h {minutes:02d}m"
            else:
                uptime = f"up {minutes}m"
        else:
            seconds = max(0, int(time.monotonic() - self._started_at))
            hours, minutes = divmod(seconds // 60, 60)
            if hours:
                uptime = f"up {hours}h {minutes:02d}m"
            else:
                uptime = f"up {minutes}m"
        try:
            self.engine_uptime.setText(uptime.replace("up ", ""))
        except RuntimeError:
            pass
        if error:
            self.engine_sub.setText(f"hippo pipeline · {uptime} · last error: {error}")
        else:
            self.engine_sub.setText(f"hippo pipeline · {uptime}")

    def _refresh_engine_details(self) -> None:
        if self._section != "engine":
            return
        engine = getattr(self, "_engine_ref", None)
        if engine is None:
            return
        try:
            port = engine.server_port()
            pid = engine.server_pid()
            cfg = str(engine.config_path())
            log = str(engine.log_path())
        except Exception:
            port, pid, cfg, log = "—", "—", "—", "—"
        try:
            values = (
                (self.engine_port, "—" if port is None else str(port)),
                (self.engine_pid, str(pid) if pid else "—"),
                (self.engine_config, cfg or "—"),
                (self.engine_log, log or "—"),
            )
            for label, value in values:
                label.setText(value)
                label.setToolTip("" if value == "—" else value)
        except RuntimeError:
            pass
        # Uptime + last error via set_engine_state path (engine_sub).
        self._update_engine_sub()

    def _copy_to_clipboard(self, text: str, caption: str = "Value") -> None:
        clean = str(text or "").strip()
        if not clean or clean == "—":
            self._toast("Nothing to copy yet.", "err")
            return
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(clean)
        self._toast(f"{caption} copied to clipboard", "ok")

    def _copy_label_text(self, label: QLabel, caption: str) -> None:
        try:
            value = label.text().strip()
        except RuntimeError:
            return
        self._copy_to_clipboard(value, caption.title())

    def _open_logs_folder(self) -> None:
        try:
            raw = self.engine_log.text().strip()
        except RuntimeError:
            raw = ""
        if not raw or raw == "—":
            self._toast("No logs folder reported yet.", "err")
            return
        path = Path(raw)
        if path.is_file():
            path = path.parent
        if not path.exists():
            parent = path.parent
            if parent.exists():
                path = parent
        try:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
            self._toast("Opened logs folder", "ok")
        except Exception as exc:  # noqa: BLE001
            self._toast(f"Could not open logs folder: {exc}", "err")

    def _toast(self, message: str, kind: str = "") -> None:
        window = self.window()
        if hasattr(window, "show_toast"):
            window.show_toast(message, kind)
        else:
            logger.info("%s", message)

    def shutdown(self) -> None:
        self._closing = True
        self._tools_poll.stop()
        self._engine_timer.stop()
