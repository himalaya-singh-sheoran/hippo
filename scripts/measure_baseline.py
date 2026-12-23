#!/usr/bin/env python3
"""Hippo baseline measurement harness (M0, read-only).

Measures the current stack without changing runtime behaviour:

  sample  Watch running Hippo processes and sample CPU, RAM, process count,
          thread count, GPU use and peak VRAM. Writes one JSON file.
  report  Read existing logs (GUI log, voice server log, metrics JSONL, GUI
          lag probe file) and print startup phases, per-turn latency, TTS
          real-time ratio, context/status counts and the latest resource sample.

GUI event-loop lag is collected by an opt-in probe. Set HIPO_GUI_LAG_FILE to a
JSONL path before starting the GUI (the default is off, so nothing changes):

    $env:HIPO_GUI_LAG_FILE = "logs\\gui_lag.jsonl"
    .\\scripts\\start-all.ps1

Then, in another terminal while the app runs:

    .venv\\Scripts\\python.exe scripts\\measure_baseline.py sample --duration 180
    .venv\\Scripts\\python.exe scripts\\measure_baseline.py report

Examples:
    python scripts/measure_baseline.py sample --duration 120 --interval 0.5
    python scripts/measure_baseline.py report --out logs/baseline-report.json
    python scripts/measure_baseline.py report --since "2026-12-19 10:51:00"
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
LOGS = ROOT / "logs"
GUI_LOG = LOGS / "hippo-gui.log"
SERVER_LOG = LOGS / "hippo-gui-server.err.log"
METRICS_PATH = LOGS / "hippo_metrics.jsonl"
LAG_DEFAULT = LOGS / "gui_lag.jsonl"

LOG_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3})\s+(.*)$")
METRIC_TS_FORMAT = "%Y-%m-%dT%H:%M:%S"

# Process groups we measure. Everything else is ignored.
GROUPS = ("gui", "llm", "stt", "tts", "voice-server", "mcp", "audio-worker")


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _now_stamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat(timespec="seconds") if moment else None


def _percentile(ordered: list[float], pct: float) -> float:
    if not ordered:
        return 0.0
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
    ordered = sorted(values)
    return {
        "count": len(ordered),
        "p50": round(_percentile(ordered, 50), 2),
        "p90": round(_percentile(ordered, 90), 2),
        "p95": round(_percentile(ordered, 95), 2),
        "max": round(ordered[-1], 2),
        "mean": round(statistics.fmean(ordered), 2),
    }


def _parse_log_ts(text: str) -> datetime | None:
    try:
        return datetime.strptime(text, "%Y-%m-%d %H:%M:%S,%f")
    except ValueError:
        return None


def _parse_since(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    raise SystemExit(f"Could not read --since value: {value!r}")


def _local_epoch(moment: datetime) -> float:
    return time.mktime(moment.timetuple())


# ---------------------------------------------------------------------------
# Process naming and sampling
# ---------------------------------------------------------------------------


def classify_process(name: str, argv: list[str] | None) -> str | None:
    """Map one OS process to a Hippo group, or None when it is not ours.

    Matching uses the executable name and argument tokens, not the raw command
    string, so shells and scripts that merely mention these names are ignored.
    """
    n = (name or "").lower()
    args = [str(arg) for arg in (argv or [])]
    lower_args = [arg.lower().replace("\\", "/") for arg in args]
    # Only look at short arguments (paths, switches). Long "-c" script bodies
    # often mention these names without being the process we want.
    short = [a for a in lower_args if "\n" not in a and len(a) <= 400]
    exe_base = Path(short[0]).name if short else ""
    is_python = n.startswith("python")
    if "llama-server" in n or exe_base.startswith("llama-server"):
        return "llm"
    if is_python and any("hippo_stt_server" in a or "hippo-stt-server" in a for a in short):
        return "stt"
    if is_python and any("hippo_tts_server" in a or "hippo-tts-server" in a for a in short):
        return "tts"
    if "speech-to-speech" in n or "speech-to-speech" in exe_base:
        return "voice-server"
    if is_python and any(a.endswith(".py") and "mcp_servers" in a for a in short):
        return "mcp"
    if is_python:
        for index, arg in enumerate(lower_args):
            if arg == "-m" and index + 1 < len(lower_args) and lower_args[index + 1] == "hippo_gui":
                return "gui"
        if any(a.endswith("hippo_gui/__main__.py") for a in short):
            return "gui"
        if any("multiprocessing.spawn" in a or "multiprocessing-fork" in a or "spawn_main" in a for a in short):
            return "audio-worker"
    return None


def read_gpu() -> dict[str, Any]:
    """Return GPU memory and utilisation from nvidia-smi, or available=False."""
    exe = shutil.which("nvidia-smi")
    if not exe:
        return {"available": False}
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = subprocess.run(
            [
                exe,
                "--query-gpu=memory.used,memory.total,utilization.gpu",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=3.0,
            **kwargs,
        )
    except Exception:
        return {"available": False}
    if result.returncode != 0:
        return {"available": False}
    used = total = util = None
    for line in (result.stdout or "").splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 3:
            continue
        try:
            line_used = float(parts[0])
            line_total = float(parts[1])
            line_util = float(parts[2])
        except ValueError:
            continue
        used = line_used if used is None else max(used, line_used)
        total = line_total if total is None else total + line_total
        util = line_util if util is None else max(util, line_util)
    if used is None or total is None:
        return {"available": False}
    return {"available": True, "used_mb": used, "total_mb": total, "util_percent": util or 0.0}


def sample_once(
    psutil_mod: Any, cache: dict[int, Any]
) -> dict[str, Any]:
    """Take one snapshot of every Hippo process group."""
    groups: dict[str, dict[str, float]] = {
        name: {"count": 0, "cpu_cores": 0.0, "rss_mb": 0.0, "threads": 0}
        for name in GROUPS
    }
    seen: set[int] = set()
    own_pid = os.getpid()
    for proc in psutil_mod.process_iter(
        ["pid", "name", "cmdline", "memory_info", "num_threads", "create_time"]
    ):
        pid = proc.info.get("pid")
        if pid is None or pid == own_pid:
            continue
        group = classify_process(proc.info.get("name") or "", proc.info.get("cmdline") or [])
        if group is None:
            continue
        created = proc.info.get("create_time")
        if pid in seen:
            continue
        seen.add(pid)
        cached = cache.get(pid)
        if cached is None or cached[0] != created:
            cached = (created, psutil_mod.Process(pid))
            cache[pid] = cached
        handle = cached[1]
        try:
            cpu = handle.cpu_percent(interval=None)
        except Exception:
            cpu = 0.0
        try:
            memory = proc.info.get("memory_info")
            rss_mb = float(memory.rss) / (1024 * 1024) if memory else 0.0
        except Exception:
            rss_mb = 0.0
        threads = int(proc.info.get("num_threads") or 0)
        bucket = groups[group]
        bucket["count"] += 1
        bucket["cpu_cores"] += float(cpu) / 100.0
        bucket["rss_mb"] += rss_mb
        bucket["threads"] += threads
    # Drop dead processes from the CPU cache so PIDs cannot leak.
    for pid in [pid for pid in cache if pid not in seen]:
        cache.pop(pid, None)
    return groups


def run_sample(args: argparse.Namespace) -> int:
    try:
        import psutil
    except ImportError:
        raise SystemExit("psutil is required for sampling. Run with the project .venv Python.")
    duration = float(args.duration)
    interval = max(0.1, float(args.interval))
    out_path = Path(args.out) if args.out else LOGS / f"baseline-sample-{_now_stamp()}.json"
    cache: dict[int, Any] = {}

    # Prime system CPU and per-process counters before the first real sample.
    psutil.cpu_percent(interval=None)
    sample_once(psutil, cache)
    started = time.monotonic()
    deadline = started + duration if duration > 0 else None
    gpu_peak = {"used_mb": 0.0, "util_percent": 0.0}
    series: list[dict[str, Any]] = []
    history: dict[str, dict[str, list[float]]] = {
        name: {"cpu_cores": [], "rss_mb": [], "count": [], "threads": []} for name in GROUPS
    }
    system_cpu: list[float] = []
    system_ram_gb: list[float] = []
    vram_series: list[float] = []
    gpu_util_series: list[float] = []
    hippo_cpu_series: list[float] = []
    hippo_rss_series: list[float] = []
    proc_count_series: list[float] = []
    print(
        f"Sampling every {interval:.2f}s"
        + (f" for {duration:.0f}s" if deadline else " until Ctrl+C")
        + f" -> {out_path}"
    )
    print("  time   sysCPU  sysRAM   VRAM   GPU   procs  hippoRSS  hippoCPU  mcp  (cores = 100% of one thread)")
    next_print = started + max(1.0, float(args.print_every or 0))
    next_tick = started + interval
    try:
        while True:
            now = time.monotonic()
            if now >= next_tick:
                groups = sample_once(psutil, cache)
                gpu = read_gpu()
                sys_cpu = float(psutil.cpu_percent(interval=None))
                mem = psutil.virtual_memory()
                ram_gb = float(mem.used) / (1024 ** 3)
                hippo_cpu = sum(g["cpu_cores"] for g in groups.values())
                hippo_rss = sum(g["rss_mb"] for g in groups.values())
                procs = sum(int(g["count"]) for g in groups.values())
                for name, bucket in groups.items():
                    history[name]["cpu_cores"].append(bucket["cpu_cores"])
                    history[name]["rss_mb"].append(bucket["rss_mb"])
                    history[name]["count"].append(bucket["count"])
                    history[name]["threads"].append(bucket["threads"])
                system_cpu.append(sys_cpu)
                system_ram_gb.append(ram_gb)
                hippo_cpu_series.append(hippo_cpu)
                hippo_rss_series.append(hippo_rss)
                proc_count_series.append(procs)
                if gpu.get("available"):
                    used = float(gpu["used_mb"])
                    util = float(gpu["util_percent"])
                    gpu_peak["used_mb"] = max(gpu_peak["used_mb"], used)
                    gpu_peak["util_percent"] = max(gpu_peak["util_percent"], util)
                    vram_series.append(used)
                    gpu_util_series.append(util)
                series.append(
                    {
                        "t": round(now - started, 3),
                        "system_cpu_percent": round(sys_cpu, 1),
                        "ram_used_gb": round(ram_gb, 2),
                        "vram_used_mb": round(float(gpu.get("used_mb", 0.0)), 1) if gpu.get("available") else None,
                        "gpu_util_percent": round(float(gpu.get("util_percent", 0.0)), 1) if gpu.get("available") else None,
                        "hippo_cpu_cores": round(hippo_cpu, 2),
                        "hippo_rss_mb": round(hippo_rss, 1),
                        "process_count": procs,
                        "mcp_count": int(groups["mcp"]["count"]),
                    }
                )
                if args.print_every and now - started >= next_print:
                    vram_text = f"{gpu['used_mb']:6.0f}" if gpu.get("available") else "   n/a"
                    util_text = f"{gpu['util_percent']:5.0f}" if gpu.get("available") else "  n/a"
                    print(
                        f"{now - started:6.1f}s {sys_cpu:6.1f}% {ram_gb:5.2f}GB {vram_text} {util_text}"
                        f" {procs:6d} {hippo_rss:8.0f}MB {hippo_cpu:8.2f} {int(groups['mcp']['count']):5d}",
                        flush=True,
                    )
                    while next_print <= now:
                        next_print += max(1.0, float(args.print_every))
                while next_tick <= now:
                    next_tick += interval
            if deadline is not None and now >= deadline:
                break
            time.sleep(min(0.05, max(0.0, next_tick - time.monotonic())))
    except KeyboardInterrupt:
        print("\nStopped by user.")
    elapsed = time.monotonic() - started
    report: dict[str, Any] = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "duration_s": round(elapsed, 2),
        "interval_s": interval,
        "samples": len(series),
        "process_groups": {},
        "system": {
            "cpu_percent": _summary(system_cpu),
            "ram_used_gb": _summary(system_ram_gb),
        },
        "hippo_total": {
            "cpu_cores": _summary(hippo_cpu_series),
            "rss_mb": _summary(hippo_rss_series),
            "process_count": _summary(proc_count_series),
        },
        "gpu": {
            "available": bool(vram_series),
            "vram_used_mb": _summary(vram_series) if vram_series else {"count": 0},
            "vram_peak_mb": round(gpu_peak["used_mb"], 1),
            "util_percent": _summary(gpu_util_series) if gpu_util_series else {"count": 0},
            "util_peak_percent": round(gpu_peak["util_percent"], 1),
        },
        "series": series,
    }
    for name in GROUPS:
        bucket = history[name]
        if not any(bucket["count"]):
            continue
        report["process_groups"][name] = {
            "count": _summary(bucket["count"]),
            "cpu_cores": _summary(bucket["cpu_cores"]),
            "rss_mb": _summary(bucket["rss_mb"]),
            "threads": _summary(bucket["threads"]),
        }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print("\nBaseline sample summary (p50 / p95 / max):")
    for name, data in report["process_groups"].items():
        cpu = data["cpu_cores"]
        rss = data["rss_mb"]
        print(
            f"  {name:<13} n={data['count']['max']:>2.0f}  cpu={cpu['p50']:.2f}/{cpu['p95']:.2f}/{cpu['max']:.2f} cores"
            f"  rss={rss['p50']:.0f}/{rss['p95']:.0f}/{rss['max']:.0f} MB"
            f"  threads={data['threads']['max']:.0f}"
        )
    total = report["hippo_total"]
    print(
        f"  {'Hippo total':<13}      cpu={total['cpu_cores']['p50']:.2f} cores"
        f"  rss={total['rss_mb']['p50']:.0f} MB"
        f"  processes={total['process_count']['max']:.0f}"
    )
    if report["gpu"]["available"]:
        print(
            f"  GPU VRAM peak {report['gpu']['vram_peak_mb']:.0f} MiB"
            f" (p50 {report['gpu']['vram_used_mb']['p50']:.0f}), util peak {report['gpu']['util_peak_percent']:.0f}%"
        )
    print(f"Saved: {out_path}")
    return 0


# ---------------------------------------------------------------------------
# Startup phases from the GUI log
# ---------------------------------------------------------------------------


def _gui_events(gui_log: Path) -> list[tuple[datetime, str]]:
    events: list[tuple[datetime, str]] = []
    if not gui_log.is_file():
        return events
    with gui_log.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            match = LOG_TS_RE.match(line.rstrip("\r\n"))
            if not match:
                continue
            moment = _parse_log_ts(match.group(1))
            if moment is None:
                continue
            events.append((moment, match.group(2)))
    return events


def parse_startup(gui_log: Path = GUI_LOG, since: datetime | None = None) -> dict[str, Any]:
    """Return phase times for the last GUI launch (or the first launch at/after since)."""
    events = _gui_events(gui_log)
    starts = [i for i, (_, text) in enumerate(events) if "Starting Hippo desktop GUI" in text]
    if not starts:
        return {"error": f"No GUI start line found in {gui_log}"}
    chosen = None
    if since is not None:
        for index in starts:
            if events[index][0] >= since:
                chosen = index
                break
    if chosen is None:
        chosen = starts[-1]
    t0 = events[chosen][0]
    window: list[tuple[datetime, str]] = []
    for moment, text in events[chosen + 1 :]:
        if "Starting Hippo desktop GUI" in text:
            break
        window.append((moment, text))

    phases: dict[str, dict[str, Any]] = {}

    def mark(name: str, moment: datetime, detail: str = "") -> None:
        if name not in phases:
            phases[name] = {
                "at_s": round((moment - t0).total_seconds(), 2),
                "time": _iso(moment),
                "detail": detail[:160],
            }

    mcp_ready_times: list[datetime] = []
    session_start: datetime | None = None
    first_listening: datetime | None = None
    session_cue: datetime | None = None
    session_tools_first: datetime | None = None
    session_tools_last: datetime | None = None
    event_log: list[dict[str, Any]] = []
    for moment, text in window:
        event_log.append({"at_s": round((moment - t0).total_seconds(), 2), "text": text[:180]})
        if "MCP server" in text and " ready" in text:
            mcp_ready_times.append(moment)
            if session_start is not None and first_listening is None:
                if session_tools_first is None:
                    session_tools_first = moment
                session_tools_last = moment
            if session_start is None:
                mark("first_mcp_ready", moment, text)
        if "Engine starting" in text:
            mark("engine_start", moment)
        if "Client config ready" in text:
            mark("client_config_ready", moment)
            if mcp_ready_times:
                before = [m for m in mcp_ready_times if m <= moment]
                if before:
                    mark("mcp_catalogue_last_ready", before[-1], f"{len(before)} MCP ready lines")
        if "Cue warm-up finished" in text:
            mark("cue_warmup_done", moment, text)
        if "Starting voice server" in text:
            mark("voice_server_start", moment, text)
        if "Voice server ready" in text:
            mark("voice_server_ready", moment, text)
        if "Starting voice session" in text:
            if session_start is None:
                session_start = moment
                mark("session_start", moment)
            elif first_listening is not None:
                event_log.append(
                    {
                        "at_s": round((moment - t0).total_seconds(), 2),
                        "text": "NEW VOICE SESSION (new chat / session switch)",
                    }
                )
        if "Cue semantic barge-in enabled" in text and session_cue is None and session_start is not None:
            session_cue = moment
            mark("session_cue_enabled", moment)
        if "Engine listening" in text and session_start is not None and first_listening is None:
            first_listening = moment
            mark("listening", moment)

    def duration(a: str, b: str) -> float | None:
        if a in phases and b in phases:
            return round(phases[b]["at_s"] - phases[a]["at_s"], 2)
        return None

    if session_tools_first is not None:
        phases["session_first_mcp_ready"] = {
            "at_s": round((session_tools_first - t0).total_seconds(), 2),
            "time": _iso(session_tools_first),
        }
    if session_tools_last is not None:
        phases["session_last_mcp_ready"] = {
            "at_s": round((session_tools_last - t0).total_seconds(), 2),
            "time": _iso(session_tools_last),
        }

    durations: dict[str, float | None] = {
        "mcp_catalogue_s": phases.get("mcp_catalogue_last_ready", {}).get("at_s"),
        "cue_warmup_reported_s": None,
        "gui_start_to_cue_warmup_done_s": phases.get("cue_warmup_done", {}).get("at_s"),
        "voice_server_start_s": duration("voice_server_start", "voice_server_ready"),
        "engine_start_to_client_config_s": duration("engine_start", "client_config_ready"),
        "session_cue_load_s": duration("session_start", "session_cue_enabled"),
        "session_tools_s": round((session_tools_last - session_tools_first).total_seconds(), 2)
        if session_tools_first and session_tools_last
        else None,
        "session_tools_after_cue_s": round((session_tools_last - session_cue).total_seconds(), 2)
        if session_tools_last and session_cue
        else None,
        "session_start_to_listening_s": duration("session_start", "listening"),
        "startup_total_s": phases.get("listening", {}).get("at_s"),
    }
    match = re.search(r"Cue warm-up finished in ([\d.]+) s", phases.get("cue_warmup_done", {}).get("detail", ""))
    if match:
        durations["cue_warmup_reported_s"] = float(match.group(1))
    # Restarts inside the same run (session switches keep the server alive).
    restarts: list[dict[str, Any]] = []
    start_indices = [i for i, (_, text) in enumerate(window) if "Starting voice session" in text]
    for index in start_indices[1:]:
        start_at = window[index][0]
        next_listening = None
        for moment, text in window[index + 1 :]:
            if "Engine listening" in text:
                next_listening = moment
                break
        restarts.append(
            {
                "at_s": round((start_at - t0).total_seconds(), 2),
                "until_listening_s": round((next_listening - start_at).total_seconds(), 2)
                if next_listening
                else None,
            }
        )
    return {
        "gui_start": _iso(t0),
        "phases": phases,
        "durations": durations,
        "session_restarts_after_listening": restarts,
        "events_in_run": len(window),
    }


# ---------------------------------------------------------------------------
# Per-turn latency and server metrics
# ---------------------------------------------------------------------------


def parse_turns(server_log: Path = SERVER_LOG, since: datetime | None = None) -> dict[str, Any]:
    """Read 'Turn ... latency:' lines from the voice server log."""
    turns: list[dict[str, Any]] = []
    status_counts: dict[str, int] = {}
    smart_counts: dict[str, int] = {}
    token_rows: list[tuple[int, int]] = []
    line_re = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3})\s+-\s+\[pipeline \d+\]\s+(.*)$")
    turn_re = re.compile(r"Turn (\S+) rev=(\d+) latency:\s*(.*)$")
    token_re = re.compile(r"this response: input_tokens=(\d+), output_tokens=(\d+)")
    if not server_log.is_file():
        return {"error": f"Server log not found: {server_log}", "turns": 0}
    with server_log.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            match = line_re.match(line.rstrip("\r\n"))
            if not match:
                continue
            moment = _parse_log_ts(match.group(1))
            if moment is None or (since is not None and moment < since):
                continue
            body = match.group(2)
            token_match = token_re.search(body)
            if token_match:
                token_rows.append((int(token_match.group(1)), int(token_match.group(2))))
            turn_match = turn_re.search(body)
            if not turn_match:
                continue
            fields: dict[str, Any] = {"turn": turn_match.group(1), "rev": int(turn_match.group(2))}
            for key, value in re.findall(r"(\w+)=([^\s]+)", turn_match.group(3)):
                if value.endswith("s") and re.fullmatch(r"-?[\d.]+s", value):
                    try:
                        fields[key] = float(value[:-1])
                    except ValueError:
                        fields[key] = value
                elif re.fullmatch(r"-?[\d.]+", value):
                    fields[key] = float(value)
                else:
                    fields[key] = value
            fields["_time"] = moment
            turns.append(fields)
            status = str(fields.get("status", "unknown"))
            status_counts[status] = status_counts.get(status, 0) + 1
            smart = str(fields.get("smart_turn_status", "unknown"))
            smart_counts[smart] = smart_counts.get(smart, 0) + 1
    metrics = ("stt", "llm", "llm_first_tts", "llm_total", "tts_ttfa", "e2e", "vad_decision", "hold")
    summary = {
        name: _summary([float(t[name]) for t in turns if isinstance(t.get(name), (int, float))])
        for name in metrics
    }
    e2e_times = [t["_time"] for t in turns if isinstance(t.get("e2e"), (int, float))]
    return {
        "since": _iso(since),
        "turns": len(turns),
        "first_turn": _iso(turns[0]["_time"]) if turns else None,
        "last_turn": _iso(turns[-1]["_time"]) if turns else None,
        "summary": summary,
        "status": status_counts,
        "smart_turn_status": smart_counts,
        "input_tokens": _summary([float(a) for a, _ in token_rows]) if token_rows else {"count": 0},
        "output_tokens": _summary([float(b) for _, b in token_rows]) if token_rows else {"count": 0},
        "e2e_turn_count": len(e2e_times),
    }


def _metric_local_time(raw: str) -> datetime | None:
    """Convert an ISO metric timestamp (UTC) to a naive local datetime."""
    try:
        moment = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is not None:
        moment = moment.astimezone().replace(tzinfo=None)
    return moment


def parse_metrics(metrics_path: Path = METRICS_PATH, since: datetime | None = None) -> dict[str, Any]:
    """Summarise stage latencies from logs/hippo_metrics.jsonl."""
    stages: dict[str, list[float]] = {}
    tts_first: list[float] = []
    tts_ratio: list[float] = []
    stt_ratio: list[float] = []
    rows = 0
    if not metrics_path.is_file():
        return {"error": f"Metrics file not found: {metrics_path}"}
    with metrics_path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            moment = _metric_local_time(record.get("timestamp", ""))
            if since is not None and (moment is None or moment < since):
                continue
            rows += 1
            stage = str(record.get("stage", "unknown"))
            latency = record.get("latency_ms")
            if isinstance(latency, (int, float)):
                # latency_ms is stored in milliseconds; report stages in seconds.
                stages.setdefault(stage, []).append(float(latency) / 1000.0)
            details = record.get("details") or {}
            if stage == "tts" and isinstance(details.get("first_audio_ms"), (int, float)):
                tts_first.append(float(details["first_audio_ms"]))
            audio_ms = record.get("audio_duration_ms")
            if isinstance(latency, (int, float)) and isinstance(audio_ms, (int, float)) and audio_ms > 0:
                ratio = float(latency) / float(audio_ms)
                if stage == "tts":
                    tts_ratio.append(ratio)
                elif stage == "stt":
                    stt_ratio.append(ratio)
    return {
        "rows": rows,
        "stages": {name: _summary(values) for name, values in sorted(stages.items())},
        "tts_first_audio_ms": _summary(tts_first),
        "tts_realtime_ratio": _summary(tts_ratio),
        "tts_slower_than_realtime_share": round(
            sum(1 for value in tts_ratio if value > 1.0) / len(tts_ratio), 3
        )
        if tts_ratio
        else None,
        "stt_realtime_ratio": _summary(stt_ratio),
    }


def parse_lag(path: Path, since_epoch: float | None = None) -> dict[str, Any]:
    """Read cumulative records from the opt-in GUI lag probe."""
    if not path.is_file():
        return {"error": f"Lag probe file not found: {path}", "enabled": False}
    records: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if since_epoch is not None and float(record.get("ts", 0.0)) < since_epoch:
                continue
            records.append(record)
    if not records:
        return {"enabled": True, "records": 0, "error": "No lag records in this time window"}
    last = records[-1]
    # A long gap between cumulative records means the probe timer itself stalled.
    record_gaps = [
        round(float(b.get("ts", 0.0)) - float(a.get("ts", 0.0)), 2)
        for a, b in zip(records, records[1:])
    ]
    return {
        "enabled": True,
        "records": len(records),
        "first_ts": records[0].get("ts"),
        "last_ts": last.get("ts"),
        "samples": last.get("samples"),
        "interval_ms": last.get("interval_ms"),
        "p50_ms": last.get("p50_ms"),
        "p95_ms": last.get("p95_ms"),
        "p99_ms": last.get("p99_ms"),
        "max_ms": last.get("max_ms"),
        "gt_50": last.get("gt_50"),
        "gt_100": last.get("gt_100"),
        "gt_250": last.get("gt_250"),
        "probe_max_gap_ms": last.get("max_gap_ms"),
        "record_gap_max_s": max(record_gaps) if record_gaps else None,
    }


# ---------------------------------------------------------------------------
# Combined report
# ---------------------------------------------------------------------------


def _fmt_stats(stats: dict[str, Any], unit: str = "s") -> str:
    if not stats or not stats.get("count"):
        return "n=0"
    return (
        f"n={int(stats['count'])} p50={stats['p50']:.2f}{unit} p90={stats['p90']:.2f}{unit}"
        f" p95={stats['p95']:.2f}{unit} max={stats['max']:.2f}{unit}"
    )


def _latest_sample(not_before_epoch: float | None) -> tuple[str | None, dict[str, Any] | None]:
    candidates = sorted(LOGS.glob("baseline-sample-*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    for path in candidates:
        if not_before_epoch is not None and path.stat().st_mtime < not_before_epoch:
            continue
        try:
            return str(path), json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
    return None, None


def build_report(args: argparse.Namespace) -> tuple[dict[str, Any], str]:
    since_override = _parse_since(args.since)
    startup = parse_startup(Path(args.gui_log), since_override)
    t0: datetime | None = None
    if startup.get("gui_start"):
        t0 = datetime.fromisoformat(str(startup["gui_start"]))
    filter_since = since_override or t0
    turns = parse_turns(Path(args.server_log), filter_since)
    metrics = parse_metrics(Path(args.metrics), filter_since)
    lag_path = Path(args.lag_file) if args.lag_file else LAG_DEFAULT
    lag = parse_lag(lag_path, _local_epoch(filter_since) if filter_since else None)
    sample_path: str | None = None
    sample: dict[str, Any] | None = None
    if args.sample:
        sample_path = args.sample
        try:
            sample = json.loads(Path(args.sample).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            sample = {"error": str(exc)}
    else:
        sample_path, sample = _latest_sample(_local_epoch(filter_since) if filter_since else None)

    report = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "window_since": _iso(filter_since),
        "startup": startup,
        "turns": turns,
        "metrics": metrics,
        "gui_lag": lag,
        "sample_file": sample_path,
        "sample": sample,
    }

    out: list[str] = []
    out.append("Hippo baseline report")
    out.append("=" * 64)
    out.append(f"window since: {_iso(filter_since) or 'all logs'}")
    out.append("")
    out.append("-- Startup phases (last GUI launch) " + "-" * 27)
    if startup.get("error"):
        out.append(f"  {startup['error']}")
    else:
        out.append(f"  GUI start: {startup['gui_start']}")
        phase_order = [
            ("first_mcp_ready", "first MCP server ready"),
            ("mcp_catalogue_last_ready", "GUI MCP catalogue ready"),
            ("engine_start", "engine thread start"),
            ("client_config_ready", "client config ready"),
            ("cue_warmup_done", "Cue warm-up done"),
            ("voice_server_start", "voice server spawn"),
            ("voice_server_ready", "voice server ready"),
            ("session_start", "voice session start"),
            ("session_cue_enabled", "Cue enabled in session"),
            ("session_last_mcp_ready", "session MCP tools ready"),
            ("listening", "listening"),
        ]
        for key, label in phase_order:
            item = (startup.get("phases") or {}).get(key)
            if item:
                out.append(f"  +{item['at_s']:7.2f}s  {label:<26} {item.get('time', '')}")
        durations = startup.get("durations") or {}
        out.append("  Durations:")
        for key in (
            "mcp_catalogue_s",
            "cue_warmup_reported_s",
            "gui_start_to_cue_warmup_done_s",
            "engine_start_to_client_config_s",
            "voice_server_start_s",
            "session_cue_load_s",
            "session_tools_s",
            "session_tools_after_cue_s",
            "session_start_to_listening_s",
            "startup_total_s",
        ):
            value = durations.get(key)
            if value is not None:
                out.append(f"    {key:<34} {value:7.2f} s")
        restarts = startup.get("session_restarts_after_listening") or []
        if restarts:
            out.append(f"  Later voice sessions in this run (new chat / switch): {len(restarts)}")
            for item in restarts[:10]:
                out.append(
                    f"    at +{item['at_s']:.1f}s  -> listening after "
                    f"{item['until_listening_s'] if item['until_listening_s'] is not None else 'n/a'} s"
                )
    out.append("")
    out.append("-- Per-turn latency (voice server 'Turn ... latency' lines) --")
    if turns.get("error"):
        out.append(f"  {turns['error']}")
    elif not turns.get("turns"):
        out.append("  No turn records in this window.")
    else:
        out.append(f"  turns={turns['turns']} first={turns.get('first_turn')} last={turns.get('last_turn')}")
        labels = [
            ("vad_decision", "VAD decision"),
            ("stt", "STT"),
            ("llm_first_tts", "LLM to first TTS"),
            ("llm", "LLM total"),
            ("tts_ttfa", "TTS first audio (in turn)"),
            ("e2e", "End-to-end"),
        ]
        for key, label in labels:
            stats = (turns.get("summary") or {}).get(key) or {}
            out.append(f"  {label:<26} {_fmt_stats(stats)}")
        out.append(f"  status: {turns.get('status')}  smart_turn: {turns.get('smart_turn_status')}")
        if (turns.get("input_tokens") or {}).get("count"):
            out.append(
                f"  prompt tokens: {_fmt_stats(turns['input_tokens'], '')}   "
                f"output tokens p50={turns['output_tokens']['p50']:.0f}"
            )
    out.append("")
    out.append("-- Server telemetry (logs/hippo_metrics.jsonl) " + "-" * 17)
    if metrics.get("error"):
        out.append(f"  {metrics['error']}")
    else:
        out.append(f"  rows={metrics['rows']}")
        labels = {"stt": "STT (server side)", "tts": "TTS (full request)", "turn": "Turn end-to-end"}
        for name, stats in (metrics.get("stages") or {}).items():
            out.append(f"  {labels.get(name, name):<20} {_fmt_stats(stats)}")
        out.append(f"  TTS first audio      {_fmt_stats(metrics.get('tts_first_audio_ms') or {}, 'ms')}")
        ratio = metrics.get("tts_realtime_ratio") or {}
        if ratio.get("count"):
            out.append(
                f"  TTS synth/audio time ratio: p50={ratio['p50']:.2f} p90={ratio['p90']:.2f} max={ratio['max']:.2f}"
                f"  (above 1.0 = slower than playback): share={metrics.get('tts_slower_than_realtime_share')}"
            )
        ratio = metrics.get("stt_realtime_ratio") or {}
        if ratio.get("count"):
            out.append(f"  STT time/audio ratio: p50={ratio['p50']:.3f} p90={ratio['p90']:.3f}")
    out.append("")
    out.append("-- GUI event-loop lag (opt-in probe) " + "-" * 26)
    if not lag.get("enabled"):
        out.append("  Not collected. Set HIPO_GUI_LAG_FILE=logs\\gui_lag.jsonl before starting the GUI.")
    elif lag.get("error"):
        out.append(f"  {lag['error']}")
    else:
        out.append(
            f"  samples={lag.get('samples')} interval={lag.get('interval_ms')}ms  "
            f"p50={lag.get('p50_ms')}ms p95={lag.get('p95_ms')}ms p99={lag.get('p99_ms')}ms max={lag.get('max_ms')}ms"
        )
        out.append(
            f"  stalls >50ms: {lag.get('gt_50')}  >100ms: {lag.get('gt_100')}  >250ms: {lag.get('gt_250')}  "
            f"worst timer gap={lag.get('probe_max_gap_ms')}ms"
        )
        out.append(f"  records={lag.get('records')} max record gap={lag.get('record_gap_max_s')}s")
    out.append("")
    out.append("-- Resource sample " + "-" * 45)
    if not sample:
        out.append("  No sample file. Run: python scripts/measure_baseline.py sample --duration 120")
    elif sample.get("error"):
        out.append(f"  Could not read sample: {sample['error']}")
    else:
        out.append(f"  file={sample_path} duration={sample.get('duration_s')}s samples={sample.get('samples')}")
        for name, data in (sample.get("process_groups") or {}).items():
            cpu = data.get("cpu_cores") or {}
            rss = data.get("rss_mb") or {}
            out.append(
                f"  {name:<13} count={data.get('count', {}).get('max', 0):>2.0f}"
                f"  cpu={cpu.get('p50', 0):.2f} cores (p95 {cpu.get('p95', 0):.2f})"
                f"  rss={rss.get('p50', 0):.0f} MB (p95 {rss.get('p95', 0):.0f})"
            )
        total = sample.get("hippo_total") or {}
        out.append(
            f"  Hippo total   cpu={total.get('cpu_cores', {}).get('p50', 0):.2f} cores"
            f"  rss={total.get('rss_mb', {}).get('p50', 0):.0f} MB"
            f"  processes={total.get('process_count', {}).get('max', 0):.0f}"
        )
        gpu = sample.get("gpu") or {}
        if gpu.get("available"):
            out.append(
                f"  GPU VRAM peak={gpu.get('vram_peak_mb')} MiB"
                f" (p50 {gpu.get('vram_used_mb', {}).get('p50', 0):.0f}),"
                f" util peak={gpu.get('util_peak_percent')}%"
            )
        else:
            out.append("  GPU: nvidia-smi not available")
    text = "\n".join(out)
    return report, text


def run_report(args: argparse.Namespace) -> int:
    report, text = build_report(args)
    print(text)
    out_path = Path(args.out) if args.out else LOGS / f"baseline-report-{_now_stamp()}.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    print(f"\nSaved: {out_path}")
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Hippo M0 baseline measurement harness (read-only)")
    sub = parser.add_subparsers(dest="command", required=True)

    sample = sub.add_parser("sample", help="Sample process CPU/RAM and GPU VRAM")
    sample.add_argument("--duration", type=float, default=120.0, help="Seconds to sample (0 = until Ctrl+C)")
    sample.add_argument("--interval", type=float, default=0.5, help="Sample interval in seconds")
    sample.add_argument("--out", default=None, help="Output JSON path")
    sample.add_argument("--print-every", type=float, default=5.0, help="Console progress interval in seconds (0 = off)")
    sample.set_defaults(func=run_sample)

    report = sub.add_parser("report", help="Summarise startup, turns, telemetry, lag and latest sample")
    report.add_argument("--since", default=None, help='Local time, for example "2026-12-19 10:51:00"')
    report.add_argument("--gui-log", default=str(GUI_LOG))
    report.add_argument("--server-log", default=str(SERVER_LOG))
    report.add_argument("--metrics", default=str(METRICS_PATH))
    report.add_argument("--lag-file", default=None, help=f"GUI lag probe JSONL (default {LAG_DEFAULT})")
    report.add_argument("--sample", default=None, help="Resource sample JSON from the sample command")
    report.add_argument("--out", default=None, help="Output JSON path")
    report.set_defaults(func=run_report)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
