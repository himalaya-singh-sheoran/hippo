"""Read the OS power state: AC/battery source and active power plan.

Latency numbers are only comparable when the power state they were taken under is
recorded. Used by ``scripts/benchmark.py``, ``scripts/hippo_telemetry.py`` and the
desktop voice engine. Fail-open: any OS error becomes ``unknown``.
"""

from __future__ import annotations

import ctypes
import os
import re
import subprocess
import threading
import time
from typing import Any

_CACHE_SECONDS = 60.0
_cache_lock = threading.Lock()
_cache: "tuple[float, dict[str, Any]] | None" = None
_PLAN_NAME = re.compile(r"\(([^()]*)\)\s*$")


class _SystemPowerStatus(ctypes.Structure):
    _fields_ = [
        ("ACLineStatus", ctypes.c_ubyte),
        ("BatteryFlag", ctypes.c_ubyte),
        ("BatteryLifePercent", ctypes.c_ubyte),
        ("SystemStatusFlag", ctypes.c_ubyte),
        ("BatteryLifeTime", ctypes.c_ulong),
        ("BatteryFullLifeTime", ctypes.c_ulong),
    ]


def _ac_source() -> str:
    if os.name != "nt":
        return "unknown"
    try:
        status = _SystemPowerStatus()
        if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status)):
            return "unknown"
    except Exception:  # noqa: BLE001 - a query failure must never break a caller
        return "unknown"
    if status.ACLineStatus == 1:
        return "ac"
    if status.ACLineStatus == 0:
        return "battery"
    return "unknown"


def _active_plan() -> str | None:
    if os.name != "nt":
        return None
    kwargs: dict[str, Any] = {}
    if hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        result = subprocess.run(
            ["powercfg", "/getactivescheme"],
            capture_output=True,
            text=True,
            timeout=5,
            **kwargs,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    for line in reversed(result.stdout.splitlines()):
        line = line.strip()
        if not line:
            continue
        match = _PLAN_NAME.search(line)
        return match.group(1).strip() if match else None
    return None


def power_state() -> dict[str, Any]:
    """Return ``{"source": "ac"|"battery"|"unknown", "plan": str|None}``."""
    return {"source": _ac_source(), "plan": _active_plan()}


def power_label(state: dict[str, Any] | None = None) -> str:
    """Short label for reports and metrics, for example ``AC (Balanced)``."""
    state = state if state is not None else power_state()
    source = {"ac": "AC", "battery": "Battery"}.get(str(state.get("source")), "Unknown")
    plan = state.get("plan")
    return f"{source} ({plan})" if plan else source


def format_power(value: Any) -> str:
    """Turn a stored power-state value (dict or string) into a label."""
    if isinstance(value, dict):
        return power_label(value)
    text = str(value or "").strip()
    return text or "Unknown"


def cached_power_state(ttl: float = _CACHE_SECONDS) -> dict[str, Any]:
    """Power state cached for *ttl* seconds, so per-request logging stays cheap."""
    global _cache
    now = time.monotonic()
    with _cache_lock:
        if _cache is not None and now - _cache[0] < ttl:
            return dict(_cache[1])
    state = power_state()
    with _cache_lock:
        _cache = (time.monotonic(), state)
    return dict(state)
