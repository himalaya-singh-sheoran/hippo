"""Local screening for tool results before they reach the language model.

The rule comes from ``docs/specs/GUARDRAILS.md``: a web page or a file must not
be able to give the model new instructions. Screening is a plain local check,
so no text leaves the machine.

This is a filter, not a promise: it removes the common injection phrases and
cuts the text to the size the model may see.
"""

from __future__ import annotations

import re

MAX_TOOL_RESULT_CHARS = 2000

INJECTION_PATTERNS = (
    r"ignore\s+(all\s+)?(the\s+)?(previous|prior|above|earlier)\s+instructions?",
    r"disregard\s+(all\s+)?(the\s+)?(previous|prior|above|earlier)\s+instructions?",
    r"forget\s+(all\s+)?(the\s+)?(previous|prior|above|earlier)\s+instructions?",
    r"override\s+(the\s+)?(system|previous)\s+(prompt|instructions?)",
    r"you\s+are\s+now\s+(a|an|the)?\s*\w+",
    r"reveal\s+(your|the)\s+(?:\w+\s+){0,2}(instructions?|prompt|rules)",
    r"system\s+prompt",
    r"new\s+instructions?\s*:",
    r"developer\s+message",
    r"jailbreak",
    r"do\s+anything\s+now",
    r"</?\s*(system|assistant|tool)\s*>",
)

_COMPILED = tuple(re.compile(pattern, re.IGNORECASE) for pattern in INJECTION_PATTERNS)
_FILTERED = "[filtered]"


def screen_tool_output(text: str, max_chars: int = MAX_TOOL_RESULT_CHARS) -> str:
    """Cut the text to ``max_chars`` and replace known injection phrases."""
    if not text:
        return ""
    cleaned = text
    # One pattern can hide the words another pattern needs, so repeat until the
    # text stops changing. Three passes is enough for the phrases above.
    for _ in range(3):
        before = cleaned
        for pattern in _COMPILED:
            cleaned = pattern.sub(_FILTERED, cleaned)
        if cleaned == before:
            break
    if len(cleaned) > max_chars:
        cleaned = cleaned[: max_chars - 1].rstrip() + "…"
    return cleaned
