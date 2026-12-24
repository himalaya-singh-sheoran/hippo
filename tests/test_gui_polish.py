"""Headless smoke checks for the Phase 4 GUI polish quick wins.

Covers the About-page shortcuts cheat-sheet, the Ctrl+F / Ctrl+, shortcuts,
and the state-aware send icon (issue: the hardcoded white icon washed out when
disabled over the light-theme card). Everything stays local and offscreen.

Run: ./.venv/Scripts/python.exe test_gui_polish.py
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.environ.setdefault("HIPO_NO_OCR_WARM", "1")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

TEMP_DIR = Path(tempfile.mkdtemp(prefix="hippo-polish-"))
os.environ["HIPO_KNOWLEDGE_DB"] = str(TEMP_DIR / "hippo.db")
os.environ["HIPO_JOBS_DB"] = str(TEMP_DIR / "hippo.db")
os.environ["HIPO_ACTIVE_WORKSPACE_FILE"] = str(TEMP_DIR / "active_workspace.txt")

from orchestrator.session_store import SessionStore  # noqa: E402


def _backend(tag: str):
    from hippo_gui.backend import LocalBackend

    backend = LocalBackend()
    backend.store.close()
    backend.store = SessionStore(TEMP_DIR / f"backend-{tag}.db")
    return backend


def test_about_shortcuts_cheatsheet() -> None:
    """The About page lists the keyboard shortcuts (P4 task 2)."""
    from PySide6.QtWidgets import QApplication, QLabel

    from hippo_gui.settings import SettingsPage

    app = QApplication.instance() or QApplication([])
    backend = _backend("about")
    page = SettingsPage(backend)
    try:
        labels = [label.text() for label in page.findChildren(QLabel)]
        assert "Keyboard shortcuts" in labels, labels
        # The wired shortcuts are all listed.
        for keys in ("Ctrl+N", "Ctrl+F", "Ctrl+,", "Esc"):
            assert keys in labels, f"{keys} missing from the cheat-sheet"
        actions = [label.text() for label in page.findChildren(QLabel)]
        assert "Search chats" in actions and "Open settings" in actions, actions
    finally:
        page.close()
        backend.store.close()


def test_send_icon_follows_state() -> None:
    """The send icon is the palette send_text token when enabled and text_faint
    when disabled, so it stays readable over the light-theme card (P4 task 3)."""
    from PySide6.QtWidgets import QApplication

    from hippo_gui.theme import palette
    from hippo_gui.window import MainWindow

    app = QApplication.instance() or QApplication([])
    backend = _backend("send")
    backend.set_gui_setting("voice_on", False)
    win = MainWindow(engine=None, backend=backend)
    try:
        win.show()
        app.processEvents()

        # Enabled: white-ish send_text on the orange gradient.
        win._ready = True
        win._restarting = False
        win._response_active = False
        win._pending_send = False
        win._update_composer_state()
        app.processEvents()
        assert win.send_btn.isEnabled()
        enabled_icon = win.send_btn.icon()
        assert not enabled_icon.isNull()

        # Disabled: the faint token, a different pixmap from the enabled one.
        win._ready = False
        win._update_composer_state()
        app.processEvents()
        assert not win.send_btn.isEnabled()
        disabled_icon = win.send_btn.icon()
        assert not disabled_icon.isNull()
        assert (
            enabled_icon.pixmap(22, 22).toImage()
            != disabled_icon.pixmap(22, 22).toImage()
        ), "the icon must change colour with the button state"

        # Both themes expose the send_text token the icon uses.
        for theme in ("light", "dark"):
            assert palette(theme)["send_text"]
    finally:
        win.close()
        backend.store.close()


def test_search_and_settings_shortcuts() -> None:
    """Ctrl+F focuses the chat search and Ctrl+, opens Settings (P4 task 2)."""
    from PySide6.QtWidgets import QApplication

    from hippo_gui.window import MainWindow

    app = QApplication.instance() or QApplication([])
    backend = _backend("shortcuts")
    backend.set_gui_setting("voice_on", False)
    win = MainWindow(engine=None, backend=backend)
    try:
        win.show()
        app.processEvents()

        # The shortcuts are wired.
        assert hasattr(win, "_shortcut_search")
        assert hasattr(win, "_shortcut_settings")

        # Ctrl+F handler focuses the search box.
        win.msg_input.setFocus()
        app.processEvents()
        win._focus_search()
        app.processEvents()
        assert win.search_input.hasFocus(), "Ctrl+F must focus the search box"

        # Ctrl+, handler opens the Settings overlay.
        win.close_settings()
        app.processEvents()
        win.open_settings()
        app.processEvents()
        assert not win.settings_page.isHidden(), "Ctrl+, must open Settings"
    finally:
        win.close()
        backend.store.close()


def test_tools_loop_serves_refresh_and_restart() -> None:
    """The Tools page loop keeps running after start, so Refresh and server
    toggles finish instead of hanging until the timeout."""
    import time

    class FakeCatalogue:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def start(self):
            self.calls.append("start")
            return {}

        async def refresh(self):
            self.calls.append("refresh")
            return []

        async def restart(self):
            self.calls.append("restart")
            return {}

        async def close(self):
            self.calls.append("close")

        def list_effective(self, session_id):
            return []

        def server_statuses(self):
            return []

    backend = _backend("toolsloop")
    fake = FakeCatalogue()
    backend._catalogue = fake
    try:
        backend.start_tools_async()
        deadline = time.monotonic() + 5.0
        while not backend.tools_ready() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert backend.tools_ready(), "tools thread did not become ready"
        snapshot = backend.refresh_tools()
        assert snapshot.get("ready"), snapshot
        snapshot = backend.restart_tools()
        assert snapshot.get("ready"), snapshot
        assert "refresh" in fake.calls and "restart" in fake.calls, fake.calls
    finally:
        backend.close()
    assert "close" in fake.calls, fake.calls


def main() -> None:
    test_about_shortcuts_cheatsheet()
    test_send_icon_follows_state()
    test_search_and_settings_shortcuts()
    test_tools_loop_serves_refresh_and_restart()
    print("test_gui_polish.py: all checks passed")


if __name__ == "__main__":
    main()