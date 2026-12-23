#!/usr/bin/env python3
"""Checks for Phase 8.5 model routing (orchestrator/model_manager.py).

Run: ./.venv/Scripts/python.exe test_model_manager.py
Uses no network and starts no process.
"""

from __future__ import annotations

import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp_servers"))

import job_hunt_server  # noqa: E402
from orchestrator import model_manager as mm  # noqa: E402

FAILURES: list[str] = []


def check(name: str, got: object, want: object) -> None:
    if got != want:
        FAILURES.append(f"{name}: got {got!r}, want {want!r}")
        print(f"[FAIL] {name}: got {got!r}, want {want!r}")
    else:
        print(f"[OK]   {name}")


TIER2_BASE = "http://127.0.0.1:8081/v1"


def config(
    *, enabled: bool = True, auto_start: bool = False, routing: dict | None = None
) -> dict:
    return {
        "tier2_cpu": {
            "enabled": enabled,
            "base_url": TIER2_BASE,
            "alias": "local-tier2",
            "auto_start": auto_start,
        },
        "routing": routing
        or {"job_scoring": "tier2", "job_draft": "tier2", "default": "tier1"},
    }


def test_route_map() -> None:
    manager = mm.ModelManager(config())
    check("known task routes to tier2", manager.route("job_scoring"), "tier2")
    check("unknown task uses default", manager.route("anything"), "tier1")
    check(
        "missing routing map falls back to tier1",
        mm.ModelManager({}).route("job_scoring"),
        "tier1",
    )


def test_disabled_tier2_falls_back() -> None:
    manager = mm.ModelManager(config(enabled=False))
    check("disabled tier2 resolves empty", manager.resolve("job_scoring"), {})


def test_healthy_tier2_used() -> None:
    manager = mm.ModelManager(config())
    manager.is_healthy = lambda force=False: True  # type: ignore[method-assign]
    resolved = manager.resolve("job_scoring")
    check(
        "healthy tier2 gives base and alias",
        resolved,
        {"base_url": TIER2_BASE, "model": "local-tier2"},
    )


def test_unhealthy_tier2_falls_back() -> None:
    manager = mm.ModelManager(config())
    manager.is_healthy = lambda force=False: False  # type: ignore[method-assign]
    check("unhealthy tier2 resolves empty", manager.resolve("job_scoring"), {})


def test_auto_start_unavailable_falls_back() -> None:
    manager = mm.ModelManager(config(auto_start=True))
    manager.is_healthy = lambda force=False: False  # type: ignore[method-assign]
    manager.ensure_started = lambda: False  # type: ignore[method-assign]
    check("auto start that fails resolves empty", manager.resolve("job_scoring"), {})


def test_llm_chat_uses_tier2_when_routed() -> None:
    captured: dict[str, object] = {}

    class FakeResponse:
        def __enter__(self) -> "FakeResponse":
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self, size: int) -> bytes:
            return (
                b'{"choices":[{"message":{"content":"{\\"score\\": 80, '
                b'\\"why\\": \\"fits\\"}"}}]}'
            )

        @property
        def status(self) -> int:
            return 200

    def fake_urlopen(request: urllib.request.Request, timeout: float):
        captured["url"] = request.full_url
        captured["body"] = json_body(request)
        return FakeResponse()

    def json_body(request: urllib.request.Request) -> dict:
        return __import__("json").loads(request.data.decode("utf-8"))

    settings = {"llm_base_url": "http://127.0.0.1:8080/v1", "llm_model": "local-qwen35-4b"}
    messages = [{"role": "user", "content": "score this"}]

    # Tier 1 fallback: routing map empty.
    job_hunt_server.model_manager.MANAGER = mm.ModelManager({})
    original_urlopen = urllib.request.urlopen
    urllib.request.urlopen = fake_urlopen  # type: ignore[assignment]
    try:
        job_hunt_server._llm_chat(messages, settings, task="job_scoring")
        check("fallback call hits tier1 base", captured["url"], "http://127.0.0.1:8080/v1/chat/completions")
        check("fallback keeps tier1 model", captured["body"]["model"], "local-qwen35-4b")

        # Tier 2: routing picks it and it is healthy.
        manager = mm.ModelManager(config())
        manager.is_healthy = lambda force=False: True  # type: ignore[method-assign]
        job_hunt_server.model_manager.MANAGER = manager
        job_hunt_server._llm_chat(messages, settings, task="job_scoring")
        check("routed call hits tier2 base", captured["url"], f"{TIER2_BASE}/chat/completions")
        check("routed call uses tier2 alias", captured["body"]["model"], "local-tier2")

        # Tier 1 task stays on tier1 even when tier2 is healthy.
        job_hunt_server._llm_chat(messages, settings, task="voice_chat")
        check("tier1 task stays on tier1", captured["url"], "http://127.0.0.1:8080/v1/chat/completions")
    finally:
        urllib.request.urlopen = original_urlopen  # type: ignore[assignment]
        job_hunt_server.model_manager.MANAGER = mm.ModelManager()


def test_config_present_and_off() -> None:
    # The shipped config must keep Tier 2 off until a model is downloaded.
    loaded = mm._load_models_config()
    tier2 = loaded.get("tier2_cpu")
    check("config has tier2_cpu section", isinstance(tier2, dict), True)
    check("tier2 ships disabled", mm.ModelManager(loaded).tier2_enabled(), False)
    check(
        "routing map shipped with job tasks",
        mm.ModelManager(loaded).route("job_scoring"),
        "tier2",
    )


def main() -> int:
    test_route_map()
    test_disabled_tier2_falls_back()
    test_healthy_tier2_used()
    test_unhealthy_tier2_falls_back()
    test_auto_start_unavailable_falls_back()
    test_llm_chat_uses_tier2_when_routed()
    test_config_present_and_off()
    if FAILURES:
        print(f"\nmodel manager checks FAILED: {len(FAILURES)}")
        return 1
    print("\nmodel manager checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
