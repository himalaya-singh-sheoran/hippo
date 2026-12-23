"""Write one voice-to-voice timing line per turn to the local metrics file.

The client sets HIPO_PROJECT_ROOT.
Without it this module does nothing, so a plain upstream checkout never
writes Hippo files. Timings only: no text.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)


def _metrics_path() -> Path | None:
    root = os.environ.get("HIPO_PROJECT_ROOT")
    if not root:
        return None
    return Path(root) / "logs" / "hippo_metrics.jsonl"


def _ms(seconds: float | None) -> float | None:
    if seconds is None:
        return None
    return round(max(0.0, seconds) * 1000.0, 2)


def record_turn_metrics(
    *,
    status: str,
    e2e_s: float | None,
    stt_s: float | None,
    llm_ttft_s: float | None,
    llm_s: float | None,
    tts_ttfa_s: float | None,
) -> None:
    """Append one stage="turn" record. Never raise into the response path."""
    path = _metrics_path()
    if path is None:
        return
    e2e_ms = _ms(e2e_s)
    latency_ms = e2e_ms if e2e_ms is not None else _ms(llm_ttft_s)
    if latency_ms is None:
        return
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "stage": "turn",
        "latency_ms": latency_ms,
        "text_chars": 0,
        "details": {
            "status": status,
            "e2e_ms": e2e_ms,
            "stt_ms": _ms(stt_s),
            "llm_ttft_ms": _ms(llm_ttft_s),
            "llm_ms": _ms(llm_s),
            "tts_ttfa_ms": _ms(tts_ttfa_s),
        },
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, separators=(",", ":")) + "\n")
    except OSError:
        logger.debug("Could not append Hippo turn metrics", exc_info=True)
