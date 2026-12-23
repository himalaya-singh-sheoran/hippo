"""Checks for the documents server (PENDING 2.1-2.3).

Run with ``./.venv/Scripts/python.exe test_documents_server.py``.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ["HIPO_NO_OCR_WARM"] = "1"
TEMP_DIR = Path(tempfile.mkdtemp(prefix="hippo-documents-"))
NOTES_DIR = TEMP_DIR / "notes"
NOTES_DIR.mkdir()
os.environ["HIPO_FILESYSTEM_ROOTS"] = str(NOTES_DIR)

from mcp_servers import documents_server as server  # noqa: E402
from orchestrator import macros, tool_settings  # noqa: E402

CHECKS = 0


def ok(condition: bool, label: str) -> None:
    global CHECKS
    CHECKS += 1
    assert condition, f"FAILED: {label}"


def call(tool: str, **arguments: object) -> dict:
    return server.call_tool(tool, {**arguments})


def text(reply: dict) -> str:
    return str(reply.get("result") or reply.get("error") or "")


def under(path: str) -> str:
    return str(NOTES_DIR / path)


def patch(attr: str, value: object):
    """Set a module attribute and return a restore function."""
    original = getattr(server, attr)
    setattr(server, attr, value)

    def restore() -> None:
        setattr(server, attr, original)

    return restore


def make_wav(path: Path, seconds: float = 0.5, rate: int = 16000, channels: int = 1) -> None:
    frames = int(seconds * rate)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(b"\x00\x00" * frames * channels)


def make_pdf(path: Path, line: str = "Hello PDF text") -> None:
    """A minimal valid one-page PDF with one line of text."""
    content = f"BT /F1 24 Tf 72 720 Td ({line}) Tj ET".encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R"
        b" /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for index, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += str(index).encode() + b" 0 obj\n" + body + b"\nendobj\n"
    xref_offset = len(out)
    out += b"xref\n0 " + str(len(objects) + 1).encode() + b"\n"
    out += b"0000000000 65535 f \n"
    for offset in offsets:
        out += ("%010d 00000 n \n" % offset).encode()
    out += (
        b"trailer\n<< /Size " + str(len(objects) + 1).encode() + b" /Root 1 0 R >>\n"
        b"startxref\n" + str(xref_offset).encode() + b"\n%%EOF\n"
    )
    path.write_bytes(bytes(out))


class FakeSTT(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        body = json.dumps({"text": "hello world"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


# ---------------------------------------------------------------------------
# doc_extract (2.2)
# ---------------------------------------------------------------------------

def test_doc_extract() -> None:
    plain = NOTES_DIR / "note.txt"
    plain.write_text("First line\nSecond line\n", encoding="utf-8")
    reply = call("doc_extract", path=str(plain))
    ok(reply["ok"] and "First line" in text(reply), "text file extracts")

    markdown = NOTES_DIR / "note.md"
    markdown.write_text("# Title\n\nBody here.\n", encoding="utf-8")
    reply = call("doc_extract", path=str(markdown))
    ok(reply["ok"] and "Body here." in text(reply), "markdown extracts")

    html_file = NOTES_DIR / "page.html"
    html_file.write_text(
        "<html><head><style>p{color:red}</style><script>evil()</script></head>"
        "<body><p>Visible words</p></body></html>",
        encoding="utf-8",
    )
    reply = call("doc_extract", path=str(html_file))
    ok(reply["ok"] and "Visible words" in text(reply), "html extracts")
    ok("evil()" not in text(reply) and "color:red" not in text(reply),
       "html scripts and styles are dropped")

    docx_path = NOTES_DIR / "doc.docx"
    import docx

    document = docx.Document()
    document.add_paragraph("Word paragraph")
    table = document.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text = "cell-a"
    table.rows[0].cells[1].text = "cell-b"
    document.save(str(docx_path))
    reply = call("doc_extract", path=str(docx_path))
    ok(reply["ok"] and "Word paragraph" in text(reply), "docx paragraphs extract")
    ok("cell-a" in text(reply) and "cell-b" in text(reply), "docx table cells extract")

    pdf_path = NOTES_DIR / "doc.pdf"
    make_pdf(pdf_path)
    reply = call("doc_extract", path=str(pdf_path))
    ok(reply["ok"] and "Hello PDF text" in text(reply), "pdf text extracts")

    blank_pdf = NOTES_DIR / "blank.pdf"
    make_pdf(blank_pdf, "")
    reply = call("doc_extract", path=str(blank_pdf))
    ok(reply["ok"] and "no readable text" in text(reply), "scanned/blank pdf says so")

    broken_pdf = NOTES_DIR / "broken.pdf"
    broken_pdf.write_bytes(b"%PDF-1.4 garbage that is not a pdf at all" * 4)
    reply = call("doc_extract", path=str(broken_pdf))
    ok(not reply["ok"] and "PDF" in text(reply), "broken pdf refuses briefly")

    broken_docx = NOTES_DIR / "broken.docx"
    broken_docx.write_bytes(b"not a word file")
    reply = call("doc_extract", path=str(broken_docx))
    ok(not reply["ok"] and "Word" in text(reply), "broken docx refuses briefly")

    weird = NOTES_DIR / "file.xyz"
    weird.write_text("data", encoding="utf-8")
    reply = call("doc_extract", path=str(weird))
    ok(not reply["ok"] and "Markdown" in text(reply), "unknown suffix lists the types")

    binary = NOTES_DIR / "binary.bin"
    binary.write_bytes(b"\x00\x01\x02")
    reply = call("doc_extract", path=str(binary))
    ok(not reply["ok"], "unsupported binary refuses")

    outside = TEMP_DIR / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    reply = call("doc_extract", path=str(outside))
    ok(not reply["ok"] and "access" in text(reply).lower(), "path outside roots refused")
    reply = call("doc_extract", path="note.txt")
    ok(not reply["ok"], "relative path refused")
    reply = call("doc_extract", path=str(NOTES_DIR / ".." / "notes" / "note.txt"))
    ok(not reply["ok"], "dot-dot path refused")
    reply = call("doc_extract", path=str(NOTES_DIR / "missing.txt"))
    ok(not reply["ok"], "missing file refused")

    # Caps come from tools.documents; patch the settings reader for a fast test.
    restore = patch("_settings", lambda: {**_base_settings(), "max_file_mb": 0})
    try:
        big = NOTES_DIR / "big.txt"
        big.write_text("x" * 4096, encoding="utf-8")
        reply = call("doc_extract", path=str(big))
        ok(not reply["ok"] and "limit is" in text(reply), "oversized file refused")
    finally:
        restore()

    restore = patch("_settings", lambda: {**_base_settings(), "max_result_chars": 60})
    try:
        long_file = NOTES_DIR / "long.txt"
        long_file.write_text("word " * 200, encoding="utf-8")
        reply = call("doc_extract", path=str(long_file))
        ok(reply["ok"] and "cut off" in text(reply), "long output is cut with a note")
        ok(len(text(reply)) <= 80, "cut stays near the limit")
    finally:
        restore()


def _base_settings() -> dict:
    return {
        "max_file_mb": 25,
        "max_result_chars": 4000,
        "max_pdf_pages": 30,
        "stt_url": "",
        "stt_timeout_seconds": 60,
        "max_media_mb": 100,
        "max_media_seconds": 300,
        "ocr_command": "",
    }


# ---------------------------------------------------------------------------
# media_transcribe (2.3)
# ---------------------------------------------------------------------------

def test_media_transcribe() -> None:
    fake = ThreadingHTTPServer(("127.0.0.1", 0), FakeSTT)
    thread = threading.Thread(target=fake.serve_forever, daemon=True)
    thread.start()
    stt_url = f"http://127.0.0.1:{fake.server_address[1]}/v1/audio/transcriptions"
    try:
        settings = {**_base_settings(), "stt_url": stt_url}
        restore = patch("_settings", lambda: settings)
        try:
            wav_path = NOTES_DIR / "voice.wav"
            make_wav(wav_path)
            reply = call("media_transcribe", path=str(wav_path))
            ok(reply["ok"] and text(reply) == "hello world", "ready WAV transcribes")

            too_long = NOTES_DIR / "long.wav"
            make_wav(too_long, seconds=2.0)
            short = {**settings, "max_media_seconds": 1}
            restore2 = patch("_settings", lambda: short)
            try:
                reply = call("media_transcribe", path=str(too_long))
                ok(not reply["ok"] and "seconds" in text(reply), "too-long WAV refused")
            finally:
                restore2()

            mp3_path = NOTES_DIR / "song.mp3"
            mp3_path.write_bytes(b"ID3 fake mp3")
            restore_which = patch("shutil", _FakeShutilNone())
            try:
                reply = call("media_transcribe", path=str(mp3_path))
                ok(not reply["ok"] and "ffmpeg" in text(reply),
                   "non-WAV without ffmpeg refuses by name")
            finally:
                restore_which()

            remote = {**settings, "stt_url": "http://example.com/transcribe"}
            restore3 = patch("_settings", lambda: remote)
            try:
                reply = call("media_transcribe", path=str(wav_path))
                ok(not reply["ok"] and "local" in text(reply).lower(),
                   "non-loopback STT URL refused")
            finally:
                restore3()

            weird = NOTES_DIR / "clip.avi"
            weird.write_bytes(b"RIFF fake")
            reply = call("media_transcribe", path=str(weird))
            ok(not reply["ok"] and "WAV" in text(reply), "unknown media suffix refused")
        finally:
            restore()
    finally:
        fake.shutdown()
        fake.server_close()

    outside = TEMP_DIR / "outside.wav"
    make_wav(outside)
    reply = call("media_transcribe", path=str(outside))
    ok(not reply["ok"], "media path outside roots refused")


class _FakeShutilNone:
    """Stands in for shutil: which() always None, everything else real."""

    def __init__(self) -> None:
        self._real = shutil

    def which(self, name: str) -> str | None:
        return None

    def __getattr__(self, name: str):  # rmtree and friends stay real
        return getattr(self._real, name)


def test_media_conversion_flow() -> None:
    """The convert branch: a patched converter produces the ready WAV."""
    fake = ThreadingHTTPServer(("127.0.0.1", 0), FakeSTT)
    threading.Thread(target=fake.serve_forever, daemon=True).start()
    stt_url = f"http://127.0.0.1:{fake.server_address[1]}/v1/audio/transcriptions"
    try:
        settings = {**_base_settings(), "stt_url": stt_url}
        restores = [
            patch("_settings", lambda: settings),
            patch("_convert_to_wav", lambda source, target: make_wav(target, seconds=0.2)),
        ]
        try:
            mp3_path = NOTES_DIR / "clip.mp3"
            mp3_path.write_bytes(b"ID3 fake mp3")
            reply = call("media_transcribe", path=str(mp3_path))
            ok(reply["ok"] and text(reply) == "hello world",
               "non-ready media converts then transcribes")
        finally:
            for restore in restores:
                restore()
    finally:
        fake.shutdown()
        fake.server_close()


# ---------------------------------------------------------------------------
# screen_ocr (2.1)
# ---------------------------------------------------------------------------

def _fake_image():
    from PIL import Image

    return Image.new("RGB", (200, 50), "white")


def test_screen_ocr() -> None:
    # Approval wiring: mandatory approval, prompt, macro block.
    ok("screen_ocr" in tool_settings.MANDATORY_APPROVAL_TOOLS, "screen_ocr needs approval")
    ok("screen_ocr" in tool_settings.APPROVAL_PROMPTS, "approval prompt exists")
    ok("screen_ocr" in macros.BLOCKED_TOOLS, "macros cannot chain screen_ocr")
    ok(doc_extract_not_blocked(), "doc_extract and media_transcribe are not gated")
    # doc_build writes a new Office file, so it is gated like the other writes.
    ok("doc_build" in tool_settings.MANDATORY_APPROVAL_TOOLS, "doc_build needs approval")
    ok("doc_build" in tool_settings.APPROVAL_PROMPTS, "doc_build prompt exists")
    ok("doc_build" in macros.BLOCKED_TOOLS, "macros cannot chain doc_build")

    restore_capture = patch("_capture_screen", _fake_image)
    try:
        # ocr_command with the path appended as an argument.
        script = TEMP_DIR / "fake_ocr.py"
        script.write_text(
            "import sys\nprint('FAKE OCR TEXT for', sys.argv[1])\n", encoding="utf-8"
        )
        settings = {**_base_settings(), "ocr_command": f'"{sys.executable}" "{script}"'}
        restore = patch("_settings", lambda: settings)
        try:
            reply = call("screen_ocr")
            ok(reply["ok"] and "FAKE OCR TEXT" in text(reply), "ocr_command runs")
            ok(".png" in text(reply), "the image path is passed as an argument")
        finally:
            restore()
        leftovers = [p for p in Path(tempfile.gettempdir()).glob("hippo-ocr-*")]
        ok(not leftovers, "the temp screenshot folder is deleted")

        # The {image} placeholder form.
        settings = {
            **_base_settings(),
            "ocr_command": f'"{sys.executable}" "{script}" {{image}}',
        }
        restore = patch("_settings", lambda: settings)
        try:
            reply = call("screen_ocr")
            ok(reply["ok"] and "FAKE OCR TEXT" in text(reply), "{image} placeholder works")
        finally:
            restore()

        # RapidOCR path, with a stub engine.
        class StubResult:
            txts = ("Line one", "Line two")

        class StubEngine:
            def __call__(self, path: str) -> StubResult:
                return StubResult()

        restore = patch("_rapidocr_engine", lambda: StubEngine())
        try:
            reply = call("screen_ocr")
            ok(reply["ok"] and "Line one" in text(reply) and "Line two" in text(reply),
               "RapidOCR result is used")
        finally:
            restore()

        # No backend anywhere: a clear "not set up" message.
        def _no_rapidocr() -> None:
            raise ImportError("no rapidocr here")

        restores = [
            patch("_rapidocr_engine", _no_rapidocr),
            patch("shutil", _FakeShutilNone()),
        ]
        try:
            reply = call("screen_ocr")
            ok(not reply["ok"] and "OCR is not set up" in text(reply),
               "missing backend says so clearly")
        finally:
            for restore in restores:
                restore()

        # Empty OCR result.
        class EmptyResult:
            txts = ()

        class EmptyEngine:
            def __call__(self, path: str) -> EmptyResult:
                return EmptyResult()

        restore = patch("_rapidocr_engine", lambda: EmptyEngine())
        try:
            reply = call("screen_ocr")
            ok(reply["ok"] and "couldn't read any text" in text(reply),
               "empty OCR says nothing was readable")
        finally:
            restore()

        # Capture failure.
        def _broken_capture():
            raise RuntimeError("no display")

        restore = patch("_capture_screen", _broken_capture)
        try:
            reply = call("screen_ocr")
            ok(not reply["ok"] and "capture" in text(reply).lower(),
               "capture failure refuses briefly")
        finally:
            restore()

        # Output cap.
        restore = patch("_capture_screen", _fake_image)
        settings = {**_base_settings(), "max_result_chars": 40}

        class LongResult:
            txts = ("x" * 200,)

        class LongEngine:
            def __call__(self, path: str) -> LongResult:
                return LongResult()

        restores = [
            patch("_settings", lambda: settings),
            patch("_rapidocr_engine", lambda: LongEngine()),
        ]
        try:
            reply = call("screen_ocr")
            ok(reply["ok"] and "cut off" in text(reply), "long OCR output is cut")
        finally:
            for restore in restores:
                restore()
    finally:
        restore_capture()


def doc_extract_not_blocked() -> bool:
    return "doc_extract" not in macros.BLOCKED_TOOLS and (
        "media_transcribe" not in macros.BLOCKED_TOOLS
    )


# ---------------------------------------------------------------------------
# Server protocol
# ---------------------------------------------------------------------------

def test_server_protocol() -> None:
    listed = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    names = [tool["name"] for tool in listed["result"]["tools"]]
    ok(
        names == ["doc_extract", "doc_build", "media_transcribe", "screen_ocr"],
        "tools/list order",
    )
    init = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {}})
    ok(init["result"]["serverInfo"]["name"] == "hippo-documents", "server identity")
    ok(server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "ping"})["result"] == {},
       "ping works")


def main() -> None:
    try:
        test_doc_extract()
        test_media_transcribe()
        test_media_conversion_flow()
        test_screen_ocr()
        test_server_protocol()
    finally:
        shutil.rmtree(TEMP_DIR, ignore_errors=True)
    print(f"test_documents_server.py: {CHECKS} checks passed")


if __name__ == "__main__":
    main()
