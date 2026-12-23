#!/usr/bin/env python3
"""Model routing (Phase 8.5): send heavy tasks to a Tier 2 CPU llama.cpp server.

The GPU model (Qwen3.5-4B) always runs on :8080 and answers every voice turn.
A larger CPU model on :8081 is better for slow, batch-style work such as job
scoring and application drafts, but only when it is installed and healthy.

Rules:

- the routing map in ``configs/hippo.yaml`` under ``models.routing`` picks the
  tier for a task name; unknown tasks go to the ``default`` tier;
- Tier 2 is used only when it is enabled and its /health replies OK;
- when Tier 2 is off, unhealthy or not installed, every call falls back to
  Tier 1, so nothing breaks when the extra model is absent;
- ``auto_start`` lets this module spawn llama-server.exe for Tier 2 on demand
  and stop it again after an idle timeout. It is off by default.

This module never raises: a routing problem must degrade to Tier 1, not fail
the caller. Only the standard library is used.
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CONFIG_PATH = ROOT / "configs" / "hippo.yaml"
TIER1 = "tier1"
TIER2 = "tier2"
DEFAULT_TIER1_BASE = "http://127.0.0.1:8080/v1"
DEFAULT_TIER2_BASE = "http://127.0.0.1:8081/v1"
DEFAULT_SERVER_PATH = ROOT / "data" / "llama-cuda-12.4" / "bin" / "llama-server.exe"
# A positive health check is trusted for this long, so the scoring loop does
# not pay one HTTP round trip per posting.
HEALTH_CACHE_S = 30.0
# A failed health check is retried sooner, so a model that starts mid-run is
# picked up quickly.
HEALTH_FAIL_CACHE_S = 5.0
WATCHDOG_POLL_S = 15.0

logger = logging.getLogger(__name__)


def _load_models_config() -> dict[str, Any]:
    try:
        import yaml

        with CONFIG_PATH.open("r", encoding="utf-8") as handle:
            config = yaml.safe_load(handle) or {}
        models = config.get("models")
        return models if isinstance(models, dict) else {}
    except Exception as exc:  # noqa: BLE001 - config problems degrade to Tier 1
        logger.info("model routing config not readable, using Tier 1: %s", exc)
        return {}


def _find_server(server_path: str) -> str | None:
    """Locate llama-server.exe: config path, CUDA folder, then PATH."""
    raw = str(server_path or "").strip()
    candidates: list[Path] = []
    if raw:
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = ROOT / candidate
        candidates.append(candidate)
    candidates.append(DEFAULT_SERVER_PATH)
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


class ModelManager:
    """Picks the model tier for a task and keeps Tier 2 alive when asked."""

    def __init__(self, models_config: dict[str, Any] | None = None) -> None:
        self.config = (
            models_config if models_config is not None else _load_models_config()
        )
        tier2 = self.config.get("tier2_cpu")
        self.tier2 = tier2 if isinstance(tier2, dict) else {}
        routing = self.config.get("routing")
        self.routing = routing if isinstance(routing, dict) else {}
        self._health_ok: bool | None = None
        self._health_at = 0.0
        self._proc: subprocess.Popen[Any] | None = None
        self._last_use = 0.0
        self._watchdog_started = False
        self._lock = threading.Lock()

    # -- routing -----------------------------------------------------------

    def route(self, task_type: str) -> str:
        """Return the tier name for a task: always TIER1 or TIER2."""
        tier = str(self.routing.get(str(task_type)) or "")
        if tier not in (TIER1, TIER2):
            tier = str(self.routing.get("default") or "")
        return tier if tier in (TIER1, TIER2) else TIER1

    def resolve(self, task_type: str) -> dict[str, str]:
        """Return {"base_url", "model"} for the task, or {} to use Tier 1.

        An empty result means the caller should use its own Tier 1 settings,
        which keeps the fallback in one place: here.
        """
        if self.route(task_type) != TIER2:
            return {}
        if not self.tier2_enabled():
            return {}
        if not self.is_healthy():
            if not self.auto_start() or not self.ensure_started() or not self.is_healthy(force=True):
                return {}
        self._touch()
        return {
            "base_url": str(self.tier2.get("base_url") or DEFAULT_TIER2_BASE),
            "model": str(self.tier2.get("alias") or "local-tier2"),
        }

    def tier2_enabled(self) -> bool:
        return bool(self.tier2.get("enabled"))

    def auto_start(self) -> bool:
        return bool(self.tier2.get("auto_start"))

    # -- health --------------------------------------------------------------

    def is_healthy(self, force: bool = False) -> bool:
        """True when the Tier 2 server answers /health. Result is cached."""
        now = time.monotonic()
        if not force:
            cache_s = HEALTH_CACHE_S if self._health_ok else HEALTH_FAIL_CACHE_S
            if self._health_ok is not None and now - self._health_at < cache_s:
                return self._health_ok
        base = str(self.tier2.get("base_url") or DEFAULT_TIER2_BASE)
        health_url = base.rstrip("/").removesuffix("/v1") + "/health"
        try:
            with urllib.request.urlopen(health_url, timeout=2.0) as response:
                ok = response.status == 200
        except Exception:  # noqa: BLE001 - any network problem means "no"
            ok = False
        self._health_ok = ok
        self._health_at = now
        return ok

    # -- process control -----------------------------------------------------

    def ensure_started(self) -> bool:
        """Start the Tier 2 CPU server when configured to. Never raises."""
        if self._proc is not None and self._proc.poll() is None:
            return True
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return True
            model_path = str(self.tier2.get("model_path") or "").strip()
            if not model_path:
                logger.info("Tier 2 auto start skipped: no models.tier2_cpu.model_path")
                return False
            model_file = Path(model_path)
            if not model_file.is_absolute():
                model_file = ROOT / model_file
            if not model_file.is_file():
                logger.info("Tier 2 auto start skipped: model file %s is missing", model_file)
                return False
            server = _find_server(str(self.tier2.get("server_path") or ""))
            if not server:
                logger.info("Tier 2 auto start skipped: llama-server.exe not found")
                return False
            try:
                port = int(self.tier2.get("port") or 8081)
                threads = int(self.tier2.get("threads") or 8)
                ctx = int(self.tier2.get("ctx_size") or 8192)
            except (TypeError, ValueError):
                port, threads, ctx = 8081, 8, 8192
            cmd = [
                server,
                "--model", str(model_file),
                "--ctx-size", str(ctx),
                "--n-predict", "512",
                "--no-mmproj",
                "--n-gpu-layers", "0",
                "--threads", str(threads),
                "--alias", str(self.tier2.get("alias") or "local-tier2"),
                "--host", "127.0.0.1",
                "--port", str(port),
                "--parallel", "1",
                "--reasoning", "off",
            ]
            try:
                self._proc = subprocess.Popen(  # noqa: S603 - fixed local server
                    cmd,
                    cwd=str(ROOT),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except OSError as exc:
                logger.info("Tier 2 auto start failed: %s", exc)
                self._proc = None
                return False
            self._last_use = time.monotonic()
            self._start_watchdog()
        # Wait until the health endpoint answers or a short start window ends.
        deadline = time.monotonic() + 90.0
        while time.monotonic() < deadline:
            if self._proc is not None and self._proc.poll() is not None:
                logger.info("Tier 2 server exited during startup")
                return False
            if self.is_healthy(force=True):
                logger.info("Tier 2 server is healthy on :%s", port)
                return True
            time.sleep(1.0)
        logger.info("Tier 2 server did not become healthy in 90 s")
        return False

    def stop(self) -> None:
        """Stop a Tier 2 server that this module started. External ones stay."""
        proc = self._proc
        if proc is None:
            return
        self._proc = None
        if proc.poll() is None:
            proc.terminate()

    def _touch(self) -> None:
        self._last_use = time.monotonic()

    def _start_watchdog(self) -> None:
        if self._watchdog_started:
            return
        self._watchdog_started = True
        thread = threading.Thread(target=self._watchdog_loop, daemon=True)
        thread.start()

    def _watchdog_loop(self) -> None:
        """Stop the spawned Tier 2 server after the idle timeout."""
        try:
            idle_timeout = max(30.0, float(self.tier2.get("idle_timeout_s") or 300))
        except (TypeError, ValueError):
            idle_timeout = 300.0
        while True:
            time.sleep(WATCHDOG_POLL_S)
            proc = self._proc
            if proc is None or proc.poll() is not None:
                return
            if time.monotonic() - self._last_use >= idle_timeout:
                logger.info("Tier 2 server idle for %.0f s, stopping it", idle_timeout)
                self.stop()
                return


MANAGER = ModelManager()
