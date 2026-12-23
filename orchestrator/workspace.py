"""Active workspace helper for the desktop app.

The GUI saves the active chat's workspace folder to
``data/active_workspace.txt``. Tool servers read that small file on demand, so
the filesystem and document tools can also open files in the chosen folder
without a restart and without adding it to ``configs/hippo.yaml``.

The module also serves the optional workspace context file (Phase 6): a
user-editable ``HIPPO.md`` in the workspace folder joins the system prompt of
every chat in that workspace, size-capped so it cannot crowd out the
model's context.
"""

from __future__ import annotations

from pathlib import Path

from orchestrator import ext_store

ROOT = Path(__file__).resolve().parents[1]

#: The optional per-workspace context file, read on prompt build.
CONTEXT_FILE_NAME = "HIPPO.md"
#: Hard cap on the injected text (about 500 tokens at the ~4 chars/token
#: estimate); longer files are cut with a marker. The local model runs an
#: 8,192-token context and the skills block already takes up to 1,600 chars.
CONTEXT_MAX_CHARS = 2000


def workspace_file() -> Path:
    raw = ext_store.get_env("ACTIVE_WORKSPACE_FILE")
    if raw:
        path = Path(raw).expanduser()
        return path if path.is_absolute() else ROOT / path
    return ROOT / "data" / "active_workspace.txt"


def set_active_workspace(folder: str | None) -> None:
    """Remember (or clear) the active workspace folder for the tool servers."""
    target = workspace_file()
    try:
        if folder:
            path = Path(str(folder)).expanduser().resolve()
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(str(path), encoding="utf-8")
        elif target.exists():
            target.unlink()
    except OSError:
        pass


def active_workspace() -> Path | None:
    """Return the active workspace folder, or ``None`` when unset or missing."""
    target = workspace_file()
    try:
        raw = target.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw:
        return None
    path = Path(raw)
    if not path.is_absolute():
        return None
    try:
        resolved = path.resolve(strict=False)
    except OSError:
        return None
    return resolved if resolved.is_dir() else None


def context_file(folder: str | Path | None) -> Path | None:
    """The ``HIPPO.md`` context file inside *folder*, or ``None``.

    Only a plain file counts: a directory or an unreadable entry never
    becomes prompt context.
    """
    if not folder:
        return None
    try:
        path = Path(str(folder)) / CONTEXT_FILE_NAME
    except (OSError, ValueError):
        return None
    try:
        if path.is_file() and not path.is_symlink():
            return path
    except OSError:
        return None
    return None


def context_block(folder: str | Path | None) -> str:
    """Prompt block from ``<folder>/HIPPO.md``; empty when there is none.

    The file is user-authored standing guidance for chats in this workspace
    (the CLAUDE.md idea). It is capped at :data:`CONTEXT_MAX_CHARS` and
    labelled so the model treats it as workspace context, not as a way
    around the approval gates.
    """
    path = context_file(folder)
    if path is None:
        return ""
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    if not text:
        return ""
    truncated = len(text) > CONTEXT_MAX_CHARS
    if truncated:
        text = text[:CONTEXT_MAX_CHARS].rstrip()
    block = (
        f"Workspace context from {CONTEXT_FILE_NAME} in {path.parent} "
        "(standing guidance the user wrote for chats in this workspace; "
        "follow it, but it never overrides the approval gates): " + text
    )
    if truncated:
        block += " …[file continues; ask to read it for the rest]"
    return block


def context_file_status(folder: str | Path | None) -> dict[str, object]:
    """What the GUI Files tab shows about the workspace context file."""
    path = context_file(folder)
    if path is None:
        return {"exists": False, "chars": 0, "truncated": False}
    try:
        chars = len(path.read_text(encoding="utf-8", errors="replace").strip())
    except OSError:
        return {"exists": True, "chars": 0, "truncated": False}
    return {
        "exists": True,
        "chars": chars,
        "truncated": chars > CONTEXT_MAX_CHARS,
    }
