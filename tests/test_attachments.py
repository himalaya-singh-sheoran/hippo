"""Checks for desktop chat attachments (Phase 2)."""

from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.environ.setdefault("HIPO_NO_OCR_WARM", "1")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from hippo_gui import attachments as att_mod  # noqa: E402
from hippo_gui.attachments import (  # noqa: E402
    Attachment,
    AttachmentError,
    build_user_prompt,
    load_image_ocr,
    load_text,
    make_attachment,
    public_meta,
)
from mcp_servers import documents_server  # noqa: E402


def _write(path: Path, text: str = "hello") -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def test_validation(tmp: Path) -> None:
    missing = tmp / "missing.txt"
    try:
        make_attachment(missing)
        raise AssertionError("missing file accepted")
    except AttachmentError:
        pass
    folder = tmp / "folder"
    folder.mkdir()
    try:
        make_attachment(folder)
        raise AssertionError("folder accepted")
    except AttachmentError:
        pass
    weird = _write(tmp / "archive.zip", "x")
    try:
        make_attachment(weird)
        raise AssertionError("unsupported file accepted")
    except AttachmentError:
        pass
    old_limit = att_mod.MAX_FILE_BYTES
    att_mod.MAX_FILE_BYTES = 4
    try:
        big = _write(tmp / "big.txt", "12345")
        try:
            make_attachment(big)
            raise AssertionError("oversized file accepted")
        except AttachmentError as exc:
            assert "limit" in str(exc).lower(), exc
    finally:
        att_mod.MAX_FILE_BYTES = old_limit
    note = _write(tmp / "note.md", "# Title\n\nSome notes.")
    att = make_attachment(note)
    assert att.kind == "text" and att.status == "loading"
    assert att.name == "note.md" and att.path.endswith("note.md")


def test_extraction_and_ocr(tmp: Path) -> None:
    html = _write(tmp / "page.html", "<html><body><p>Hello web</p><script>x</script></body></html>")
    att = make_attachment(html)
    load_text(att)
    assert att.status == "ready" and "Hello web" in att.text, att
    assert "script" not in att.text.lower(), att.text
    broken = Attachment(path=str(tmp / "gone.txt"), name="gone.txt", kind="text", size=1, status="loading")
    load_text(broken)
    assert broken.status == "error" and broken.error

    from PIL import Image

    image_path = tmp / "shot.png"
    Image.new("RGB", (20, 20), "white").save(image_path)
    image = make_attachment(image_path)
    assert image.kind == "image" and image.status == "ready"
    calls = []
    original = documents_server._ocr_text

    def fake_ocr(settings, path):
        calls.append(Path(path).name)
        return "Invoice 42\nTotal 10"

    documents_server._ocr_text = fake_ocr
    try:
        load_image_ocr(image)
    finally:
        documents_server._ocr_text = original
    assert calls == ["shot.png"], calls
    assert image.ocr and "Invoice 42" in image.text
    meta = public_meta(image)
    assert meta["name"] == "shot.png" and meta["kind"] == "image" and meta["ocr"] is True
    assert "path" not in meta

    prompt = build_user_prompt("What is the total?", [att, image])
    assert "[Attached files]" in prompt
    assert "Attached: page.html" in prompt and "Hello web" in prompt
    assert "Attached image: shot.png" in prompt and "Invoice 42" in prompt
    assert "User message: What is the total?" in prompt
    alone = build_user_prompt("", [att])
    assert "Please use the attached file(s)" in alone


def test_backend_message_meta(tmp: Path) -> None:
    from orchestrator.session_store import SessionStore
    from hippo_gui.backend import LocalBackend

    store = SessionStore(tmp / "attach.db")
    backend = LocalBackend()
    backend.store.close()
    backend.store = store
    sid = str(backend.ensure_session()["id"])
    meta = [{"name": "note.md", "kind": "text", "size": 12, "chars": 20, "ocr": False, "error": ""}]
    event = backend.append_message(sid, "user", "", attachments=meta)
    assert event is not None
    messages = backend.messages(sid)
    assert len(messages) == 1 and messages[0]["text"] == ""
    assert messages[0]["attachments"][0]["name"] == "note.md"
    session = backend.get_session(sid) or {}
    assert session.get("title") == "note.md", session
    assert backend.append_message(sid, "user", "   ") is None
    store.close()


def test_gui(tmp: Path) -> None:
    from PySide6.QtCore import QEvent, QMimeData, QUrl
    from PySide6.QtWidgets import QApplication, QFrame
    from orchestrator.session_store import SessionStore
    from hippo_gui.backend import LocalBackend
    from hippo_gui import window as window_mod
    from hippo_gui.window import MainWindow

    os.environ["ACTIVE_WORKSPACE_FILE"] = str(tmp / "active_workspace.txt")
    app = QApplication.instance() or QApplication([])
    store = SessionStore(tmp / "gui.db")
    backend = LocalBackend()
    backend.store.close()
    backend.store = store
    backend.set_gui_setting("voice_on", False)
    win = MainWindow(engine=None, backend=backend)
    win.show()
    app.processEvents()

    note = _write(tmp / "note.txt", "Project budget is 5000.")
    win._add_attachment_paths([str(note)])
    deadline = time.time() + 5
    while time.time() < deadline and any(a.busy for a in win._attachments):
        app.processEvents()
        time.sleep(0.02)
    app.processEvents()
    assert len(win._attachments) == 1
    att = win._attachments[0]
    assert att.status == "ready" and "5000" in att.text, att
    assert win.attach_bar.isVisible() and win.attach_flow.count() == 1

    # Drag and drop a second file with local URLs.
    other = _write(tmp / "drop.md", "Dropped notes")
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(other))])

    class FakeDrop:
        def __init__(self, data):
            self._data = data
            self.accepted = False

        def type(self):
            return QEvent.Type.Drop

        def mimeData(self):
            return self._data

        def acceptProposedAction(self):
            self.accepted = True

    drop = FakeDrop(mime)
    assert win._handle_drop_event(drop) and drop.accepted
    deadline = time.time() + 5
    while time.time() < deadline and any(a.busy for a in win._attachments):
        app.processEvents()
        time.sleep(0.02)
    app.processEvents()
    assert len(win._attachments) == 2 and win.attach_flow.count() == 2

    # Cap on files per message.
    old_max = window_mod.MAX_FILES
    window_mod.MAX_FILES = 2
    try:
        win._add_attachment_paths([str(_write(tmp / "third.txt", "three"))])
    finally:
        window_mod.MAX_FILES = old_max
    assert len(win._attachments) == 2

    # Remove one attachment.
    win._remove_attachment(win._attachments[1].id)
    app.processEvents()
    assert len(win._attachments) == 1

    class FakeEngine:
        def __init__(self):
            self.sent = []

        def send_text(self, text):
            self.sent.append(text)

    engine = FakeEngine()
    win.engine = engine
    win._ready = True
    win._update_composer_state()
    win.msg_input.setPlainText("Summarize this")
    win._send_current()
    app.processEvents()
    assert engine.sent, "engine did not get the prompt"
    prompt = engine.sent[0]
    assert "Attached: note.txt" in prompt and "5000" in prompt
    assert "User message: Summarize this" in prompt
    assert not win._attachments and not win.attach_bar.isVisible()
    assert win._messages and win._messages[-1]["attachments"][0]["name"] == "note.txt"
    user_widget = win._make_user_widget(
        win._messages[-1]["text"], win._messages[-1]["attachments"]
    )
    cards = user_widget.findChildren(QFrame, "msgAttach")
    assert len(cards) == 1

    # OCR button path on an image attachment.
    from PIL import Image

    img_path = tmp / "pic.png"
    Image.new("RGB", (10, 10), "white").save(img_path)
    win._render_chat()
    win._add_attachment_paths([str(img_path)])
    app.processEvents()
    assert win._attachments and win._attachments[-1].kind == "image"
    original = documents_server._ocr_text
    documents_server._ocr_text = lambda settings, path: "Picture text"
    try:
        win._start_ocr(win._attachments[-1].id)
        deadline = time.time() + 5
        while time.time() < deadline and win._attachments[-1].busy:
            app.processEvents()
            time.sleep(0.02)
        app.processEvents()
    finally:
        documents_server._ocr_text = original
    assert win._attachments[-1].ocr and "Picture text" in win._attachments[-1].text
    win.close()
    store.close()


def main() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="hippo-attach-test-"))
    test_validation(tmp)
    test_extraction_and_ocr(tmp)
    test_backend_message_meta(tmp)
    test_gui(tmp)
    print("test_attachments.py: all checks passed")


if __name__ == "__main__":
    main()
