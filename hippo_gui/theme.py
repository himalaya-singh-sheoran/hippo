"""Warm cream/amber visual theme, SVG icons and the Hippo mascot."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import QByteArray, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

DARK: dict[str, str] = {
    # Exact tokens from new_ui_sample/src/index.css (.dark)
    "page": "#0c0a08",
    "bg": "#14110e",
    "bg_deep": "#110e0b",
    "panel": "#1a1612",
    "panel_2": "#211c17",
    "card": "#211c17",
    "hover": "#29231d",
    "elev": "#26201a",
    "input_bg": "#181410",
    "surface_glass": "rgba(26,22,18,219)",
    # Hairlines and window chrome
    "border": "#332c24",
    "border_soft": "#27211b",
    "border_strong": "#433a30",
    "win_border": "#332c24",
    # Warm amber accent
    "accent": "#ec8f34",
    "accent_2": "#f4b76e",
    "accent_text": "#f3b56c",
    "accent_dim": "rgba(236,143,52,36)",
    "accent_dim_solid": "#332619",
    "accent_border": "rgba(236,143,52,107)",
    "active_bg": "rgba(236,143,52,33)",
    "amber_glow": "rgba(236,143,52,71)",
    "selection_bg": "#4d3822",
    "toggle_off_bg": "#2e2822",
    "toggle_off_border": "#5b5145",
    "toggle_thumb": "#ffffff",
    # Bubbles and avatars
    "user_bubble": "#302418",
    "user_border": "#443424",
    "avatar_bg": "#292017",
    "avatar_border": "#453625",
    # Text
    "text": "#f1ebe0",
    "text_dim": "#bab0a0",
    "text_faint": "#8a8070",
    # Semantic colors
    "green": "#8ac48c",
    "green_dim": "rgba(138,196,140,36)",
    "red": "#e58875",
    "red_dim": "rgba(229,136,117,36)",
    # Code
    "code_bg": "#18130f",
    "code_head": "#201a14",
    "code_text": "#e2d9c9",
    "kw": "#ee9c56",
    "fn": "#7dc7be",
    "num": "#f0c07c",
    "cm": "#7f7568",
    "str": "#a4cc8e",
    # Buttons and overlays
    "send_a": "#f29a3e",
    "send_b": "#df7d1e",
    "send_hover_a": "#f6a650",
    "send_hover_b": "#e8872a",
    "send_text": "#ffffff",
    "disabled_bg": "#28221c",
    "disabled_text": "#7a7062",
    "muted": "#8a8070",
    "modal_overlay": "rgba(8,6,4,163)",
    "shadow_color": "#000000",
}

LIGHT: dict[str, str] = {
    # Exact tokens from new_ui_sample/src/index.css (:root)
    "page": "#ede9e1",
    "bg": "#ffffff",
    "bg_deep": "#f8f6f2",
    "panel": "#f5f2ec",
    "panel_2": "#efebe3",
    "card": "#fbf9f6",
    "hover": "#ede8df",
    "elev": "#ffffff",
    "input_bg": "#ffffff",
    "surface_glass": "rgba(255,255,255,224)",
    # Hairlines and window chrome
    "border": "#dfd8cb",
    "border_soft": "#eae4d9",
    "border_strong": "#cfc6b6",
    "win_border": "#dfd8cb",
    # High-contrast amber accent
    "accent": "#d47218",
    "accent_2": "#b85f0e",
    "accent_text": "#aa580e",
    "accent_dim": "rgba(212,114,24,28)",
    "accent_dim_solid": "#f6eadc",
    "accent_border": "rgba(212,114,24,92)",
    "active_bg": "#f6eadc",
    "amber_glow": "rgba(212,114,24,51)",
    "selection_bg": "#f0d4b9",      # with #241f18 ink = 11.54:1 contrast
    "toggle_off_bg": "#e2dbd0",
    "toggle_off_border": "#8d806f", # 3.85:1 against #ffffff
    "toggle_thumb": "#ffffff",
    # Bubbles and avatars
    "user_bubble": "#f7ece0",
    "user_border": "#ead5bc",
    "avatar_bg": "#fdf1e2",
    "avatar_border": "#ecd7bc",
    # Text
    "text": "#241f18",
    "text_dim": "#5e5548",
    "text_faint": "#847a6b",
    # Semantic colors
    "green": "#2f7d41",
    "green_dim": "rgba(47,125,65,28)",
    "red": "#bf4d3a",
    "red_dim": "rgba(191,77,58,28)",
    # Code
    "code_bg": "#f8f5ef",
    "code_head": "#f0ebe2",
    "code_text": "#3a3126",
    "kw": "#b45309",
    "fn": "#0f766e",
    "num": "#b45309",
    "cm": "#8c8273",
    "str": "#3f6f3b",
    # Buttons and overlays
    # Accessible primary button gradient (#ffffff on #b85b0c = 4.63:1, #9c4b08 = 6.13:1)
    "send_a": "#b85b0c",
    "send_b": "#9c4b08",
    "send_hover_a": "#9c4b08",
    "send_hover_b": "#853f06",
    "send_text": "#ffffff",
    "disabled_bg": "#e7e1d6",
    "disabled_text": "#8c8273",
    "muted": "#847a6b",
    "modal_overlay": "rgba(20,17,14,89)",
    "shadow_color": "#241f18",
}

MASCOT_BODY = """
    <path d="M7 20 L5 5 L19 11 Z" fill="#e8873c"/>
    <path d="M41 20 L43 5 L29 11 Z" fill="#e8873c"/>
    <path d="M9.6 16.6 L8.6 9.2 L15.2 12.1 Z" fill="#f2a6a0"/>
    <path d="M38.4 16.6 L39.4 9.2 L32.8 12.1 Z" fill="#f2a6a0"/>
    <ellipse cx="24" cy="26" rx="16.5" ry="14.5" fill="#e8873c"/>
    <path d="M24 11.5 C20.6 17 20.6 21.8 24 24.4 C27.4 21.8 27.4 17 24 11.5 Z" fill="#fdf3e7"/>
    <ellipse cx="24" cy="32.5" rx="10.5" ry="8" fill="#fdf3e7"/>
    <g stroke="#c96f28" stroke-width="1.6" stroke-linecap="round">
      <line x1="11.5" y1="16" x2="15" y2="18"/>
      <line x1="36.5" y1="16" x2="33" y2="18"/>
    </g>
    <ellipse cx="17" cy="24.5" rx="2.2" ry="2.7" fill="#3a2008"/>
    <ellipse cx="31" cy="24.5" rx="2.2" ry="2.7" fill="#3a2008"/>
    <circle cx="17.8" cy="23.6" r=".7" fill="#fff"/>
    <circle cx="31.8" cy="23.6" r=".7" fill="#fff"/>
    <path d="M22.4 29.4 h3.2 L24 31.7 Z" fill="#e0796a"/>
    <path d="M24 31.7 v1.3 M24 33 q-1.7 1.8 -3.5 .6 M24 33 q1.7 1.8 3.5 .6" stroke="#c98d5f" stroke-width="1.1" fill="none" stroke-linecap="round"/>
    <g stroke="#f7e3cc" stroke-width="1" stroke-linecap="round" opacity=".85">
      <line x1="3" y1="28.5" x2="12.5" y2="29.5"/>
      <line x1="3.5" y1="32.5" x2="12.5" y2="32"/>
      <line x1="45" y1="28.5" x2="35.5" y2="29.5"/>
      <line x1="44.5" y1="32.5" x2="35.5" y2="32"/>
    </g>
"""

# Inline 24x24 icon drawings (stroke defaults are supplied by the wrapper).
ICONS: dict[str, str] = {
    "search": '<circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/>',
    "sort": '<line x1="4" y1="6" x2="20" y2="6"/><line x1="4" y1="12" x2="14" y2="12"/><line x1="4" y1="18" x2="8" y2="18"/>',
    "mic": '<path d="M12 15a3 3 0 0 0 3-3V6a3 3 0 1 0-6 0v6a3 3 0 0 0 3 3Z"/><path d="M19 10v2a7 7 0 0 1-14 0v-2"/><line x1="12" y1="19" x2="12" y2="22"/>',
    "bolt": '<polygon points="13 2 3 14 12 14 11 22 21 10 12 10"/>',
    "attach": '<path d="M21.44 11.05l-9.19 9.19a6 6 0 0 1-8.49-8.49l9.19-9.19a4 4 0 0 1 5.66 5.66l-9.2 9.19a2 2 0 0 1-2.83-2.83l8.49-8.48"/>',
    "send": '<polygon points="5 3 19 12 5 21"/>',
    "gear": '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1Z"/>',
    "sliders": '<line x1="4" y1="21" x2="4" y2="14"/><line x1="4" y1="10" x2="4" y2="3"/><line x1="12" y1="21" x2="12" y2="12"/><line x1="12" y1="8" x2="12" y2="1"/><line x1="20" y1="21" x2="20" y2="16"/><line x1="20" y1="12" x2="20" y2="1"/><line x1="1" y1="14" x2="7" y2="14"/><line x1="9" y1="8" x2="15" y2="8"/><line x1="17" y1="16" x2="23" y2="16"/>',
    "sun": '<circle cx="12" cy="12" r="4"/><line x1="12" y1="2" x2="12" y2="5"/><line x1="12" y1="19" x2="12" y2="22"/><line x1="2" y1="12" x2="5" y2="12"/><line x1="19" y1="12" x2="22" y2="12"/><line x1="4.9" y1="4.9" x2="7" y2="7"/><line x1="17" y1="17" x2="19.1" y2="19.1"/><line x1="4.9" y1="19.1" x2="7" y2="17"/><line x1="17" y1="7" x2="19.1" y2="4.9"/>',
    "moon": '<path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/>',
    "minimize": '<line x1="4" y1="12" x2="20" y2="12"/>',
    "maximize": '<rect x="5" y="5" width="14" height="14" rx="2"/>',
    "restore": '<rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2"/>',
    "close": '<line x1="5" y1="5" x2="19" y2="19"/><line x1="19" y1="5" x2="5" y2="19"/>',
    "pencil": '<path d="M12 20h9"/><path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/>',
    "star": '<polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/>',
    "trash": '<polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/><line x1="10" y1="11" x2="10" y2="17"/><line x1="14" y1="11" x2="14" y2="17"/>',
    "voice": '<path d="M12 15a3 3 0 0 0 3-3V6a3 3 0 1 0-6 0v6a3 3 0 0 0 3 3Z"/><path d="M19 10v2a7 7 0 0 1-14 0v-2"/><line x1="12" y1="19" x2="12" y2="22"/>',
    "text": '<path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2Z"/>',
    "file": '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8Z"/><path d="M14 2v6h6"/>',
    "folder": '<path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2Z"/>',
    "folder_open": '<path d="m6 14 1.45-2.9A2 2 0 0 1 9.24 10H20a2 2 0 0 1 1.94 2.5l-1.55 6a2 2 0 0 1-1.94 1.5H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h3.93a2 2 0 0 1 1.66.9l.82 1.2a2 2 0 0 0 1.66.9H18a2 2 0 0 1 2 2v2"/>',
    "image": '<rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8.5" cy="8.5" r="1.5"/><path d="M21 15l-5-5L5 21"/>',
    "audio": '<polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/>',
    "copy": '<rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>',
    "refresh": '<polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/>',
    "back": '<line x1="19" y1="12" x2="5" y2="12"/><polyline points="12 19 5 12 12 5"/>',
    "chevron": '<polyline points="6 9 12 15 18 9"/>',
    "chevron_left": '<polyline points="15 6 9 12 15 18"/>',
    "chevron_right": '<polyline points="9 6 15 12 9 18"/>',
    "arrow_right": '<line x1="5" y1="12" x2="19" y2="12"/><polyline points="12 5 19 12 12 19"/>',
    "chip": '<rect x="4" y="4" width="16" height="16" rx="2"/><rect x="9" y="9" width="6" height="6"/><line x1="9" y1="1" x2="9" y2="4"/><line x1="15" y1="1" x2="15" y2="4"/><line x1="9" y1="20" x2="9" y2="23"/><line x1="15" y1="20" x2="15" y2="23"/><line x1="20" y1="9" x2="23" y2="9"/><line x1="20" y1="14" x2="23" y2="14"/><line x1="1" y1="9" x2="4" y2="9"/><line x1="1" y1="14" x2="4" y2="14"/>',
    "pipeline": '<circle cx="5" cy="6" r="2"/><circle cx="19" cy="18" r="2"/><path d="M7 6h6a4 4 0 0 1 4 4v6"/><path d="M5 8v4a4 4 0 0 0 4 4h6"/>',
    "wrench": '<path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z"/>',
    "book": '<path d="M2 3h6a4 4 0 0 1 4 4v14a3 3 0 0 0-3-3H2z"/><path d="M22 3h-6a4 4 0 0 0-4 4v14a3 3 0 0 1 3-3h7z"/>',
    "brain": '<path d="M9.5 2A2.5 2.5 0 0 1 12 4.5v15a2.5 2.5 0 0 1-4.96.44A2.5 2.5 0 0 1 4.5 17.38a2.5 2.5 0 0 1-1.42-4.24A2.5 2.5 0 0 1 3.5 8.6a2.5 2.5 0 0 1 3.4-3.19A2.5 2.5 0 0 1 9.5 2Z"/><path d="M14.5 2A2.5 2.5 0 0 0 12 4.5v15a2.5 2.5 0 0 0 4.96.44 2.5 2.5 0 0 0 2.54-3.56 2.5 2.5 0 0 0 1.42-4.24 2.5 2.5 0 0 0 .58-4.54 2.5 2.5 0 0 0-3.4-3.19A2.5 2.5 0 0 0 14.5 2Z"/>',
    "engine": '<ellipse cx="12" cy="5" rx="9" ry="3"/><path d="M21 12c0 1.66-4 3-9 3s-9-1.34-9-3"/><path d="M3 5v14c0 1.66 4 3 9 3s9-1.34 9-3V5"/>',
    "database": '<ellipse cx="12" cy="5" rx="9" ry="3"/><path d="M3 5v14c0 1.66 4 3 9 3s9-1.34 9-3V5"/><path d="M3 12c0 1.66 4 3 9 3s9-1.34 9-3"/>',
    "info": '<circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/>',
    "plus": '<line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/>',
    "check": '<polyline points="20 6 9 17 4 12"/>',
    "check_circle": '<circle cx="12" cy="12" r="10"/><polyline points="8 12.5 11 15.5 16 9.5"/>',
    "x_circle": '<circle cx="12" cy="12" r="10"/><line x1="15" y1="9" x2="9" y2="15"/><line x1="9" y1="9" x2="15" y2="15"/>',
    "clock": '<circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/>',
    "alert": '<path d="M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/>',
    "wifi": '<path d="M5 12.55a11 11 0 0 1 14.08 0"/><path d="M1.42 9a16 16 0 0 1 21.16 0"/><path d="M8.53 16.11a6 6 0 0 1 6.95 0"/><line x1="12" y1="20" x2="12.01" y2="20"/>',
    "heart": '<path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78l1.06 1.06L12 21.23l7.78-7.78 1.06-1.06a5.5 5.5 0 0 0 0-7.78z"/>',
    "offline": '<path d="M1 1l22 22"/><path d="M16.72 11.06A10.94 10.94 0 0 1 19 12.55"/><path d="M5 12.55a10.94 10.94 0 0 1 5.17-2.39"/><path d="M10.71 5.05A16 16 0 0 1 22.58 9"/><path d="M1.42 9a15.91 15.91 0 0 1 4.7-2.88"/><path d="M8.53 16.11a6 6 0 0 1 6.95 0"/><line x1="12" y1="20" x2="12.01" y2="20"/>',
    "monitor": '<rect x="2" y="3" width="20" height="14" rx="2"/><line x1="8" y1="21" x2="16" y2="21"/><line x1="12" y1="17" x2="12" y2="21"/>',
    "plug": '<path d="M12 22v-5"/><path d="M9 8V2"/><path d="M15 8V2"/><path d="M18 8v5a4 4 0 0 1-4 4h-4a4 4 0 0 1-4-4V8Z"/>',
    # ---- added icons (Feather / Lucide stroke style) ----
    "more": '<circle cx="5" cy="12" r="1.4"/><circle cx="12" cy="12" r="1.4"/><circle cx="19" cy="12" r="1.4"/>',
    "stop": '<rect x="6" y="6" width="12" height="12" rx="2.5"/>',
    "sidebar": '<rect x="3" y="4" width="18" height="16" rx="2"/><line x1="9" y1="4" x2="9" y2="20"/>',
    "external": '<path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/>',
    "terminal": '<polyline points="4 17 10 11 4 5"/><line x1="12" y1="19" x2="20" y2="19"/>',
    "shield": '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/>',
    "sparkles": '<path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9Z"/><path d="M19 15l.8 2.2L22 18l-2.2.8L19 21l-.8-2.2L16 18l2.2-.8Z"/>',
    "globe": '<circle cx="12" cy="12" r="10"/><line x1="2" y1="12" x2="22" y2="12"/><path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"/>',
    "cpu": '<rect x="4" y="4" width="16" height="16" rx="2"/><rect x="9" y="9" width="6" height="6"/><line x1="9" y1="1" x2="9" y2="4"/><line x1="15" y1="1" x2="15" y2="4"/><line x1="9" y1="20" x2="9" y2="23"/><line x1="15" y1="20" x2="15" y2="23"/><line x1="20" y1="9" x2="23" y2="9"/><line x1="20" y1="14" x2="23" y2="14"/><line x1="1" y1="9" x2="4" y2="9"/><line x1="1" y1="14" x2="4" y2="14"/>',
    "mail": '<rect x="2" y="4" width="20" height="16" rx="2"/><path d="m22 7-8.97 5.7a1.94 1.94 0 0 1-2.06 0L2 7"/>',
    "volume": '<polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><path d="M15.54 8.46a5 5 0 0 1 0 7.07"/><path d="M19.07 4.93a10 10 0 0 1 0 14.14"/>',
    "eye": '<path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/>',
    "eye_off": '<path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94"/><path d="M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19"/><path d="M14.12 14.12a3 3 0 1 1-4.24-4.24"/><line x1="1" y1="1" x2="23" y2="23"/>',
    "trash_sm": '<polyline points="4 7 6 7 20 7"/><path d="M18 7v13a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2V7m3 0V5a2 2 0 0 1 2-2h2a2 2 0 0 1 2 2v2"/><line x1="10" y1="11" x2="10" y2="17"/><line x1="14" y1="11" x2="14" y2="17"/>',
    "keyboard": '<rect x="2" y="5" width="20" height="14" rx="2"/><line x1="6" y1="9" x2="6.01" y2="9"/><line x1="10" y1="9" x2="10.01" y2="9"/><line x1="14" y1="9" x2="14.01" y2="9"/><line x1="18" y1="9" x2="18.01" y2="9"/><line x1="6" y1="13" x2="6.01" y2="13"/><line x1="18" y1="13" x2="18.01" y2="13"/><line x1="9" y1="15" x2="15" y2="15"/>',
    # ---- mockup-specific lucide icons ----
    "arrow_up": '<line x1="12" y1="19" x2="12" y2="5"/><polyline points="5 12 12 5 19 12"/>',
    "arrow_down": '<line x1="12" y1="5" x2="12" y2="19"/><polyline points="19 12 12 19 5 12"/>',
    "activity": '<polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/>',
    "layers": '<polygon points="12 2 2 7 12 12 22 7 12 2"/><polyline points="2 17 12 22 22 17"/><polyline points="2 12 12 17 22 12"/>',
    "wallet": '<path d="M19 7V4a1 1 0 0 0-1-1H5a2 2 0 0 0 0 4h15a1 1 0 0 1 1 1v4h-3a2 2 0 0 0 0 4h3a1 1 0 0 0 1-1v-2a1 1 0 0 0-1-1"/><path d="M3 5v14a2 2 0 0 0 2 2h15a1 1 0 0 0 1-1v-4"/>',
    "code": '<polyline points="16 18 22 12 16 6"/><polyline points="8 6 2 12 8 18"/>',
    "corner_left_up": '<polyline points="9 14 4 9 9 4"/><path d="M20 20v-7a4 4 0 0 0-4-4H4"/>',
    "panel_left": '<rect x="3" y="4" width="18" height="16" rx="2"/><line x1="9" y1="4" x2="9" y2="20"/>',
    "file_text": '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8Z"/><path d="M14 2v6h6"/><line x1="16" y1="13" x2="8" y2="13"/><line x1="16" y1="17" x2="8" y2="17"/><line x1="10" y1="9" x2="8" y2="9"/>',
}


def palette(theme: str) -> dict[str, str]:
    return LIGHT if str(theme).lower() == "light" else DARK


def _render_svg(svg: str, size: int, dpr: int = 3) -> QPixmap:
    renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
    pixmap = QPixmap(max(1, int(size * dpr)), max(1, int(size * dpr)))
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    renderer.render(painter)
    painter.end()
    pixmap.setDevicePixelRatio(float(dpr))
    return pixmap


def mascot_pixmap(size: int, dpr: int = 3) -> QPixmap:
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 48 48">'
        + MASCOT_BODY
        + "</svg>"
    )
    return _render_svg(svg, size, dpr)


def qcolor(value: str) -> QColor:
    """Parse palette colours: #hex, named, and CSS rgba(r,g,b,a) (alpha 0-1 or 0-255)."""
    text = str(value or "").strip()
    if text.startswith("rgba(") and text.endswith(")"):
        parts = [p.strip() for p in text[5:-1].split(",")]
        if len(parts) == 4:
            try:
                r, g, b = (int(float(p)) for p in parts[:3])
                alpha_raw = float(parts[3])
                alpha = alpha_raw * 255.0 if alpha_raw <= 1.0 else alpha_raw
                color = QColor(r, g, b)
                color.setAlpha(max(0, min(255, int(round(alpha)))))
                return color
            except (TypeError, ValueError):
                pass
    return QColor(text)


def icon_pixmap(
    name: str,
    color: str,
    size: int = 16,
    *,
    stroke_width: float = 1.85,
    fill: bool = False,
    dpr: int = 3,
) -> QPixmap:
    body = ICONS.get(name, ICONS["info"])
    if fill:
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" '
            f'fill="{color}" stroke="none">{body}</svg>'
        )
    else:
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" '
            f'fill="none" stroke="{color}" stroke-width="{stroke_width}" '
            f'stroke-linecap="round" stroke-linejoin="round">{body}</svg>'
        )
    return _render_svg(svg, size, dpr)


def icon(name: str, color: str, size: int = 16, **kwargs: Any) -> QIcon:
    return QIcon(icon_pixmap(name, color, size, **kwargs))


def build_stylesheet(theme: str) -> str:
    p = palette(theme)
    send_a = p["send_a"]
    send_b = p["send_b"]
    send_hover_a = p["send_hover_a"]
    send_hover_b = p["send_hover_b"]
    sans = '"DM Sans", "Segoe UI Variable Text", "Segoe UI", sans-serif'
    display = '"Plus Jakarta Sans", "Segoe UI Variable Display", "Segoe UI", sans-serif'
    mono = '"JetBrains Mono", "Cascadia Code", "Consolas", monospace'
    return f"""
* {{
    font-family: {sans};
    color: {p['text']};
}}
QWidget {{
    background: transparent;
    font-size: 12px;
}}
QPlainTextEdit, QTextEdit, QLineEdit, QAbstractItemView {{
    selection-background-color: {p['selection_bg']};
    selection-color: {p['text']};
}}
QToolTip {{
    background: {p['elev']};
    color: {p['text']};
    border: 1px solid {p['border_strong']};
    padding: 5px 9px;
    border-radius: 7px;
    font-size: 11px;
}}
QFrame#appFrame {{
    background: {p['bg']};
    border: 1px solid {p['win_border']};
    border-radius: 12px;
}}
QFrame#appFrame[maximized="true"] {{
    border: none;
    border-radius: 0px;
}}
QFrame#appFrame[maximized="true"] QFrame#titlebar {{
    border-top-left-radius: 0px;
    border-top-right-radius: 0px;
}}
QFrame#appFrame[maximized="true"] QFrame#sidebar {{
    border-bottom-left-radius: 0px;
}}
QFrame#titlebar {{
    background: {p['panel']};
    border: none;
    border-bottom: 1px solid {p['border_soft']};
    border-top-left-radius: 12px;
    border-top-right-radius: 12px;
}}
QLabel#titleBrand {{
    font-size: 12px; font-weight: 600; color: {p['text_dim']};
    background: transparent; border: none;
}}
QLabel#titleCrumb {{
    font-size: 11.5px; color: {p['text_faint']};
    background: transparent; border: none;
}}
QLabel#titleSep {{
    font-size: 11px; color: {p['border_strong']};
    background: transparent; border: none;
}}
QFrame#tbDivider {{
    background: {p['border_soft']}; border: none;
    min-width: 1px; max-width: 1px; min-height: 18px; max-height: 18px;
}}
QPushButton#winBtn {{
    width: 38px; height: 28px; border: none; border-radius: 7px;
    color: {p['text_faint']}; font-size: 13px; background: transparent;
}}
QPushButton#winBtn:hover {{ background: {p['hover']}; color: {p['text_dim']}; }}
QPushButton#winClose {{ background: transparent; }}
QPushButton#winClose:hover {{ background: {p['red_dim']}; color: {p['red']}; }}

QFrame#sidebar {{
    background: {p['panel']};
    border: none;
    border-right: 1px solid {p['border_soft']};
    border-bottom-left-radius: 12px;
}}
QLabel#brandTitle {{ font-size: 15px; font-weight: 600; color: {p['text']}; background: transparent; border: none; }}
QLabel#brandVer {{
    font-family: {mono}; font-size: 9.5px; color: {p['text_faint']};
    background: {p['panel_2']}; border: 1px solid {p['border_soft']};
    border-radius: 7px; padding: 1px 5px;
}}
QLabel#brandSub {{ font-size: 10.5px; color: {p['text_faint']}; background: transparent; border: none; }}
QFrame#avatarLg {{
    background: {p['avatar_bg']};
    border: 1px solid {p['avatar_border']};
    border-radius: 18px;
}}
QFrame#avatarMsg {{
    background: {p['avatar_bg']};
    border: 1px solid {p['avatar_border']};
    border-radius: 15px;
}}
QFrame#avatarEmpty {{
    background: {p['avatar_bg']};
    border: 1px solid {p['avatar_border']};
    border-radius: 28px;
}}
QFrame#searchBox {{
    background: {p['input_bg']};
    border: 1px solid {p['border_soft']};
    border-radius: 10px;
}}
QFrame#searchBox[focused="true"] {{ border-color: {p['accent']}; }}
QLineEdit#searchInput {{
    border: none; background: transparent; font-size: 12px; color: {p['text']};
    padding: 0;
}}
QLineEdit#searchInput {{ placeholder-text-color: {p['text_faint']}; }}
QPushButton#iconBtn {{
    width: 26px; height: 26px; border: none; border-radius: 7px;
    background: transparent; padding: 0;
}}
QPushButton#iconBtn:hover {{ background: {p['hover']}; }}
QLabel#sectionHeader {{
    font-size: 9.5px; font-weight: 600; color: {p['text_faint']};
    padding: 8px 6px 4px 6px; background: transparent; border: none;
}}
QFrame#sessionBar {{
    background: {p['accent']}; border: none; border-radius: 1px;
}}
QFrame#sessionItem {{
    border: none; border-radius: 10px;
    background: transparent;
}}
QFrame#sessionItem:hover {{ background: {p['hover']}; }}
QFrame#sessionItem[active="true"] {{ background: {p['active_bg']}; }}
QLabel#sTitle {{ font-size: 12px; font-weight: 500; color: {p['text_dim']}; background: transparent; border: none; }}
QFrame#sessionItem[active="true"] QLabel#sTitle {{ color: {p['text']}; font-weight: 600; }}
QLabel#sMeta {{ font-size: 10.5px; color: {p['muted']}; background: transparent; border: none; }}
QLabel#noResults {{ font-size: 11px; color: {p['text_faint']}; padding: 10px 6px; }}
QLabel#searchAll, QCheckBox#searchAll {{
    font-size: 10.5px; color: {p['text_faint']};
    border: 1px solid {p['border_soft']}; border-radius: 10px;
    padding: 3px 9px; background: transparent; spacing: 0px;
}}
QCheckBox#searchAll::indicator {{ width: 0px; height: 0px; }}
QCheckBox#searchAll:hover {{ color: {p['text_dim']}; border-color: {p['border_strong']}; }}
QCheckBox#searchAll:checked {{
    color: {p['accent_text']}; background: {p['accent_dim']};
    border-color: {p['accent_border']};
}}
QPushButton#newSession {{
    margin: 4px 12px 10px 12px; padding: 9px 12px; border-radius: 10px;
    border: 1px solid {p['accent_border']};
    color: {p['accent_text']}; font-size: 12px; font-weight: 600;
    background: {p['accent_dim']};
}}
QPushButton#newSession:hover {{ background: {p['accent_dim_solid']}; border-color: {p['accent']}; }}
QPushButton#newSession:disabled {{ color: {p['disabled_text']}; background: {p['disabled_bg']}; border-color: {p['border_soft']}; }}
QFrame#pipelineBox {{
    background: {p['panel_2']};
    border: 1px solid {p['border_soft']};
    border-radius: 11px;
}}
QFrame#pipelineBox:hover {{ border-color: {p['accent_border']}; }}
QLabel#pbTitle {{ font-size: 10px; font-weight: 600; color: {p['text_faint']}; background: transparent; border: none; }}
QLabel#pbKey {{ font-size: 10px; font-weight: 600; color: {p['text_faint']}; background: transparent; border: none; }}
QLabel#pbRow {{
    font-size: 11px; color: {p['text_dim']};
    background: transparent; border: none;
}}
QLabel#pbDot {{ background: {p['green']}; border-radius: 3px; }}
QLabel#pbDot[busy="true"] {{ background: {p['accent']}; }}
QLabel#pbDot[bad="true"] {{ background: {p['red']}; }}

/* ---- workspace box and context panel ---- */
QFrame#workspaceBox {{
    background: {p['panel_2']};
    border: 1px solid {p['border_soft']};
    border-radius: 10px;
}}
QFrame#workspaceBox:hover {{
    background: {p['hover']};
    border-color: {p['accent_border']};
}}
QLabel#wsName {{
    font-size: 12px; font-weight: 600; color: {p['text']};
    background: transparent; border: none;
}}
QLabel#wsSub {{
    font-size: 10px; color: {p['text_faint']};
    background: transparent; border: none;
}}
QFrame#contextPanel {{
    background: {p['panel']};
    border: none;
    border-left: 1px solid {p['border_soft']};
}}
QFrame#segTabs {{
    background: {p['panel_2']};
    border: 1px solid {p['border_soft']};
    border-radius: 10px;
}}
QPushButton#ctxTab {{
    border: none; border-radius: 7px; padding: 5px 10px;
    font-size: 11px; color: {p['text_faint']}; background: transparent;
}}
QPushButton#ctxTab:hover {{ background: {p['hover']}; color: {p['text_dim']}; }}
QPushButton#ctxTab[active="true"] {{
    background: {p['accent_dim']}; color: {p['accent_text']}; font-weight: 600;
}}
QLabel#ctxTitle {{
    font-size: 12px; font-weight: 600; color: {p['text']};
    background: transparent; border: none;
}}
QLabel#ctxPath {{
    font-size: 10.5px; color: {p['text_faint']};
    background: transparent; border: none;
}}
QFrame#ctxRow {{ background: transparent; border: none; border-radius: 7px; }}
QFrame#ctxRow:hover {{ background: {p['hover']}; }}
QLabel#ctxName {{
    font-size: 12px; color: {p['text_dim']};
    background: transparent; border: none;
}}
QLabel#ctxMeta {{
    font-size: 10.5px; color: {p['text_faint']};
    background: transparent; border: none;
}}
QLabel#ctxEmpty {{
    font-size: 11px; color: {p['text_faint']};
    background: transparent; border: none; padding: 6px 2px;
}}
QPushButton#ctxBtn {{
    border: 1px solid {p['border_soft']}; border-radius: 8px;
    background: transparent; color: {p['text_dim']};
    font-size: 11px; padding: 6px 10px;
}}
QPushButton#ctxBtn:hover {{
    background: {p['hover']}; border-color: {p['accent_border']}; color: {p['accent_text']};
}}
QPushButton#ctxBtn:disabled {{ color: {p['text_faint']}; }}
QScrollArea#ctxScroll {{ border: none; background: transparent; }}
QScrollArea#ctxScroll > QWidget > QWidget {{ background: transparent; }}
QFrame#metricTile {{
    background: {p['panel_2']};
    border: 1px solid {p['border_soft']};
    border-radius: 10px;
}}
QLabel#metricCaption {{ font-size: 9.5px; font-weight: 600; color: {p['text_faint']}; background: transparent; border: none; }}
QLabel#metricValue {{ font-family: {mono}; font-size: 12px; font-weight: 600; color: {p['text']}; background: transparent; border: none; }}
QFrame#hippoCard {{
    background: {p['accent_dim']};
    border: 1px solid {p['accent_border']};
    border-radius: 9px;
}}
QLabel#hippoCardText {{ font-size: 10.5px; color: {p['accent_text']}; background: transparent; border: none; }}
QProgressBar#budgetBar {{
    background: {p['panel_2']}; border: 1px solid {p['border_soft']}; border-radius: 6px;
    min-height: 14px; max-height: 14px; text-align: center;
    font-family: {mono}; font-size: 9.5px; color: {p['text_dim']};
}}
QProgressBar#budgetBar::chunk {{
    border-radius: 5px;
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 {p['accent']}, stop:1 {p['accent_2']});
}}
QProgressBar#budgetBar[over="true"]::chunk {{ background: {p['red']}; }}

QFrame#tabbar {{
    background: {p['bg']};
    border: none;
    border-bottom: 1px solid {p['border_soft']};
}}
QFrame#statusBanner {{
    background: {p['panel_2']};
    border: none;
    border-bottom: 1px solid {p['red']};
}}
QFrame#statusBanner[kind="busy"] {{ border-bottom-color: {p['accent']}; }}
QLabel#statusBannerText {{
    font-size: 11.5px; color: {p['text']};
    background: transparent; border: none;
}}
QLabel#tabLabel {{ font-size: 12px; color: {p['text_faint']}; }}
QFrame#tabPill {{
    background: transparent; border: 1px solid transparent; border-radius: 9px;
}}
QFrame#tabPill:hover {{ background: {p['hover']}; }}
QFrame#tabPill[active="true"] {{
    background: {p['active_bg']}; border-color: {p['accent_border']};
}}
QPushButton#tabBtn {{
    border: none; border-radius: 8px;
    padding: 0 6px; font-size: 12px; color: {p['text_faint']};
    background: transparent; min-height: 30px; text-align: left;
}}
QPushButton#tabBtn:hover {{ color: {p['text_dim']}; }}
QPushButton#tabBtn[active="true"] {{
    color: {p['accent_text']}; font-weight: 600;
}}
QPushButton#tabClose {{
    border: none; border-radius: 7px; background: transparent; color: {p['text_faint']};
    font-size: 11px; padding: 0; width: 22px; height: 22px;
}}
QPushButton#tabClose:hover {{ background: {p['hover']}; color: {p['text']}; }}
QFrame#tbRight {{ border: none; border-left: 1px solid {p['border_soft']}; }}
QScrollArea#tabsScroll {{ border: none; background: transparent; }}
QScrollArea#tabsScroll > QWidget > QWidget {{ background: transparent; }}
QScrollBar:horizontal {{ height: 0px; background: transparent; }}
QPushButton#tabScrollBtn {{
    border: none; border-radius: 7px; background: transparent;
    color: {p['text_faint']}; padding: 0; width: 24px; height: 28px;
}}
QPushButton#tabScrollBtn:hover {{ background: {p['hover']}; color: {p['text']}; }}

QScrollArea#chatScroll {{ border: none; background: {p['bg']}; }}
QWidget#chatInner {{ background: {p['bg']}; }}
QWidget#chatColumnCenter {{ background: transparent; }}
QLabel#welcomeTitle {{
    font-size: 22px; font-weight: 600; color: {p['text']};
    background: transparent; border: none;
}}
QLabel#welcomeSub {{
    font-size: 12.5px; color: {p['text_dim']};
    background: transparent; border: none;
}}
QFrame#welcomeBadge {{
    background: {p['panel_2']}; border: 1px solid {p['border_soft']};
    border-radius: 12px;
}}
QLabel#welcomeBadgeText {{ font-size: 10.5px; color: {p['text_dim']}; background: transparent; border: none; }}
QFrame#suggestCard {{
    background: {p['panel_2']}; border: 1px solid {p['border_soft']};
    border-radius: 12px;
}}
QFrame#suggestCard:hover {{
    background: {p['card']}; border-color: {p['accent_border']};
}}
QFrame#suggestIconBadge {{
    background: {p['accent_dim']}; border: 1px solid {p['accent_border']};
    border-radius: 9px;
}}
QLabel#suggestTitle {{ font-size: 12px; font-weight: 600; color: {p['text']}; background: transparent; border: none; }}
QLabel#suggestSub {{ font-size: 10.5px; color: {p['text_faint']}; background: transparent; border: none; }}
QFrame#userBubble {{
    background: {p['user_bubble']};
    border: 1px solid {p['user_border']};
    border-top-left-radius: 16px; border-top-right-radius: 16px;
    border-bottom-left-radius: 16px; border-bottom-right-radius: 4px;
}}
QLabel#userText {{ font-size: 13.5px; color: {p['text']}; background: transparent; border: none; }}
QFrame#msgAttach {{
    background: {p['card']};
    border: 1px solid {p['border_soft']};
    border-radius: 9px;
}}
QLabel#msgAttachName {{
    font-size: 11px; color: {p['text']};
    background: transparent; border: none;
}}
QLabel#msgAttachMeta {{
    font-size: 10px; color: {p['text_faint']};
    background: transparent; border: none;
}}
QLabel#aName {{ font-size: 13px; font-weight: 600; color: {p['text']}; background: transparent; border: none; }}
QLabel#aTime {{ font-size: 10.5px; color: {p['muted']}; background: transparent; border: none; }}
QLabel#aBody {{ font-size: 13.5px; color: {p['text']}; background: transparent; border: none; }}
QPushButton#jumpLatest {{
    background: {p['elev']};
    border: 1px solid {p['border']};
    border-radius: 16px;
    padding: 7px 15px;
    font-size: 11px; font-weight: 600; color: {p['text']};
}}
QPushButton#jumpLatest:hover {{
    background: {p['hover']}; border-color: {p['accent_border']}; color: {p['accent_text']};
}}
QLabel#sysPill {{
    font-family: {mono}; font-size: 10px;
    color: {p['text_faint']}; border: 1px solid {p['border_soft']};
    background: {p['panel_2']}; padding: 5px 13px; border-radius: 14px;
}}
QLabel#toolMsg {{ font-size: 11px; color: {p['text_faint']}; background: transparent; border: none; }}
/* ---- grouped activity trace (hippo_gui.progress) ---- */
QWidget#ActivityTrace {{ background: transparent; border: none; }}
QFrame#ActivityTraceHeader {{
    background: transparent;
    border: 1px solid {p['border_soft']};
    border-radius: 8px;
}}
QFrame#ActivityTraceHeader:hover {{ background: {p['hover']}; }}
QLabel#ActivitySummary {{
    font-size: 12px; color: {p['text_dim']};
    background: transparent; border: none;
}}
QLabel#ActivityDuration {{
    font-size: 11px; color: {p['text_faint']};
    background: transparent; border: none;
}}
QPushButton#ActivityChevron {{
    border: none; border-radius: 5px; background: transparent; padding: 0;
}}
QPushButton#ActivityChevron:hover {{ background: {p['hover']}; }}
QPushButton#ActivityChevron:focus {{ border: 1px solid {p['accent_border']}; }}
QWidget#ActivityBody, QWidget#ActivityRows,
QWidget#ActivityStepRow, QWidget#ActivityStepDetailWrap {{
    background: transparent; border: none;
}}
QFrame#ActivityGuide {{ background: {p['border']}; border: none; }}
QFrame#ActivityStepHeader {{
    background: transparent; border: 1px solid transparent; border-radius: 6px;
}}
QFrame#ActivityStepHeader:hover {{ background: {p['hover']}; }}
QFrame#ActivityStepHeader[status="running"] {{
    background: {p['accent_dim']}; border-color: {p['accent_border']};
}}
QFrame#ActivityStepHeader[status="error"] {{
    background: {p['red_dim']}; border-color: {p['red']};
}}
QLabel#ActivityStepLabel {{
    font-size: 12px; color: {p['text_dim']};
    background: transparent; border: none;
}}
QFrame#ActivityStepHeader[status="running"] QLabel#ActivityStepLabel {{ color: {p['text']}; }}
QFrame#ActivityStepHeader[status="error"] QLabel#ActivityStepLabel {{ color: {p['red']}; }}
QLabel#ActivityStepDuration {{
    font-size: 11px; color: {p['text_faint']};
    background: transparent; border: none;
}}
QPlainTextEdit#ActivityStepDetail {{
    background: {p['code_bg']}; color: {p['code_text']};
    border: 1px solid {p['border_soft']}; border-radius: 8px;
    font-size: 11px; padding: 8px 10px;
    selection-background-color: {p['selection_bg']}; selection-color: {p['text']};
}}
QPlainTextEdit#ActivityStepDetail[mono="true"] {{
    font-family: {mono}; font-size: 10.5px;
}}
QLabel#emptyText {{ font-size: 12px; color: {p['text_faint']}; }}
QFrame#codeBlock {{
    background: {p['code_bg']};
    border: 1px solid {p['border_soft']};
    border-radius: 12px;
}}
QFrame#codeHead {{
    background: {p['code_head']};
    border: none;
    border-bottom: 1px solid {p['border_soft']};
    border-top-left-radius: 11px; border-top-right-radius: 11px;
}}
QLabel#codeLang {{
    font-family: {mono}; font-size: 9.5px; font-weight: 600;
    color: {p['accent_text']}; background: {p['accent_dim']};
    border: 1px solid {p['accent_border']}; border-radius: 7px;
    padding: 1px 7px;
}}
QPushButton#copyBtn {{
    border: none; border-radius: 6px; background: transparent;
    color: {p['text_faint']}; font-family: {mono};
    font-size: 10px; padding: 3px 8px;
}}
QPushButton#copyBtn:hover {{ background: {p['hover']}; color: {p['accent_text']}; }}
QPlainTextEdit#codeText {{
    background: {p['code_bg']}; color: {p['code_text']}; border: none;
    font-family: {mono}; font-size: 11.5px;
    padding: 10px 12px; selection-background-color: {p['selection_bg']}; selection-color: {p['text']};
}}

QFrame#inputZone {{
    background: {p['bg']};
    border: none;
}}
QFrame#composer {{
    background: {p['panel_2']};
    border: 1px solid {p['border']};
    border-radius: 18px;
}}
QFrame#composer[focused="true"] {{ border-color: {p['accent']}; }}
QFrame#composer[dragging="true"] {{ border-color: {p['accent']}; background: {p['accent_dim']}; }}
QFrame#attachChip {{
    background: {p['card']};
    border: 1px solid {p['border_soft']};
    border-radius: 9px;
}}
QFrame#attachChip[status="error"] {{ border-color: {p['red']}; }}
QLabel#attachName {{
    font-size: 11px; color: {p['text']};
    background: transparent; border: none;
}}
QLabel#attachMeta {{
    font-size: 10px; color: {p['text_faint']};
    background: transparent; border: none;
}}
QFrame#attachChip[status="error"] QLabel#attachMeta {{ color: {p['red']}; }}
QPushButton#attachAction {{
    border: none; border-radius: 5px; background: transparent;
    color: {p['accent_text']}; font-size: 10px; padding: 2px 5px;
}}
QPushButton#attachAction:hover {{ background: {p['accent_dim']}; }}
QPushButton#attachAction:disabled {{ color: {p['text_faint']}; }}
QWidget#attachBar {{ background: transparent; }}

/* ---- permission cards and tool trace ---- */
QFrame#approvalCard {{
    background: {p['panel_2']};
    border: 1px solid {p['accent_border']};
    border-left: 3px solid {p['accent']};
    border-radius: 12px;
}}
QFrame#approvalCard[state="deny"], QFrame#approvalCard[state="expired"],
QFrame#approvalCard[state="cancelled"] {{
    border-color: {p['border_soft']}; border-left-color: {p['red']};
}}
QFrame#approvalCard[state="allow_once"], QFrame#approvalCard[state="allow_session"] {{
    border-color: {p['border_soft']}; border-left-color: {p['green']};
}}
QLabel#approvalTitle {{ font-size: 12.5px; font-weight: 600; color: {p['text']}; background: transparent; border: none; }}
QLabel#approvalTool {{
    font-family: {mono}; font-size: 10px;
    color: {p['accent_text']}; background: {p['accent_dim']};
    border: 1px solid {p['accent_border']}; border-radius: 7px;
    padding: 1px 7px;
}}
QLabel#approvalCount {{ font-size: 10px; color: {p['text_faint']}; background: transparent; border: none; }}
QLabel#approvalPrompt {{ font-size: 12.5px; color: {p['text']}; background: transparent; border: none; }}
QLabel#approvalArgs {{
    background: {p['code_bg']}; border: 1px solid {p['border_soft']}; border-radius: 8px;
    color: {p['code_text']}; font-family: {mono};
    font-size: 10.5px; padding: 8px 10px;
}}
QLabel#approvalNote {{ font-size: 11px; font-weight: 600; color: {p['accent_text']}; background: transparent; border: none; }}
QProgressBar#approvalProgress {{
    background: {p['border_soft']}; border: none; border-radius: 2px;
    min-height: 4px; max-height: 4px;
}}
QProgressBar#approvalProgress::chunk {{
    border-radius: 2px; background: {p['accent']};
}}
QPushButton#approvalAllow {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 {send_a}, stop:1 {send_b});
    color: {p['send_text']}; border: none; border-radius: 8px;
    font-size: 11.5px; font-weight: 600; padding: 7px 13px;
}}
QPushButton#approvalAllow:hover {{ background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 {send_hover_a}, stop:1 {send_hover_b}); }}
QPushButton#approvalAllow:disabled {{ background: {p['disabled_bg']}; color: {p['disabled_text']}; }}
QPushButton#approvalAlways {{
    border: 1px solid {p['border']}; border-radius: 8px; background: transparent;
    color: {p['text_dim']}; font-size: 11.5px; padding: 7px 11px;
}}
QPushButton#approvalAlways:hover {{ border-color: {p['accent_border']}; color: {p['accent_text']}; background: {p['accent_dim']}; }}
QPushButton#approvalDeny {{
    border: 1px solid transparent; border-radius: 8px; background: transparent;
    color: {p['text_dim']}; font-size: 11.5px; padding: 7px 12px;
}}
QPushButton#approvalDeny:hover {{ border-color: {p['red']}; color: {p['red']}; background: {p['red_dim']}; }}
QFrame#traceRow {{
    background: {p['panel_2']};
    border: 1px solid {p['border_soft']};
    border-radius: 10px;
}}
QFrame#traceRow:hover {{ border-color: {p['border_strong']}; }}
QFrame#traceRow[status="running"] {{ border-color: {p['accent_border']}; background: {p['accent_dim']}; }}
QFrame#traceRow[status="error"], QFrame#traceRow[status="denied"] {{ border-color: {p['red']}; background: {p['red_dim']}; }}
QLabel#traceName {{ font-size: 11.5px; font-weight: 600; color: {p['text']}; background: transparent; border: none; }}
QLabel#traceStatus {{ font-size: 10px; color: {p['muted']}; background: transparent; border: none; }}
QLabel#traceTime {{
    font-family: {mono}; font-size: 9.5px;
    color: {p['muted']}; background: {p['panel']};
    border: 1px solid {p['border_soft']}; border-radius: 7px; padding: 1px 5px;
}}
QLabel#traceArgs {{
    font-family: {mono}; font-size: 10px;
    color: {p['text_dim']}; background: transparent; border: none;
}}
QLabel#traceResult {{ font-size: 10px; color: {p['text_faint']}; background: transparent; border: none; }}
QLabel#traceDetail {{
    font-family: {mono}; font-size: 10px; color: {p['code_text']};
    background: {p['code_bg']}; border: 1px solid {p['border_soft']};
    border-radius: 7px; padding: 6px 8px;
}}
QPushButton#micBtn {{
    width: 36px; height: 36px; border-radius: 18px;
    border: 1.5px solid {p['accent']}; background: {p['accent_dim']};
}}
QPushButton#micBtn:hover {{ background: {p['accent_dim_solid']}; }}
QPushButton#micBtn[paused="true"] {{
    border-color: {p['border']}; background: transparent;
}}
QPushButton#micBtn[muted="true"] {{
    border-color: {p['border_soft']}; background: transparent;
}}
QPushButton#micBtn:disabled {{
    border-color: {p['border_soft']}; background: transparent;
}}
QFrame#listenPill {{
    background: {p['accent_dim']};
    border: 1px solid {p['accent_border']};
    border-radius: 16px;
}}
QLabel#listenLabel {{ font-size: 11px; color: {p['accent_text']}; background: transparent; border: none; }}
QLabel#listenTime {{
    font-family: {mono}; font-size: 10px;
    color: {p['accent_text']}; background: transparent; border: none;
}}
QLabel#autoLabel {{ font-size: 11px; color: {p['text_dim']}; background: transparent; border: none; }}
QTextEdit#msgInput {{
    background: transparent; border: none; color: {p['text']};
    font-size: 13.5px; padding: 4px 2px; selection-background-color: {p['selection_bg']}; selection-color: {p['text']};
}}
QPushButton#sendBtn {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 {send_a}, stop:1 {send_b});
    color: {p['send_text']}; border: none; border-radius: 10px;
    font-size: 12px; font-weight: 600; padding: 8px 15px;
}}
QPushButton#sendBtn:hover {{ background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 {send_hover_a}, stop:1 {send_hover_b}); }}
QPushButton#sendBtn:disabled {{ background: {p['disabled_bg']}; color: {p['disabled_text']}; }}
QPushButton#stopBtn {{
    background: {p['red_dim']}; color: {p['red']};
    border: 1px solid {p['red']}; border-radius: 10px;
    font-size: 12px; font-weight: 600; padding: 8px 14px;
}}
QPushButton#stopBtn:hover {{ background: {p['red']}; color: {p['send_text']}; }}
QLabel#inputHint {{ font-size: 10px; color: {p['muted']}; background: transparent; border: none; }}

QPushButton#linkBtn {{
    border: none; background: transparent; color: {p['accent_text']};
    font-size: 11px; padding: 2px 4px;
}}
QLabel#cfgLabel {{ font-size: 11px; font-weight: 600; color: {p['text_dim']}; }}
QLabel#cfgSub {{ font-size: 10px; color: {p['muted']}; }}
QLabel#cfgKey {{ font-family: {mono}; font-size: 9.5px; color: {p['text_faint']}; }}
QLabel#hintLabel {{ font-size: 10px; color: {p['muted']}; }}
QLabel#stageLabel {{ font-size: 11px; font-weight: 600; color: {p['text_dim']}; }}
QLabel#aboutTagText {{ font-size: 10.5px; color: {p['text_dim']}; background: transparent; border: none; }}
QLabel#cardTitle {{ font-size: 13.5px; font-weight: 600; color: {p['text']}; }}
QLabel#cardIcon {{
    background: {p['accent_dim']}; border: 1px solid {p['accent_border']};
    border-radius: 8px;
}}
QLabel#paneTitle {{ font-size: 19px; font-weight: 600; color: {p['text']}; }}
QLabel#paneDesc {{ font-size: 11.5px; color: {p['text_faint']}; }}
QLabel#srLabel {{ font-size: 12px; color: {p['text']}; }}
QLabel#srSub {{ font-size: 11px; color: {p['muted']}; }}
QLabel#srVal {{
    font-family: {mono}; font-size: 11px;
    color: {p['accent_text']};
}}
QLabel#countPill {{
    font-family: {mono}; font-size: 10px;
    color: {p['text_faint']}; font-weight: 400;
    background: {p['panel_2']}; border: 1px solid {p['border_soft']};
    border-radius: 8px; padding: 2px 7px;
}}
QFrame#spCard {{
    background: {p['panel']};
    border: 1px solid {p['border_soft']};
    border-radius: 12px;
}}
QFrame#spCardHero {{
    background: {p['panel_2']};
    border: 1px solid {p['accent_border']};
    border-radius: 12px;
}}
QFrame#spRow {{
    background: {p['panel_2']};
    border: 1px solid {p['border_soft']};
    border-radius: 9px;
}}
QFrame#spRow:hover {{ border-color: {p['border_strong']}; }}
QFrame#spHeader {{
    background: {p['bg_deep']};
    border: none;
    border-bottom: 1px solid {p['border_soft']};
}}
QLabel#spHeaderTitle {{ font-size: 15px; font-weight: 600; color: {p['text']}; }}
QLabel#spHeaderSub {{ font-size: 10.5px; color: {p['text_faint']}; }}
QFrame#spNav {{
    background: {p['panel']};
    border: none;
    border-right: 1px solid {p['border_soft']};
}}
QPushButton#spNavBtn {{
    text-align: left; border: none; border-left: 3px solid transparent;
    border-radius: 9px; padding: 9px 12px;
    font-size: 12px; color: {p['text_dim']}; background: transparent;
}}
QPushButton#spNavBtn:hover {{ background: {p['hover']}; color: {p['text']}; }}
QPushButton#spNavBtn[active="true"] {{
    background: {p['accent_dim']}; color: {p['accent_text']}; font-weight: 600;
    border-left: 3px solid {p['accent']};
}}
QPushButton#spBackBtn {{
    border: 1px solid {p['border']}; border-radius: 9px; padding: 8px 13px;
    background: {p['panel_2']}; color: {p['text_dim']}; font-size: 11.5px;
}}
QPushButton#spBackBtn:hover {{ border-color: {p['accent']}; color: {p['accent_text']}; }}
QScrollArea#spContentScroll {{ border: none; background: {p['bg']}; }}
QWidget#spContentInner {{ background: {p['bg']}; }}
QWidget#spPane {{ background: {p['bg']}; }}

QPushButton#ddBtn {{
    text-align: left; padding: 8px 30px 8px 11px; border-radius: 9px;
    border: 1px solid {p['border']}; background: {p['card']};
    font-size: 12px; color: {p['text']};
}}
QPushButton#ddBtn:hover {{ border-color: {p['accent_border']}; }}
QPushButton#ddBtn:disabled {{ color: {p['disabled_text']}; background: {p['disabled_bg']}; }}
QPushButton#addModel {{
    padding: 6px 12px; border-radius: 8px; border: 1px solid {p['accent_border']};
    background: {p['accent_dim']}; color: {p['accent_text']}; font-size: 11px; font-weight: 600;
}}
QPushButton#addModel:hover {{ background: {p['accent_dim_solid']}; border-color: {p['accent']}; }}
QMenu {{
    background: {p['elev']}; border: 1px solid {p['border']}; border-radius: 9px;
    padding: 5px;
}}
QMenu::item {{
    padding: 7px 12px; border-radius: 6px; color: {p['text_dim']}; font-size: 12px;
}}
QMenu::item:selected {{ background: {p['accent_dim']}; color: {p['text']}; }}
QMenu::separator {{ height: 1px; background: {p['border_soft']}; margin: 4px 6px; }}
QFrame#modelRow {{
    background: {p['panel_2']};
    border: 1px solid {p['border_soft']};
    border-radius: 10px;
}}
QFrame#modelRow:hover {{ border-color: {p['border_strong']}; }}
QFrame#modelRow[active="true"] {{
    border-color: {p['accent_border']};
    background: {p['accent_dim']};
}}
QLabel#modelName {{ font-size: 12px; color: {p['text']}; background: transparent; border: none; }}
QLabel#modelActiveMark {{
    font-size: 12px; font-weight: 600; color: {p['accent_text']};
    background: transparent; border: none;
}}
QFrame#skillRow {{
    background: {p['panel_2']}; border: 1px solid {p['border_soft']};
    border-radius: 9px;
}}
QFrame#skillRow:hover {{ border-color: {p['border_strong']}; }}
QFrame#skillRow[active="true"] {{
    background: {p['accent_dim']}; border-color: {p['accent_border']};
}}
QLabel#tagChip {{
    border: 1px solid {p['border_soft']}; background: {p['elev']};
    border-radius: 9px; padding: 2px 7px; font-size: 9.5px; color: {p['text_dim']};
}}
QLabel#tagChipType {{
    border: 1px solid {p['accent_border']}; background: {p['accent_dim']};
    border-radius: 9px; padding: 2px 7px; font-size: 9.5px; font-weight: 600;
    color: {p['accent_text']};
}}
QLabel#tagChipType[kind="stt"] {{
    border-color: {p['green']}; background: {p['green_dim']}; color: {p['green']};
}}
QLabel#tagChipType[kind="tts"] {{
    border-color: {p['red']}; background: {p['red_dim']}; color: {p['red']};
}}
QPushButton#editBtn {{
    padding: 4px 10px; border-radius: 7px; border: 1px solid {p['border']};
    font-size: 10px; color: {p['text_dim']}; background: {p['card']};
}}
QPushButton#editBtn:hover {{ border-color: {p['accent']}; color: {p['accent_text']}; }}
QFrame#flowCard {{
    background: {p['panel_2']}; border: 1px solid {p['border_soft']};
    border-radius: 12px;
}}
QFrame#flowNode {{
    background: {p['panel']}; border: 1px solid {p['border_soft']};
    border-radius: 9px;
}}
QFrame#flowNode[active="true"] {{ border-color: {p['accent_border']}; background: {p['accent_dim']}; }}
QLabel#flowStage {{ font-size: 9px; font-weight: 600; color: {p['text_faint']}; background: transparent; border: none; }}
QLabel#flowValue {{ font-size: 10.5px; font-weight: 600; color: {p['text']}; background: transparent; border: none; }}
QLabel#stgSelected {{ font-size: 10px; color: {p['accent_text']}; background: {p['accent_dim']}; border: 1px solid {p['accent_border']}; border-radius: 7px; padding: 1px 6px; }}

QComboBox {{
    padding: 7px 10px; border-radius: 9px; border: 1px solid {p['border']};
    background: {p['input_bg']}; color: {p['text']}; font-size: 12px;
    min-height: 16px;
}}
QComboBox:focus {{ border-color: {p['accent']}; }}
QComboBox::drop-down {{ border: none; width: 22px; }}
QComboBox QAbstractItemView {{
    background: {p['elev']}; border: 1px solid {p['border']};
    selection-background-color: {p['selection_bg']}; selection-color: {p['text']};
    selection-color: {p['text']}; color: {p['text_dim']};
    outline: none; padding: 4px;
}}
QLineEdit {{
    padding: 7px 10px; border-radius: 9px; border: 1px solid {p['border']};
    background: {p['input_bg']}; color: {p['text']}; font-size: 12px;
    selection-background-color: {p['selection_bg']}; selection-color: {p['text']};
}}
QLineEdit:focus {{ border-color: {p['accent']}; }}
QLineEdit:disabled {{ color: {p['disabled_text']}; background: {p['disabled_bg']}; }}
QComboBox#monoCombo, QLineEdit#cfgInput, QLineEdit#monoInput {{
    font-family: {mono}; font-size: 11px;
}}
QPlainTextEdit#pipeCode {{
    border: 1px solid {p['border_soft']}; border-radius: 9px;
    background: {p['code_bg']}; color: {p['code_text']};
    font-family: {mono}; font-size: 11px;
    padding: 9px 11px; selection-background-color: {p['selection_bg']}; selection-color: {p['text']};
}}
QPlainTextEdit#bodyText {{
    border: 1px solid {p['border_soft']}; border-radius: 9px;
    background: {p['code_bg']}; color: {p['text_dim']};
    font-family: {mono}; font-size: 11px; padding: 8px 10px;
    selection-background-color: {p['selection_bg']}; selection-color: {p['text']};
}}
QPushButton#reloadBtn {{
    padding: 6px 12px; border-radius: 8px; border: 1px solid {p['border']};
    background: {p['panel_2']}; color: {p['text_dim']}; font-size: 11px;
}}
QPushButton#reloadBtn:hover {{ border-color: {p['accent']}; color: {p['accent_text']}; }}
QPushButton#reloadBtn:disabled {{ color: {p['text_faint']}; }}
QLabel#validBadge {{ font-size: 11px; color: {p['green']}; }}
QLabel#validBadge[warn="true"] {{ color: {p['accent_text']}; }}
QLabel#validBadge[bad="true"] {{ color: {p['red']}; }}

QPushButton#toolRow {{
    border: none; border-bottom: 1px solid {p['border_soft']};
    background: transparent; padding: 9px 4px; text-align: left;
}}
QPushButton#toolRow:hover {{ background: {p['hover']}; }}
QFrame#toolIcon, QLabel#toolIcon {{
    background: {p['accent_dim']}; border: 1px solid {p['accent_border']};
    border-radius: 9px;
}}
QFrame#toolIcon QLabel {{ background: transparent; border: none; }}
QFrame#toolIcon[off="true"], QLabel#toolIcon[off="true"] {{
    background: {p['card']}; border-color: {p['border_soft']};
}}
QLabel#toolName {{ font-size: 12px; color: {p['text']}; }}
QLabel#toolDesc {{ font-size: 10.5px; color: {p['muted']}; }}
QLabel#toolState {{ font-family: {mono}; font-size: 10px; color: {p['green']}; }}
QLabel#toolState[off="true"] {{ color: {p['text_faint']}; }}
QLabel#toolName[dim="true"], QLabel#toolDesc[dim="true"],
QLabel#toolState[dim="true"] {{ color: {p['disabled_text']}; }}
QFrame#toolIcon[dim="true"], QLabel#toolIcon[dim="true"] {{ background: {p['disabled_bg']}; border-color: {p['border_soft']}; }}

QProgressBar {{
    background: {p['card']}; border: none; border-radius: 3px;
    max-height: 7px; min-height: 7px; text-align: center;
}}
QProgressBar::chunk {{
    border-radius: 3px;
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 {p['accent']}, stop:1 {p['accent_2']});
}}
QFrame#aboutTag, QFrame#aboutBadge {{
    border: 1px solid {p['border']}; background: {p['panel_2']};
    border-radius: 13px; padding: 4px 10px;
}}
QLabel#aboutTag {{ font-size: 10px; color: {p['text_dim']}; }}
QLabel#aboutTitle {{ font-size: 22px; font-weight: 600; color: {p['text']}; }}
QLabel#aboutVer {{ font-size: 11px; color: {p['text_faint']}; }}
QLabel#aboutBody {{ font-size: 12px; color: {p['text_dim']}; }}
QFrame#aboutHero {{
    background: {p['panel']}; border: 1px solid {p['border_soft']};
    border-radius: 16px;
}}
QFrame#aboutPaths {{
    border: 1px solid {p['border_soft']}; background: {p['panel_2']};
    border-radius: 12px;
}}
QLabel#aboutPathKey {{ font-size: 10px; font-weight: 600; color: {p['text_faint']}; background: transparent; border: none; }}
QLabel#aboutPathValue {{ font-family: {mono}; font-size: 10.5px; color: {p['text_dim']}; background: transparent; border: none; }}
QFrame#aboutShortcuts {{
    border: 1px solid {p['border_soft']}; background: {p['panel']};
    border-radius: 12px;
}}
QLabel#aboutShortcutsTitle {{ font-size: 12px; font-weight: 600; color: {p['text_dim']}; background: transparent; border: none; }}
QLabel#aboutShortcutKey {{
    font-family: {mono}; font-size: 10px; font-weight: 600;
    color: {p['accent_text']}; background: {p['panel_2']};
    border: 1px solid {p['border']}; border-radius: 6px;
    padding: 3px 2px;
}}
QLabel#aboutShortcutAction {{ font-size: 11.5px; color: {p['text_dim']}; background: transparent; border: none; }}

/* ---- status pills ---- */
QLabel#statusPill {{
    border-radius: 10px; padding: 2px 9px;
    font-size: 10.5px; font-weight: 600;
    background: {p['panel_2']}; border: 1px solid {p['border_soft']};
    color: {p['text_faint']};
}}
QLabel#statusPill[state="ready"] {{
    background: {p['green_dim']}; border-color: {p['green']}; color: {p['green']};
}}
QLabel#statusPill[state="offline"] {{
    background: {p['red_dim']}; border-color: {p['red']}; color: {p['red']};
}}
QLabel#statusPill[state="attention"] {{
    background: {p['accent_dim']}; border-color: {p['accent_border']}; color: {p['accent_text']};
}}
QLabel#statusPill[state="busy"] {{
    background: {p['accent_dim']}; border-color: {p['accent_border']}; color: {p['accent_text']};
}}
QLabel#statusPill[state="neutral"] {{
    background: {p['panel_2']}; border-color: {p['border_soft']}; color: {p['text_faint']};
}}

/* ---- collapsible section ---- */
QFrame#collapseHeader {{
    background: {p['panel_2']}; border: 1px solid {p['border_soft']};
    border-radius: 10px;
}}
QFrame#collapseHeader:hover {{ border-color: {p['accent_border']}; background: {p['hover']}; }}
QLabel#collapseTitle {{ font-size: 12px; font-weight: 600; color: {p['text_dim']}; background: transparent; border: none; }}
QWidget#collapseBody {{ background: transparent; }}
QFrame#collapseCard {{
    background: {p['panel']}; border: 1px solid {p['border_soft']};
    border-radius: 12px;
}}

/* ---- engine page ---- */
QFrame#engineHero {{
    background: {p['panel_2']}; border: 1px solid {p['border_soft']};
    border-radius: 14px;
}}
QLabel#engineUptimeKey {{ font-size: 9.5px; font-weight: 600; color: {p['text_faint']}; background: transparent; border: none; }}
QLabel#engineUptimeValue {{ font-family: {mono}; font-size: 18px; font-weight: 600; color: {p['accent_text']}; background: transparent; border: none; }}
QFrame#metaTile {{
    background: {p['panel_2']}; border: 1px solid {p['border_soft']};
    border-radius: 10px;
}}
QLabel#engineMetaKey {{ font-size: 9.5px; font-weight: 600; color: {p['text_faint']}; background: transparent; border: none; }}
QLabel#engineMetaValue {{ font-family: {mono}; font-size: 10.5px; color: {p['text_dim']}; background: transparent; border: none; }}
QFrame#errorCallout {{
    background: {p['red_dim']}; border: 1px solid {p['red']};
    border-radius: 10px;
}}
QFrame#errorCallout QLabel {{ color: {p['red']}; }}

QFrame#veil {{ background: rgba(10,8,6,168); }}
QFrame#veilCard {{
    background: {p['panel']}; border: 1px solid {p['border']}; border-radius: 16px;
}}
QLabel#veilTitle {{ font-size: 14px; font-weight: 600; color: {p['text']}; }}
QLabel#veilSub {{ font-size: 11px; color: {p['text_faint']}; }}
QLabel#veilStep {{ font-size: 11px; color: {p['text_dim']}; }}
QLabel#veilStep[done="true"] {{ color: {p['text']}; }}
QLabel#veilCount {{ font-family: {mono}; font-size: 10px; color: {p['text_faint']}; }}
QFrame#veilStepRow {{
    background: transparent; border: 1px solid transparent; border-radius: 8px;
}}
QFrame#veilStepRow[active="true"] {{
    background: {p['accent_dim']}; border-color: {p['accent_border']};
}}
QProgressBar#veilProgress {{
    background: {p['border_soft']}; border: none; border-radius: 3px;
    min-height: 6px; max-height: 6px;
}}
QProgressBar#veilProgress::chunk {{
    border-radius: 3px;
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 {p['accent']}, stop:1 {p['accent_2']});
}}

QFrame#toast {{ background: transparent; border: none; }}
QFrame#toastCard {{
    background: {p['elev']}; border: 1px solid {p['border']}; border-radius: 12px;
}}
QLabel#toastLabel {{ font-size: 11.5px; color: {p['text_dim']}; background: transparent; border: none; }}
QFrame#toast[kind="ok"] QFrame#toastCard {{ border-color: {p['green']}; }}
QFrame#toast[kind="ok"] QLabel#toastLabel {{ color: {p['green']}; }}
QFrame#toast[kind="err"] QFrame#toastCard {{ border-color: {p['red']}; }}
QFrame#toast[kind="err"] QLabel#toastLabel {{ color: {p['red']}; }}

QDialog#overlayDialog {{ background: transparent; }}
QFrame#modalBackdrop {{ background: {p['modal_overlay']}; }}
QFrame#modal {{
    background: {p['panel']}; border: 1px solid {p['border']}; border-radius: 16px;
}}
QLabel#modalTitle {{ font-size: 16px; font-weight: 600; color: {p['text']}; }}
QLabel#modalLabel {{ font-size: 10.5px; color: {p['text_faint']}; }}
QPushButton#cancelBtn {{
    padding: 8px 14px; border-radius: 8px; border: none;
    background: transparent; color: {p['text_dim']}; font-size: 12px;
}}
QPushButton#cancelBtn:hover {{ background: {p['hover']}; }}
QPushButton#dangerBtn {{
    padding: 8px 14px; border-radius: 8px; border: 1px solid rgba(224,120,100,115);
    background: transparent; color: {p['red']}; font-size: 12px;
}}
QPushButton#dangerBtn:hover {{ background: {p['red_dim']}; }}
QListWidget#tagPick {{
    background: {p['elev']}; border: 1px solid {p['border']}; border-radius: 9px;
    color: {p['text_dim']}; font-size: 11px; outline: none; padding: 3px;
}}
QListWidget#tagPick::item {{ padding: 5px 8px; border-radius: 5px; }}
QListWidget#tagPick::item:selected {{ background: {p['accent_dim']}; color: {p['accent_text']}; }}

QFrame#hsep {{
    background: {p['border_soft']}; border: none;
    min-height: 1px; max-height: 1px;
}}
QLabel#listenDot {{
    background: {p['red']}; border-radius: 3px;
}}
QFrame#listenPill[paused="true"] QLabel#listenDot {{
    background: {p['text_faint']};
}}
QFrame#listenPill[connecting="true"] {{
    background: {p['panel_2']}; border-color: {p['border']};
}}
QFrame#listenPill[connecting="true"] QLabel#listenLabel,
QFrame#listenPill[connecting="true"] QLabel#listenTime {{ color: {p['text_faint']}; }}
QFrame#listenPill[connecting="true"] QLabel#listenDot {{ background: {p['accent']}; }}
QFrame#listenPill[hiddenVoice="true"] {{ background: {p['panel_2']}; border-color: {p['border']}; }}
QLabel#healthDot {{
    background: {p['green']}; border-radius: 4px;
}}
QLabel#healthDot[busy="true"] {{ background: {p['accent']}; }}
QLabel#compDot {{
    background: {p['green']}; border-radius: 4px;
}}
QLabel#compDot[ok="false"] {{ background: {p['red']}; }}
QLabel#compDot[busy="true"] {{ background: {p['accent']}; }}
QLabel#engineStatusDot {{
    background: {p['green']}; border-radius: 5px;
}}
QLabel#engineStatusDot[busy="true"] {{ background: {p['accent']}; }}
QLabel#engineStatusDot[bad="true"] {{ background: {p['red']}; }}
QPushButton#winBtn {{
    background: transparent;
}}
QScrollBar:vertical {{
    background: transparent; width: 7px; margin: 2px;
}}
QScrollBar::handle:vertical {{
    background: transparent; border-radius: 3px; min-height: 28px;
}}
QScrollBar::handle:vertical:hover {{ background: {p['border_strong']}; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0px; }}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
QScrollBar:horizontal {{
    background: transparent; height: 7px; margin: 2px;
}}
QScrollBar::handle:horizontal {{
    background: transparent; border-radius: 3px; min-width: 28px;
}}
QScrollBar::handle:horizontal:hover {{ background: {p['border_strong']}; }}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ width: 0px; }}
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{ background: transparent; }}

/* ---- keyboard focus rings ---- */
QLineEdit:focus, QComboBox:focus, QPlainTextEdit:focus, QTextEdit:focus {{
    border: 1px solid {p['accent']};
}}
QPushButton#sendBtn:focus, QPushButton#newSession:focus, QPushButton#spNavBtn:focus,
QPushButton#tabBtn:focus, QPushButton#ctxTab:focus, QPushButton#ctxBtn:focus,
QPushButton#tabClose:focus, QPushButton#copyBtn:focus, QPushButton#stepToggle:focus,
QPushButton#approvalAlways:focus, QPushButton#approvalDeny:focus,
QPushButton#reloadBtn:focus, QPushButton#addModel:focus, QPushButton#editBtn:focus,
QPushButton#ddBtn:focus, QPushButton#spBackBtn:focus, QPushButton#cancelBtn:focus,
QPushButton#dangerBtn:focus, QPushButton#linkBtn:focus, QPushButton#attachAction:focus,
QPushButton#toolRow:focus, QPushButton#winBtn:focus, QPushButton#winClose:focus {{
    border: 1px solid {p['accent']};
}}
QPushButton#sendBtn:focus, QPushButton#approvalAllow:focus {{
    border: 2px solid {p['send_text']};
}}
QPushButton#modalPrimary:focus {{ border: 2px solid {p['send_text']}; }}
QPushButton#modalPrimary {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 {send_a}, stop:1 {send_b});
    color: {p['send_text']}; border: none; border-radius: 8px;
    font-size: 12px; font-weight: 600; padding: 8px 14px;
}}
QPushButton#modalPrimary:hover {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 {send_hover_a}, stop:1 {send_hover_b});
}}
QPushButton#modalPrimary:disabled {{ background: {p['disabled_bg']}; color: {p['disabled_text']}; }}
QCalendarWidget QWidget, QListView, QTreeView, QTableView, QListWidget {{
    outline: none;
}}
QFrame#spCardDesc, QLabel#paneSub {{ font-size: 11px; color: {p['muted']}; }}

/* ====================================================================
   Mockup alignment overrides (new_ui_sample/src/index.css tokens)
   ==================================================================== */
QFrame#titlebar {{
    background: {p['bg_deep']};
    border-bottom: 1px solid {p['border_soft']};
    border-top-left-radius: 12px; border-top-right-radius: 12px;
}}
QLabel#titleBrand {{
    font-family: {display}; font-size: 13px; font-weight: 600;
    color: {p['text']}; background: transparent; border: none;
}}
QLabel#titleSep {{
    font-size: 12.5px; color: {p['text_faint']};
    background: transparent; border: none;
}}
QLabel#titleCrumb {{
    font-size: 12.5px; font-weight: 500; color: {p['text_dim']};
    background: transparent; border: none;
}}
QLabel#statusPill {{
    border-radius: 10px; padding: 2px 8px; font-size: 11px; font-weight: 600;
}}
QLabel#statusPill[plain="true"] {{
    background: transparent; border: none; padding: 0px;
    font-size: 12px; font-weight: 500; color: {p['text_dim']};
}}
QPushButton#winBtn {{ width: 30px; height: 28px; border-radius: 6px; }}
QPushButton#winClose {{ width: 30px; height: 28px; border-radius: 6px; }}

QFrame#sidebar {{
    background: {p['panel']};
    border: none; border-right: 1px solid {p['border']};
    border-bottom-left-radius: 12px;
}}
QLabel#brandTitle {{
    font-family: {display}; font-size: 14px; font-weight: 700;
    color: {p['text']}; background: transparent; border: none;
}}
QLabel#brandVer {{
    font-family: {mono}; font-size: 10.5px; font-weight: 400; color: {p['text_faint']};
    background: transparent; border: none; padding: 0px;
}}
QLabel#brandSub {{ font-size: 10.5px; color: {p['text_faint']}; background: transparent; border: none; }}
QPushButton#newSession {{
    text-align: left; margin: 0px; padding: 8px 10px 8px 12px;
    border-radius: 10px; border: 1px solid {p['border']};
    background: {p['card']}; color: {p['text']};
    font-size: 12.5px; font-weight: 500;
}}
QPushButton#newSession:hover {{ background: {p['elev']}; border-color: {p['border_strong']}; }}
QPushButton#newSession:disabled {{ background: {p['disabled_bg']}; color: {p['disabled_text']}; }}
QLabel#newSessionText {{ font-size: 12.5px; font-weight: 500; color: {p['text']}; background: transparent; border: none; }}
QLabel#kbdChip {{
    font-family: {mono}; font-size: 10px; color: {p['text_faint']};
    background: {p['bg_deep']}; border: 1px solid {p['border_soft']};
    border-radius: 5px; padding: 1px 5px;
}}
QFrame#workspaceBox {{
    background: {p['input_bg']}; border: 1px solid {p['border_soft']}; border-radius: 8px;
}}
QFrame#workspaceBox:hover {{ background: {p['hover']}; border-color: {p['border']}; }}
QLabel#wsName {{
    font-family: {mono}; font-size: 11.5px; font-weight: 400; color: {p['text_dim']};
    background: transparent; border: none;
}}
QFrame#searchBox {{
    background: {p['input_bg']}; border: 1px solid {p['border_soft']}; border-radius: 8px;
}}
QFrame#searchBox[focused="true"] {{ border-color: {p['accent_border']}; }}
QLineEdit#searchInput {{ border: none; background: transparent; font-size: 12.5px; color: {p['text']}; padding: 0; }}
QLineEdit#searchInput {{ placeholder-text-color: {p['text_faint']}; }}
QCheckBox#searchAll {{
    font-size: 11px; color: {p['text_faint']}; spacing: 6px;
    border: none; background: transparent; padding: 0px;
}}
QCheckBox#searchAll::indicator {{
    width: 14px; height: 14px; border-radius: 4px;
    border: 1px solid {p['border_strong']}; background: {p['input_bg']};
}}
QCheckBox#searchAll::indicator:hover {{ border-color: {p['accent_border']}; }}
QCheckBox#searchAll::indicator:checked {{ background: {p['accent']}; border-color: {p['accent']}; }}
QPushButton#sortChip {{
    border: none; background: transparent; color: {p['text_faint']};
    font-size: 11px; padding: 0px; text-align: right;
}}
QPushButton#sortChip:hover {{ color: {p['text_dim']}; }}
QLabel#sectionHeader {{
    font-size: 10.5px; font-weight: 600; color: {p['text_faint']};
    padding: 10px 8px 3px 8px; background: transparent; border: none;
}}
QFrame#sessionItem {{ border: none; border-radius: 9px; background: transparent; }}
QFrame#sessionItem:hover {{ background: {p['hover']}; }}
QFrame#sessionItem[active="true"] {{ background: {p['active_bg']}; }}
QFrame#sessionBar {{ background: transparent; border: none; }}
QLabel#sTitle {{ font-size: 12.5px; font-weight: 500; color: {p['text']}; background: transparent; border: none; }}
QLabel#sMeta {{ font-size: 11px; color: {p['text_faint']}; background: transparent; border: none; }}
QFrame#pipelineBox {{
    background: {p['card']}; border: 1px solid {p['border_soft']}; border-radius: 10px;
}}
QFrame#pipelineBox:hover {{ border-color: {p['accent_border']}; }}
QLabel#pbTitle {{
    font-size: 10.5px; font-weight: 600; color: {p['text_faint']};
    background: transparent; border: none;
}}
QLabel#pbLine1 {{
    font-family: {mono}; font-size: 11.5px; color: {p['text_dim']};
    background: transparent; border: none;
}}
QLabel#pbLine2 {{
    font-family: {mono}; font-size: 11px; color: {p['text_faint']};
    background: transparent; border: none;
}}

QFrame#tabbar {{ background: {p['bg']}; border-bottom: 1px solid {p['border_soft']}; }}
QFrame#tabPill {{ border-radius: 15px; border: 1px solid transparent; background: transparent; }}
QFrame#tabPill[active="true"] {{ background: {p['elev']}; border: 1px solid {p['border']}; }}
QPushButton#tabBtn {{
    border: none; background: transparent; padding: 0px 8px;
    font-size: 12.5px; font-weight: 500; color: {p['text_dim']}; min-height: 28px;
}}
QPushButton#tabBtn:hover {{ color: {p['text']}; }}
QPushButton#tabBtn[active="true"] {{ color: {p['text']}; font-weight: 500; }}
QPushButton#tabClose {{
    border: none; border-radius: 10px; background: transparent; color: {p['text_faint']};
    font-size: 11px; padding: 0px; width: 20px; height: 20px;
}}
QPushButton#tabClose:hover {{ background: {p['hover']}; color: {p['text']}; }}
QFrame#tbRight {{ border: none; border-left: none; }}
QPushButton#tabScrollBtn {{
    border: none; border-radius: 8px; background: transparent;
    color: {p['text_faint']}; padding: 0; width: 24px; height: 28px;
}}
QFrame#statusBanner {{
    background: {p['red_dim']}; border: none; border-bottom: 1px solid {p['border_soft']};
}}
QFrame#statusBanner[kind="busy"] {{ background: {p['accent_dim']}; }}
QLabel#statusBannerText {{ font-size: 12.5px; color: {p['text']}; background: transparent; border: none; }}
QFrame#statusBanner[kind="bad"] QLabel#statusBannerText {{ color: {p['red']}; }}
QFrame#statusBanner[kind="busy"] QLabel#statusBannerText {{ color: {p['accent_text']}; }}
QPushButton#bannerLink {{
    border: none; background: transparent; font-size: 12.5px; font-weight: 600;
    color: {p['red']}; padding: 0 2px;
}}
QFrame#statusBanner[kind="busy"] QPushButton#bannerLink {{ color: {p['accent_text']}; }}
QPushButton#bannerLink:hover {{ color: {p['text']}; }}

QScrollArea#chatScroll {{ border: none; background: {p['bg']}; }}
QWidget#chatInner, QWidget#chatColumn {{ background: {p['bg']}; }}
QLabel#welcomeTitle {{
    font-family: {display}; font-size: 28px; font-weight: 600; letter-spacing: -0.3px;
    color: {p['text']}; background: transparent; border: none;
}}
QLabel#welcomeSub {{ font-size: 14px; color: {p['text_dim']}; background: transparent; border: none; }}
QFrame#welcomeBadge {{ background: transparent; border: none; }}
QFrame#suggestCard {{
    background: {p['card']}; border: 1px solid {p['border_soft']}; border-radius: 12px;
}}
QFrame#suggestCard:hover {{ background: {p['elev']}; border-color: {p['accent_border']}; }}
QFrame#suggestIconBadge {{ background: transparent; border: none; border-radius: 0px; }}
QLabel#suggestTitle {{
    font-family: {display}; font-size: 13.5px; font-weight: 600; color: {p['text']};
    background: transparent; border: none;
}}
QLabel#suggestSub {{ font-size: 12px; color: {p['text_dim']}; background: transparent; border: none; }}
QFrame#userBubble {{
    background: {p['user_bubble']}; border: 1px solid {p['user_border']};
    border-top-left-radius: 16px; border-top-right-radius: 16px;
    border-bottom-left-radius: 16px; border-bottom-right-radius: 5px;
}}
QLabel#userText {{ font-size: 14px; color: {p['text']}; background: transparent; border: none; }}
QFrame#msgAttach {{
    background: {p['card']}; border: 1px solid {p['border_soft']}; border-radius: 6px;
}}
QLabel#msgAttachName {{ font-size: 11.5px; color: {p['text_dim']}; background: transparent; border: none; }}
QLabel#msgAttachMeta {{ font-size: 10.5px; color: {p['text_faint']}; background: transparent; border: none; }}
QLabel#aName {{
    font-family: {display}; font-size: 13px; font-weight: 600; color: {p['text']};
    background: transparent; border: none;
}}
QLabel#aTime {{ font-family: {mono}; font-size: 11px; color: {p['text_faint']}; background: transparent; border: none; }}
QLabel#aBody {{ font-size: 14px; color: {p['text']}; background: transparent; border: none; }}
QLabel#sysPill {{
    font-family: {mono}; font-size: 11.5px; color: {p['text_faint']};
    background: transparent; border: none; padding: 0 6px;
}}
QFrame#sysLine {{ background: {p['border_soft']}; border: none; min-height: 1px; max-height: 1px; }}
QFrame#stepsHost {{ background: transparent; border: none; }}
QFrame#stepSummary {{
    background: transparent; border: 1px solid transparent; border-radius: 8px;
}}
QFrame#stepSummary:hover {{ background: {p['hover']}; border-color: transparent; }}
QLabel#stepSummaryLabel {{
    font-size: 12px; color: {p['text_faint']}; background: transparent; border: none;
}}
QFrame#stepRow {{
    background: transparent; border: 1px solid transparent; border-radius: 9px;
}}
QFrame#stepRow:hover {{ background: {p['hover']}; }}
QFrame#stepRow[status="running"] {{
    background: {p['panel_2']}; border-color: {p['border_soft']};
}}
QLabel#stepLabel {{ font-size: 12px; color: {p['text_dim']}; background: transparent; border: none; }}
QLabel#stepTime {{
    font-family: {mono}; font-size: 11px; color: {p['text_faint']};
    background: transparent; border: none; padding: 0px;
}}
QFrame#codeBlock {{
    background: {p['code_bg']}; border: 1px solid {p['border_soft']}; border-radius: 10px;
}}
QFrame#codeHead {{
    background: {p['code_head']}; border: none; border-bottom: 1px solid {p['border_soft']};
    border-top-left-radius: 9px; border-top-right-radius: 9px;
}}
QLabel#codeLang {{
    font-family: {mono}; font-size: 11px; font-weight: 400; color: {p['text_faint']};
    background: transparent; border: none; padding: 0px;
}}
QPushButton#copyBtn {{
    border: none; border-radius: 6px; background: transparent;
    color: {p['text_dim']}; font-family: {sans}; font-size: 11px; font-weight: 500; padding: 2px 6px;
}}
QPushButton#copyBtn:hover {{ background: {p['hover']}; color: {p['text']}; }}
QPlainTextEdit#codeText {{
    background: {p['code_bg']}; color: {p['code_text']}; border: none;
    font-family: {mono}; font-size: 12px;
    padding: 14px; selection-background-color: {p['selection_bg']}; selection-color: {p['text']};
}}
QPushButton#jumpLatest {{
    background: {p['elev']}; border: 1px solid {p['border']}; border-radius: 16px;
    padding: 7px 13px; font-size: 12px; font-weight: 500; color: {p['text']};
}}
QPushButton#jumpLatest:hover {{ background: {p['hover']}; border-color: {p['border_strong']}; color: {p['text']}; }}
QFrame#inputZone {{ background: {p['bg']}; border: none; }}
QFrame#composer {{
    background: {p['card']}; border: 1px solid {p['border']}; border-radius: 16px;
}}
QFrame#composer[focused="true"] {{ border-color: {p['accent_border']}; }}
QFrame#composer[dragging="true"] {{ border-color: {p['accent']}; background: {p['accent_dim']}; }}
QFrame#composerDivider {{ background: {p['border_soft']}; border: none; min-height: 1px; max-height: 1px; }}
QFrame#listenPill {{ background: transparent; border: none; border-radius: 0px; }}
QFrame#listenPill[connecting="true"] {{ background: transparent; border: none; }}
QLabel#listenLabel {{ font-size: 12px; font-weight: 500; color: {p['text_dim']}; background: transparent; border: none; }}
QLabel#listenTime {{ font-family: {mono}; font-size: 10.5px; color: {p['text_faint']}; background: transparent; border: none; }}
QLabel#autoLabel {{ font-size: 11.5px; color: {p['text_faint']}; background: transparent; border: none; }}
QPushButton#micBtn {{
    width: 30px; height: 30px; border-radius: 8px; border: none;
    background: {p['accent_dim']};
}}
QPushButton#micBtn:hover {{ background: {p['accent_dim_solid']}; }}
QPushButton#micBtn[paused="true"], QPushButton#micBtn[muted="true"], QPushButton#micBtn:disabled {{
    border: none; background: {p['hover']};
}}
QTextEdit#msgInput {{
    background: transparent; border: none; color: {p['text']};
    font-size: 14px; padding: 5px 2px; selection-background-color: {p['selection_bg']}; selection-color: {p['text']};
}}
QPushButton#sendBtn {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 {send_a}, stop:1 {send_b});
    color: {p['send_text']}; border: none; border-radius: 10px; padding: 0px;
}}
QPushButton#sendBtn:hover {{ background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 {send_hover_a}, stop:1 {send_hover_b}); }}
QPushButton#sendBtn:disabled {{ background: {p['disabled_bg']}; color: {p['disabled_text']}; }}
QPushButton#stopBtn {{
    background: {p['red']}; color: #ffffff; border: none; border-radius: 10px; padding: 0px;
}}
QPushButton#stopBtn:hover {{ background: {p['red']}; }}
QPushButton#stopBtn:disabled {{ background: {p['disabled_bg']}; }}
QLabel#inputHint {{ font-size: 11px; color: {p['text_faint']}; background: transparent; border: none; }}
QFrame#attachChip {{
    background: {p['card']}; border: 1px solid {p['border']}; border-radius: 7px;
}}

QFrame#contextPanel {{
    background: {p['panel']}; border: none; border-left: 1px solid {p['border']};
}}
QFrame#segTabs {{
    background: {p['bg_deep']}; border: 1px solid {p['border_soft']}; border-radius: 9px;
}}
QPushButton#ctxTab {{
    border: none; border-radius: 7px; padding: 5px 8px;
    font-size: 12px; font-weight: 500; color: {p['text_faint']};
    background: transparent;
}}
QPushButton#ctxTab:hover {{ color: {p['text_dim']}; background: transparent; }}
QPushButton#ctxTab[active="true"] {{ background: {p['elev']}; color: {p['text']}; font-weight: 500; }}
QPushButton#ctxTab[active="true"]:hover {{ background: {p['elev']}; color: {p['text']}; }}
QLabel#ctxHeading {{
    font-size: 11px; font-weight: 600; color: {p['text_faint']};
    background: transparent; border: none;
}}
QFrame#ctxPathBar {{
    background: {p['input_bg']}; border: 1px solid {p['border_soft']}; border-radius: 8px;
}}
QFrame#ctxPathBar:hover {{ border-color: {p['border']}; }}
QLabel#ctxPath {{
    font-family: {mono}; font-size: 11.5px; color: {p['text_dim']};
    background: transparent; border: none;
}}
QLabel#ctxName {{ font-size: 12.5px; color: {p['text']}; background: transparent; border: none; }}
QLabel#ctxMeta {{ font-family: {mono}; font-size: 11px; color: {p['text_faint']}; background: transparent; border: none; }}
QFrame#ctxRow {{ background: transparent; border: none; border-radius: 7px; }}
QFrame#ctxRow:hover {{ background: {p['hover']}; }}
QLabel#ctxEmpty {{
    font-size: 12.5px; color: {p['text_faint']}; background: transparent; border: none; padding: 8px 2px;
}}
QFrame#metricTile {{
    background: {p['card']}; border: 1px solid {p['border_soft']}; border-radius: 10px;
}}
QLabel#metricCaption {{ font-size: 11px; font-weight: 400; color: {p['text_faint']}; background: transparent; border: none; }}
QLabel#metricValue {{
    font-family: {mono}; font-size: 15px; font-weight: 600; color: {p['text']};
    background: transparent; border: none;
}}
QProgressBar#budgetBar {{
    background: {p['border_soft']}; border: none; border-radius: 3px;
    min-height: 6px; max-height: 6px; text-align: left;
    color: transparent; font-size: 0px;
}}
QProgressBar#budgetBar::chunk {{ border-radius: 3px; background: {p['accent']}; }}
QProgressBar#budgetBar[over="true"]::chunk {{ background: {p['red']}; }}
QPushButton#ctxBtn {{
    border: 1px solid {p['border']}; border-radius: 8px;
    background: transparent; color: {p['text_dim']};
    font-size: 12px; font-weight: 500; padding: 6px 10px;
}}
QPushButton#ctxBtn:hover {{ background: {p['hover']}; border-color: {p['border_strong']}; color: {p['text']}; }}
QPushButton#ctxBtn:disabled {{ color: {p['disabled_text']}; }}
QPushButton#ctxBtn[danger="true"] {{ color: {p['red']}; }}
QPushButton#ctxBtn[danger="true"]:hover {{ border-color: {p['red']}; background: {p['red_dim']}; color: {p['red']}; }}
QPushButton#linkBtn {{ border: none; background: transparent; color: {p['text_dim']}; font-size: 11.5px; padding: 2px 4px; }}
QPushButton#linkBtn:hover {{ color: {p['text']}; }}
QFrame#traceRow {{
    background: {p['card']}; border: 1px solid {p['border_soft']}; border-radius: 10px;
}}
QFrame#traceRow:hover {{ border-color: {p['border']}; }}
QFrame#traceRow[status="running"] {{ background: {p['card']}; border-color: {p['accent_border']}; }}
QFrame#traceRow[status="error"], QFrame#traceRow[status="denied"] {{
    background: {p['card']}; border-color: {p['red']};
}}
QLabel#traceName {{
    font-family: {mono}; font-size: 12px; font-weight: 500; color: {p['text']};
    background: transparent; border: none;
}}
QLabel#traceTime {{
    font-family: {mono}; font-size: 11px; color: {p['text_faint']};
    background: transparent; border: none; padding: 0px;
}}
QLabel#traceArgs {{ font-family: {mono}; font-size: 11px; color: {p['text_faint']}; background: transparent; border: none; }}
QLabel#traceResult {{ font-size: 11.5px; color: {p['text_dim']}; background: transparent; border: none; }}
QLabel#traceDetail {{
    font-family: {mono}; font-size: 11px; color: {p['code_text']};
    background: {p['code_bg']}; border: 1px solid {p['border_soft']};
    border-radius: 7px; padding: 7px 9px;
}}
QFrame#hippoCard {{
    background: {p['green_dim']}; border: 1px solid {p['border_soft']}; border-radius: 8px;
}}
QLabel#hippoCardText {{ font-size: 11px; color: {p['green']}; background: transparent; border: none; }}
QPlainTextEdit#bodyText {{
    border: 1px solid {p['border_soft']}; border-radius: 8px;
    background: {p['card']}; color: {p['text_dim']};
    font-family: {sans}; font-size: 12.5px; padding: 8px 10px;
    selection-background-color: {p['selection_bg']}; selection-color: {p['text']};
}}

QFrame#approvalCard {{
    background: {p['card']}; border: 1px solid {p['border_soft']}; border-radius: 12px;
}}
QFrame#approvalCard[state="pending"] {{ border-color: {p['accent_border']}; }}
QFrame#approvalCard[state="deny"], QFrame#approvalCard[state="expired"],
QFrame#approvalCard[state="cancelled"] {{ border-color: {p['border_soft']}; }}
QFrame#approvalCard[state="allow_once"], QFrame#approvalCard[state="allow_session"] {{
    border-color: {p['border_soft']};
}}
QLabel#approvalTitle {{
    font-family: {display}; font-size: 13px; font-weight: 600; color: {p['text']};
    background: transparent; border: none;
}}
QLabel#approvalTool {{
    font-family: {mono}; font-size: 11px; color: {p['accent_text']};
    background: transparent; border: none; padding: 0px;
}}
QLabel#approvalCount {{ font-family: {mono}; font-size: 11px; color: {p['text_faint']}; background: transparent; border: none; }}
QLabel#approvalPrompt {{ font-size: 13px; color: {p['text']}; background: transparent; border: none; }}
QLabel#approvalArgs {{
    background: {p['code_bg']}; border: 1px solid {p['border_soft']}; border-radius: 8px;
    color: {p['code_text']}; font-family: {mono}; font-size: 11px; padding: 10px;
}}
QLabel#approvalNote {{ font-size: 12px; font-weight: 500; color: {p['text_dim']}; background: transparent; border: none; }}
QFrame#approvalCard[state="allow_once"] QLabel#approvalNote,
QFrame#approvalCard[state="allow_session"] QLabel#approvalNote {{ color: {p['green']}; }}
QFrame#approvalCard[state="deny"] QLabel#approvalNote,
QFrame#approvalCard[state="expired"] QLabel#approvalNote,
QFrame#approvalCard[state="cancelled"] QLabel#approvalNote {{ color: {p['red']}; }}
QProgressBar#approvalProgress {{
    background: {p['border_soft']}; border: none; border-radius: 1px;
    min-height: 2px; max-height: 2px;
}}
QProgressBar#approvalProgress::chunk {{ border-radius: 1px; background: {p['accent']}; }}
QPushButton#approvalAllow {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 {send_a}, stop:1 {send_b});
    color: {p['send_text']}; border: none; border-radius: 8px;
    font-size: 12px; font-weight: 600; padding: 7px 13px;
}}
QPushButton#approvalAllow:hover {{ background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 {send_hover_a}, stop:1 {send_hover_b}); }}
QPushButton#approvalAlways {{
    border: 1px solid {p['border']}; border-radius: 8px; background: transparent;
    color: {p['text_dim']}; font-size: 12px; font-weight: 500; padding: 7px 11px;
}}
QPushButton#approvalAlways:hover {{ border-color: {p['border_strong']}; color: {p['text']}; background: {p['hover']}; }}
QPushButton#approvalDeny {{
    border: 1px solid {p['border']}; border-radius: 8px; background: transparent;
    color: {p['text_dim']}; font-size: 12px; font-weight: 500; padding: 7px 12px;
}}
QPushButton#approvalDeny:hover {{ border-color: {p['red']}; color: {p['red']}; background: transparent; }}

/* ---- settings overlay card ---- */
QWidget#settingsOverlay {{ background: {p['modal_overlay']}; }}
QFrame#settingsCard {{
    background: {p['bg']}; border: 1px solid {p['border']}; border-radius: 16px;
}}
QFrame#spNav {{
    background: {p['panel']}; border: none; border-right: 1px solid {p['border_soft']};
    border-top-left-radius: 16px; border-bottom-left-radius: 16px;
}}
QLabel#spNavTitle {{
    font-family: {display}; font-size: 14px; font-weight: 600; color: {p['text']};
    background: transparent; border: none;
}}
QLabel#spNavGroup {{
    font-size: 10.5px; font-weight: 600; color: {p['text_faint']};
    background: transparent; border: none; padding: 2px 8px;
}}
QPushButton#spNavBtn {{
    text-align: left; border: none; border-radius: 8px; padding: 7px 10px;
    font-size: 13px; font-weight: 500; color: {p['text_dim']}; background: transparent;
}}
QPushButton#spNavBtn:hover {{ background: {p['hover']}; color: {p['text']}; }}
QPushButton#spNavBtn[active="true"] {{ background: {p['active_bg']}; color: {p['accent_text']}; font-weight: 500; }}
QPushButton#spNavBtn[active="true"]:hover {{ background: {p['active_bg']}; color: {p['accent_text']}; }}
QPushButton#spBackBtn {{
    border: 1px solid {p['border']}; border-radius: 8px; padding: 7px 10px;
    background: transparent; color: {p['text_dim']}; font-size: 12px;
}}
QPushButton#spBackBtn:hover {{ background: {p['hover']}; color: {p['text']}; }}
QPushButton#settingsClose {{
    border: none; border-radius: 8px; background: transparent;
    color: {p['text_faint']}; padding: 0px; width: 30px; height: 30px;
}}
QPushButton#settingsClose:hover {{ background: {p['hover']}; color: {p['text']}; }}
QScrollArea#spContentScroll {{ border: none; background: {p['bg']}; }}
QWidget#spContentInner {{ background: {p['bg']}; }}
QWidget#spPane {{ background: {p['bg']}; }}
QLabel#paneTitle {{
    font-family: {display}; font-size: 20px; font-weight: 600; color: {p['text']};
    background: transparent; border: none;
}}
QLabel#paneDesc {{ font-size: 13px; color: {p['text_dim']}; background: transparent; border: none; }}
QFrame#paneHeaderSep {{ background: {p['border_soft']}; border: none; min-height: 1px; max-height: 1px; }}
QFrame#spCard, QFrame#spCardHero {{
    background: {p['card']}; border: 1px solid {p['border_soft']}; border-radius: 12px;
}}
QFrame#spRow {{ background: transparent; border: none; border-radius: 0px; }}
QLabel#cardTitle {{
    font-family: {display}; font-size: 13.5px; font-weight: 600; color: {p['text']};
    background: transparent; border: none;
}}
QLabel#srLabel {{ font-size: 13px; color: {p['text']}; background: transparent; border: none; }}
QLabel#srSub {{ font-size: 12px; color: {p['text_dim']}; background: transparent; border: none; }}
QLabel#hintLabel {{ font-size: 11px; color: {p['text_faint']}; background: transparent; border: none; }}
QPushButton#addModel {{
    padding: 7px 12px; border-radius: 8px; border: none;
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 {send_a}, stop:1 {send_b});
    color: {p['send_text']}; font-size: 12.5px; font-weight: 600;
}}
QPushButton#addModel:hover {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 {send_hover_a}, stop:1 {send_hover_b});
}}
QPushButton#addModel:disabled {{ background: {p['disabled_bg']}; color: {p['disabled_text']}; }}
QFrame#flowCard {{
    background: {p['card']}; border: 1px solid {p['border_soft']}; border-radius: 12px;
}}
QFrame#flowNode {{
    background: {p['elev']}; border: 1px solid {p['border']}; border-radius: 8px;
}}
QFrame#flowNode[active="true"] {{ border-color: {p['border']}; background: {p['elev']}; }}
QLabel#flowStage {{
    font-family: {display}; font-size: 11px; font-weight: 600; letter-spacing: 0.4px;
    color: {p['accent_text']}; background: transparent; border: none;
}}
QLabel#flowValue {{
    font-family: {mono}; font-size: 11.5px; font-weight: 400; color: {p['text']};
    background: transparent; border: none;
}}
QFrame#modelRow {{
    background: {p['card']}; border: 1px solid {p['border_soft']}; border-radius: 12px;
}}
QFrame#modelRow:hover {{ border-color: {p['border']}; }}
QFrame#modelRow[active="true"] {{ background: {p['card']}; border-color: {p['accent_border']}; }}
QLabel#modelName {{
    font-family: {display}; font-size: 13.5px; font-weight: 600; color: {p['text']};
    background: transparent; border: none;
}}
QLabel#modelActiveMark {{
    font-family: {mono}; font-size: 11px; color: {p['accent_text']};
    background: transparent; border: none;
}}
QFrame#skillRow {{
    background: transparent; border: 1px solid transparent; border-radius: 8px;
}}
QFrame#skillRow:hover {{ background: {p['hover']}; }}
QFrame#skillRow[active="true"] {{ background: {p['active_bg']}; border-color: transparent; }}
QLabel#tagChip {{
    border: 1px solid {p['border_soft']}; background: {p['elev']};
    border-radius: 8px; padding: 2px 7px; font-size: 10px; color: {p['text_dim']};
}}
QLabel#tagChipType {{
    border: 1px solid {p['accent_border']}; background: {p['accent_dim']};
    border-radius: 8px; padding: 2px 7px; font-size: 10px; font-weight: 600;
    color: {p['accent_text']};
}}
QLabel#tagChipType[kind="stt"] {{ border-color: {p['green']}; background: {p['green_dim']}; color: {p['green']}; }}
QLabel#tagChipType[kind="tts"] {{ border-color: {p['red']}; background: {p['red_dim']}; color: {p['red']}; }}
QPushButton#editBtn {{
    padding: 4px 10px; border-radius: 7px; border: 1px solid {p['border']};
    font-size: 11px; color: {p['text_dim']}; background: transparent;
}}
QPushButton#editBtn:hover {{ border-color: {p['border_strong']}; color: {p['text']}; background: {p['hover']}; }}
QPushButton#reloadBtn {{
    padding: 6px 12px; border-radius: 8px; border: 1px solid {p['border']};
    background: transparent; color: {p['text_dim']}; font-size: 12px;
}}
QPushButton#reloadBtn:hover {{ border-color: {p['border_strong']}; color: {p['text']}; background: {p['hover']}; }}
QLabel#countPill {{
    font-family: {mono}; font-size: 11px; color: {p['text_faint']}; font-weight: 400;
    background: transparent; border: none; padding: 0px;
}}
QFrame#aboutHero {{
    background: transparent; border: none; border-bottom: 1px solid {p['border_soft']}; border-radius: 0px;
}}
QFrame#aboutPaths, QFrame#aboutShortcuts {{
    border: 1px solid {p['border_soft']}; background: {p['card']}; border-radius: 12px;
}}
QFrame#aboutTag, QFrame#aboutBadge {{
    border: 1px solid {p['border_soft']}; background: {p['card']}; border-radius: 8px; padding: 3px 8px;
}}
QLabel#aboutTitle {{
    font-family: {display}; font-size: 22px; font-weight: 700; color: {p['text']};
    background: transparent; border: none;
}}
QLabel#aboutVer {{ font-size: 13px; color: {p['text_dim']}; background: transparent; border: none; }}
QLabel#aboutShortcutsTitle {{
    font-family: {display}; font-size: 13.5px; font-weight: 600; color: {p['text']};
    background: transparent; border: none;
}}
QLabel#aboutShortcutAction {{ font-size: 13px; color: {p['text_dim']}; background: transparent; border: none; }}
QLabel#aboutShortcutKey {{
    font-family: {mono}; font-size: 11px; font-weight: 400;
    color: {p['text']}; background: {p['elev']};
    border: 1px solid {p['border']}; border-radius: 6px; padding: 2px 7px;
}}
QFrame#engineHero {{
    background: {p['card']}; border: 1px solid {p['border_soft']}; border-radius: 12px;
}}
QFrame#metaTile {{
    background: {p['card']}; border: 1px solid {p['border_soft']}; border-radius: 10px;
}}
QLabel#engineMetaKey {{
    font-size: 11.5px; font-weight: 400; color: {p['text_faint']};
    background: transparent; border: none;
}}
QLabel#engineMetaValue {{
    font-family: {mono}; font-size: 12px; color: {p['text']};
    background: transparent; border: none;
}}
QFrame#errorCallout {{
    background: {p['red_dim']}; border: 1px solid {p['red']}; border-radius: 10px;
}}
QFrame#spRow {{ background: transparent; border: none; }}
QFrame#veilCard {{
    background: {p['elev']}; border: 1px solid {p['border']}; border-radius: 16px;
}}
QLabel#veilTitle {{ font-family: {display}; font-size: 16px; font-weight: 600; color: {p['text']}; background: transparent; border: none; }}
QLabel#veilSub {{ font-size: 12.5px; color: {p['text_dim']}; background: transparent; border: none; }}
QLabel#veilStep {{ font-size: 12.5px; color: {p['text_dim']}; background: transparent; border: none; }}
QLabel#veilCount {{ font-family: {mono}; font-size: 12px; color: {p['accent_text']}; background: transparent; border: none; }}
QProgressBar#veilProgress {{
    background: {p['border_soft']}; border: none; border-radius: 2px;
    min-height: 4px; max-height: 4px;
}}
QProgressBar#veilProgress::chunk {{
    border-radius: 2px;
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 {send_a}, stop:1 {send_b});
}}
QFrame#toastCard {{
    background: {p['elev']}; border: 1px solid {p['border']}; border-radius: 8px;
}}
QLabel#toastLabel {{ font-size: 12.5px; font-weight: 500; color: {p['text']}; background: transparent; border: none; }}
QFrame#modal {{ background: {p['elev']}; border: 1px solid {p['border']}; border-radius: 14px; }}

/* ---- extra mockup alignment tokens ---- */
QFrame#themeCard {{
    background: {p['card']}; border: 1px solid {p['border']}; border-radius: 12px;
}}
QFrame#themeCard:hover {{ border-color: {p['border_strong']}; }}
QFrame#themeCard[active="true"] {{ background: {p['active_bg']}; border-color: {p['accent_border']}; }}
QLabel#themeCardTitle {{
    font-family: {display}; font-size: 13px; font-weight: 600; color: {p['text']};
    background: transparent; border: none;
}}
QLabel#themeCardSub {{ font-size: 11.5px; color: {p['text_dim']}; background: transparent; border: none; }}
QLabel#paneSubTitle {{
    font-family: {display}; font-size: 14px; font-weight: 600; color: {p['text']};
    background: transparent; border: none; padding-top: 4px;
}}
QLabel#stageSelectLabel {{ font-size: 12px; font-weight: 500; color: {p['text_dim']}; background: transparent; border: none; }}
QLabel#flowArrow {{ font-size: 14px; color: {p['text_faint']}; background: transparent; border: none; }}
QLabel#modelDot {{ font-size: 13px; color: {p['text_faint']}; background: transparent; border: none; }}
QLabel#modelType {{
    font-family: {mono}; font-size: 11.5px; font-weight: 500; color: {p['accent_text']};
    background: transparent; border: none;
}}
QLabel#modelEndpoint {{
    font-family: {mono}; font-size: 12px; color: {p['text_dim']};
    background: transparent; border: none;
}}
QLabel#modelTags {{ font-size: 11px; color: {p['text_faint']}; background: transparent; border: none; }}
QPushButton#testBtn {{
    padding: 5px 10px; border-radius: 8px; border: 1px solid {p['border']};
    font-size: 12px; color: {p['text_dim']}; background: transparent;
}}
QPushButton#testBtn:hover {{ border-color: {p['border_strong']}; color: {p['text']}; background: {p['hover']}; }}
QPushButton#trashBtn {{
    border: none; border-radius: 8px; background: transparent; padding: 0px;
}}
QPushButton#trashBtn:hover {{ background: {p['hover']}; }}
QLabel#traceStatus {{
    font-family: {mono}; font-size: 10.5px; color: {p['text_faint']};
    background: transparent; border: none;
}}
QLabel#traceStatus[status="running"] {{ color: {p['accent_text']}; }}
QLabel#traceStatus[status="ok"] {{ color: {p['green']}; }}
QLabel#traceStatus[status="error"], QLabel#traceStatus[status="denied"] {{ color: {p['red']}; }}
QLabel#sTime {{ font-size: 10.5px; color: {p['text_faint']}; background: transparent; border: none; }}
QFrame#sysLine {{ background: {p['border_soft']}; border: none; }}

QPlainTextEdit#promptEdit {{
    border: 1px solid {p['border']}; border-radius: 10px;
    background: {p['code_bg']}; color: {p['text']};
    font-family: {sans}; font-size: 13px;
    padding: 12px 14px;
    selection-background-color: {p['selection_bg']};
    selection-color: {p['text']};
}}
QPlainTextEdit#promptEdit:focus {{
    border: 1.5px solid {p['accent']};
}}

/* Active sidebar row: crisp rounded inset card */
QFrame#sessionItem {{
    border: 1px solid transparent; border-radius: 10px; background: transparent;
}}
QFrame#sessionItem:hover {{ background: {p['hover']}; }}
QFrame#sessionItem[active="true"] {{
    background: {p['active_bg']};
    border: 1px solid {p['accent_border']};
}}

/* Consistent text-action buttons across all Settings pages and modals */
QPushButton#modalPrimary,
QPushButton#reloadBtn,
QPushButton#cancelBtn,
QPushButton#dangerBtn,
QPushButton#addModel {{
    min-height: 34px;
    padding: 0 14px;
    border-radius: 8px;
    font-size: 12.5px;
    font-weight: 500;
}}
QPushButton#modalPrimary,
QPushButton#addModel {{
    font-weight: 600;
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 {send_a}, stop:1 {send_b});
    color: {p['send_text']};
    border: 1px solid {send_b};
}}
QPushButton#modalPrimary:hover,
QPushButton#addModel:hover {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 {send_hover_a}, stop:1 {send_hover_b});
    border-color: {send_hover_b};
}}
QPushButton#modalPrimary:disabled,
QPushButton#addModel:disabled {{
    background: {p['disabled_bg']};
    color: {p['disabled_text']};
    border-color: {p['border_soft']};
}}
QPushButton#reloadBtn {{
    background: {p['elev']};
    color: {p['text']};
    border: 1px solid {p['border']};
}}
QPushButton#reloadBtn:hover {{
    background: {p['hover']};
    border-color: {p['border_strong']};
}}
QPushButton#cancelBtn {{
    background: transparent;
    color: {p['text_dim']};
    border: 1px solid transparent;
}}
QPushButton#cancelBtn:hover {{
    background: {p['hover']};
    color: {p['text']};
}}
QPushButton#dangerBtn {{
    background: transparent;
    color: {p['red']};
    border: 1px solid {p['red']};
}}
QPushButton#dangerBtn:hover {{
    background: {p['red_dim']};
}}
"""
