"""Chat attachments for the Hippo desktop GUI.

Files are read locally. Text extraction and OCR reuse
``mcp_servers.documents_server`` so the rules stay in one place.
"""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        return max(1, int(raw)) if raw else default
    except ValueError:
        return default


MAX_FILES = _env_int("HIPO_ATTACHMENT_MAX_FILES", 6)
MAX_FILE_MB = _env_int("HIPO_ATTACHMENT_MAX_MB", 10)
MAX_FILE_BYTES = MAX_FILE_MB * 1024 * 1024
MAX_TEXT_CHARS = _env_int("HIPO_ATTACHMENT_TEXT_CHARS", 6000)
MAX_TOTAL_CHARS = _env_int("HIPO_ATTACHMENT_TOTAL_CHARS", 16000)

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}
DOCUMENT_SUFFIXES = {".pdf", ".docx", ".doc", ".html", ".htm"}
TEXT_SUFFIXES = {
    ".txt", ".md", ".markdown", ".rst", ".csv", ".json", ".log", ".yaml", ".yml",
    ".xml", ".ini", ".cfg", ".toml", ".py", ".js", ".ts", ".tsx", ".jsx", ".java",
    ".c", ".cpp", ".h", ".hpp", ".cs", ".go", ".rs", ".rb", ".php", ".sh", ".ps1",
    ".sql", ".bat",
}
SUPPORTED_SUFFIXES = IMAGE_SUFFIXES | DOCUMENT_SUFFIXES | TEXT_SUFFIXES


class AttachmentError(ValueError):
    """A user-fixable attachment problem."""


@dataclass
class Attachment:
    path: str
    name: str
    kind: str
    size: int
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    text: str = ""
    status: str = "ready"  # ready | loading | ocr | error
    error: str = ""
    ocr: bool = False

    @property
    def busy(self) -> bool:
        return self.status in {"loading", "ocr"}

    @property
    def display_error(self) -> str:
        if self.status == "error" or (self.kind == "image" and self.error and not self.ocr):
            return self.error
        return ""


def _human_size(size: int) -> str:
    value = float(max(0, int(size)))
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def make_attachment(path: str | Path) -> Attachment:
    """Validate one file and create an attachment record (no extraction yet)."""
    raw = str(path or "").strip()
    if not raw:
        raise AttachmentError("No file was chosen.")
    file_path = Path(os.path.expandvars(os.path.expanduser(raw)))
    try:
        resolved = file_path.resolve(strict=True)
    except OSError as exc:
        raise AttachmentError(f"“{file_path.name or raw}” does not exist.") from exc
    if not resolved.is_file():
        raise AttachmentError(f"“{resolved.name}” is a folder, not a file.")
    suffix = resolved.suffix.lower()
    if suffix not in SUPPORTED_SUFFIXES:
        raise AttachmentError(
            f"“{resolved.name}” is not a supported file. Use text, PDF, Word, "
            "HTML or PNG/JPEG images."
        )
    try:
        size = resolved.stat().st_size
    except OSError as exc:
        raise AttachmentError(f"I couldn't read “{resolved.name}”.") from exc
    if size > MAX_FILE_BYTES:
        raise AttachmentError(
            f"“{resolved.name}” is {_human_size(size)}. The limit is {MAX_FILE_MB} MB."
        )
    if suffix in IMAGE_SUFFIXES:
        kind = "image"
        status = "ready"
    elif suffix in DOCUMENT_SUFFIXES:
        kind = "document"
        status = "loading"
    else:
        kind = "text"
        status = "loading"
    return Attachment(
        path=str(resolved), name=resolved.name, kind=kind, size=size, status=status
    )


def load_text(attachment: Attachment) -> None:
    """Extract text for a text or document attachment (safe to call in a thread)."""
    if attachment.kind == "image":
        return
    try:
        from mcp_servers.documents_server import extract_local

        attachment.text = extract_local(attachment.path, max_chars=MAX_TEXT_CHARS)
        attachment.error = ""
        attachment.status = "ready"
    except Exception as exc:  # noqa: BLE001
        attachment.status = "error"
        attachment.error = str(exc) or "I couldn't read that file."
        attachment.text = ""


def load_image_ocr(attachment: Attachment) -> None:
    """Read text from an image attachment (safe to call in a thread)."""
    if attachment.kind != "image":
        return
    try:
        from mcp_servers.documents_server import ocr_image_file

        attachment.text = ocr_image_file(attachment.path, max_chars=MAX_TEXT_CHARS)
        if attachment.text.startswith("I couldn't read any text"):
            attachment.ocr = False
            attachment.error = attachment.text
        else:
            attachment.ocr = True
            attachment.error = ""
    except Exception as exc:  # noqa: BLE001
        attachment.ocr = False
        attachment.error = str(exc) or "OCR could not read that image."
        attachment.text = ""
    attachment.status = "ready"


def public_meta(attachment: Attachment) -> dict[str, Any]:
    """Metadata saved with the chat message event (never the full path)."""
    return {
        "name": attachment.name,
        "kind": attachment.kind,
        "size": int(attachment.size),
        "chars": len(attachment.text),
        "ocr": bool(attachment.ocr),
        "error": attachment.error if (attachment.status == "error" or not attachment.ocr) else "",
    }


def meta_label(meta: dict[str, Any]) -> str:
    name = str(meta.get("name") or "file")
    kind = str(meta.get("kind") or "text")
    size = _human_size(int(meta.get("size") or 0))
    chars = int(meta.get("chars") or 0)
    error = str(meta.get("error") or "")
    if kind == "image":
        if chars > 0:
            return f"Image · {chars} chars of text"
        if error:
            return "Image · OCR failed"
        return f"Image · {size}"
    if error:
        return "Could not read text"
    if chars > 0:
        return f"{size} · {chars} chars"
    return size


def build_user_prompt(text: str, attachments: list[Attachment]) -> str:
    """Build the text sent to the model: attachment text first, then the user ask."""
    question = str(text or "").strip()
    if not attachments:
        return question
    budget = MAX_TOTAL_CHARS
    blocks: list[str] = []
    for attachment in attachments:
        header = f"Attached image: {attachment.name}" if attachment.kind == "image" else f"Attached: {attachment.name}"
        body = str(attachment.text or "").strip()
        if attachment.busy:
            blocks.append(f"{header} (text is still loading)")
            continue
        if attachment.kind == "image":
            if body and attachment.ocr:
                if len(body) > budget:
                    body = body[: max(1, budget)].rstrip() + "…"
                budget -= len(body)
                blocks.append(f"{header}\nText in image:\n{body}")
            elif attachment.error:
                blocks.append(f"{header} (OCR could not read text: {attachment.error})")
            else:
                blocks.append(f"{header} (no text read from this image)")
            continue
        if attachment.status == "error" or attachment.error:
            blocks.append(f"{header} (text could not be read: {attachment.error or 'unreadable file'})")
            continue
        if body:
            if len(body) > budget:
                body = body[: max(1, budget)].rstrip() + "…"
            budget -= len(body)
            blocks.append(f"{header}\n{body}")
        else:
            blocks.append(f"{header} (no readable text)")
    block = "[Attached files]\n" + "\n\n".join(blocks)
    if question:
        return f"{block}\n\nUser message: {question}"
    return f"{block}\n\nPlease use the attached file(s)."
