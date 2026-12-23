#!/usr/bin/env python3
"""Local knowledge MCP server over stdio: notes search and pinned preferences.

- ``kb_search`` finds passages in the user's own notes (Markdown, text, PDF and
  DOCX files) under the roots in ``configs/hippo.yaml`` (``tools.knowledge``).
  Changed files are re-indexed in short slices into the local SQLite FTS5 table
  ``fts5_knowledge``; the search is a BM25 query, so it needs no model and no
  network. Only files inside the configured roots are read.
- ``preference_save`` and ``preference_read`` store short personal facts (name,
  city, signature, default recipient) in the ``preferences`` table, sealed with
  Windows DPAPI. The voice client adds them to the session instructions, so
  history compaction does not drop them.

Only JSON-RPC replies go to stdout; stdout is the MCP channel.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from orchestrator import preferences  # noqa: E402
from orchestrator import ext_store  # noqa: E402

CONFIG_PATH = ROOT / "configs" / "hippo.yaml"
CHUNK_CHARS = 1600
CHUNK_OVERLAP = 200
SKIP_DIRS = {
    "node_modules", "__pycache__", ".git", ".svn", ".hg", ".venv", "venv",
    "site-packages", "dist", "build", ".idea", ".vscode", "appdata",
}
DEFAULT_EXTENSIONS = (".md", ".markdown", ".txt", ".rst", ".pdf", ".docx")
MAX_SNIPPET_CHARS = 200

logger = logging.getLogger("hippo.knowledge")


class KnowledgeError(Exception):
    """A refusal the user can hear as one short sentence."""


def _one_line(value: Any, limit: int = 200) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _settings() -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "roots": ["~/Documents"],
        "extensions": list(DEFAULT_EXTENSIONS),
        "max_file_bytes": 2 * 1024 * 1024,
        "max_files": 2000,
        "index_seconds": 6.0,
    }
    try:
        config = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        config = {}
    section = ((config.get("tools") or {}).get("knowledge") or {}) if isinstance(config, dict) else {}
    if isinstance(section, dict):
        for key in defaults:
            if key in section and section[key] not in (None, "", []):
                defaults[key] = section[key]
        if section.get("max_file_mb"):
            try:
                defaults["max_file_bytes"] = int(float(section["max_file_mb"]) * 1024 * 1024)
            except (TypeError, ValueError):
                pass
    roots_env = ext_store.get_env("KNOWLEDGE_ROOTS", "").strip()
    if roots_env:
        defaults["roots"] = [part for part in roots_env.split(os.pathsep) if part.strip()]
    return defaults


def _connect() -> sqlite3.Connection:
    path = preferences.db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=15.0)
    db.row_factory = sqlite3.Row
    with db:
        preferences.ensure_table(db)
        db.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS fts5_knowledge USING fts5(
                source_id,
                chunk_id,
                content,
                source_path,
                tokenize='porter unicode61'
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS knowledge_sources (
                source_id TEXT PRIMARY KEY,
                source_path TEXT NOT NULL,
                file_hash TEXT NOT NULL,
                last_indexed TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
    return db


# ---------------------------------------------------------------------------
# Indexing
# ---------------------------------------------------------------------------

def _roots(settings: dict[str, Any]) -> list[Path]:
    resolved: list[Path] = []
    for raw in settings.get("roots") or []:
        path = Path(os.path.expandvars(os.path.expanduser(str(raw)))).resolve()
        if path.is_dir() and path not in resolved:
            resolved.append(path)
    return resolved


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root)
        return True
    except (OSError, ValueError):
        return False


def _iter_files(settings: dict[str, Any]) -> list[Path]:
    extensions = {
        str(ext).lower() if str(ext).startswith(".") else "." + str(ext).lower()
        for ext in (settings.get("extensions") or DEFAULT_EXTENSIONS)
    }
    try:
        max_bytes = max(1024, int(settings.get("max_file_bytes") or 2 * 1024 * 1024))
        max_files = max(1, int(settings.get("max_files") or 2000))
    except (TypeError, ValueError):
        max_bytes, max_files = 2 * 1024 * 1024, 2000
    found: list[tuple[float, Path]] = []
    for root in _roots(settings):
        for dirpath, dirnames, filenames in os.walk(root):
            current = Path(dirpath)
            kept_dirs: list[str] = []
            for name in dirnames:
                if name.startswith(".") or name.lower() in SKIP_DIRS:
                    continue
                candidate = current / name
                if candidate.is_symlink() and not _inside(candidate, root):
                    continue
                kept_dirs.append(name)
            dirnames[:] = kept_dirs
            for name in filenames:
                path = current / name
                if path.suffix.lower() not in extensions:
                    continue
                if path.is_symlink() and not _inside(path, root):
                    continue
                try:
                    info = path.stat()
                except OSError:
                    continue
                if info.st_size <= 0 or info.st_size > max_bytes:
                    continue
                found.append((info.st_mtime, path))
                if len(found) >= max_files:
                    break
            if len(found) >= max_files:
                break
    # Newest files first, so recent notes are searchable within the first call.
    found.sort(key=lambda item: item[0], reverse=True)
    return [path for _, path in found]


def _extract_text(path: Path, raw: bytes) -> str:
    suffix = path.suffix.lower()
    try:
        if suffix == ".pdf":
            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(raw))
            return "\n\n".join((page.extract_text() or "") for page in reader.pages[:30])
        if suffix in {".docx", ".doc"}:
            import docx

            document = docx.Document(io.BytesIO(raw))
            return "\n".join(paragraph.text for paragraph in document.paragraphs)
    except Exception:  # a damaged file must not stop the index
        logger.info("Could not read %s", path, exc_info=True)
        return ""
    return raw.decode("utf-8", errors="replace")


def _chunks(text: str, size: int = CHUNK_CHARS, overlap: int = CHUNK_OVERLAP) -> list[str]:
    cleaned = re.sub(r"\n{3,}", "\n\n", str(text or "")).strip()
    if not cleaned:
        return []
    pieces: list[str] = []
    start = 0
    while start < len(cleaned):
        end = min(len(cleaned), start + size)
        if end < len(cleaned):
            cut = cleaned.rfind("\n\n", start + size // 3, end)
            if cut <= start:
                cut = cleaned.rfind(" ", start + size // 3, end)
            if cut > start:
                end = cut
        piece = cleaned[start:end].strip()
        if piece:
            pieces.append(piece)
        if end >= len(cleaned):
            break
        start = max(start + 1, end - overlap)
    return pieces[:80]


def _index_changed(db: sqlite3.Connection, settings: dict[str, Any], deadline: float) -> tuple[int, bool]:
    """Index changed files until the time budget ends. Returns (files, complete)."""
    files = _iter_files(settings)
    known = {
        str(row["source_id"]): str(row["file_hash"])
        for row in db.execute("SELECT source_id, file_hash FROM knowledge_sources")
    }
    updated = 0
    complete = True
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for path in files:
        if time.monotonic() >= deadline:
            complete = False
            break
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        digest = hashlib.sha256(raw).hexdigest()
        source_id = str(path)
        if known.get(source_id) == digest:
            continue
        text = _extract_text(path, raw)
        pieces = _chunks(text)
        with db:
            db.execute("DELETE FROM fts5_knowledge WHERE source_id = ?", (source_id,))
            for index, piece in enumerate(pieces):
                db.execute(
                    "INSERT INTO fts5_knowledge (source_id, chunk_id, content, source_path) "
                    "VALUES (?, ?, ?, ?)",
                    (source_id, index, piece, source_id),
                )
            db.execute(
                "INSERT INTO knowledge_sources (source_id, source_path, file_hash, last_indexed) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(source_id) DO UPDATE SET "
                "source_path = excluded.source_path, file_hash = excluded.file_hash, "
                "last_indexed = excluded.last_indexed",
                (source_id, source_id, digest, now),
            )
        updated += 1
    return updated, complete


def _fts_query(query: str) -> str:
    tokens = [
        token for token in re.findall(r"[a-z0-9]+", str(query or "").lower())
        if len(token) > 1 or token.isdigit()
    ][:12]
    if not tokens:
        raise KnowledgeError("Tell me what to search for in your notes.")
    return " OR ".join(f'"{token}"' for token in tokens)


def kb_search(args: dict[str, Any]) -> str:
    query = str(args.get("query") or "").strip()
    if not query:
        raise KnowledgeError("Tell me what to search for in your notes.")
    match = _fts_query(query)
    settings = _settings()
    try:
        budget = max(0.5, min(float(settings.get("index_seconds") or 6.0), 10.0))
    except (TypeError, ValueError):
        budget = 6.0
    deadline = time.monotonic() + budget
    with _connect() as db:
        updated, complete = _index_changed(db, settings, deadline)
        rows = db.execute(
            "SELECT source_path, snippet(fts5_knowledge, 2, '', '', '…', 18) AS snip, "
            "bm25(fts5_knowledge) AS rank FROM fts5_knowledge "
            "WHERE fts5_knowledge MATCH ? ORDER BY rank LIMIT 4",
            (match,),
        ).fetchall()
        sources = int(
            db.execute("SELECT COUNT(*) AS n FROM knowledge_sources").fetchone()["n"]
        )
    if updated:
        logger.info("Indexed %d notes", updated)
    if not sources:
        return "I found no notes to search yet."
    base = ""
    if not rows:
        base = f"I found nothing in your notes for that. I have {sources} files indexed."
    else:
        parts: list[str] = []
        seen: set[str] = set()
        for row in rows:
            name = Path(str(row["source_path"])).name
            snippet = _one_line(row["snip"], MAX_SNIPPET_CHARS)
            key = f"{name}|{snippet}"
            if key in seen:
                continue
            seen.add(key)
            parts.append(f"{name}: {snippet}")
            if len(parts) >= 3:
                break
        base = "From your notes: " + " | ".join(parts)
        base = " ".join(base.split())[:1500]
    if not complete:
        base += " Some files are still being indexed; ask me again in a moment."
    return base


# ---------------------------------------------------------------------------
# Pinned preferences
# ---------------------------------------------------------------------------

def save_preference(args: dict[str, Any]) -> str:
    key = str(args.get("key") or "").strip()
    value = str(args.get("value") or "").strip()
    if not key:
        raise KnowledgeError("Tell me the name of the fact, like name or city.")
    if not value:
        raise KnowledgeError("Tell me what to remember.")
    try:
        facts = preferences.save_fact(key, value)
    except ValueError as exc:
        raise KnowledgeError(str(exc)) from exc
    except (sqlite3.Error, OSError):
        logger.exception("Could not save the pinned preference")
        raise KnowledgeError("I couldn't save that just now. Let me try again.") from None
    logger.info("Pinned fact saved (%d facts)", len(facts))
    return f"Saved. I will remember that your {key} is {value}."


def read_preferences(args: dict[str, Any]) -> str:
    del args
    facts = preferences.load_pinned()
    if not facts:
        return "I don't have any pinned facts about you yet."
    parts = [f"your {key} is {value}" for key, value in list(facts.items())[:20]]
    return _one_line("I remember that " + "; ".join(parts) + ".", 900)


# ---------------------------------------------------------------------------
# Local knowledge graph on top of the FTS5 index (PENDING 2.12 and 2.13)
# ---------------------------------------------------------------------------
#
# Plain SQLite tables in the same database; the graph is rebuilt from the
# indexed chunks on demand. Entity extraction is a curated regex for
# capitalized phrases with a stopword list — no spaCy (its model load timed
# out in this environment) and no NLP dependency at all. Path finding is a
# breadth-first search over the co-occurrence edges, so NetworkX is not needed.

# No "." in the word class: a sentence end must not glue the next sentence's
# first word onto this entity ("Karnataka. Amazon" stays two entities).
ENTITY_RE = re.compile(
    r"\b[A-Z][a-zA-Z0-9+#&-]*(?:\s+[A-Z][a-zA-Z0-9+#&-]*){0,3}\b"
)
KG_STOPWORDS = {
    # sentence starters and glue
    "The", "This", "That", "These", "Those", "There", "Here", "What", "When",
    "Where", "Why", "How", "All", "Some", "Any", "Most", "Many", "Much",
    "And", "But", "Also", "However", "Therefore", "Thus", "Hence", "Moreover",
    "Furthermore", "Indeed", "Anyway", "Instead", "Otherwise", "Perhaps",
    "It", "He", "She", "We", "You", "They", "His", "Her", "Their", "My",
    "First", "Second", "Third", "Next", "Finally", "Then", "Now", "After",
    "Before", "During", "About", "Above", "Below", "Under", "Over", "Again",
    # document furniture
    "Note", "Chapter", "Section", "Part", "Page", "Table", "Figure", "Example",
    "Summary", "Introduction", "Contents", "Appendix", "References", "Notes",
    # weekdays and months
    "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday",
    "January", "February", "March", "April", "May", "June", "July", "August",
    "September", "October", "November", "December",
}
MAX_KG_CHUNKS = 2000
MAX_ENTITIES_PER_CHUNK = 8
MAX_KG_NODES = 5000
KG_EMPTY_MESSAGE = (
    "I have no indexed notes yet. Search your notes with kb_search once, "
    "then build the graph again."
)


def _entity_key(name: str) -> str:
    return "entity:" + " ".join(str(name or "").lower().split())


def _extract_entities(text: str) -> list[str]:
    """Capitalized phrases from one chunk, deduplicated and capped."""
    found: list[str] = []
    seen: set[str] = set()
    for match in ENTITY_RE.finditer(str(text or "")):
        phrase = " ".join(match.group(0).split())
        if len(phrase) < 3:
            continue
        words = phrase.split()
        # Any stopword inside the phrase means the match crossed a sentence or
        # picked up a starter word ("Bangalore\n\nWe" is not an entity).
        if any(word in KG_STOPWORDS for word in words):
            continue
        key = _entity_key(phrase)
        if key in seen:
            continue
        seen.add(key)
        found.append(phrase)
        if len(found) >= MAX_ENTITIES_PER_CHUNK:
            break
    return found


def _kg_ensure(db: sqlite3.Connection) -> None:
    with db:
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS kg_nodes (
                key TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                name TEXT NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS kg_edges (
                src TEXT NOT NULL,
                dst TEXT NOT NULL,
                kind TEXT NOT NULL,
                weight INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY (src, dst, kind)
            )
            """
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS kg_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )


def _kg_add_node(
    db: sqlite3.Connection, nodes: dict[str, tuple[str, str]], key: str, kind: str, name: str
) -> bool:
    if key in nodes:
        return True
    if len(nodes) >= MAX_KG_NODES:
        return False
    nodes[key] = (kind, name)
    return True


def _kg_add_edge(
    db: sqlite3.Connection,
    edges: dict[tuple[str, str, str], int],
    src: str,
    dst: str,
    kind: str,
) -> None:
    edge_key = (src, dst, kind)
    edges[edge_key] = edges.get(edge_key, 0) + 1


def kg_build(args: dict[str, Any]) -> str:
    del args
    started = time.monotonic()
    with _connect() as db:
        _kg_ensure(db)
        chunks = db.execute(
            "SELECT source_id, source_path, chunk_id, content FROM fts5_knowledge "
            "ORDER BY source_id, chunk_id LIMIT ?",
            (MAX_KG_CHUNKS,),
        ).fetchall()
        # kb_search keeps the chunks of a file that was deleted from disk; the
        # graph must not, so chunks without a file are skipped here.
        chunks = [row for row in chunks if Path(str(row["source_id"])).is_file()]
        if not chunks:
            db.execute("DELETE FROM kg_edges")
            db.execute("DELETE FROM kg_nodes")
            with db:
                db.execute("DELETE FROM kg_meta")
            return KG_EMPTY_MESSAGE
        db.execute("DELETE FROM kg_edges")
        db.execute("DELETE FROM kg_nodes")
        nodes: dict[str, tuple[str, str]] = {}
        edges: dict[tuple[str, str, str], int] = {}
        contexts_seen: set[str] = set()
        for row in chunks:
            source_id = str(row["source_id"])
            note_key = f"note:{source_id}"
            _kg_add_node(db, nodes, note_key, "note", Path(source_id).name)
            context_name = Path(source_id).parent.name or "root"
            context_key = f"context:{context_name.lower()}"
            if _kg_add_node(db, nodes, context_key, "context", context_name):
                if context_key not in contexts_seen:
                    contexts_seen.add(context_key)
                    _kg_add_edge(db, edges, note_key, context_key, "in_context")
            chunk_entities = _extract_entities(str(row["content"] or ""))
            entity_keys: list[str] = []
            for phrase in chunk_entities:
                key = _entity_key(phrase)
                if _kg_add_node(db, nodes, key, "entity", phrase):
                    entity_keys.append(key)
                    _kg_add_edge(db, edges, note_key, key, "mentions")
                elif key in nodes:
                    entity_keys.append(key)
                    _kg_add_edge(db, edges, note_key, key, "mentions")
            for index, left in enumerate(entity_keys):
                for right in entity_keys[index + 1 :]:
                    pair = tuple(sorted((left, right)))
                    _kg_add_edge(db, edges, pair[0], pair[1], "co_occurs")
        with db:
            db.executemany(
                "INSERT INTO kg_nodes (key, kind, name) VALUES (?, ?, ?)",
                [(key, kind, name) for key, (kind, name) in nodes.items()],
            )
            db.executemany(
                "INSERT OR REPLACE INTO kg_edges (src, dst, kind, weight) "
                "VALUES (?, ?, ?, ?)",
                [(src, dst, kind, weight) for (src, dst, kind), weight in edges.items()],
            )
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            entity_count = sum(1 for kind, _ in nodes.values() if kind == "entity")
            note_count = sum(1 for kind, _ in nodes.values() if kind == "note")
            context_count = sum(1 for kind, _ in nodes.values() if kind == "context")
            meta = {
                "built_at": now,
                "chunks": str(len(chunks)),
                "nodes": str(len(nodes)),
                "edges": str(len(edges)),
                "entities": str(entity_count),
                "notes": str(note_count),
                "contexts": str(context_count),
            }
            db.executemany(
                "INSERT INTO kg_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                list(meta.items()),
            )
    elapsed = time.monotonic() - started
    return (
        f"Built the knowledge graph from {meta['chunks']} chunks in {elapsed:.1f} s: "
        f"{meta['entities']} entities, {meta['notes']} notes, {meta['contexts']} contexts, "
        f"{meta['edges']} links. Run kg_stats or kg_neighbors to use it."
    )


def _kg_meta(db: sqlite3.Connection) -> dict[str, str]:
    rows = db.execute("SELECT key, value FROM kg_meta").fetchall()
    return {str(row["key"]): str(row["value"]) for row in rows}


def kg_stats(args: dict[str, Any]) -> str:
    del args
    with _connect() as db:
        _kg_ensure(db)
        meta = _kg_meta(db)
        if not meta.get("built_at"):
            return "The knowledge graph is empty. Run kg_build first."
        node_rows = db.execute(
            "SELECT kind, COUNT(*) AS n FROM kg_nodes GROUP BY kind"
        ).fetchall()
        edge_rows = db.execute(
            "SELECT kind, COUNT(*) AS n FROM kg_edges GROUP BY kind"
        ).fetchall()
    node_kinds = {str(row["kind"]): int(row["n"]) for row in node_rows}
    edge_kinds = {str(row["kind"]): int(row["n"]) for row in edge_rows}
    return _one_line(
        f"Knowledge graph built at {meta.get('built_at')} from {meta.get('chunks', '?')} "
        f"chunks: {node_kinds.get('entity', 0)} entities, "
        f"{node_kinds.get('note', 0)} notes, {node_kinds.get('context', 0)} contexts; "
        f"edges: {edge_kinds.get('mentions', 0)} mentions, "
        f"{edge_kinds.get('co_occurs', 0)} co-occurrences, "
        f"{edge_kinds.get('in_context', 0)} context links.",
        900,
    )


# -- read helpers for the desktop GUI (Phase 6 Memory page) ----------------

def recent_notes(limit: int = 12) -> list[dict[str, str]]:
    """The most recently indexed note files, newest first.

    Read-only view for the Memory page; an empty list when nothing was ever
    indexed or the index tables do not exist yet. Never raises.
    """
    try:
        take = max(1, min(50, int(limit)))
    except (TypeError, ValueError):
        take = 12
    try:
        with _connect() as db:
            rows = db.execute(
                """
                SELECT source_path, last_indexed FROM knowledge_sources
                ORDER BY last_indexed DESC, source_id DESC LIMIT ?
                """,
                (take,),
            ).fetchall()
    except sqlite3.Error:
        logger.debug("Could not read the knowledge index", exc_info=True)
        return []
    return [
        {"path": str(row["source_path"]), "last_indexed": str(row["last_indexed"] or "")}
        for row in rows
    ]


def kg_summary() -> dict[str, str]:
    """When the knowledge graph was last built, or ``{}`` when never built."""
    try:
        with _connect() as db:
            try:
                meta = _kg_meta(db)
            except sqlite3.Error:
                return {}
    except sqlite3.Error:
        return {}
    built_at = str(meta.get("built_at") or "")
    return {"built_at": built_at} if built_at else {}


def _kg_resolve_entity(db: sqlite3.Connection, name: str) -> str | None:
    key = _entity_key(name)
    row = db.execute("SELECT key FROM kg_nodes WHERE key = ?", (key,)).fetchone()
    return str(row["key"]) if row is not None else None


def kg_neighbors(args: dict[str, Any]) -> str:
    entity = str(args.get("entity") or "").strip()
    if not entity:
        raise KnowledgeError("Tell me which entity to look up, like a city or a project.")
    try:
        limit = int(args.get("limit") or 10)
    except (TypeError, ValueError):
        limit = 10
    limit = max(1, min(20, limit))
    with _connect() as db:
        _kg_ensure(db)
        key = _kg_resolve_entity(db, entity)
        if key is None:
            return (
                f"I don't know an entity called {entity!r} in the graph yet. "
                "Run kg_build after searching your notes."
            )
        rows = db.execute(
            "SELECT src, dst, kind, weight FROM kg_edges WHERE src = ? OR dst = ?",
            (key, key),
        ).fetchall()
        node_info = {
            str(row["key"]): (str(row["kind"]), str(row["name"]))
            for row in db.execute("SELECT key, kind, name FROM kg_nodes").fetchall()
        }
    entities: list[tuple[str, int]] = []
    notes: list[tuple[str, int]] = []
    scored: dict[str, int] = {}
    for row in rows:
        other = str(row["dst"]) if str(row["src"]) == key else str(row["src"])
        weight = int(row["weight"])
        scored[other] = scored.get(other, 0) + weight
    for other, weight in scored.items():
        node_kind, label = node_info.get(other, ("", other.split(":", 1)[-1]))
        if node_kind == "entity":
            entities.append((label, weight))
        elif node_kind in {"note", "context"}:
            notes.append((label, weight))
    entities.sort(key=lambda item: (-item[1], item[0]))
    notes.sort(key=lambda item: (-item[1], item[0]))
    parts: list[str] = []
    if entities:
        listed = ", ".join(f"{label} ({weight})" for label, weight in entities[:limit])
        parts.append(f"Entities: {listed}.")
    if notes:
        listed = ", ".join(f"{label} ({weight})" for label, weight in notes[:limit])
        parts.append(f"Notes and contexts: {listed}.")
    if not parts:
        return f"{entity} is in the graph but has no links yet. Run kg_build to rebuild."
    label = node_info.get(key, ("", entity))[1]
    return _one_line(f"{label} is linked to " + " ".join(parts), 1200)


def kg_path(args: dict[str, Any]) -> str:
    start = str(args.get("from_entity") or "").strip()
    end = str(args.get("to_entity") or "").strip()
    if not start or not end:
        raise KnowledgeError("Tell me the two entities to connect.")
    try:
        max_hops = int(args.get("max_hops") or 4)
    except (TypeError, ValueError):
        max_hops = 4
    max_hops = max(1, min(8, max_hops))
    with _connect() as db:
        _kg_ensure(db)
        start_key = _kg_resolve_entity(db, start)
        end_key = _kg_resolve_entity(db, end)
        if start_key is None or end_key is None:
            missing = start if start_key is None else end
            return f"I don't know an entity called {missing!r} in the graph yet."
        if start_key == end_key:
            return f"{start} is the same entity as itself."
        adjacency: dict[str, list[str]] = {}
        for row in db.execute(
            "SELECT src, dst FROM kg_edges WHERE kind = 'co_occurs'"
        ).fetchall():
            src, dst = str(row["src"]), str(row["dst"])
            adjacency.setdefault(src, []).append(dst)
            adjacency.setdefault(dst, []).append(src)
    # Breadth-first search over the co-occurrence edges.
    queue: list[tuple[str, list[str]]] = [(start_key, [start_key])]
    seen = {start_key}
    path: list[str] | None = None
    while queue:
        current, trail = queue.pop(0)
        if len(trail) - 1 >= max_hops:
            continue
        for neighbour in adjacency.get(current, []):
            if neighbour in seen:
                continue
            stepped = trail + [neighbour]
            if neighbour == end_key:
                path = stepped
                break
            seen.add(neighbour)
            queue.append((neighbour, stepped))
        if path:
            break
    if path is None:
        return (
            f"I found no path between {start} and {end} within {max_hops} hops. "
            "They may not share any notes yet."
        )
    names = {start_key: start, end_key: end}
    with _connect() as db:
        for key in path:
            if key not in names:
                row = db.execute(
                    "SELECT name FROM kg_nodes WHERE key = ?", (key,)
                ).fetchone()
                names[key] = str(row["name"]) if row else key.split(":", 1)[-1]
    return " → ".join(names.get(key, key) for key in path)


def _kg_find_notes(db: sqlite3.Connection, target: str) -> list[str]:
    """Note keys whose file name (or stem) matches *target*, case-insensitive."""
    wanted = " ".join(str(target or "").lower().split())
    stem = wanted[:-3] if wanted.endswith(".md") or wanted.endswith(".txt") else wanted
    rows = db.execute(
        "SELECT key, name FROM kg_nodes WHERE kind = 'note'"
    ).fetchall()
    matches: list[str] = []
    for row in rows:
        name = str(row["name"]).lower()
        name_stem = name.rsplit(".", 1)[0] if "." in name else name
        if name == wanted or name_stem == stem:
            matches.append(str(row["key"]))
    return matches


def kg_related_notes(args: dict[str, Any]) -> str:
    target = str(args.get("target") or "").strip()
    if not target:
        raise KnowledgeError("Tell me a note or an entity to find related notes for.")
    try:
        limit = int(args.get("limit") or 5)
    except (TypeError, ValueError):
        limit = 5
    limit = max(1, min(10, limit))
    with _connect() as db:
        _kg_ensure(db)
        names = {
            str(row["key"]): (str(row["kind"]), str(row["name"]))
            for row in db.execute("SELECT key, kind, name FROM kg_nodes").fetchall()
        }
        contexts: dict[str, str] = {}
        for row in db.execute(
            "SELECT src, dst FROM kg_edges WHERE kind = 'in_context'"
        ).fetchall():
            src, dst = str(row["src"]), str(row["dst"])
            if dst in names:
                contexts[src] = names[dst][1]
        mention_edges = db.execute(
            "SELECT src, dst, weight FROM kg_edges WHERE kind = 'mentions'"
        ).fetchall()
        note_entities: dict[str, dict[str, int]] = {}
        for row in mention_edges:
            note_entities.setdefault(str(row["src"]), {})[str(row["dst"])] = int(row["weight"])
        # A note name wins over an entity with the same word ("trip" is both a
        # file stem and an entity in the test notes); the entity is the fallback.
        note_keys = _kg_find_notes(db, target)
        entity_key = None if note_keys else _kg_resolve_entity(db, target)
        if entity_key is not None:
            # An entity: every note that mentions it, strongest first.
            scored = [
                (note_key, weights.get(entity_key, 0))
                for note_key, weights in note_entities.items()
                if entity_key in weights
            ]
            scored.sort(key=lambda item: (-item[1], item[0]))
            parts = []
            for note_key, weight in scored[:limit]:
                kind, name = names.get(note_key, ("note", note_key))
                parts.append(f"{name} (mentions {weight})")
            if not parts:
                return f"No notes mention {target} in the graph yet."
            return _one_line(f"Notes mentioning {target}: " + "; ".join(parts), 1200)
        if not note_keys:
            return (
                f"I don't know a note called {target!r} or an entity with that name "
                "in the graph yet. Run kg_build after searching your notes."
            )
        # A note: rank other notes by shared entities.
        results: list[tuple[str, int]] = []
        for source in note_keys:
            shared = note_entities.get(source, {})
            if not shared:
                continue
            scores: dict[str, int] = {}
            for other, weights in note_entities.items():
                if other in note_keys:
                    continue
                overlap = sum(
                    weight for entity, weight in shared.items() if entity in weights
                )
                if overlap:
                    scores[other] = overlap
            for other, overlap in scores.items():
                results.append((other, overlap))
        results.sort(key=lambda item: (-item[1], item[0]))
        seen: set[str] = set()
        parts = []
        for note_key, overlap in results:
            if note_key in seen:
                continue
            seen.add(note_key)
            kind, name = names.get(note_key, ("note", note_key))
            folder = contexts.get(note_key, "")
            source_folders = {contexts.get(source, "") for source in note_keys}
            different = folder and folder not in source_folders
            label = f"{name} (shares {overlap} entities"
            label += ", different folder)" if different else ")"
            parts.append(label)
            if len(parts) >= limit:
                break
        if not parts:
            return "I found no related notes for that yet."
        return _one_line("Related notes: " + "; ".join(parts) + ".", 1200)


HANDLERS: dict[str, Callable[[dict[str, Any]], str]] = {
    "kb_search": kb_search,
    "preference_save": save_preference,
    "preference_read": read_preferences,
    "kg_build": kg_build,
    "kg_stats": kg_stats,
    "kg_neighbors": kg_neighbors,
    "kg_path": kg_path,
    "kg_related_notes": kg_related_notes,
}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "kb_search",
        "description": (
            "Search the user's own local notes, Markdown, text, PDF and Word files for a "
            "phrase or question. Give the source file name briefly, and say when nothing matches."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Words or a question to look for in the notes",
                }
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "preference_save",
        "description": (
            "Remember a short personal fact or preference for later conversations, such as "
            "name, city, signature, or a default recipient. Use it when the user says to remember something."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "key": {
                    "type": "string",
                    "description": "Short label, for example name, city, signature",
                },
                "value": {"type": "string", "description": "What to remember"},
            },
            "required": ["key", "value"],
            "additionalProperties": False,
        },
    },
    {
        "name": "preference_read",
        "description": "Read back the pinned personal facts you remember about the user.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "kg_build",
        "description": (
            "Rebuild the local knowledge graph from the indexed notes: entities, "
            "notes, folders and how they mention each other. Run it after kb_search "
            "has indexed new notes; it is idempotent and replaces the old graph."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "kg_stats",
        "description": "Report what the knowledge graph holds: when it was built, how many entities, notes and contexts, and how the links break down.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "kg_neighbors",
        "description": (
            "List the entities and notes linked to one entity in the knowledge "
            "graph, strongest links first. Use it for 'what is connected to X'."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "entity": {"type": "string", "description": "The entity name, like Bangalore"},
                "limit": {"type": "integer", "description": "How many links, 1-20, default 10"},
            },
            "required": ["entity"],
            "additionalProperties": False,
        },
    },
    {
        "name": "kg_path",
        "description": (
            "Find the shortest chain of shared notes between two entities in the "
            "knowledge graph, like 'how are Bangalore and Amazon connected'. Refuses "
            "briefly when there is no path within the hop limit."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "from_entity": {"type": "string", "description": "The first entity"},
                "to_entity": {"type": "string", "description": "The second entity"},
                "max_hops": {"type": "integer", "description": "Hop limit 1-8, default 4"},
            },
            "required": ["from_entity", "to_entity"],
            "additionalProperties": False,
        },
    },
    {
        "name": "kg_related_notes",
        "description": (
            "Find notes related to a note (by file name or stem) or to an entity, "
            "by shared entities. Notes in a different folder are marked as cross-context "
            "links. Use it for 'what else do I have about X'."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "description": "A note name like trip.md or trip, or an entity name",
                },
                "limit": {"type": "integer", "description": "How many notes, 1-10, default 5"},
            },
            "required": ["target"],
            "additionalProperties": False,
        },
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
    except KnowledgeError as exc:
        return _fail(str(exc))
    except Exception:  # a tool must never kill the server
        logger.exception("Knowledge tool %s failed", name)
        return _fail("Something went wrong with the notes. Let me try again.")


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
                "serverInfo": {"name": "hippo-knowledge", "version": "1.0"},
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
