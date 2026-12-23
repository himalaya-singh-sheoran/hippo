#!/usr/bin/env python3
"""Documents MCP server over stdio: extraction, building, transcription and OCR.

Four local tools. Only ``screen_ocr`` and ``doc_build`` change anything, and
both are spoken-approval gated (wired in ``tool_settings.MANDATORY_APPROVAL_TOOLS``
and ``macros.BLOCKED_TOOLS``); the other two are read-only:

- ``doc_extract(path)`` pulls plain text out of a text, Markdown, PDF, Word or
  HTML file inside the filesystem roots (the same realpath + case-insensitive
  prefix check as ``filesystem_server``). Nothing is written; the result is cut
  to ``tools.documents.max_result_chars``.
- ``doc_build(format, path, spec)`` creates one NEW Word (docx), Excel (xlsx)
  or PowerPoint (pptx) file from a small structured spec, using the installed
  ``python-docx`` / ``openpyxl`` / ``python-pptx`` libraries in this process.
  The target must be inside the filesystem roots (or the active workspace), the
  parent folder must exist, and an existing file is never overwritten. This is
  the write path the Phase 4 starter skills teach; ``sandbox_run`` cannot do it
  (its import allowlist is stdlib-only and ``open`` is banned there).
- ``media_transcribe(path)`` sends a local audio or video file to the existing
  Parakeet STT server on loopback (``tools.documents.stt_url``). WAV files that
  are already mono 16 kHz 16-bit go straight across; anything else is converted
  with ``ffmpeg`` when it is on ``PATH`` and refused politely when it is not.
  Temp files are always deleted. The file never leaves the machine.
- ``screen_ocr()`` captures the primary screen with Pillow and reads the text
  with, in order: ``tools.documents.ocr_command`` (any local command, the temp
  image path is passed as an argument or through ``{image}``), RapidOCR when
  importable, then the Tesseract CLI. The screenshot is written only to a temp
  file, OCR'd, then deleted; it is never saved under ``data/``. A background
  thread warms the RapidOCR engine at server start, because its first call
  otherwise takes ~12 s (lazy model load).

Only JSON-RPC replies go to stdout; stdout is the MCP channel.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import wave
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from orchestrator import ext_store  # noqa: E402

CONFIG_PATH = ROOT / "configs" / "hippo.yaml"

TEXT_SUFFIXES = {
    ".txt", ".md", ".markdown", ".rst", ".csv", ".json", ".log", ".yaml", ".yml",
    ".xml", ".ini", ".cfg", ".toml",
    # code files
    ".py", ".js", ".ts", ".tsx", ".jsx", ".java", ".c", ".cpp", ".h", ".hpp",
    ".cs", ".go", ".rs", ".rb", ".php", ".sh", ".ps1", ".sql", ".bat",
}
MEDIA_SUFFIXES = {
    ".mp3", ".m4a", ".mp4", ".webm", ".ogg", ".flac", ".opus", ".aac", ".wma",
    ".mov", ".mkv",
}
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
SUPPORTED_MESSAGE = (
    "I can extract text from text, Markdown, PDF, Word or HTML files."
)

logger = logging.getLogger("hippo.documents")


class DocumentError(Exception):
    """A refusal the user can hear as one short sentence."""


def _settings() -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "max_file_mb": 25,
        "max_result_chars": 4000,
        "max_pdf_pages": 30,
        "stt_url": "http://127.0.0.1:8090/v1/audio/transcriptions",
        "stt_timeout_seconds": 60,
        "max_media_mb": 100,
        "max_media_seconds": 300,
        "ocr_command": "",
    }
    try:
        config = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        config = {}
    section = ((config.get("tools") or {}).get("documents") or {}) if isinstance(config, dict) else {}
    if isinstance(section, dict):
        for key in defaults:
            value = section.get(key)
            if value not in (None, ""):
                defaults[key] = value
    return defaults


def _clip(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "… (cut off)"


# ---------------------------------------------------------------------------
# Path safety: the same roots and checks as filesystem_server
# ---------------------------------------------------------------------------

def _resolve_path(raw: Any) -> Path:
    from mcp_servers.filesystem_server import AccessError, resolve_path

    try:
        return resolve_path(raw)
    except AccessError as exc:
        raise DocumentError(str(exc)) from exc


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError as exc:
        raise DocumentError("I couldn't read that file.") from exc


# ---------------------------------------------------------------------------
# doc_extract
# ---------------------------------------------------------------------------

def _read_plain(path: Path) -> str:
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise DocumentError("I couldn't read that file.") from exc
    if b"\x00" in data[:8192]:
        raise DocumentError("That file is not text, so I can't extract it.")
    return data.decode("utf-8", errors="replace")


def _extract_pdf(path: Path, max_pages: int) -> str:
    try:
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        pages = []
        for page in reader.pages[:max_pages]:
            try:
                pages.append(page.extract_text() or "")
            except Exception:  # a damaged page must not stop the rest
                pages.append("")
        return "\n\n".join(pages)
    except DocumentError:
        raise
    except Exception:
        raise DocumentError("I couldn't read that PDF.") from None


def _extract_docx(path: Path) -> str:
    try:
        import docx

        document = docx.Document(str(path))
        parts = [paragraph.text for paragraph in document.paragraphs]
        for table in document.tables:
            for row in table.rows:
                cells = [cell.text for cell in row.cells]
                line = " ".join(part for part in cells if part).strip()
                if line:
                    parts.append(line)
        return "\n".join(parts)
    except DocumentError:
        raise
    except Exception:
        raise DocumentError("I couldn't read that Word file.") from None


def _extract_html(path: Path) -> str:
    try:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(path.read_text(encoding="utf-8", errors="replace"), "lxml")
        for tag in soup(["script", "style"]):
            tag.decompose()
        return soup.get_text("\n", strip=True)
    except DocumentError:
        raise
    except Exception:
        raise DocumentError("I couldn't read that HTML file.") from None


def extract_local(path: str | Path, *, max_chars: int | None = None) -> str:
    """Extract plain text from a local file the caller already approved.

    Used by ``doc_extract`` after the root check and by the desktop GUI for
    chat attachments, which the user picks directly with a file dialog.
    """
    file_path = Path(path)
    settings = _settings()
    if not file_path.is_file():
        raise DocumentError("That is a folder, not a file.")
    max_bytes = max(1024, int(float(settings["max_file_mb"]) * 1024 * 1024))
    size = _file_size(file_path)
    if size > max_bytes:
        raise DocumentError(
            f"That file is {size // (1024 * 1024)} MB; the limit is "
            f"{settings['max_file_mb']} MB."
        )
    suffix = file_path.suffix.lower()
    if suffix == ".pdf":
        text = _extract_pdf(file_path, max(1, int(settings["max_pdf_pages"])))
    elif suffix in {".docx", ".doc"}:
        text = _extract_docx(file_path)
    elif suffix in {".html", ".htm"}:
        text = _extract_html(file_path)
    elif suffix in TEXT_SUFFIXES:
        text = _read_plain(file_path)
    else:
        raise DocumentError(SUPPORTED_MESSAGE)
    text = "\n".join(line.rstrip() for line in text.splitlines()).strip()
    if not text:
        if suffix == ".pdf":
            return "That PDF has no readable text. It may be a scan."
        return "That file has no readable text."
    limit = int(max_chars) if max_chars is not None else int(settings["max_result_chars"])
    return _clip(text, max(1, limit))


def doc_extract(args: dict[str, Any]) -> str:
    path = _resolve_path(args.get("path"))
    return extract_local(path)


# ---------------------------------------------------------------------------
# doc_build (approval-gated write path for the skills starter packs)
# ---------------------------------------------------------------------------

DOC_FORMATS = {"docx": ".docx", "xlsx": ".xlsx", "pptx": ".pptx"}
DOC_BLOCK_STYLES = {
    "title": "Title",
    "h1": "Heading 1",
    "h2": "Heading 2",
    "h3": "Heading 3",
    "bullet": "List Bullet",
    "quote": "Quote",
    "normal": "Normal",
}
DOC_BLOCK_STYLES.setdefault("list bullet", "List Bullet")
DOC_BLOCK_STYLES.setdefault("heading 1", "Heading 1")
DOC_BLOCK_STYLES.setdefault("heading 2", "Heading 2")
MAX_DOC_BLOCKS = 300
MAX_DOC_ITEM_CHARS = 2000
MAX_DOC_SPEC_CHARS = 40000
MAX_DOC_SHEETS = 10
MAX_DOC_ROWS = 500
MAX_DOC_SLIDES = 50
MAX_DOC_BULLETS = 20


def _doc_text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if value is None or isinstance(value, (bool, int, float)):
        return str(value).strip()
    return " ".join(str(value).split())


def _doc_cell(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    text = _doc_text(value)
    if len(text) > MAX_DOC_ITEM_CHARS:
        raise DocumentError("One cell is too long; keep cells under 2000 characters.")
    return text


def _build_docx(target: Path, spec: dict[str, Any]) -> str:
    import docx

    blocks = spec.get("blocks")
    if not isinstance(blocks, list) or not blocks:
        raise DocumentError("A Word document needs a non-empty 'blocks' list.")
    if len(blocks) > MAX_DOC_BLOCKS:
        raise DocumentError(f"At most {MAX_DOC_BLOCKS} blocks per document.")
    document = docx.Document()
    count = 0
    for block in blocks:
        if isinstance(block, str):
            text, style = _doc_text(block), "Normal"
        elif isinstance(block, dict):
            text = _doc_text(block.get("text"))
            style = DOC_BLOCK_STYLES.get(
                _doc_text(block.get("style")).lower(), "Normal"
            )
        else:
            raise DocumentError("Each block is a text string or {text, style}.")
        if not text:
            continue
        if len(text) > MAX_DOC_ITEM_CHARS:
            raise DocumentError("One block is too long; split it into two paragraphs.")
        try:
            document.add_paragraph(text, style=style)
        except KeyError:
            document.add_paragraph(text)
        count += 1
    if not count:
        raise DocumentError("The blocks have no text to write.")
    document.save(str(target))
    # The full path, so the model can tell the user exactly where it landed.
    return f"Created {target} with {count} paragraph(s)."


def _build_xlsx(target: Path, spec: dict[str, Any]) -> str:
    from openpyxl import Workbook

    sheets = spec.get("sheets")
    if not isinstance(sheets, list) or not sheets:
        raise DocumentError("A workbook needs a non-empty 'sheets' list.")
    if len(sheets) > MAX_DOC_SHEETS:
        raise DocumentError(f"At most {MAX_DOC_SHEETS} sheets per workbook.")
    workbook = Workbook()
    total_rows = 0
    for index, sheet in enumerate(sheets):
        if not isinstance(sheet, dict):
            raise DocumentError("Each sheet is {name, rows}.")
        rows = sheet.get("rows")
        if not isinstance(rows, list) or not rows:
            raise DocumentError("Each sheet needs a non-empty 'rows' list.")
        if len(rows) > MAX_DOC_ROWS:
            raise DocumentError(f"At most {MAX_DOC_ROWS} rows per sheet.")
        worksheet = workbook.active if index == 0 else workbook.create_sheet()
        name = " ".join(_doc_text(sheet.get("name") or f"Sheet {index + 1}").split())[:31]
        for char in ":\\/?*[]":
            name = name.replace(char, "-")
        worksheet.title = name or f"Sheet {index + 1}"
        for row in rows:
            if not isinstance(row, list):
                raise DocumentError("Each row is a list of cell values.")
            worksheet.append([_doc_cell(cell) for cell in row])
            total_rows += 1
    workbook.save(str(target))
    return f"Created {target} with {len(sheets)} sheet(s) and {total_rows} row(s)."


def _build_pptx(target: Path, spec: dict[str, Any]) -> str:
    from pptx import Presentation

    slides = spec.get("slides")
    if not isinstance(slides, list) or not slides:
        raise DocumentError("A presentation needs a non-empty 'slides' list.")
    if len(slides) > MAX_DOC_SLIDES:
        raise DocumentError(f"At most {MAX_DOC_SLIDES} slides per presentation.")
    presentation = Presentation()
    count = 0
    for index, item in enumerate(slides, start=1):
        if not isinstance(item, dict):
            raise DocumentError("Each slide is {title, bullets, notes}.")
        title = _doc_text(item.get("title"))
        bullets_raw = item.get("bullets") or []
        if not isinstance(bullets_raw, list):
            raise DocumentError("Slide bullets must be a list of lines.")
        bullets = [_doc_text(entry) for entry in bullets_raw if _doc_text(entry)]
        if len(bullets) > MAX_DOC_BULLETS:
            raise DocumentError(f"At most {MAX_DOC_BULLETS} bullets per slide.")
        notes = _doc_text(item.get("notes"))
        for text in [title, notes, *bullets]:
            if len(text) > MAX_DOC_ITEM_CHARS:
                raise DocumentError(f"Slide {index} has a text over {MAX_DOC_ITEM_CHARS} characters.")
        layout = presentation.slide_layouts[1 if bullets else 5]
        slide = presentation.slides.add_slide(layout)
        try:
            if title and slide.shapes.title is not None:
                slide.shapes.title.text = title
            if bullets:
                frame = slide.placeholders[1].text_frame
                frame.text = bullets[0]
                for extra in bullets[1:]:
                    frame.add_paragraph().text = extra
            if notes:
                slide.notes_slide.notes_text_frame.text = notes
        except (KeyError, IndexError, ValueError) as exc:
            raise DocumentError(f"Slide {index} could not be built: {exc}") from exc
        count += 1
    presentation.save(str(target))
    return f"Created {target} with {count} slide(s)."


def _docx_blocks_from_content(content: str) -> list[dict[str, Any]]:
    """Plain text to docx blocks: blank-line paragraphs, short first line = title.

    The small local model fills a plain string far more easily than nested
    blocks (measured 2026-12-20: it sent an empty ``blocks`` list).
    """
    paragraphs = [part.strip() for part in re.split(r"\n\s*\n", content) if part.strip()]
    if not paragraphs:
        paragraphs = [line.strip() for line in content.splitlines() if line.strip()]
    blocks: list[dict[str, Any]] = []
    for index, paragraph in enumerate(paragraphs):
        style = "title" if index == 0 and len(paragraph) <= 60 else "normal"
        blocks.append({"text": paragraph, "style": style})
    return blocks


def _resolve_build_target(raw: Any) -> Path:
    """A safe absolute write target; a bare filename lands in the workspace.

    The model cannot see the chat header, so it does not know the workspace
    path — measured 2026-12-20 it invented relative paths and then claimed a
    file it never created. A relative ``path`` therefore resolves against the
    active chat workspace (the same file the filesystem guards read); the
    resolved path still goes through the roots/workspace guard.
    """
    from mcp_servers.filesystem_server import AccessError, resolve_writable_path

    text = str(raw or "").strip().strip('"')
    if not text:
        raise DocumentError("I need a path for the new file.")
    if not Path(text).is_absolute():
        from orchestrator.workspace import active_workspace

        workspace = active_workspace()
        if workspace is None:
            raise DocumentError(
                "That is not a full path, and no workspace folder is set for "
                "this chat — pick one with the workspace chip, or give a full "
                "path starting with the drive."
            )
        text = str(workspace / text)
    try:
        return resolve_writable_path(text)
    except AccessError as exc:
        raise DocumentError(str(exc)) from exc


def doc_build(args: dict[str, Any]) -> str:
    fmt = _doc_text(args.get("format")).lower()
    if fmt not in DOC_FORMATS:
        raise DocumentError("I can build docx, xlsx or pptx files.")
    try:
        config = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        config = {}
    filesystem_section = ((config.get("tools") or {}).get("filesystem") or {})
    if isinstance(filesystem_section, dict) and filesystem_section.get("read_only") is True:
        raise DocumentError("File writing is switched off in the config.")
    target = _resolve_build_target(args.get("path"))
    if target.suffix.lower() != DOC_FORMATS[fmt]:
        raise DocumentError(f"A {fmt} file must end in {DOC_FORMATS[fmt]}.")
    if target.exists():
        raise DocumentError("That file already exists; pick another name.")
    spec = args.get("spec")
    if not isinstance(spec, dict):
        content = args.get("content")
        if fmt == "docx" and isinstance(content, str) and content.strip():
            # Plain-text fallback: the small model fills this far more easily.
            spec = {"blocks": _docx_blocks_from_content(content)}
        else:
            raise DocumentError(
                "The spec must be an object — or pass 'content' plain text for a docx."
            )
    if len(json.dumps(spec, ensure_ascii=False, default=str)) > MAX_DOC_SPEC_CHARS:
        raise DocumentError("That document spec is too large.")
    if fmt == "docx":
        return _build_docx(target, spec)
    if fmt == "xlsx":
        return _build_xlsx(target, spec)
    return _build_pptx(target, spec)


# ---------------------------------------------------------------------------
# media_transcribe
# ---------------------------------------------------------------------------

def _wav_is_ready(path: Path) -> bool:
    try:
        with wave.open(str(path), "rb") as wav:
            return (
                wav.getnchannels() == 1
                and wav.getsampwidth() == 2
                and wav.getframerate() == 16000
                and wav.getnframes() > 0
            )
    except (wave.Error, EOFError, OSError):
        return False


def _wav_seconds(path: Path) -> float:
    try:
        with wave.open(str(path), "rb") as wav:
            rate = wav.getframerate() or 16000
            return wav.getnframes() / float(rate)
    except (wave.Error, EOFError, OSError):
        return 0.0


def _ffmpeg() -> str:
    found = shutil.which("ffmpeg")
    if not found:
        raise DocumentError(
            "I need ffmpeg to convert that file, and it is not on this machine."
        )
    return found


def _convert_to_wav(source: Path, target: Path) -> None:
    command = [
        _ffmpeg(), "-y", "-loglevel", "error", "-i", str(source),
        "-ac", "1", "-ar", "16000", "-sample_fmt", "s16", str(target),
    ]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=120,
            # No console window flash on Windows (the GUI has no console).
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        raise DocumentError("That media file took too long to convert.") from None
    except OSError:
        raise DocumentError("I couldn't run ffmpeg.") from None
    if result.returncode != 0 or not target.is_file():
        raise DocumentError("I couldn't convert that media file.")


def _is_loopback(url: str) -> bool:
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        return False
    return host.lower() in LOOPBACK_HOSTS


def _post_to_stt(stt_url: str, wav_path: Path, timeout: float) -> str:
    import httpx

    try:
        with wav_path.open("rb") as handle:
            response = httpx.post(
                stt_url,
                files={"file": (wav_path.name, handle, "audio/wav")},
                data={"response_format": "json"},
                timeout=timeout,
            )
    except httpx.HTTPError as exc:
        raise DocumentError(
            "The local speech-to-text server is not answering. Start it with "
            "scripts\\start-stt.ps1."
        ) from exc
    if response.status_code != 200:
        detail = " ".join(str(response.text).split())[:160]
        raise DocumentError(f"The speech-to-text server said: {detail}")
    try:
        payload = response.json()
    except ValueError:
        return str(response.text)
    if isinstance(payload, dict):
        return str(payload.get("text") or "")
    return str(payload)


def media_transcribe(args: dict[str, Any]) -> str:
    settings = _settings()
    path = _resolve_path(args.get("path"))
    if not path.is_file():
        raise DocumentError("That is a folder, not a file.")
    max_bytes = max(1024, int(float(settings["max_media_mb"]) * 1024 * 1024))
    if _file_size(path) > max_bytes:
        raise DocumentError("That media file is too large.")
    stt_url = str(settings["stt_url"]).strip()
    if not _is_loopback(stt_url):
        raise DocumentError("Transcription only works with the local STT server on this machine.")
    suffix = path.suffix.lower()
    if suffix != ".wav" and suffix not in MEDIA_SUFFIXES:
        raise DocumentError(
            "I can transcribe WAV audio and common media files like MP3 or MP4."
        )
    temp_dir: Path | None = None
    try:
        if suffix == ".wav" and _wav_is_ready(path):
            wav_path = path
        else:
            # A WAV the STT server cannot take is converted like the rest.
            temp_dir = Path(tempfile.mkdtemp(prefix="hippo-media-"))
            wav_path = temp_dir / "converted.wav"
            _convert_to_wav(path, wav_path)
        seconds = _wav_seconds(wav_path)
        max_seconds = float(settings["max_media_seconds"])
        if seconds > max_seconds:
            raise DocumentError(
                f"That file is {int(seconds)} seconds long; the limit is "
                f"{int(max_seconds)} seconds."
            )
        text = _post_to_stt(
            stt_url, wav_path, max(1.0, float(settings["stt_timeout_seconds"]))
        )
    finally:
        if temp_dir is not None:
            shutil.rmtree(temp_dir, ignore_errors=True)
    text = " ".join(str(text).split())
    if not text:
        return "I couldn't hear any words in that file."
    return _clip(text, int(settings["max_result_chars"]))


# ---------------------------------------------------------------------------
# screen_ocr
# ---------------------------------------------------------------------------

_OCR_ENGINE: Any = None
_OCR_LOCK = threading.Lock()


def _capture_screen() -> Any:
    """Grab the primary screen. Patched in the tests."""
    from PIL import ImageGrab

    return ImageGrab.grab()


def _rapidocr_engine() -> Any:
    global _OCR_ENGINE
    with _OCR_LOCK:
        if _OCR_ENGINE is None:
            from rapidocr import RapidOCR

            _OCR_ENGINE = RapidOCR()
        return _OCR_ENGINE


def _warm_ocr() -> None:
    try:
        _rapidocr_engine()
        logger.info("RapidOCR engine is warm")
    except Exception:
        logger.debug("RapidOCR warm-up skipped", exc_info=True)


def _maybe_warm_ocr() -> None:
    if os.environ.get("HIPO_NO_OCR_WARM", "").strip():
        # Tests import this module; they must not pay for a model warm-up.
        return
    try:
        settings = _settings()
    except Exception:
        return
    if str(settings.get("ocr_command") or "").strip():
        return
    try:
        import rapidocr  # noqa: F401
    except ImportError:
        return
    threading.Thread(target=_warm_ocr, name="hippo-ocr-warm", daemon=True).start()


def _run_ocr_command(command: str, image_path: Path) -> str:
    # The command is hand-written in the trusted config, so a shell is fine;
    # the image path is quoted for spaces.
    text = command.strip()
    if "{image}" in text:
        full = text.replace("{image}", f'"{image_path}"')
    else:
        full = text + f' "{image_path}"'
    try:
        result = subprocess.run(
            full,
            capture_output=True,
            text=True,
            timeout=60,
            shell=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        raise DocumentError("The OCR command took too long.") from None
    except OSError:
        raise DocumentError("I couldn't run the OCR command.") from None
    if result.returncode != 0:
        raise DocumentError("The OCR command failed.")
    return str(result.stdout or "")


def _run_rapidocr(image_path: Path) -> str:
    engine = _rapidocr_engine()
    result = engine(str(image_path))
    txts = getattr(result, "txts", None) or ()
    return "\n".join(str(item) for item in txts)


def _run_tesseract(image_path: Path) -> str:
    exe = shutil.which("tesseract")
    if not exe:
        raise DocumentError("Tesseract is not on this machine.")
    try:
        result = subprocess.run(
            [exe, str(image_path), "stdout"],
            capture_output=True,
            text=True,
            timeout=60,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        raise DocumentError("Tesseract took too long.") from None
    except OSError:
        raise DocumentError("I couldn't run Tesseract.") from None
    if result.returncode != 0:
        raise DocumentError("Tesseract failed.")
    return str(result.stdout or "")


def _ocr_text(settings: dict[str, Any], image_path: Path) -> str:
    command = str(settings.get("ocr_command") or "").strip()
    if command:
        return _run_ocr_command(command, image_path)
    try:
        return _run_rapidocr(image_path)
    except ImportError:
        pass
    except Exception:
        logger.exception("RapidOCR failed on the screen capture")
    if shutil.which("tesseract"):
        try:
            return _run_tesseract(image_path)
        except Exception:
            logger.exception("Tesseract failed on the screen capture")
    raise DocumentError(
        "OCR is not set up. Install RapidOCR, put Tesseract on the PATH, or set "
        "tools.documents.ocr_command."
    )


IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}


def ocr_image_file(path: str | Path, *, max_chars: int | None = None) -> str:
    """Read text from one local image file (used by the GUI attachment chips)."""
    image_path = Path(path)
    if not image_path.is_file():
        raise DocumentError("That is a folder, not a file.")
    if image_path.suffix.lower() not in IMAGE_SUFFIXES:
        raise DocumentError("OCR works on PNG, JPEG, WebP, BMP or TIFF images.")
    settings = _settings()
    text = _ocr_text(settings, image_path)
    text = "\n".join(line.rstrip() for line in str(text).splitlines()).strip()
    if not text:
        return "I couldn't read any text from that image."
    limit = int(max_chars) if max_chars is not None else int(settings["max_result_chars"])
    return _clip(text, max(1, limit))


def screen_ocr(args: dict[str, Any]) -> str:
    del args
    settings = _settings()
    try:
        image = _capture_screen()
    except Exception:
        logger.exception("Screen capture failed")
        raise DocumentError("I couldn't capture the screen.") from None
    temp_dir = Path(tempfile.mkdtemp(prefix="hippo-ocr-"))
    image_path = temp_dir / "screen.png"
    try:
        image.save(image_path, format="PNG")
        text = _ocr_text(settings, image_path)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
    text = "\n".join(line.rstrip() for line in str(text).splitlines()).strip()
    if not text:
        return "I couldn't read any text from the screen."
    return _clip(text, int(settings["max_result_chars"]))


_maybe_warm_ocr()

HANDLERS: dict[str, Callable[[dict[str, Any]], str]] = {
    "doc_extract": doc_extract,
    "doc_build": doc_build,
    "media_transcribe": media_transcribe,
    "screen_ocr": screen_ocr,
}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "doc_extract",
        "description": (
            "Extract the plain text of one local file: text, Markdown, PDF, Word "
            "(DOCX) or HTML. The path must be inside the user's folders. A scanned "
            "PDF with no text layer says so. Read-only; no approval needed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Full file path, e.g. C:\\Users\\You\\Documents\\note.md",
                }
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "doc_build",
        "description": (
            "Create one NEW Word (docx), Excel (xlsx) or PowerPoint (pptx) file "
            "from content. Preferred: pass a bare filename — the file is created "
            "in the chat's active workspace folder. A full absolute path works "
            "only inside an allowed folder. The file must not exist yet; the "
            "user confirms first and sees the landing path. Simplest docx: "
            "{\"format\": \"docx\", \"path\": \"report.docx\", \"content\": "
            "\"Title\\n\\nFirst paragraph.\\n\\nSecond paragraph.\"}. "
            "Structured shapes — docx spec: {\"blocks\": [{\"text\": \"...\", "
            "\"style\": \"title|h1|h2|h3|bullet|quote|normal\"}]}; xlsx: "
            "{\"sheets\": [{\"name\": \"...\", \"rows\": [[cell, ...], ...]}]}; "
            "pptx: {\"slides\": [{\"title\": \"...\", \"bullets\": [\"line\", "
            "...], \"notes\": \"...\"}]}."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "format": {
                    "type": "string",
                    "enum": ["docx", "xlsx", "pptx"],
                    "description": "Which document type to build",
                },
                "path": {
                    "type": "string",
                    "description": (
                        "Bare filename for the new file (recommended — created "
                        "in the chat's workspace), or a full absolute path whose "
                        "parent folder exists. Never copy an example path from "
                        "the docs; use the workspace or the user's exact words."
                    ),
                },
                "spec": {
                    "type": "object",
                    "description": (
                        "The document content in the format's shape (see the "
                        "description). For docx, 'content' is an easier alternative."
                    ),
                },
                "content": {
                    "type": "string",
                    "description": (
                        "docx only: plain text. Blank-line-separated paragraphs "
                        "become paragraphs and a short first line becomes the "
                        "title. Use this instead of 'spec' for simple documents."
                    ),
                },
            },
            "required": ["format", "path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "media_transcribe",
        "description": (
            "Turn one local audio or video file into text with the local "
            "speech-to-text server on this machine; the file never leaves the "
            "computer. WAV works directly; MP3, M4A, MP4 and similar are converted "
            "when ffmpeg is available. Use it when the user names a recording."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Full file path of the audio or video file",
                }
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "screen_ocr",
        "description": (
            "Read the text visible on the user's screen and return it. The user "
            "confirms out loud first; the screenshot is only a temp file and is "
            "deleted right after. Never call it to look at a password field."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
]


def _ok(text: str) -> dict[str, Any]:
    return {
        "ok": True,
        "result": text,
        "error": None,
        "content": [{"type": "text", "text": text}],
        "isError": False,
    }


def _fail(text: str) -> dict[str, Any]:
    return {
        "ok": False,
        "result": None,
        "error": text,
        "content": [{"type": "text", "text": text}],
        "isError": True,
    }


def call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    handler = HANDLERS.get(name)
    if handler is None:
        return _fail(f"I don't have a tool called {name!r}.")
    try:
        return _ok(handler(arguments))
    except DocumentError as exc:
        return _fail(str(exc))
    except Exception:  # a tool must never kill the server
        logger.exception("Document tool %s failed", name)
        return _fail("Something went wrong with that file. Let me try again.")


def handle_message(message: dict[str, Any]) -> dict[str, Any] | None:
    method = message.get("method")
    request_id = message.get("id")
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": str(
                    message.get("params", {}).get("protocolVersion") or "2024-11-05"
                ),
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "hippo-documents", "version": "1.0"},
            },
        }
    if method in {"notifications/initialized", "notifications/cancelled"}:
        return None
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = message.get("params") or {}
        name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32602, "message": "arguments must be an object"},
            }
        return {"jsonrpc": "2.0", "id": request_id, "result": call_tool(name, arguments)}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if request_id is None:
        return None
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": -32601, "message": f"Unknown method {method}"},
    }


def main() -> None:
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(message, dict):
            continue
        response = handle_message(message)
        if response is not None:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
