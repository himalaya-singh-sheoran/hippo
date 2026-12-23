#!/usr/bin/env python3
"""Hippo benchmark: stage latency, VRAM and word error rate (S6 baseline).

Reads logs/hippo_metrics.jsonl and data/hippo.db. Writes
logs/benchmark-<date>.json so runs can be compared over time.

Usage:
    python scripts/benchmark.py
    python scripts/benchmark.py --wer data/wer_reference.txt
    python scripts/benchmark.py --since 2026-12-13
    python scripts/benchmark.py --summary   # p50/p95 by day + power state, top outliers

Every report records the current power state (AC/battery + active
power plan). Rows written by the telemetry helper and the voice engine carry
their own ``power_state`` label; older rows group as ``Unknown``.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from orchestrator.power_state import format_power, power_label, power_state  # noqa: E402

METRICS_PATH = ROOT / "logs" / "hippo_metrics.jsonl"
DB_PATH = ROOT / "data" / "hippo.db"
LOG_DIR = ROOT / "logs"
TOP_OUTLIERS = 10
SUMMARY_METRICS = ("stt", "tts_first_audio", "llm_ttft", "turn")


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * (pct / 100.0)
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    weight = rank - low
    return ordered[low] * (1.0 - weight) + ordered[high] * weight


def _summary(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0}
    return {
        "count": len(values),
        "p50": round(_percentile(values, 50), 2),
        "p95": round(_percentile(values, 95), 2),
        "max": round(max(values), 2),
    }


def _record_power(record: dict[str, Any]) -> str:
    """Power state label on a metrics row, or ``Unknown`` for old rows."""
    details = record.get("details") or {}
    value = record.get("power_state") or details.get("power_state")
    return format_power(value)


def collect_metrics(since: str | None) -> dict[str, Any]:
    """Group latency by stage and by day + power state. Numbers only, no text."""
    latencies: dict[str, list[float]] = {}
    first_audio: list[float] = []
    turn_fields: dict[str, list[float]] = {}
    turn_status: dict[str, int] = {}
    groups: dict[str, dict[str, list[float]]] = {}
    outliers: list[dict[str, Any]] = []
    rows = 0

    with METRICS_PATH.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            timestamp = str(record.get("timestamp", ""))
            if since and timestamp < since:
                continue
            rows += 1
            stage = str(record.get("stage", "unknown"))
            details = record.get("details") or {}
            latency = record.get("latency_ms")
            # A cancelled turn has no heard speech end, so it has no e2e time.
            # Keep it out of the voice-to-voice series.
            measured = stage != "turn" or details.get("e2e_ms") is not None
            if isinstance(latency, (int, float)) and measured:
                latencies.setdefault(stage, []).append(float(latency))
            fa = details.get("first_audio_ms")
            if isinstance(fa, (int, float)):
                first_audio.append(float(fa))
            day = timestamp[:10] or "unknown"
            group_key = f"{day} | {_record_power(record)}"

            def add(metric: str, value: float) -> None:
                bucket = groups.setdefault(group_key, {})
                bucket.setdefault(metric, []).append(float(value))

            if isinstance(latency, (int, float)):
                outliers.append(
                    {
                        "timestamp": timestamp,
                        "stage": stage,
                        "latency_ms": round(float(latency), 2),
                        "status": str(details.get("status") or ""),
                        "power_state": _record_power(record),
                    }
                )
                if stage == "stt" and measured:
                    add("stt", latency)
                if stage == "llm_ttft" and measured:
                    add("llm_ttft", latency)
                if stage == "turn" and measured:
                    add("turn", latency)
            if isinstance(fa, (int, float)):
                add("tts_first_audio", fa)
            if stage == "turn":
                status = str(details.get("status", "unknown"))
                turn_status[status] = turn_status.get(status, 0) + 1
                for key, value in details.items():
                    if key.endswith("_ms") and isinstance(value, (int, float)):
                        turn_fields.setdefault(key, []).append(float(value))
                llm_ttft = details.get("llm_ttft_ms")
                if isinstance(llm_ttft, (int, float)):
                    add("llm_ttft", llm_ttft)

    stages = {stage: _summary(values) for stage, values in sorted(latencies.items())}
    if first_audio:
        stages["tts_first_audio"] = _summary(first_audio)
    parts = {key: _summary(values) for key, values in sorted(turn_fields.items()) if key != "e2e_ms"}
    by_day_power = {
        key: {metric: _summary(values) for metric, values in sorted(metrics.items())}
        for key, metrics in sorted(groups.items())
    }
    outliers.sort(key=lambda item: item["latency_ms"], reverse=True)
    return {
        "rows": rows,
        "stages": stages,
        "turn_parts": parts,
        "turn_status": turn_status,
        "by_day_power": by_day_power,
        "outliers": outliers[:TOP_OUTLIERS],
    }


def print_summary(latency: dict[str, Any]) -> None:
    """Print p50/p95 by day + power state and the worst latency outliers."""
    print("\nBy day and power state (ms)")
    print(f"{'day | power state':<40}{'metric':<16}{'n':>5}{'p50':>10}{'p95':>10}")
    groups = latency.get("by_day_power") or {}
    if not groups:
        print("  (no rows)")
    for key, metrics in groups.items():
        for name in SUMMARY_METRICS:
            stats = metrics.get(name) or {}
            if not stats.get("count"):
                continue
            print(
                f"{key:<40}{name:<16}{stats['count']:>5}"
                f"{stats['p50']:>10.1f}{stats['p95']:>10.1f}"
            )
    print("\nTop outliers")
    outliers = latency.get("outliers") or []
    if not outliers:
        print("  (no rows)")
    for item in outliers:
        extra = f" [{item['status']}]" if item.get("status") else ""
        print(
            f"  {item['timestamp']}  {item['stage']:<10}"
            f"{item['latency_ms']:>12.1f} ms  {item['power_state']}{extra}"
        )


def vram_used_mib() -> float | None:
    """Dedicated GPU memory in MiB, or None when nvidia-smi is absent."""
    try:
        result = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=memory.used",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    values = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if line:
            try:
                values.append(float(line))
            except ValueError:
                continue
    return max(values) if values else None


def _edit_distance(ref: list[str], hyp: list[str]) -> int:
    previous = list(range(len(hyp) + 1))
    for i, ref_word in enumerate(ref, start=1):
        current = [i]
        for j, hyp_word in enumerate(hyp, start=1):
            cost = 0 if ref_word == hyp_word else 1
            current.append(
                min(
                    previous[j] + 1,
                    current[j - 1] + 1,
                    previous[j - 1] + cost,
                )
            )
        previous = current
    return previous[-1]


def _normalize(text: str) -> list[str]:
    return [word.strip(".,!?;:\"'").lower() for word in text.split() if word.strip()]


def word_error_rate(reference_path: Path) -> dict[str, Any]:
    """Pair each reference line with the next STT transcript from the DB."""
    references = [
        line.strip()
        for line in reference_path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    if not references:
        raise SystemExit(f"No reference lines in {reference_path}")
    if not DB_PATH.exists():
        raise SystemExit(f"Database not found: {DB_PATH}")

    with sqlite3.connect(DB_PATH) as db:
        rows = db.execute(
            "SELECT transcript FROM voice_events "
            "WHERE stage='stt' ORDER BY id DESC LIMIT ?",
            (len(references),),
        ).fetchall()
    hypotheses = [row[0] for row in reversed(rows)]

    if not hypotheses:
        raise SystemExit("No STT transcripts in the database yet")

    pairs = min(len(references), len(hypotheses))
    errors = 0
    words = 0
    per_line = []
    for index in range(pairs):
        ref_words = _normalize(references[index])
        hyp_words = _normalize(hypotheses[index])
        distance = _edit_distance(ref_words, hyp_words)
        errors += distance
        words += len(ref_words)
        per_line.append(
            {
                "line": index + 1,
                "reference": references[index],
                "heard": hypotheses[index],
                "errors": distance,
                "words": len(ref_words),
            }
        )

    wer = (errors / words * 100.0) if words else 0.0
    return {
        "reference_file": str(reference_path),
        "lines_compared": pairs,
        "reference_lines": len(references),
        "stt_transcripts": len(hypotheses),
        "errors": errors,
        "words": words,
        "wer_percent": round(wer, 2),
        "pass": wer < 10.0 and pairs >= 20,
        "lines": per_line,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Hippo benchmark (S6 baseline)")
    parser.add_argument("--since", help="Only use metrics at or after this ISO time")
    parser.add_argument("--wer", type=Path, help="Reference text file, one line per utterance")
    parser.add_argument("--quiet", action="store_true", help="Do not write the JSON file")
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Print p50/p95 by day and power state, plus the top outliers",
    )
    parser.add_argument("--metrics", type=Path, help="Metrics JSONL file")
    args = parser.parse_args()

    global METRICS_PATH
    if args.metrics is not None:
        METRICS_PATH = args.metrics
    if not METRICS_PATH.exists():
        raise SystemExit(f"Metrics file not found: {METRICS_PATH}")

    current_power = power_state()
    report: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "metrics_file": str(METRICS_PATH),
        "since": args.since,
        "power_state": current_power,
        "latency": collect_metrics(args.since),
        "vram_used_mib": vram_used_mib(),
    }

    print("Hippo benchmark")
    print("=" * 52)
    print(f"power state: {power_label(current_power)}")
    print(f"metrics rows: {report['latency']['rows']}")
    print(f"{'stage':<18}{'n':>5}{'p50':>10}{'p95':>10}{'max':>10}")
    for stage, stats in report["latency"]["stages"].items():
        print(
            f"{stage:<18}{stats['count']:>5}"
            f"{stats['p50']:>10.1f}{stats['p95']:>10.1f}{stats['max']:>10.1f}"
        )
    latency = report["latency"]["stages"]
    turn = latency.get("turn", {})
    if turn.get("count"):
        print(
            f"\nVoice-to-voice (turn e2e): p50 {turn['p50']:.0f} ms, "
            f"p95 {turn['p95']:.0f} ms over {turn['count']} turns "
            f"{report['latency']['turn_status']}"
        )
        for name, stats in report["latency"]["turn_parts"].items():
            print(f"  {name:<12}{stats['count']:>5}{stats['p50']:>10.0f}{stats['p95']:>10.0f}")
    elif "stt" in latency and "tts_first_audio" in latency:
        combined = latency["stt"]["p50"] + latency["tts_first_audio"]["p50"]
        print(f"\nSTT + TTS first audio p50: {combined:.1f} ms (no turn records yet)")
    if args.summary:
        print_summary(report["latency"])
    vram = report["vram_used_mib"]
    if vram is None:
        print("VRAM: nvidia-smi not available")
    else:
        print(f"VRAM used: {vram:.0f} MiB (guard 5400 MiB) -> "
              f"{'PASS' if vram < 5400 else 'FAIL'}")

    if args.wer:
        report["wer"] = word_error_rate(args.wer)
        wer = report["wer"]
        print(
            f"\nWER: {wer['wer_percent']:.2f}% over {wer['lines_compared']} lines "
            f"({wer['errors']} errors / {wer['words']} words) -> "
            f"{'PASS' if wer['pass'] else 'FAIL (need 20 lines and <10%)'}"
        )
        for line in wer["lines"]:
            if line["errors"]:
                print(f"  line {line['line']}: heard '{line['heard']}'")

    if not args.quiet:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        output = LOG_DIR / f"benchmark-{stamp}.json"
        output.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"\nSaved: {output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
