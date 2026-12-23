"""Deterministic Hinglish (romanized Hindi) normalization for tool search.

The goal is small and strict: let tool search and knowledge search understand
casual romanized Hindi mixed with English, for example "kharcha dikhao" finding
the expense tools. This is **not** translation and never rewrites the user's
replies — only search queries and the transparent ``hinglish_normalize`` tool.

Rules (from the research in docs/PENDING.md §2.11):

- NFKC normalization and whitespace collapsing first.
- Curated phrase map first (longest phrases win), then a curated word map.
- Whole-word matching only; English text must stay unchanged.
- Words that are also normal English or too ambiguous (``me``, ``the``,
  ``par``, ``se``, ``ko``, ``ka``, ``ki``, ``ke``, ``ya``) are never mapped.
- ``kal`` is ambiguous in Hindi (yesterday or tomorrow); it keeps the exact
  mapping to "tomorrow" and that limitation is documented, not guessed around.

Zero dependencies: a fixed lexicon and :mod:`unicodedata`.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

# Multi-word phrases, matched before single words so "band karo" becomes
# "close" and not "band do".
PHRASES: dict[str, str] = {
    "yaad rakho": "remember",
    "khol do": "open",
    "kholo": "open",
    "band karo": "close",
    "chalu karo": "start",
    "shuru karo": "start",
    "dikha do": "show",
    "dikhao": "show",
    "bata do": "tell me",
    "batao": "tell me",
    "dhoondo": "find",
    "dhundo": "find",
    "bhej do": "send",
    "bhejo": "send",
    "bana do": "create",
    "banao": "create",
    "kya hai": "what is",
    "kitna": "how much",
    "kitne": "how many",
}

# Single words. Anything that is also an English word or too ambiguous is
# deliberately absent (me, the, par, se, ko, ka, ki, ke, ya, ...).
WORDS: dict[str, str] = {
    "likho": "write",
    "padho": "read",
    "kaise": "how",
    "kahan": "where",
    "kab": "when",
    "kyun": "why",
    "aaj": "today",
    # Hindi "kal" can mean yesterday or tomorrow; the exact mapping is
    # "tomorrow" and the ambiguity is a known limitation.
    "kal": "tomorrow",
    "abhi": "now",
    "mera": "my",
    "meri": "my",
    "mere": "my",
    "mujhe": "me",
    "kharcha": "expense",
    "kharch": "expense",
    "paisa": "money",
    "paise": "money",
    "hisaab": "summary",
    "hisab": "summary",
    "naam": "name",
    "shahar": "city",
    "shehar": "city",
    "kaam": "work",
    "dost": "friend",
    "ghar": "home",
    "aur": "and",
    "mein": "in",
    "hai": "is",
    "nahi": "no",
    "haan": "yes",
    "karo": "do",
}


@dataclass
class Normalization:
    """What a normalization run did, for the transparent tool result."""

    normalized: str
    replaced: list[tuple[str, str]] = field(default_factory=list)

    @property
    def detected(self) -> bool:
        return bool(self.replaced)

    def to_dict(self) -> dict[str, object]:
        return {
            "normalized": self.normalized,
            "detected": self.detected,
            "replaced": [{"from": src, "to": dst} for src, dst in self.replaced],
        }


def _compile(entries: dict[str, str]) -> list[tuple[re.Pattern[str], str, str]]:
    compiled = []
    for src, dst in entries.items():
        pattern = re.compile(r"(?<!\w)" + re.escape(src) + r"(?!\w)", re.IGNORECASE)
        compiled.append((pattern, dst, src))
    # Longest source first so phrases win over the words inside them.
    compiled.sort(key=lambda item: len(item[2]), reverse=True)
    return compiled


_PHRASE_RULES = _compile(PHRASES)
_WORD_RULES = _compile(WORDS)
_ALL_RULES = _PHRASE_RULES + _WORD_RULES


def normalize(text: str) -> Normalization:
    """Return the Hinglish-normalized form of *text* plus what changed.

    English sentences come back unchanged. Matching is whole-word and
    case-insensitive; the replacement is always the lowercase English entry.
    """
    cleaned = " ".join(unicodedata.normalize("NFKC", str(text or "")).split())
    if not cleaned:
        return Normalization(normalized="")
    replaced: list[tuple[str, str]] = []
    result = cleaned
    for pattern, dst, src in _ALL_RULES:
        def _swap(match: re.Match[str], dst: str = dst) -> str:
            replaced.append((match.group(0), dst))
            return dst

        result = pattern.sub(_swap, result)
    return Normalization(normalized=result, replaced=replaced)


def normalize_text(text: str) -> str:
    """Just the normalized string, for search queries."""
    return normalize(text).normalized
