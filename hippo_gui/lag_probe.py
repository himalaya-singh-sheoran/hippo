"""Opt-in GUI event-loop lag probe (measurement only).

The baseline harness needs to know when the Qt GUI thread stalls. A timer that
fires every 20 ms measures how late each tick arrives; the delay is the
event-loop lag. Qt timers run on the GUI thread, so a busy GUI thread or a
blocking call inside a slot shows up here.

The probe is enabled only when the environment variable ``HIPO_GUI_LAG_FILE``
holds a file path. When it is unset, nothing is installed and the GUI behaves
exactly as before. Records are cumulative snapshots written as JSONL every
second, so ``scripts/measure_baseline.py report`` can read the latest one.
"""

from __future__ import annotations

import json
import os
import statistics
import time
from pathlib import Path
from typing import Any

ENV_NAME = "HIPO_GUI_LAG_FILE"
INTERVAL_MS = 20
WRITE_EVERY_S = 1.0


class LagProbe:
    """Measure how late a 20 ms Qt timer fires and write cumulative stats."""

    def __init__(self, app: Any, path: str | Path) -> None:
        from PySide6.QtCore import Qt, QTimer

        self._app = app
        self._path = Path(path)
        if self._path.parent and str(self._path.parent) not in {"", "."}:
            self._path.parent.mkdir(parents=True, exist_ok=True)
        # Append so several GUI runs can share one file; reports filter by time.
        self._handle = self._path.open("a", encoding="utf-8")
        self._started = time.monotonic()
        self._last_tick = self._started
        self._last_write = self._started
        self._lags: list[float] = []
        self._max_gap_ms = 0.0
        self._gt_50 = 0
        self._gt_100 = 0
        self._gt_250 = 0
        self._timer = QTimer(app)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.setInterval(INTERVAL_MS)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    def _tick(self) -> None:
        now = time.monotonic()
        elapsed_ms = (now - self._last_tick) * 1000.0
        self._last_tick = now
        if elapsed_ms > self._max_gap_ms:
            self._max_gap_ms = elapsed_ms
        lag = max(0.0, elapsed_ms - INTERVAL_MS)
        self._lags.append(lag)
        if lag > 50.0:
            self._gt_50 += 1
        if lag > 100.0:
            self._gt_100 += 1
        if lag > 250.0:
            self._gt_250 += 1
        if now - self._last_write >= WRITE_EVERY_S:
            self._last_write = now
            self._write()

    def _stats(self) -> dict[str, Any]:
        if not self._lags:
            return {"samples": 0, "p50_ms": 0.0, "p95_ms": 0.0, "p99_ms": 0.0, "max_ms": 0.0}
        ordered = sorted(self._lags)
        count = len(ordered)

        def pct(value: float) -> float:
            index = min(count - 1, max(0, int(round((count - 1) * value))))
            return round(ordered[index], 2)

        return {
            "samples": count,
            "p50_ms": pct(0.50),
            "p95_ms": pct(0.95),
            "p99_ms": pct(0.99),
            "max_ms": round(ordered[-1], 2),
            "mean_ms": round(statistics.fmean(ordered), 2),
        }

    def _write(self) -> None:
        record = {
            "ts": time.time(),
            "elapsed_s": round(time.monotonic() - self._started, 2),
            "interval_ms": INTERVAL_MS,
            "gt_50": self._gt_50,
            "gt_100": self._gt_100,
            "gt_250": self._gt_250,
            "max_gap_ms": round(self._max_gap_ms, 2),
            **self._stats(),
        }
        try:
            self._handle.write(json.dumps(record, separators=(",", ":")) + "\n")
            self._handle.flush()
        except (OSError, ValueError):
            pass

    def close(self) -> None:
        try:
            self._timer.stop()
            self._write()
        finally:
            try:
                self._handle.close()
            except OSError:
                pass


def install_from_env(app: Any) -> LagProbe | None:
    """Install the probe only when HIPO_GUI_LAG_FILE is set."""
    target = os.environ.get(ENV_NAME, "").strip()
    if not target:
        return None
    probe = LagProbe(app, target)
    try:
        app.aboutToQuit.connect(probe.close)
    except Exception:
        pass
    return probe
