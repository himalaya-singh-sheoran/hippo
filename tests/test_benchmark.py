"""Focused checks for the benchmark power state and summary mode.

Run: python test_benchmark.py
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import benchmark  # noqa: E402
from orchestrator import power_state as power  # noqa: E402


def _row(timestamp: str, stage: str, latency: float, **details) -> dict:
    record = {
        "timestamp": timestamp,
        "stage": stage,
        "latency_ms": latency,
        "text_chars": 0,
    }
    if details:
        record["details"] = details
    return record


def main() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="hippo-bench-"))
    metrics = tmp / "hippo_metrics.jsonl"
    rows = [
        {
            **_row("2026-12-20T10:00:00.000+00:00", "stt", 200.0),
            "power_state": {"source": "ac", "plan": "Balanced"},
        },
        {
            **_row("2026-12-20T10:00:05.000+00:00", "stt", 400.0),
            "power_state": {"source": "ac", "plan": "Balanced"},
        },
        {
            **_row("2026-12-20T10:00:05.000+00:00", "tts", 500.0, first_audio_ms=300.0),
            "power_state": {"source": "ac", "plan": "Balanced"},
        },
        {
            **_row(
                "2026-12-20T10:00:06.000+00:00",
                "turn",
                4000.0,
                status="completed",
                e2e_ms=4000.0,
                stt_ms=300.0,
                llm_ttft_ms=600.0,
                tts_ttfa_ms=700.0,
            ),
            "power_state": {"source": "ac", "plan": "Balanced"},
        },
        _row(
            "2026-12-19T09:00:00.000+00:00",
            "turn",
            1132860.3,
            status="cancelled",
            e2e_ms=1132860.3,
            llm_ttft_ms=500.0,
        ),
        _row(
            "2026-12-18T08:00:00.000+00:00",
            "turn",
            1200.0,
            status="completed",
            e2e_ms=None,
            llm_ttft_ms=1200.0,
        ),
    ]
    metrics.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    benchmark.METRICS_PATH = metrics
    result = benchmark.collect_metrics(None)

    assert result["rows"] == 6, result["rows"]
    groups = result["by_day_power"]
    ac_key = "2026-12-20 | AC (Balanced)"
    assert ac_key in groups, list(groups)
    assert groups[ac_key]["stt"]["count"] == 2
    assert groups[ac_key]["stt"]["p50"] == 300.0
    assert groups[ac_key]["tts_first_audio"]["p50"] == 300.0
    assert groups[ac_key]["llm_ttft"]["p50"] == 600.0
    assert groups[ac_key]["turn"]["p50"] == 4000.0
    unknown_key = "2026-12-19 | Unknown"
    assert unknown_key in groups, list(groups)
    assert groups[unknown_key]["turn"]["p50"] == 1132860.3
    assert groups[unknown_key]["llm_ttft"]["p50"] == 500.0
    # A cancelled turn with no heard speech end stays out of the turn series.
    assert not groups.get("2026-12-18 | Unknown", {}).get("turn", {}).get("count"), groups

    outliers = result["outliers"]
    assert outliers[0]["latency_ms"] == 1132860.3, outliers[0]
    assert outliers[0]["status"] == "cancelled"
    assert len(outliers) == 6

    label = power.power_label({"source": "battery", "plan": "Power saver"})
    assert label == "Battery (Power saver)", label
    assert power.power_label({"source": "unknown", "plan": None}) == "Unknown"
    assert power.format_power({"source": "ac", "plan": "Balanced"}) == "AC (Balanced)"
    assert power.format_power("AC (Performance)") == "AC (Performance)"
    assert power.format_power(None) == "Unknown"
    state = power.power_state()
    assert set(state) == {"source", "plan"}, state
    assert state["source"] in {"ac", "battery", "unknown"}, state

    buffer = io.StringIO()
    old_argv = sys.argv
    sys.argv = ["benchmark.py", "--summary", "--metrics", str(metrics), "--quiet"]
    try:
        with redirect_stdout(buffer):
            code = benchmark.main()
    finally:
        sys.argv = old_argv
    assert code == 0, code
    output = buffer.getvalue()
    assert "power state:" in output, output
    assert "By day and power state" in output, output
    assert ac_key in output, output
    assert "Top outliers" in output, output
    assert "1132860.3" in output, output

    print("all checks passed")


if __name__ == "__main__":
    main()
