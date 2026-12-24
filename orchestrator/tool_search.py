"""Shared natural-language tool ranking for tool_link and voice_tools.

Normalizes Hinglish queries, drops conversational filler, applies light
plural/verb normalization, and expands domain synonyms so small local models
find the right tool without the user naming it explicitly.
"""

from __future__ import annotations

import difflib
import logging
import re
from typing import Any, Iterable

from orchestrator import hinglish

logger = logging.getLogger(__name__)

STOPWORDS = frozenset({
    "a", "an", "the", "my", "me", "i", "you", "your", "is", "are", "was",
    "were", "for", "of", "on", "in", "to", "at", "by", "with", "from", "and",
    "or", "this", "that", "it", "can", "could", "would", "should", "please",
    "show", "tell", "check", "get", "give", "do", "did", "does", "what",
    "whats", "how", "much", "many", "some", "any", "just", "now", "recent",
    "latest", "about", "need", "want", "help", "use", "tool", "hippo",
})

TOKEN_ALIASES: dict[str, str] = {
    "summarize": "summary",
    "summarise": "summary",
    "summarizing": "summary",
    "summaries": "summary",
    "spending": "spend",
    "spent": "spend",
    "expenses": "expense",
    "kharcha": "expense",
    "kharch": "expense",
    "hisab": "summary",
    "hisaab": "summary",
    "launching": "launch",
    "opening": "open",
    "closing": "close",
    "quitting": "close",
    "reading": "read",
    "writing": "write",
    "creating": "create",
    "building": "build",
    "deleting": "delete",
    "removing": "delete",
    "searching": "search",
    "finding": "find",
    "running": "run",
    "executing": "run",
    "sending": "send",
    "drafting": "draft",
    "copying": "copy",
    "copied": "copy",
    "remembering": "remember",
    "browsing": "browser",
    "clicking": "click",
    "typing": "type",
}

SEARCH_SYNONYMS: dict[str, tuple[str, ...]] = {
    # Documents & office files
    "document": ("doc_build", "doc_extract", "documents"),
    "doc": ("doc_build", "doc_extract", "documents"),
    "docx": ("doc_build", "doc_extract"),
    "word": ("doc_build", "doc_extract"),
    "pdf": ("doc_extract", "kb_search", "job_resume_load"),
    "xlsx": ("doc_build", "job_export_excel"),
    "excel": ("doc_build", "job_export_excel", "app_launch"),
    "spreadsheet": ("doc_build", "job_export_excel"),
    "sheet": ("doc_build", "job_export_excel"),
    "pptx": ("doc_build",),
    "ppt": ("doc_build",),
    "slide": ("doc_build",),
    "presentation": ("doc_build",),
    "audio": ("media_transcribe",),
    "video": ("media_transcribe",),
    "recording": ("media_transcribe",),
    "transcribe": ("media_transcribe",),
    "transcript": ("media_transcribe",),
    "screen": ("screen_ocr", "browser_screenshot"),
    "ocr": ("screen_ocr",),
    "screenshot": ("browser_screenshot", "screen_ocr"),
    # Filesystem
    "file": ("fs_list_directory", "fs_read_file", "fs_search_files", "fs_open_file", "fs_create_file", "fs_append_file", "filesystem"),
    "folder": ("fs_list_directory", "fs_search_files", "filesystem"),
    "directory": ("fs_list_directory", "filesystem"),
    "append": ("fs_append_file",),
    # Email
    "mail": ("email_draft", "send_email", "email_preview", "email"),
    "email": ("email_draft", "send_email", "email_preview", "email"),
    "message": ("email_draft", "send_email", "email"),
    "draft": ("email_draft", "job_apply_draft", "email_preview"),
    "send": ("send_email",),
    # Expenses
    "spend": ("expense_add", "expense_list", "expense_summary", "expenses"),
    "expense": ("expense_add", "expense_list", "expense_summary", "expense_delete", "expenses"),
    "money": ("expense_add", "expense_list", "expense_summary", "expenses"),
    "budget": ("expense_summary", "expense_list"),
    "cost": ("expense_add", "expense_summary"),
    "rupee": ("expense_add", "expense_summary"),
    "inr": ("expense_add", "expense_summary"),
    "bill": ("expense_add", "expense_list", "expense_summary"),
    # Knowledge, notes & memory
    "note": ("kb_search", "kg_related_notes", "kg_neighbors", "kg_build", "knowledge"),
    "summary": ("kb_search", "expense_summary", "background_jobs_list"),
    "graph": ("kg_build", "kg_stats", "kg_neighbors", "kg_path", "kg_related_notes"),
    "connect": ("kg_path", "kg_neighbors"),
    "related": ("kg_related_notes", "kg_neighbors"),
    "remember": ("preference_save", "preference_read"),
    "memory": ("preference_read", "preference_save", "kb_search"),
    "fact": ("preference_read", "preference_save"),
    "preference": ("preference_read", "preference_save", "personalize_set", "personalize_get"),
    # Web & stocks
    "web": ("web_search", "web_fetch", "browser_search", "web"),
    "internet": ("web_search", "web_fetch", "browser_search"),
    "google": ("web_search", "browser_search"),
    "online": ("web_search", "browser_search"),
    "search": ("web_search", "browser_search", "kb_search", "fs_search_files"),
    "lookup": ("web_search", "browser_search"),
    "information": ("web_search", "browser_search"),
    "weather": ("web_search",),
    "news": ("web_search",),
    # Everyday questions about places, shops and food need a web search.
    "place": ("web_search", "browser_search"),
    "restaurant": ("web_search", "browser_search"),
    "food": ("web_search", "browser_search"),
    "eat": ("web_search", "browser_search"),
    "nearby": ("web_search", "browser_search"),
    "local": ("web_search", "browser_search"),
    "url": ("web_fetch", "browser_open"),
    "link": ("web_fetch", "browser_open"),
    "website": ("web_fetch", "browser_open", "browser_read"),
    "page": ("web_fetch", "browser_read", "browser_open"),
    "stock": ("get_stock_price",),
    "share": ("get_stock_price",),
    "price": ("get_stock_price", "web_search"),
    "nifty": ("get_stock_price",),
    "sensex": ("get_stock_price",),
    "market": ("get_stock_price", "web_search"),
    # Browser
    "browser": ("browser_tabs", "browser_open", "browser_read", "browser_search", "browser_click", "browser_type", "browser_screenshot", "browser_close"),
    "tab": ("browser_tabs", "browser_open", "browser_close", "browser_read"),
    "click": ("browser_click",),
    "type": ("browser_type",),
    # Windows apps
    "app": ("app_launch", "app_list_running", "app_close", "desktop"),
    "application": ("app_launch", "app_list_running", "app_close"),
    "program": ("app_launch", "app_list_running", "app_close"),
    "launch": ("app_launch",),
    "open": ("app_launch", "fs_open_file", "browser_open"),
    "start": ("app_launch", "job_search_start"),
    "close": ("app_close", "browser_close"),
    "chrome": ("app_launch", "browser_tabs"),
    "notepad": ("app_launch",),
    "whatsapp": ("app_launch",),
    "explorer": ("app_launch",),
    "copilot": ("app_launch",),
    # Jobs & resume
    "job": ("job_search_start", "job_matches_list", "job_profile_read", "job_profile_save", "job_status_set", "job_applications_list", "background_jobs_list", "jobs"),
    "career": ("job_search_start", "job_matches_list", "job_profile_read"),
    "resume": ("job_resume_load", "job_profile_read"),
    "cv": ("job_resume_load", "job_profile_read"),
    "apply": ("job_apply_draft", "job_apply_confirm", "job_status_set"),
    "match": ("job_matches_list",),
    "task": ("background_jobs_list", "background_jobs_status", "background_jobs_cancel"),
    "background": ("background_jobs_list", "background_jobs_status", "background_jobs_cancel"),
    "cancel": ("background_jobs_cancel",),
    # Clipboard
    "clipboard": ("clipboard_get", "clipboard_set", "clipboard_history", "clipboard_search", "clipboard_clear_history"),
    "copy": ("clipboard_get", "clipboard_history", "clipboard_search", "clipboard_set"),
    "paste": ("clipboard_get", "clipboard_history"),
    # Git
    "git": ("git_status", "git_log", "git_diff", "git_branch_list", "git_stage", "git_commit", "git_branch_create"),
    "repo": ("git_status", "git_log", "git_diff"),
    "repository": ("git_status", "git_log", "git_diff"),
    "commit": ("git_log", "git_commit"),
    "diff": ("git_diff",),
    "change": ("git_status", "git_diff"),
    "branch": ("git_branch_list", "git_branch_create"),
    "stage": ("git_stage",),
    # Sandbox / Python
    "python": ("sandbox_run",),
    "code": ("sandbox_run",),
    "script": ("sandbox_run",),
    "calculate": ("sandbox_run",),
    "calc": ("sandbox_run",),
    "run": ("sandbox_run", "macro_run"),
    # Vault / secrets
    "vault": ("vault_list", "vault_get", "vault_add", "vault_delete", "vault_import"),
    "password": ("vault_list", "vault_get", "vault_add"),
    "secret": ("vault_list", "vault_get", "vault_add"),
    "login": ("vault_list", "vault_get", "vault_add"),
    "credential": ("vault_list", "vault_get"),
    "bitwarden": ("vault_import",),
    "keepass": ("vault_import",),
    # Macros, skills & assistant
    "macro": ("macro_run", "macro_list", "macro_create", "macro_get", "macro_edit", "macro_delete", "macros"),
    "workflow": ("macro_list", "macro_create", "skill_list", "skill_get"),
    "routine": ("macro_list", "macro_create", "macro_run"),
    "skill": ("skill_list", "skill_get", "skill_save", "skill_delete", "skill_enable", "skill_disable", "skills"),
    "tone": ("personalize_set", "personalize_get"),
    "style": ("personalize_set", "personalize_get"),
    "profile": ("personalize_get", "personalize_set", "job_profile_read"),
    "hint": ("suggestion_list", "suggestion_dismiss"),
    "suggestion": ("suggestion_list", "suggestion_dismiss"),
    "hinglish": ("hinglish_normalize",),
}


def stem_token(token: str) -> str:
    word = token.lower().strip()
    if word in TOKEN_ALIASES:
        return TOKEN_ALIASES[word]
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 4 and word.endswith(("sses", "ches", "shes", "xes", "zes")):
        return word[:-2]
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def normalize_query(query: str) -> tuple[str, list[str]]:
    raw = str(query or "")
    try:
        normalized = " ".join(hinglish.normalize_text(raw).lower().split())
    except Exception:
        logger.exception("Hinglish normalization failed during tool search")
        normalized = " ".join(raw.lower().split())
    raw_tokens = [tok for tok in re.findall(r"[a-z0-9_]+", normalized) if len(tok) > 1]
    meaningful = [stem_token(tok) for tok in raw_tokens if tok not in STOPWORDS]
    # Keep raw tokens if everything looked like a stopword (e.g., query="check")
    tokens = meaningful if meaningful else [stem_token(tok) for tok in raw_tokens]
    # Deduplicate preserving order
    seen: set[str] = set()
    unique: list[str] = []
    for tok in tokens:
        if tok not in seen:
            seen.add(tok)
            unique.append(tok)
    return normalized, unique


def rank_tools(
    query: str,
    entries: Iterable[dict[str, Any]],
) -> tuple[str, list[tuple[int, dict[str, Any]]]]:
    """Score tool dicts having keys: name, description, category, server, keywords."""
    text, tokens = normalize_query(query)
    if not text:
        return "", []
    items = list(entries)
    names = [str(e.get("name") or "") for e in items]
    synonym_targets: list[str] = []
    for token in tokens or [text]:
        for target in SEARCH_SYNONYMS.get(token, ()):
            if target not in synonym_targets:
                synonym_targets.append(target)

    fuzzy: set[str] = set()
    for token in tokens:
        if len(token) >= 4:
            fuzzy.update(difflib.get_close_matches(token, names, n=5, cutoff=0.72))

    scored: list[tuple[int, dict[str, Any]]] = []
    for entry in items:
        name = str(entry.get("name") or "").lower()
        name_words = name.replace("_", " ")
        desc = str(entry.get("description") or "").lower()
        keywords = str(entry.get("keywords") or "").lower()
        category = str(entry.get("category") or "").lower()
        server = str(entry.get("server") or "").lower()

        score = 0
        if name == text or name_words == text:
            score += 120
        elif text in name or text in name_words:
            score += 40
        if name.startswith(text):
            score += 15

        for token in tokens or [text]:
            if token == name:
                score += 60
            elif token in name:
                score += 20
            if token in keywords:
                score += 10
            if token in desc:
                score += 5
            if token in category or token == server:
                score += 6

        for target in synonym_targets:
            if target == name:
                score += 30
            elif target in name:
                score += 16
            elif target == category or target == server or target in keywords:
                score += 10

        if str(entry.get("name") or "") in fuzzy:
            score += 12

        if score > 0:
            scored.append((score, entry))

    scored.sort(key=lambda pair: (-pair[0], str(pair[1].get("name") or "")))
    # A general question may not name any tool keyword ("best dosa in
    # Hyderabad"). Keep web_search as a low-ranked fallback so the model still
    # sees a useful tool instead of believing no search tool exists.
    matched = {str(entry.get("name") or "") for _score, entry in scored}
    for entry in items:
        if str(entry.get("name") or "") == "web_search" and "web_search" not in matched:
            scored.append((1, entry))
            break
    scored.sort(key=lambda pair: (-pair[0], str(pair[1].get("name") or "")))
    return text, scored
