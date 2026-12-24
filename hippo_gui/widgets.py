"""Reusable styled widgets for the Hippo desktop GUI."""

from __future__ import annotations

import math
from typing import Any, Callable

from PySide6.QtCore import (
    Property,
    QEasingCurve,
    QPoint,
    QPointF,
    QPropertyAnimation,
    QRect,
    QRectF,
    QRegularExpression,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QGuiApplication,
    QIcon,
    QPainter,
    QPainterPath,
    QPen,
    QRadialGradient,
    QSyntaxHighlighter,
    QTextCharFormat,
    QTransform,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QDialog,
    QFrame,
    QGraphicsDropShadowEffect,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from hippo_gui.theme import icon_pixmap, mascot_pixmap, palette, qcolor

ANIMATED_ORB_STATES = frozenset(
    {"idle", "connecting", "listening", "hearing", "thinking", "speaking"}
)


def _set_prop(widget: QWidget, name: str, value: str) -> None:
    widget.setProperty(name, value)
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)
    widget.update()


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


def _with_alpha(color: QColor, alpha: int) -> QColor:
    c = QColor(color)
    c.setAlpha(max(0, min(255, int(alpha))))
    return c


class ToggleSwitch(QAbstractButton):
    """Small amber track switch matching the web mockup."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        checked: bool = False,
        small: bool = False,
        theme: str = "dark",
    ) -> None:
        super().__init__(parent)
        self.setCheckable(True)
        self.setChecked(checked)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._small = small
        self._theme = theme
        self._offset = 1.0 if checked else 0.0
        self._hover = False
        self._anim = QPropertyAnimation(self, b"offset", self)
        self._anim.setDuration(130)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.toggled.connect(self._animate)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setFixedSize(self.sizeHint())

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(32, 18) if self._small else QSize(40, 22)

    def setChecked(self, checked: bool) -> None:  # type: ignore[override]
        super().setChecked(checked)
        if self.signalsBlocked():
            self._anim.stop()
            self._offset = 1.0 if checked else 0.0
            self.update()

    def set_theme(self, theme: str) -> None:
        self._theme = theme
        self.update()

    def _get_offset(self) -> float:
        return self._offset

    def _set_offset(self, value: float) -> None:
        self._offset = float(value)
        self.update()

    offset = Property(float, _get_offset, _set_offset)

    def _animate(self, checked: bool) -> None:
        self._anim.stop()
        self._anim.setStartValue(self._offset)
        self._anim.setEndValue(1.0 if checked else 0.0)
        self._anim.start()

    def enterEvent(self, event: Any) -> None:  # noqa: N802
        self._hover = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event: Any) -> None:  # noqa: N802
        self._hover = False
        self.update()
        super().leaveEvent(event)

    def changeEvent(self, event: Any) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() == event.Type.EnabledChange:
            self.update()

    def focusInEvent(self, event: Any) -> None:  # noqa: N802
        super().focusInEvent(event)
        self.update()

    def focusOutEvent(self, event: Any) -> None:  # noqa: N802
        super().focusOutEvent(event)
        self.update()

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        p = palette(self._theme)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w, h = float(self.width()), float(self.height())
        enabled = self.isEnabled()
        checked = self.isChecked()
        rect = QRectF(1.0, 1.0, w - 2.0, h - 2.0)
        radius = rect.height() / 2.0

        if not enabled:
            track = qcolor(p["disabled_bg"])
            border = qcolor(p["border_soft"])
        elif checked:
            track = qcolor(p["accent"])
            border = qcolor(p["accent"])
        else:
            track = qcolor(p["toggle_off_bg"])
            border = qcolor(p["accent_border"]) if self._hover else qcolor(p["toggle_off_border"])

        painter.setPen(QPen(border, 1.25))
        painter.setBrush(track)
        painter.drawRoundedRect(rect, radius, radius)

        margin = 3.0
        thumb_d = h - margin * 2.0
        left = margin + self._offset * (w - thumb_d - margin * 2.0)
        thumb = QRectF(left, margin, thumb_d, thumb_d)

        # Subtle drop shadow so the white knob pops on both OFF and ON tracks
        if enabled:
            shadow = QColor(36, 31, 24, 52) if self._theme == "light" else QColor(0, 0, 0, 105)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(shadow)
            painter.drawEllipse(thumb.translated(0.0, 1.0))

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(qcolor(p["disabled_text"]) if not enabled else qcolor(p["toggle_thumb"]))
        painter.drawEllipse(thumb)

        if self.hasFocus():
            painter.setPen(QPen(qcolor(p["accent"]), 1.5))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(
                rect.adjusted(-0.5, -0.5, 0.5, 0.5),
                radius + 0.5,
                radius + 0.5,
            )
        painter.end()


class IconButton(QAbstractButton):
    """Flat 26x26 icon button with hover background and optional active pill."""

    def __init__(
        self,
        icon_name: str,
        *,
        size: int = 26,
        icon_size: int = 14,
        tooltip: str = "",
        parent: QWidget | None = None,
        theme: str = "dark",
        fill: bool = False,
    ) -> None:
        super().__init__(parent)
        self._icon_name = icon_name
        self._icon_size = icon_size
        self._theme = theme
        self._fill = fill
        self._hover = False
        self._active = False
        self._color_override: str | None = None
        self.setFixedSize(size, size)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setToolTip(tooltip)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)

    def set_icon_name(self, name: str, tooltip: str | None = None) -> None:
        self._icon_name = name
        if tooltip is not None:
            self.setToolTip(tooltip)
        self.update()

    def set_theme(self, theme: str) -> None:
        self._theme = theme
        self.update()

    def set_color_override(self, color: str | None) -> None:
        self._color_override = color
        self.update()

    def set_active(self, active: bool) -> None:
        active = bool(active)
        if active != self._active:
            self._active = active
            self.update()

    def enterEvent(self, event: Any) -> None:  # noqa: N802
        self._hover = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event: Any) -> None:  # noqa: N802
        self._hover = False
        self.update()
        super().leaveEvent(event)

    def focusInEvent(self, event: Any) -> None:  # noqa: N802
        super().focusInEvent(event)
        self.update()

    def focusOutEvent(self, event: Any) -> None:  # noqa: N802
        super().focusOutEvent(event)
        self.update()

    def changeEvent(self, event: Any) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() == event.Type.EnabledChange:
            self.update()

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        p = palette(self._theme)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        enabled = self.isEnabled()
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        if self._active and enabled:
            bg = _with_alpha(qcolor(p["accent"]), 40)
            painter.setPen(QPen(_with_alpha(qcolor(p["accent"]), 110), 1.0))
            painter.setBrush(bg)
            painter.drawRoundedRect(rect, 8, 8)
        elif self._hover and enabled:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(qcolor(p["hover"]))
            painter.drawRoundedRect(self.rect(), 8, 8)
        if not enabled:
            color = p["disabled_text"]
        elif self._color_override:
            color = self._color_override
        elif self._active:
            color = p["accent_text"]
        elif self._hover:
            color = p["text_dim"]
        else:
            color = p["text_faint"]
        pix = icon_pixmap(self._icon_name, color, self._icon_size, fill=self._fill)
        x = (self.width() - self._icon_size) // 2
        y = (self.height() - self._icon_size) // 2
        painter.drawPixmap(x, y, pix)
        if self.hasFocus():
            painter.setPen(QPen(qcolor(p["accent"]), 1.5))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(QRectF(0.75, 0.75, self.width() - 1.5, self.height() - 1.5), 8, 8)
        painter.end()


class ToolbarButton(QAbstractButton):
    """Toolbar button with an optional icon + label (mockup Trace/Files/Context)."""

    def __init__(
        self,
        icon_name: str,
        text: str = "",
        *,
        height: int = 28,
        icon_size: int = 14,
        tooltip: str = "",
        parent: QWidget | None = None,
        theme: str = "dark",
    ) -> None:
        super().__init__(parent)
        self._icon_name = icon_name
        self._text = str(text or "")
        self._icon_size = icon_size
        self._theme = theme
        self._hover = False
        self._active = False
        self._color_override: str | None = None
        self.setFixedHeight(height)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        if tooltip:
            self.setToolTip(tooltip)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self._sync_width()

    def _sync_width(self) -> None:
        width = self.height()
        if self._text:
            width = max(
                self.height(),
                self.fontMetrics().horizontalAdvance(self._text) + self._icon_size + 22,
            )
        self.setFixedWidth(width)

    def set_icon_name(self, name: str, tooltip: str | None = None) -> None:
        self._icon_name = name
        if tooltip is not None:
            self.setToolTip(tooltip)
        self.update()

    def set_text(self, text: str) -> None:  # type: ignore[override]
        self._text = str(text or "")
        self._sync_width()
        self.update()

    def set_theme(self, theme: str) -> None:
        self._theme = theme
        self.update()

    def set_color_override(self, color: str | None) -> None:
        self._color_override = color
        self.update()

    def set_active(self, active: bool) -> None:
        active = bool(active)
        if active != self._active:
            self._active = active
            self.update()

    def enterEvent(self, event: Any) -> None:  # noqa: N802
        self._hover = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event: Any) -> None:  # noqa: N802
        self._hover = False
        self.update()
        super().leaveEvent(event)

    def focusInEvent(self, event: Any) -> None:  # noqa: N802
        super().focusInEvent(event)
        self.update()

    def focusOutEvent(self, event: Any) -> None:  # noqa: N802
        super().focusOutEvent(event)
        self.update()

    def changeEvent(self, event: Any) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() == event.Type.EnabledChange:
            self.update()

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        p = palette(self._theme)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        enabled = self.isEnabled()
        rect = QRectF(self.rect())
        if self._active and enabled:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(qcolor(p["active_bg"]))
            painter.drawRoundedRect(rect, 8, 8)
        elif self._hover and enabled:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(qcolor(p["hover"]))
            painter.drawRoundedRect(rect, 8, 8)
        if not enabled:
            color = p["disabled_text"]
        elif self._color_override:
            color = self._color_override
        elif self._active:
            color = p["accent_text"]
        elif self._hover:
            color = p["text"]
        else:
            color = p["text_dim"]
        pix = icon_pixmap(self._icon_name, color, self._icon_size)
        if self._text:
            gap = 6
            total = self._icon_size + gap + self.fontMetrics().horizontalAdvance(self._text)
            x = max(8.0, (self.width() - total) / 2.0)
            y_icon = (self.height() - self._icon_size) / 2.0
            painter.drawPixmap(int(x), int(y_icon), pix)
            painter.setPen(QColor(color))
            font = painter.font()
            font.setPixelSize(12)
            font.setWeight(QFont.Weight.Medium if hasattr(QFont, "Weight") else QFont.Weight.Normal)
            painter.setFont(font)
            text_rect = QRectF(x + self._icon_size + gap, 0, self.width(), self.height())
            painter.drawText(
                text_rect,
                int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
                self._text,
            )
        else:
            x = (self.width() - self._icon_size) // 2
            y = (self.height() - self._icon_size) // 2
            painter.drawPixmap(x, y, pix)
        if self.hasFocus():
            painter.setPen(QPen(qcolor(p["accent"]), 1.5))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(QRectF(0.75, 0.75, self.width() - 1.5, self.height() - 1.5), 8, 8)
        painter.end()


class DropdownButton(QPushButton):
    """Push button that paints a crisp right-aligned SVG chevron."""

    def __init__(self, text: str = "", parent: QWidget | None = None, *, theme: str = "dark") -> None:
        super().__init__(text, parent)
        self._theme = theme
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)

    def set_theme(self, theme: str) -> None:
        self._theme = theme
        self.update()

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        super().paintEvent(event)
        p = palette(self._theme)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        color = p["text_faint"] if self.isEnabled() else p["disabled_text"]
        pix = icon_pixmap("chevron", color, 11)
        x = max(6, self.width() - 22)
        y = (self.height() - 11) // 2
        painter.drawPixmap(x, y, pix)
        painter.end()


class ClickableFrame(QFrame):
    """QFrame that emits ``clicked`` on a left-button release."""

    clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)

    def mouseReleaseEvent(self, event: Any) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
        super().mouseReleaseEvent(event)


class FlowLayout(QLayout):
    """Simple wrapping layout for tag chips."""

    def __init__(self, parent: QWidget | None = None, margin: int = 0, spacing: int = 6) -> None:
        super().__init__(parent)
        self._items: list[Any] = []
        self._spacing = spacing
        self.setContentsMargins(margin, margin, margin, margin)

    def addItem(self, item: Any) -> None:  # noqa: N802
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int) -> Any:  # noqa: N802
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    def takeAt(self, index: int) -> Any:  # noqa: N802
        if 0 <= index < len(self._items):
            return self._items.pop(index)
        return None

    def expandingDirections(self) -> Qt.Orientation:  # noqa: N802
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:  # noqa: N802
        return True

    def heightForWidth(self, width: int) -> int:  # noqa: N802
        return self._do_layout(QRect(0, 0, width, 0), True)

    def setGeometry(self, rect: QRect) -> None:  # noqa: N802
        super().setGeometry(rect)
        self._do_layout(rect, False)

    def sizeHint(self) -> QSize:  # noqa: N802
        width = sum(item.sizeHint().width() for item in self._items)
        width += self._spacing * max(0, len(self._items) - 1)
        height = max((item.sizeHint().height() for item in self._items), default=0)
        return QSize(width, height)

    def minimumSize(self) -> QSize:  # noqa: N802
        size = QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        return size

    def _do_layout(self, rect: QRect, test_only: bool) -> int:
        left, top, right, bottom = self.getContentsMargins()
        x = rect.x() + left
        y = rect.y() + top
        line_height = 0
        available = max(1, rect.width() - left - right)
        for item in self._items:
            hint = item.sizeHint()
            if x > rect.x() + left and x + hint.width() > rect.x() + left + available:
                x = rect.x() + left
                y += line_height + self._spacing
                line_height = 0
            if not test_only:
                item.setGeometry(QRect(QPoint(x, y), hint))
            x += hint.width() + self._spacing
            line_height = max(line_height, hint.height())
        return y + line_height - rect.y() + bottom


class MascotWidget(QWidget):
    """Paints the orange & white Hippo cat at any requested size."""

    def __init__(self, size: int, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._size = size
        self.setFixedSize(size, size)

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.drawPixmap(0, 0, mascot_pixmap(self._size))
        painter.end()


class Avatar(QFrame):
    """Circular avatar frame containing the mascot."""

    def __init__(
        self,
        size: int,
        mascot_size: int,
        *,
        object_name: str = "avatarMsg",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName(object_name)
        self.setFixedSize(size, size)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(MascotWidget(mascot_size), 0, Qt.AlignmentFlag.AlignCenter)


class ChatInner(QWidget):
    """Scroll content whose height tracks wrapped chat content at the viewport width."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._fit_width = 0

    def set_fit_width(self, width: int) -> None:
        width = max(0, int(width))
        if width != self._fit_width:
            self._fit_width = width
            self.updateGeometry()

    def _fit_size(self, base: QSize) -> QSize:
        if self._fit_width <= 0:
            return base
        height = self.heightForWidth(self._fit_width)
        if height <= 0:
            return base
        return QSize(base.width(), height)

    def sizeHint(self) -> QSize:  # noqa: N802
        return self._fit_size(super().sizeHint())

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return self._fit_size(super().minimumSizeHint())


class MiniWave(QWidget):
    """Animated equalizer bars shown on the active voice session."""

    def __init__(self, parent: QWidget | None = None, *, theme: str = "dark") -> None:
        super().__init__(parent)
        self._theme = theme
        self._phase = 0
        self._active = False
        self._reduced = prefers_reduced_motion()
        self.setFixedSize(18, 14)
        self._timer = QTimer(self)
        self._timer.setInterval(110)
        self._timer.timeout.connect(self._tick)

    def set_theme(self, theme: str) -> None:
        self._theme = theme
        self.update()

    def set_reduced_motion(self, reduced: bool) -> None:
        self._reduced = bool(reduced)
        if self._reduced:
            self._timer.stop()
        elif self._active and self.isVisible():
            self._timer.start()
        self.update()

    def set_active(self, active: bool) -> None:
        self._active = bool(active)
        if self._active and not self._timer.isActive() and not self._reduced and self.isVisible():
            self._timer.start()
        elif not self._active:
            self._timer.stop()
            self._phase = 0
        self.update()

    def showEvent(self, event: Any) -> None:  # noqa: N802
        super().showEvent(event)
        if self._active and not self._reduced and not self._timer.isActive():
            self._timer.start()

    def hideEvent(self, event: Any) -> None:  # noqa: N802
        self._timer.stop()
        super().hideEvent(event)

    def _tick(self) -> None:
        self._phase = (self._phase + 1) % 4
        self.update()

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        p = palette(self._theme)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(qcolor(p["accent"]))
        heights = (6, 12, 8, 13)
        for i, base in enumerate(heights):
            if self._active and not self._reduced:
                wave = (self._phase + i) % 4
                factor = (0.4, 1.0, 0.65, 0.85)[wave]
                h = max(3, int(base * factor))
            else:
                h = base
            x = i * 4.2
            painter.drawRoundedRect(QRectF(x, 14 - h, 2.5, h), 1.2, 1.2)
        painter.end()


def icon_label(
    name: str,
    theme: str,
    *,
    size: int = 14,
    color_key: str = "text_faint",
    fill: bool = False,
    width: int | None = None,
    height: int | None = None,
) -> QLabel:
    p = palette(theme)
    label = QLabel()
    label.setPixmap(icon_pixmap(name, p.get(color_key, p["text_faint"]), size, fill=fill))
    label.setFixedSize(width or size, height or size)
    label.setAlignment(Qt.AlignmentFlag.AlignCenter)
    label.setStyleSheet("background: transparent; border: none;")
    return label


def set_label_icon(
    label: QLabel,
    name: str,
    theme: str,
    *,
    size: int = 14,
    color_key: str = "text_faint",
    fill: bool = False,
) -> None:
    p = palette(theme)
    label.setPixmap(icon_pixmap(name, p.get(color_key, p["text_faint"]), size, fill=fill))


def clear_layout(layout: Any) -> None:
    while layout.count():
        item = layout.takeAt(0)
        widget = item.widget()
        if widget is not None:
            # Hide first: setParent(None) on a visible widget makes it a
            # top-level window, which flashes on screen for a moment.
            widget.hide()
            widget.setParent(None)
            widget.deleteLater()
        else:
            child = item.layout()
            if child is not None:
                clear_layout(child)


class VoiceOrb(QWidget):
    """Animated voice-assistant orb: the visual centerpiece of the app."""

    STATE_ALIASES = {
        "starting": "connecting",
        "connecting": "connecting",
        "connected": "listening",
        "listening": "listening",
        "hearing": "hearing",
        "thinking": "thinking",
        "busy": "thinking",
        "speaking": "speaking",
        "playing": "speaking",
        "paused": "paused",
        "offline": "offline",
        "stopped": "offline",
        "disconnected": "offline",
        "error": "offline",
        "idle": "idle",
    }

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        size: int = 28,
        theme: str = "dark",
        state: str = "idle",
        reduced_motion: bool | None = None,
    ) -> None:
        super().__init__(parent)
        self._size = max(12, int(size))
        self._theme = theme
        self._state = "idle"
        self._phase = 0.0
        self._suspended = False
        self._reduced = (
            prefers_reduced_motion() if reduced_motion is None else bool(reduced_motion)
        )
        self.setFixedSize(self._size, self._size)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._timer = QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._tick)
        self.set_state(state)

    # -- public API ---------------------------------------------------------
    def set_state(self, state: str) -> None:
        key = str(state or "").strip().lower()
        canonical = self.STATE_ALIASES.get(key, "idle")
        if canonical != self._state:
            self._state = canonical
            self._phase = 0.0
        self._sync_timer()
        self.update()

    def state(self) -> str:
        return self._state

    def set_theme(self, theme: str) -> None:
        self._theme = theme
        self.update()

    def set_reduced_motion(self, reduced: bool) -> None:
        self._reduced = bool(reduced)
        self._sync_timer()
        self.update()

    def set_suspended(self, suspended: bool) -> None:
        """Stop animating while the window is minimized or hidden."""
        self._suspended = bool(suspended)
        self._sync_timer()

    # -- timer lifecycle ----------------------------------------------------
    def _should_animate(self) -> bool:
        if self._reduced or self._suspended:
            return False
        if self._state not in ANIMATED_ORB_STATES:
            return False
        if not self.isVisible():
            return False
        window = self.window()
        if window is not None and window.isMinimized():
            return False
        return True

    def _sync_timer(self) -> None:
        if self._should_animate():
            if not self._timer.isActive():
                self._timer.start()
        else:
            if self._timer.isActive():
                self._timer.stop()

    def showEvent(self, event: Any) -> None:  # noqa: N802
        super().showEvent(event)
        self._sync_timer()

    def hideEvent(self, event: Any) -> None:  # noqa: N802
        self._timer.stop()
        super().hideEvent(event)

    def changeEvent(self, event: Any) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() in (
            event.Type.ParentChange,
            event.Type.WindowStateChange,
            event.Type.EnabledChange,
        ):
            self._sync_timer()

    def _tick(self) -> None:
        if not self._should_animate():
            self._timer.stop()
            return
        speeds = {
            "idle": 0.05,
            "connecting": 0.11,
            "listening": 0.09,
            "hearing": 0.28,
            "thinking": 0.17,
            "speaking": 0.24,
        }
        self._phase = (self._phase + speeds.get(self._state, 0.1)) % 628.318
        self.update()

    # -- painting -----------------------------------------------------------
    def paintEvent(self, event: Any) -> None:  # noqa: N802
        """Faithful reproduction of the new_ui_sample VoiceOrb component."""
        p = palette(self._theme)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w = float(min(self.width(), self.height()))
        cx = self.width() / 2.0
        cy = self.height() / 2.0
        if w <= 4:
            painter.end()
            return

        state = self._state
        phase = self._phase
        muted = state in {"paused", "offline"}
        core_color = (
            qcolor(p["red"])
            if state == "offline"
            else (qcolor(p["text_faint"]) if muted else qcolor(p["accent"]))
        )
        ring_color = (
            qcolor(p["red_dim"])
            if state == "offline"
            else (
                qcolor(p["border"])
                if muted
                else _with_alpha(qcolor(p["accent"]), 84)
            )
        )
        compact = w < 44.0
        breathe = 0.5 + 0.5 * math.sin(phase)

        if compact:
            r = w / 2.0 - 1.0
            if state == "thinking":
                pen = QPen(qcolor(p["accent"]), max(1.6, w * 0.11))
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                painter.setPen(pen)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                rect = QRectF(cx - r * 0.82, cy - r * 0.82, r * 1.64, r * 1.64)
                start = int(-math.degrees(phase) * 16)
                painter.drawArc(rect, start, 110 * 16)
                pen2 = QPen(qcolor(p["accent_2"]), max(1.6, w * 0.11))
                pen2.setCapStyle(Qt.PenCapStyle.RoundCap)
                painter.setPen(pen2)
                painter.drawArc(rect, start + 180 * 16, 80 * 16)
                painter.end()
                return
            if state in {"hearing", "speaking"}:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(core_color)
                bar_w = max(1.6, w * 0.11)
                gap = max(1.4, w * 0.11)
                total = bar_w * 3 + gap * 2
                base_h = w * 0.62
                speed = 2.4 if state == "speaking" else 1.7
                for i in range(3):
                    wave = 0.5 + 0.5 * math.sin(phase * speed + i * 0.9)
                    ratio = (1.0 if i == 1 else 0.7) * (0.55 + 0.45 * wave)
                    h = max(2.0, base_h * ratio)
                    x = cx - total / 2 + i * (bar_w + gap)
                    painter.drawRoundedRect(
                        QRectF(x, cy - h / 2, bar_w, h), bar_w / 2, bar_w / 2
                    )
                painter.end()
                return
            # ambient ring (breathes unless muted) + core dot
            r_ring = r * (1.0 if muted or self._reduced else 0.94 + 0.06 * breathe)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(ring_color if muted or self._reduced else _with_alpha(ring_color, int(min(255, 120 + 90 * breathe))))
            painter.drawEllipse(QPointF(cx, cy), r_ring, r_ring)
            if state == "offline":
                painter.setPen(QPen(qcolor(p["red"]), max(1.2, w * 0.08)))
                painter.setBrush(ring_color)
                r_inner = r * 0.82
                painter.drawEllipse(QPointF(cx, cy), r_inner, r_inner)
            dot = max(2.4, w * 0.24)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(core_color)
            painter.drawEllipse(QPointF(cx, cy), dot, dot)
            painter.end()
            return

        # ---- hero orb ----
        dim = max(24.0, w - 36.0)
        # outer ambient radial ring
        if not muted:
            scale = 1.0 if self._reduced else 0.96 + 0.10 * breathe
            radius = (w / 2.0) * scale
            gradient = QRadialGradient(QPointF(cx, cy), max(1.0, radius))
            dim_color = _with_alpha(qcolor(p["accent"]), 72)
            gradient.setColorAt(0.0, dim_color)
            gradient.setColorAt(0.72, _with_alpha(dim_color, 0))
            gradient.setColorAt(1.0, _with_alpha(dim_color, 0))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(gradient)
            painter.drawEllipse(QPointF(cx, cy), radius, radius)

        # secondary concentric border
        sec_r = (dim + 14.0) / 2.0
        sec = qcolor(p["border"]) if muted else qcolor(p["accent_border"])
        pen = QPen(_with_alpha(sec, int((0.55 if muted else 0.7) * 255)), 1.0)
        if state == "thinking":
            pen.setStyle(Qt.PenStyle.DashLine)
            pen.setDashPattern([2.0, 2.0])
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(QPointF(cx, cy), sec_r, sec_r)

        # rotating core arc for thinking
        if state == "thinking":
            arc_r = dim / 2.0
            arc_rect = QRectF(cx - arc_r, cy - arc_r, arc_r * 2, arc_r * 2)
            start = int(-math.degrees(phase * 2.2) * 16)
            pen_main = QPen(qcolor(p["accent"]), 2.2)
            pen_main.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen_main)
            painter.drawArc(arc_rect, start, 100 * 16)
            pen_alt = QPen(qcolor(p["accent_2"]), 2.2)
            pen_alt.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen_alt)
            painter.drawArc(arc_rect, start + 180 * 16, 70 * 16)

        # glow + main orb disc
        disc_d = dim - 8.0
        disc_r = disc_d / 2.0
        if not muted:
            glow = QRadialGradient(QPointF(cx, cy), max(1.0, disc_r + 14.0))
            glow_color = _with_alpha(qcolor(p["accent"]), min(255, int(150 + 60 * breathe)))
            glow.setColorAt(0.55, glow_color)
            glow.setColorAt(1.0, _with_alpha(glow_color, 0))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(glow)
            painter.drawEllipse(QPointF(cx, cy), disc_r + 14.0, disc_r + 14.0)
        disc_border = qcolor(p["border"]) if muted else qcolor(p["accent_border"])
        painter.setPen(QPen(disc_border, 1.0))
        painter.setBrush(qcolor(p["elev"]))
        painter.drawEllipse(QPointF(cx, cy), disc_r, disc_r)

        # inner content
        if state in {"hearing", "speaking", "listening"}:
            ratios = (0.55, 1.0, 0.78, 0.92, 0.5)
            max_h = min(disc_r * 0.70, 28.0)
            bar_w = 4.0
            gap = 5.0
            total = len(ratios) * bar_w + (len(ratios) - 1) * gap
            speed = 2.6 if state == "speaking" else (2.2 if state == "hearing" else 0.9)
            opacity = 0.72 if state == "listening" else 1.0
            color = _with_alpha(core_color, int(255 * opacity))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color)
            for i, ratio in enumerate(ratios):
                if self._reduced:
                    wave = 1.0
                else:
                    wave = 0.42 + 0.58 * (0.5 + 0.5 * math.sin(phase * speed + i * 0.8))
                h_base = max_h * ratio
                h = max(bar_w, h_base * (wave if state != "listening" else 0.55 + 0.45 * wave))
                x = cx - total / 2.0 + i * (bar_w + gap)
                painter.drawRoundedRect(
                    QRectF(x, cy - h / 2.0, bar_w, h), bar_w / 2.0, bar_w / 2.0
                )
        else:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(core_color)
            dot_r = min(5.0, disc_r * 0.14)
            painter.drawEllipse(QPointF(cx, cy), max(3.5, dot_r), max(3.5, dot_r))
        painter.end()


class StatusBadge(QLabel):
    """Compact pill badge with a dot prefix and theme-aware state colors."""

    clicked = Signal()

    def __init__(
        self,
        text: str = "",
        state: str = "neutral",
        parent: QWidget | None = None,
        *,
        theme: str = "dark",
        clickable: bool = False,
        plain: bool = False,
    ) -> None:
        super().__init__(parent)
        self._theme = theme
        self._state = "neutral"
        self._plain_text = ""
        self._clickable = bool(clickable)
        self._plain = bool(plain)
        self.setObjectName("statusPill")
        self.setProperty("plain", "true" if self._plain else "false")
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        if self._clickable:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.set_state(state)
        self.set_text(text)

    @staticmethod
    def _normalize_state(state: str) -> str:
        value = str(state or "").strip().lower()
        if value in {"ready", "ok", "connected", "running", "enabled", "online", "local"}:
            return "ready"
        if value in {"offline", "error", "bad", "failed", "disconnected", "stopped", "off"}:
            return "offline"
        if value in {"attention", "warn", "warning"}:
            return "attention"
        if value in {"busy", "starting", "loading", "checking", "reconnecting", "connecting"}:
            return "busy"
        return "neutral"

    def set_state(self, state: str) -> None:
        normalized = self._normalize_state(state)
        if normalized != self._state or not self.property("state"):
            self._state = normalized
            _set_prop(self, "state", normalized)
        self._refresh_display()

    def state(self) -> str:
        return self._state

    def set_text(self, text: str) -> None:
        self._plain_text = str(text or "")
        self._refresh_display()
        self.setAccessibleName(self._plain_text)

    def _refresh_display(self) -> None:
        if not self._plain:
            if self._plain_text:
                self.setText(f"\u25cf  {self._plain_text}")
            else:
                self.setText("")
            return
        if not self._plain_text:
            self.setText("")
            return
        p = palette(self._theme)
        dot = {
            "ready": p["green"],
            "offline": p["red"],
            "busy": p["accent"],
        }.get(self._state, p["text_dim"])
        self.setTextFormat(Qt.TextFormat.RichText)
        self.setText(
            f'<span style="color:{dot};">&#9679;</span>'
            f'&nbsp; {self._plain_text}'
        )

    def plain_text(self) -> str:
        return self._plain_text

    def set_theme(self, theme: str) -> None:
        self._theme = theme
        self._refresh_display()
        self.update()

    def mouseReleaseEvent(self, event: Any) -> None:  # noqa: N802
        if (
            self._clickable
            and event.button() == Qt.MouseButton.LeftButton
            and self.rect().contains(event.position().toPoint())
        ):
            self.clicked.emit()
        super().mouseReleaseEvent(event)


class CollapsibleSection(QWidget):
    """Animated header + chevron + collapsible body container."""

    toggled = Signal(bool)

    def __init__(
        self,
        title: str,
        parent: QWidget | None = None,
        *,
        expanded: bool = False,
        theme: str = "dark",
        reduced_motion: bool | None = None,
    ) -> None:
        super().__init__(parent)
        self._theme = theme
        self._expanded = bool(expanded)
        self._reduced = (
            prefers_reduced_motion() if reduced_motion is None else bool(reduced_motion)
        )
        self._anim_target = self._expanded
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self._header = ClickableFrame(self)
        self._header.setObjectName("collapseHeader")
        header_layout = QHBoxLayout(self._header)
        header_layout.setContentsMargins(12, 9, 12, 9)
        header_layout.setSpacing(8)
        self._chevron = QLabel(self._header)
        self._chevron.setFixedSize(14, 14)
        self._chevron.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._chevron.setStyleSheet("background: transparent; border: none;")
        header_layout.addWidget(self._chevron)
        self._title = QLabel(str(title), self._header)
        self._title.setObjectName("collapseTitle")
        header_layout.addWidget(self._title, 1)
        self._header.clicked.connect(self.toggle)
        outer.addWidget(self._header)

        self._body = QWidget(self)
        self._body.setObjectName("collapseBody")
        self._body_layout = QVBoxLayout(self._body)
        self._body_layout.setContentsMargins(0, 8, 0, 0)
        self._body_layout.setSpacing(8)
        outer.addWidget(self._body)

        self._anim = QPropertyAnimation(self._body, b"maximumHeight", self)
        self._anim.setDuration(180)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._anim.finished.connect(self._on_anim_finished)
        self._update_chevron()
        self._apply_state(instant=True)

    @property
    def body_layout(self) -> QVBoxLayout:
        return self._body_layout

    def body_widget(self) -> QWidget:
        return self._body

    def is_expanded(self) -> bool:
        return self._expanded

    def add_widget(self, widget: QWidget) -> None:
        self._body_layout.addWidget(widget)

    def set_theme(self, theme: str) -> None:
        self._theme = theme
        self._update_chevron()
        self.update()

    def set_reduced_motion(self, reduced: bool) -> None:
        self._reduced = bool(reduced)

    def _update_chevron(self) -> None:
        p = palette(self._theme)
        pix = icon_pixmap("chevron", p["text_faint"], 12)
        if self._expanded:
            pix = pix.transformed(QTransform().rotate(180))
        self._chevron.setPixmap(pix)

    def toggle(self) -> None:
        self.set_expanded(not self._expanded)

    def set_expanded(self, expanded: bool, *, animate: bool = True) -> None:
        expanded = bool(expanded)
        if expanded == self._expanded:
            return
        self._expanded = expanded
        self._update_chevron()
        self.toggled.emit(expanded)
        if self._reduced or not animate or not self.isVisible():
            self._apply_state(instant=True)
            return
        self._animate_to(expanded)

    def _target_height(self) -> int:
        hint = self._body.sizeHint().height()
        if hint <= 0:
            hint = self._body_layout.sizeHint().height()
        return max(1, int(hint))

    def _apply_state(self, *, instant: bool) -> None:
        self._anim.stop()
        if self._expanded:
            self._body.setVisible(True)
            self._body.setMaximumHeight(16777215)
        else:
            self._body.setVisible(False)
            self._body.setMaximumHeight(0)

    def _animate_to(self, expanded: bool) -> None:
        self._anim.stop()
        self._anim_target = expanded
        if expanded:
            target = self._target_height()
            self._body.setVisible(True)
            self._body.setMaximumHeight(0)
            self._anim.setStartValue(0)
            self._anim.setEndValue(target)
            self._anim.start()
        else:
            start = self._body.height()
            if start <= 0:
                start = self._target_height()
            self._anim.setStartValue(start)
            self._anim.setEndValue(0)
            self._anim.start()

    def _on_anim_finished(self) -> None:
        if self._anim_target:
            self._body.setMaximumHeight(16777215)
        else:
            self._body.setMaximumHeight(0)
            self._body.setVisible(False)


class CodeHighlighter(QSyntaxHighlighter):
    """Lightweight regex syntax highlighter using the shared theme tokens."""

    LANGUAGE_ALIASES = {
        "py": "python",
        "python": "python",
        "python3": "python",
        "yml": "yaml",
        "yaml": "yaml",
        "json": "json",
        "jsonc": "json",
        "js": "javascript",
        "javascript": "javascript",
        "jsx": "javascript",
        "ts": "typescript",
        "typescript": "typescript",
        "tsx": "typescript",
        "sh": "bash",
        "bash": "bash",
        "shell": "bash",
        "zsh": "bash",
        "ps1": "powershell",
        "powershell": "powershell",
        "pwsh": "powershell",
        "sql": "sql",
        "md": "markdown",
        "markdown": "markdown",
        "": "text",
        "text": "text",
        "txt": "text",
        "plain": "text",
    }

    def __init__(
        self,
        document: Any,
        *,
        language: str = "text",
        theme: str = "dark",
    ) -> None:
        super().__init__(document)
        self._theme = theme
        self._language = "text"
        self._rules: list[tuple[QRegularExpression, QTextCharFormat]] = []
        self.set_language(language)

    @classmethod
    def normalize_language(cls, language: str) -> str:
        key = str(language or "").strip().lower().lstrip(".")
        return cls.LANGUAGE_ALIASES.get(key, "text")

    def language(self) -> str:
        return self._language

    def set_language(self, language: str) -> None:
        self._language = self.normalize_language(language)
        self._build_rules()
        self.rehighlight()

    def set_theme(self, theme: str) -> None:
        self._theme = theme
        self._build_rules()
        self.rehighlight()

    # -- rule construction --------------------------------------------------
    def _fmt(
        self,
        p: dict[str, str],
        color_key: str,
        *,
        bold: bool = False,
        italic: bool = False,
    ) -> QTextCharFormat:
        fmt = QTextCharFormat()
        fmt.setForeground(QColor(p.get(color_key, p["text"])))
        if bold:
            fmt.setFontWeight(QFont.Weight.DemiBold)
        if italic:
            fmt.setFontItalic(True)
        return fmt

    def _add(
        self,
        rules: list[tuple[QRegularExpression, QTextCharFormat]],
        pattern: str,
        fmt: QTextCharFormat,
        *,
        case_insensitive: bool = False,
    ) -> None:
        options = QRegularExpression.PatternOption.NoPatternOption
        if case_insensitive:
            options = QRegularExpression.PatternOption.CaseInsensitiveOption
        rx = QRegularExpression(pattern, options)
        if rx.isValid():
            rules.append((rx, fmt))

    def _build_rules(self) -> None:
        p = palette(self._theme)
        rules: list[tuple[QRegularExpression, QTextCharFormat]] = []
        kw = self._fmt(p, "kw", bold=True)
        fn = self._fmt(p, "fn")
        num = self._fmt(p, "num")
        cm = self._fmt(p, "cm", italic=True)
        string = self._fmt(p, "str")
        accent = self._fmt(p, "accent_text", bold=True)
        lang = self._language

        if lang == "python":
            self._add(rules, r"@[A-Za-z_][\w.]*", accent)
            self._add(
                rules,
                r"\b(?:False|None|True|and|as|assert|async|await|break|class|continue|def|del|elif|else|except|finally|for|from|global|if|import|in|is|lambda|nonlocal|not|or|pass|raise|return|try|while|with|yield|match|case)\b",
                kw,
            )
            self._add(rules, r"\b(?:0[xX][0-9a-fA-F]+|\d+(?:\.\d+)?)\b", num)
            self._add(rules, r"\b[A-Za-z_][A-Za-z0-9_]*(?=\s*\()", fn)
            self._add(rules, r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'', string)
            self._add(rules, r"#.*$", cm)
        elif lang == "yaml":
            self._add(rules, r"^[ \t]*-[ \t]+", accent)
            self._add(rules, r"^[ \t-]*[A-Za-z0-9_.\-/]+(?=\s*:)", accent)
            self._add(rules, r"(?<![\w-])-?\b\d+(?:\.\d+)?\b", num)
            self._add(
                rules,
                r"\b(?:true|false|null|yes|no|on|off|True|False|Null|Yes|No|On|Off)\b",
                kw,
            )
            self._add(rules, r"&[A-Za-z0-9_-]+|\*[A-Za-z0-9_-]+", fn)
            self._add(rules, r'"(?:\\.|[^"\\])*"|\'(?:\'\'|[^\'])*\'', string)
            self._add(rules, r"#.*$", cm)
        elif lang == "json":
            self._add(rules, r'"(?:\\.|[^"\\])*"(?=\s*:)', accent)
            self._add(rules, r"-?\b\d+(?:\.\d+)?(?:[eE][+-]?\d+)?\b", num)
            self._add(rules, r"\b(?:true|false|null)\b", kw)
            self._add(rules, r'"(?:\\.|[^"\\])*"', string)
            self._add(rules, r"//.*$", cm)
        elif lang in {"javascript", "typescript"}:
            self._add(
                rules,
                r"\b(?:async|await|break|case|catch|class|const|continue|debugger|default|delete|do|else|export|extends|false|finally|for|from|function|if|import|in|instanceof|interface|let|new|null|of|return|static|super|switch|this|throw|true|try|typeof|var|void|while|with|yield|type|enum|implements|public|private|protected|readonly)\b",
                kw,
            )
            self._add(rules, r"\b(?:0[xX][0-9a-fA-F]+|\d+(?:\.\d+)?)\b", num)
            self._add(rules, r"\b[A-Za-z_$][\w$]*(?=\s*\()", fn)
            self._add(
                rules,
                r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`(?:\\.|[^`\\])*`',
                string,
            )
            self._add(rules, r"/\*.*?\*/", cm)
            self._add(rules, r"//.*$", cm)
        elif lang in {"bash", "powershell"}:
            extra = (
                r"|param|begin|process|end|try|catch|finally|throw|filter|switch|class|using|Select-Object|Where-Object|ForEach-Object"
                if lang == "powershell"
                else ""
            )
            self._add(
                rules,
                r"\b(?:if|then|else|elif|fi|for|do|done|while|until|in|case|esac|function|return|local|export|readonly|echo|set|unset|source|alias"
                + extra
                + r")\b",
                kw,
                case_insensitive=(lang == "powershell"),
            )
            self._add(rules, r"\$\{[^}]+\}|\$[A-Za-z_][\w]*", accent)
            self._add(rules, r"\b\d+(?:\.\d+)?\b", num)
            self._add(rules, r'"(?:\\.|[^"\\])*"|\'[^\']*\'', string)
            self._add(rules, r"#.*$", cm)
        elif lang == "sql":
            self._add(
                rules,
                r"\b(?:SELECT|FROM|WHERE|INSERT|INTO|VALUES|UPDATE|SET|DELETE|CREATE|TABLE|DROP|ALTER|JOIN|LEFT|RIGHT|INNER|OUTER|ON|GROUP|BY|ORDER|HAVING|LIMIT|OFFSET|AS|AND|OR|NOT|NULL|IS|IN|LIKE|BETWEEN|DISTINCT|COUNT|SUM|AVG|MIN|MAX|CASE|WHEN|THEN|ELSE|END|PRIMARY|KEY|FOREIGN|REFERENCES|INDEX|VIEW|UNION|ALL|ASC|DESC|WITH)\b",
                kw,
                case_insensitive=True,
            )
            self._add(rules, r"\b\d+(?:\.\d+)?\b", num)
            self._add(rules, r"\b[A-Za-z_][\w]*(?=\s*\()", fn)
            self._add(rules, r"'(?:''|[^'])*'", string)
            self._add(rules, r"--.*$", cm)
        elif lang == "markdown":
            self._add(rules, r"^#{1,6}\s.*$", accent)
            self._add(rules, r"^```.*$", cm)
            self._add(rules, r"`[^`\n]+`", string)
            self._add(rules, r"^\s*(?:[-*+]|\d+\.)\s", kw)
            self._add(rules, r"\[[^\]]+\]\([^)]+\)", fn)
            self._add(rules, r"^\s*>.*$", cm)
            self._add(rules, r"^---\s*$", cm)
            self._add(rules, r"\*\*[^*\n]+\*\*", accent)
        elif lang == "text":
            pass
        else:
            self._add(rules, r'"(?:\\.|[^"\\])*"|\'[^\']*\'', string)
            self._add(rules, r"\b\d+(?:\.\d+)?\b", num)
        self._rules = rules

    def highlightBlock(self, text: str) -> None:  # noqa: N802
        source = str(text or "")
        for rx, fmt in self._rules:
            iterator = rx.globalMatch(source)
            while iterator.hasNext():
                match = iterator.next()
                length = match.capturedLength()
                if length <= 0:
                    continue
                self.setFormat(match.capturedStart(), length, fmt)


class ToastManager:
    """Stack of transient notifications, bottom-center above the composer."""

    def __init__(self, parent: QWidget) -> None:
        self.parent = parent
        self.toasts: list[QFrame] = []
        self._theme = "dark"

    def set_theme(self, theme: str) -> None:
        self._theme = theme
        for frame in list(self.toasts):
            try:
                icon = getattr(frame, "_toast_icon", None)
                kind = str(frame.property("kind") or "")
                if icon is not None:
                    icon.setPixmap(self._icon_pixmap(kind))
                card = getattr(frame, "_toast_card", None)
                shadow = getattr(frame, "_toast_shadow", None)
                if shadow is not None:
                    shadow.setColor(self._shadow_color())
            except RuntimeError:
                pass

    def _icon_name(self, kind: str) -> str:
        if kind == "ok":
            return "check_circle"
        if kind == "err":
            return "alert"
        return "info"

    def _icon_color(self, kind: str) -> str:
        p = palette(self._theme)
        if kind == "ok":
            return p["green"]
        if kind == "err":
            return p["red"]
        return p["accent_text"]

    def _icon_pixmap(self, kind: str) -> Any:
        return icon_pixmap(self._icon_name(kind), self._icon_color(kind), 15)

    def _shadow_color(self) -> QColor:
        p = palette(self._theme)
        c = qcolor(p["shadow_color"])
        c.setAlpha(90 if self._theme == "dark" else 55)
        return c

    def show(self, message: str, kind: str = "") -> None:
        outer = QFrame(self.parent)
        outer.setObjectName("toast")
        outer.setProperty("kind", kind)
        outer.setFixedWidth(300)
        outer.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        outer_layout = QVBoxLayout(outer)
        outer_layout.setContentsMargins(0, 0, 0, 0)
        outer_layout.setSpacing(0)
        card = QFrame(outer)
        card.setObjectName("toastCard")
        layout = QHBoxLayout(card)
        layout.setContentsMargins(12, 9, 13, 9)
        layout.setSpacing(9)
        icon = QLabel(card)
        icon.setFixedSize(15, 15)
        icon.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter)
        icon.setStyleSheet("background: transparent; border: none;")
        icon.setPixmap(self._icon_pixmap(kind))
        layout.addWidget(icon, 0, Qt.AlignmentFlag.AlignTop)
        label = QLabel(str(message), card)
        label.setObjectName("toastLabel")
        label.setWordWrap(True)
        label.setStyleSheet("background: transparent; border: none;")
        layout.addWidget(label, 1)
        outer_layout.addWidget(card)
        shadow = QGraphicsDropShadowEffect(card)
        shadow.setBlurRadius(20)
        shadow.setOffset(0, 4)
        shadow.setColor(self._shadow_color())
        card.setGraphicsEffect(shadow)
        opacity = QGraphicsOpacityEffect(outer)
        opacity.setOpacity(1.0)
        outer.setGraphicsEffect(opacity)
        outer._toast_icon = icon  # type: ignore[attr-defined]
        outer._toast_card = card  # type: ignore[attr-defined]
        outer._toast_shadow = shadow  # type: ignore[attr-defined]
        outer._toast_opacity = opacity  # type: ignore[attr-defined]
        self.toasts.append(outer)
        outer.show()
        outer.raise_()
        self._reposition()
        QTimer.singleShot(3200, lambda f=outer: self._fade_out(f))

    def _fade_out(self, frame: QFrame) -> None:
        if frame not in self.toasts:
            return
        try:
            if prefers_reduced_motion():
                self._remove(frame)
                return
            opacity = getattr(frame, "_toast_opacity", None)
            if opacity is None:
                self._remove(frame)
                return
            anim = QPropertyAnimation(opacity, b"opacity", frame)
            anim.setDuration(180)
            anim.setEasingCurve(QEasingCurve.Type.OutCubic)
            anim.setStartValue(float(opacity.opacity()))
            anim.setEndValue(0.0)
            anim.finished.connect(lambda f=frame: self._remove(f))
            frame._toast_fade = anim  # type: ignore[attr-defined]
            anim.start()
        except RuntimeError:
            self._remove(frame)

    def _remove(self, frame: QFrame) -> None:
        if frame in self.toasts:
            self.toasts.remove(frame)
        try:
            frame.hide()
            frame.setParent(None)
            frame.deleteLater()
        except RuntimeError:
            pass
        self._reposition()

    def _anchor_top(self) -> int:
        """Y coordinate where the toast stack must stop (above the composer)."""
        try:
            parent_h = self.parent.height()
            parent_w = self.parent.width()
        except RuntimeError:
            return 0
        zone = getattr(self.parent, "input_zone", None)
        if zone is not None:
            try:
                if zone.isVisible() and zone.height() > 0:
                    return zone.mapTo(self.parent, QPoint(0, 0)).y() - 10
            except RuntimeError:
                pass
        return parent_h - 72

    def _reposition(self) -> None:
        if not self.toasts:
            return
        try:
            parent_w = self.parent.width()
        except RuntimeError:
            return
        widths: list[int] = []
        heights: list[int] = []
        for frame in self.toasts:
            frame.layout().activate()
            frame.adjustSize()
            width = min(340, max(230, frame.sizeHint().width()))
            frame.setFixedWidth(width)
            widths.append(width)
            heights.append(frame.height())
        total = sum(heights) + 8 * max(0, len(heights) - 1)
        y = max(8, self._anchor_top() - total)
        for frame, width, height in zip(self.toasts, widths, heights):
            x = max(8, (parent_w - width) // 2)
            frame.move(QPoint(x, y))
            y += height + 8
            frame.raise_()


class ApprovalCard(QFrame):
    """Permission card shown in the chat for an approval-gated tool call."""

    decided = Signal(str)  # allow_once | allow_session | deny | expired

    def __init__(
        self,
        approval_id: str,
        tool_name: str,
        prompt: str,
        arguments_text: str = "",
        *,
        mandatory: bool = False,
        ttl_seconds: int = 120,
        theme: str = "dark",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.approval_id = str(approval_id)
        self._theme = theme
        self._mandatory = bool(mandatory)
        self._ttl = max(1, int(ttl_seconds))
        self._remaining = self._ttl
        self._resolved = False
        self._decision = ""
        self.setObjectName("approvalCard")
        self.setProperty("state", "pending")
        self.setMaximumWidth(680)
        if self._mandatory:
            self.setToolTip("This tool always asks before it acts.")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 13, 16, 13)
        layout.setSpacing(8)
        head = QHBoxLayout()
        head.setSpacing(8)
        self._icon = icon_label("alert", theme, size=14, color_key="accent")
        head.addWidget(self._icon)
        title = QLabel("Permission needed", self)
        title.setObjectName("approvalTitle")
        head.addWidget(title)
        tool = QLabel(tool_name, self)
        tool.setObjectName("approvalTool")
        head.addWidget(tool)
        head.addStretch(1)
        self.count_label = QLabel(self)
        self.count_label.setObjectName("approvalCount")
        head.addWidget(self.count_label)
        layout.addLayout(head)

        prompt_label = QLabel(prompt, self)
        prompt_label.setObjectName("approvalPrompt")
        prompt_label.setWordWrap(True)
        prompt_label.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(prompt_label)
        if arguments_text:
            args_label = QLabel(arguments_text, self)
            args_label.setObjectName("approvalArgs")
            args_label.setWordWrap(True)
            args_label.setTextFormat(Qt.TextFormat.PlainText)
            args_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            layout.addWidget(args_label)

        actions = QHBoxLayout()
        actions.setSpacing(7)
        self.allow_btn = QPushButton("Allow once", self)
        self.allow_btn.setObjectName("approvalAllow")
        self.always_btn = QPushButton("Always allow", self)
        self.always_btn.setObjectName("approvalAlways")
        self.always_btn.setToolTip("Allow this tool for the rest of this chat")
        self.deny_btn = QPushButton("Deny", self)
        self.deny_btn.setObjectName("approvalDeny")
        for button in (self.allow_btn, self.always_btn, self.deny_btn):
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        if self._mandatory:
            self.always_btn.hide()
        self.allow_btn.clicked.connect(lambda: self._finish("allow_once"))
        self.always_btn.clicked.connect(lambda: self._finish("allow_session"))
        self.deny_btn.clicked.connect(lambda: self._finish("deny"))
        actions.addWidget(self.allow_btn)
        actions.addWidget(self.always_btn)
        actions.addStretch(1)
        actions.addWidget(self.deny_btn)
        layout.addLayout(actions)

        self.note = QLabel(self)
        self.note.setObjectName("approvalNote")
        self.note.hide()
        layout.addWidget(self.note)

        self.progress = QProgressBar(self)
        self.progress.setObjectName("approvalProgress")
        self.progress.setTextVisible(False)
        self.progress.setRange(0, self._ttl)
        self.progress.setFixedHeight(4)
        layout.addWidget(self.progress)

        self._shadow = QGraphicsDropShadowEffect(self)
        self._shadow.setBlurRadius(22)
        self._shadow.setOffset(0, 5)
        self._shadow.setColor(self._shadow_color())
        self.setGraphicsEffect(self._shadow)

        self._update_count()
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    def _shadow_color(self) -> QColor:
        p = palette(self._theme)
        c = qcolor(p["shadow_color"])
        c.setAlpha(80 if self._theme == "dark" else 50)
        return c

    @property
    def resolved(self) -> bool:
        return self._resolved

    @property
    def decision(self) -> str:
        return self._decision

    def set_theme(self, theme: str) -> None:
        self._theme = theme
        try:
            set_label_icon(self._icon, "alert", theme, size=14, color_key="accent")
            self._shadow.setColor(self._shadow_color())
        except RuntimeError:
            pass

    def stop_timer(self) -> None:
        timer = getattr(self, "_timer", None)
        if timer is not None:
            try:
                timer.stop()
            except RuntimeError:
                pass

    def _update_count(self) -> None:
        self.count_label.setText(f"Expires in {self._remaining}s")
        try:
            self.progress.setValue(max(0, int(self._remaining)))
        except RuntimeError:
            pass

    def _tick(self) -> None:
        if self._resolved:
            self.stop_timer()
            return
        self._remaining -= 1
        if self._remaining <= 0:
            try:
                self.progress.setValue(0)
            except RuntimeError:
                pass
            self._finish("expired")
            return
        self._update_count()

    def _finish(self, decision: str) -> None:
        if self._resolved:
            return
        self.settle(decision)
        self.decided.emit(decision)

    def settle(self, decision: str) -> None:
        """Mark the card resolved without emitting a new decision."""
        if self._resolved:
            return
        self._resolved = True
        self._decision = str(decision or "deny")
        self.stop_timer()
        for button in (self.allow_btn, self.always_btn, self.deny_btn):
            button.setEnabled(False)
            button.hide()
        texts = {
            "allow_once": "Allowed once",
            "allow_session": "Allowed for this chat",
            "deny": "Denied",
            "expired": "Expired — denied",
            "cancelled": "Cancelled — denied",
        }
        self.note.setText(texts.get(self._decision, "Denied"))
        self.note.show()
        self.count_label.setText("Closed")
        try:
            self.progress.setValue(0)
        except RuntimeError:
            pass
        self.setProperty("state", self._decision if self._decision in texts else "deny")
        try:
            self.style().unpolish(self)
            self.style().polish(self)
            self.update()
        except RuntimeError:
            pass

    def closeEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        self.stop_timer()
        super().closeEvent(event)


class Veil(QFrame):
    """Full-window overlay shown while the pipeline engine restarts."""

    def __init__(self, parent: QWidget, theme: str = "dark") -> None:
        super().__init__(parent)
        self._theme = theme
        self._total = 0
        self._done = 0
        self._rows: list[tuple[QFrame, QLabel, QLabel, str]] = []
        self.setObjectName("veil")
        self.hide()
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setAlignment(Qt.AlignmentFlag.AlignCenter)
        card = QFrame()
        card.setObjectName("veilCard")
        card.setFixedWidth(390)
        self._card = card
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(24, 22, 24, 22)
        card_layout.setSpacing(6)
        card_layout.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        card_layout.addWidget(MascotWidget(46), 0, Qt.AlignmentFlag.AlignHCenter)
        title = QLabel("Restarting pipeline")
        title.setObjectName("veilTitle")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        card_layout.addWidget(title)
        self.subtitle = QLabel(
            "Hippo is applying your configuration.\nThis only takes a moment."
        )
        self.subtitle.setObjectName("veilSub")
        self.subtitle.setAlignment(Qt.AlignmentFlag.AlignCenter)
        card_layout.addWidget(self.subtitle)

        progress_row = QHBoxLayout()
        progress_row.setContentsMargins(0, 10, 0, 2)
        progress_row.setSpacing(8)
        self.progress = QProgressBar(card)
        self.progress.setObjectName("veilProgress")
        self.progress.setTextVisible(False)
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        self.progress.setFixedHeight(6)
        progress_row.addWidget(self.progress, 1)
        self.counter = QLabel("0 / 0", card)
        self.counter.setObjectName("veilCount")
        progress_row.addWidget(self.counter)
        card_layout.addLayout(progress_row)

        self.steps_layout = QVBoxLayout()
        self.steps_layout.setContentsMargins(0, 4, 0, 0)
        self.steps_layout.setSpacing(4)
        card_layout.addLayout(self.steps_layout)
        outer.addWidget(card, 0, Qt.AlignmentFlag.AlignCenter)

        self._shadow = QGraphicsDropShadowEffect(card)
        self._shadow.setBlurRadius(38)
        self._shadow.setOffset(0, 12)
        self._shadow.setColor(self._shadow_color())
        card.setGraphicsEffect(self._shadow)

    def _shadow_color(self) -> QColor:
        c = QColor(palette(self._theme)["shadow_color"])
        c.setAlpha(150 if self._theme == "dark" else 70)
        return c

    def set_theme(self, theme: str) -> None:
        self._theme = theme
        try:
            self._shadow.setColor(self._shadow_color())
            p = palette(self._theme)
            for index, (row, icon, label, _step) in enumerate(self._rows):
                done = label.property("done") == "true"
                if done:
                    icon.setPixmap(icon_pixmap("check_circle", p["green"], 14))
                else:
                    active = row.property("active") == "true"
                    icon.setText("\u25cb")
                    icon.setStyleSheet(
                        "background: transparent; border: none; color: "
                        + (p["accent"] if active else p["text_faint"])
                        + "; font-size: 12px;"
                    )
        except RuntimeError:
            pass

    def begin(self, steps: list[str]) -> None:
        clear_layout(self.steps_layout)
        self._rows = []
        self._total = len(steps)
        self._done = 0
        p = palette(self._theme)
        for index, step in enumerate(steps):
            row = QFrame()
            row.setObjectName("veilStepRow")
            row.setProperty("active", "true" if index == 0 else "false")
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(8, 5, 8, 5)
            row_layout.setSpacing(8)
            icon = QLabel("\u25cb")
            icon.setFixedSize(16, 16)
            icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
            icon.setStyleSheet(
                "background: transparent; border: none; color: "
                + (p["accent"] if index == 0 else p["text_faint"])
                + "; font-size: 12px;"
            )
            label = QLabel(step, row)
            label.setObjectName("veilStep")
            label.setWordWrap(True)
            row_layout.addWidget(icon)
            row_layout.addWidget(label, 1)
            self.steps_layout.addWidget(row)
            self._rows.append((row, icon, label, step))
        self.progress.setRange(0, max(1, self._total))
        self.progress.setValue(0)
        self.counter.setText(f"0 / {self._total}")
        self.show()
        self.raise_()

    def mark_done(self, index: int) -> None:
        if index < 0 or index >= len(self._rows):
            return
        p = palette(self._theme)
        row, icon, label, _step = self._rows[index]
        _set_prop(row, "active", "false")
        icon.setText("")
        icon.setPixmap(icon_pixmap("check_circle", p["green"], 14))
        _set_prop(label, "done", "true")
        self._done = max(self._done, index + 1)
        self.progress.setValue(min(self._done, max(1, self._total)))
        self.counter.setText(f"{self._done} / {self._total}")
        next_index = index + 1
        if next_index < len(self._rows):
            next_row, next_icon, _next_label, _next_step = self._rows[next_index]
            _set_prop(next_row, "active", "true")
            next_icon.setStyleSheet(
                f"background: transparent; border: none; color: {p['accent']}; font-size: 12px;"
            )


class ThemedDialog(QDialog):
    """Small themed modal used for confirms and single-line prompts."""

    def __init__(
        self,
        parent: QWidget | None,
        title: str,
        message: str = "",
        *,
        confirm_label: str = "Confirm",
        cancel_label: str = "Cancel",
        danger: bool = False,
        prompt: bool = False,
        text: str = "",
        placeholder: str = "",
    ) -> None:
        super().__init__(parent)
        host = parent.window() if parent is not None else None
        self.setObjectName("overlayDialog")
        self.setWindowFlags(
            Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setModal(True)
        if host is not None:
            self.setParent(host)
            origin = host.mapToGlobal(QPoint(0, 0))
            self.setGeometry(origin.x(), origin.y(), host.width(), host.height())
        else:
            self.resize(480, 260)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        backdrop = QFrame(self)
        backdrop.setObjectName("modalBackdrop")
        outer.addWidget(backdrop)
        backdrop_layout = QVBoxLayout(backdrop)
        backdrop_layout.setContentsMargins(24, 24, 24, 24)
        backdrop_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        card = QFrame(backdrop)
        card.setObjectName("modal")
        card.setFixedWidth(420)
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(24, 22, 24, 18)
        card_layout.setSpacing(12)

        title_label = QLabel(title, card)
        title_label.setObjectName("modalTitle")
        title_label.setWordWrap(True)
        card_layout.addWidget(title_label)

        if message:
            msg_label = QLabel(message, card)
            msg_label.setObjectName("modalLabel")
            msg_label.setWordWrap(True)
            msg_label.setTextFormat(Qt.TextFormat.PlainText)
            card_layout.addWidget(msg_label)

        self.input: QLineEdit | None = None
        if prompt:
            self.input = QLineEdit(card)
            self.input.setText(text)
            self.input.setPlaceholderText(placeholder)
            self.input.setSelectAllOnFocus(True)
            card_layout.addWidget(self.input)

        divider = QFrame(card)
        divider.setObjectName("hsep")
        divider.setFixedHeight(1)
        card_layout.addWidget(divider)

        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, 2, 0, 0)
        buttons.setSpacing(8)
        buttons.addStretch(1)
        self.cancel_btn = QPushButton(cancel_label, card)
        self.cancel_btn.setObjectName("cancelBtn")
        self.cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cancel_btn.clicked.connect(self.reject)
        buttons.addWidget(self.cancel_btn)
        self.confirm_btn = QPushButton(confirm_label, card)
        self.confirm_btn.setObjectName("dangerBtn" if danger else "modalPrimary")
        self.confirm_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.confirm_btn.clicked.connect(self.accept)
        buttons.addWidget(self.confirm_btn)
        card_layout.addLayout(buttons)
        backdrop_layout.addWidget(card)

        shadow = QGraphicsDropShadowEffect(card)
        shadow.setBlurRadius(40)
        shadow.setOffset(0, 12)
        p = palette("dark")
        color = qcolor(p["shadow_color"])
        color.setAlpha(130)
        shadow.setColor(color)
        card.setGraphicsEffect(shadow)

        if self.input is not None:
            self.input.returnPressed.connect(self.accept)
            self.input.setFocus()
        else:
            self.cancel_btn.setFocus()

    @classmethod
    def confirm(
        cls,
        parent: QWidget | None,
        title: str,
        message: str,
        *,
        confirm_label: str = "Confirm",
        cancel_label: str = "Cancel",
        danger: bool = True,
    ) -> bool:
        dialog = cls(
            parent,
            title,
            message,
            confirm_label=confirm_label,
            cancel_label=cancel_label,
            danger=danger,
        )
        return dialog.exec() == QDialog.DialogCode.Accepted

    @classmethod
    def prompt(
        cls,
        parent: QWidget | None,
        title: str,
        message: str,
        *,
        text: str = "",
        placeholder: str = "",
        confirm_label: str = "Save",
    ) -> str | None:
        dialog = cls(
            parent,
            title,
            message,
            confirm_label=confirm_label,
            prompt=True,
            text=text,
            placeholder=placeholder,
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        return dialog.input.text().strip() if dialog.input is not None else None


class ElidedLabel(QLabel):
    """Single-line QLabel that elides to its real width without expanding layouts."""

    def __init__(
        self,
        text: str = "",
        parent: QWidget | None = None,
        *,
        mode: Qt.TextElideMode = Qt.TextElideMode.ElideRight,
    ) -> None:
        super().__init__("", parent)
        self._full_text = str(text or "")
        self._mode = mode
        self._custom_tooltip: str | None = None
        self.setWordWrap(False)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(0)
        self._apply_elide()

    def setText(self, text: str) -> None:  # type: ignore[override]
        self._full_text = str(text or "")
        self._apply_elide()

    def setToolTip(self, tooltip: str) -> None:  # type: ignore[override]
        self._custom_tooltip = str(tooltip or "")
        super().setToolTip(self._custom_tooltip)

    def full_text(self) -> str:
        return self._full_text

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(0, self.fontMetrics().height() + 2)

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(0, self.fontMetrics().height() + 2)

    def resizeEvent(self, event: Any) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._apply_elide()

    def _apply_elide(self) -> None:
        available = max(0, self.contentsRect().width())
        if available > 0:
            elided = self.fontMetrics().elidedText(self._full_text, self._mode, available)
        else:
            elided = self._full_text
        super().setText(elided)
        if self._custom_tooltip is None:
            super().setToolTip(
                self._full_text if available > 0 and elided != self._full_text else ""
            )
