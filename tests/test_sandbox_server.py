"""Checks for the code sandbox (PENDING 2.6).

Run with ``./.venv/Scripts/python.exe test_sandbox_server.py``.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ["HIPO_EXT_DB"] = str(
    Path(tempfile.mkdtemp(prefix="hippo-sandbox-")) / "hippo.db"
)

from mcp_servers import sandbox_server as server  # noqa: E402
from orchestrator import macros, tool_settings  # noqa: E402

CHECKS = 0


def ok(condition: bool, label: str) -> None:
    global CHECKS
    CHECKS += 1
    assert condition, f"FAILED: {label}"


def call(tool: str, **arguments: object) -> dict:
    return server.call_tool(tool, {**arguments})


def text(reply: dict) -> str:
    return str(reply.get("result") or reply.get("error") or "")


def test_basic_run() -> None:
    reply = call("sandbox_run", code="print(2+3)")
    ok(reply["ok"] and text(reply).strip() == "5", "print(2+3) gives 5")

    reply = call("sandbox_run", code="import math\nprint(math.sqrt(16))")
    ok(reply["ok"] and "4.0" in text(reply), "an allowed import works")

    reply = call("sandbox_run", code="import json\nprint(json.dumps({'a': 1}))")
    ok(reply["ok"] and '"a": 1' in text(reply), "json works")

    reply = call("sandbox_run", code="x = 1")
    ok(reply["ok"] and "without printing" in text(reply), "silence is reported")


def test_ast_refusals() -> None:
    started: list[object] = []
    original_popen = server.subprocess.Popen

    def spy_popen(*args: object, **kwargs: object):
        started.append(args)
        return original_popen(*args, **kwargs)

    server.subprocess.Popen = spy_popen
    try:
        for code, needle in (
            ("import os", "os"),
            ("from subprocess import run", "subprocess"),
            ("import socket", "socket"),
            ("from . import x", "Relative"),
            ("open('x')", "open"),
            ("eval('1+1')", "eval"),
            ("exec('x=1')", "exec"),
            ("__import__('os')", "__import__"),
            ("f = open", "open"),
            ("print(().__class__)", "underscore"),
            ("print((42).__class__.__bases__)", "underscore"),
            ("getattr(print, '__class__')", "getattr"),
            ("print(dir())", "dir"),
        ):
            started.clear()
            reply = call("sandbox_run", code=code)
            ok(not reply["ok"] and needle in text(reply), f"{code!r} is refused")
            ok(not started, f"{code!r} never reaches a process")
    finally:
        server.subprocess.Popen = original_popen


def test_syntax_and_caps() -> None:
    reply = call("sandbox_run", code="def broken(:")
    ok(not reply["ok"] and "not valid Python" in text(reply), "bad syntax refuses")

    reply = call("sandbox_run", code="")
    ok(not reply["ok"] and "Tell me" in text(reply), "empty code refuses")

    reply = call("sandbox_run", code="print('x' * 7000)")
    ok(reply["ok"], "output below the cap is returned")
    ok(len(text(reply)) <= 4200, "output stays near the cap")


def test_timeout() -> None:
    original = server._settings
    server._settings = lambda: {
        "timeout_seconds": 1.0,
        "max_code_chars": 6000,
        "max_output_chars": 4000,
        "memory_limit_mb": 256,
    }
    try:
        reply = call("sandbox_run", code="while True:\n    pass")
        ok(not reply["ok"] and "limit" in text(reply), "an infinite loop is stopped")
    finally:
        server._settings = original


def test_runtime_error() -> None:
    reply = call("sandbox_run", code="raise ValueError('boom')")
    ok(not reply["ok"] and "boom" in text(reply), "a runtime error is reported")


def test_approval_wiring() -> None:
    ok("sandbox_run" in tool_settings.MANDATORY_APPROVAL_TOOLS, "sandbox needs approval")
    ok("sandbox_run" in tool_settings.APPROVAL_PROMPTS, "approval prompt exists")
    ok("sandbox_run" in macros.BLOCKED_TOOLS, "macros cannot chain sandbox_run")


def test_server_protocol() -> None:
    listed = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    ok(
        [tool["name"] for tool in listed["result"]["tools"]] == ["sandbox_run"],
        "tools/list has sandbox_run",
    )
    init = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {}})
    ok(init["result"]["serverInfo"]["name"] == "hippo-sandbox", "server identity")
    ok(server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "ping"})["result"] == {},
       "ping works")


def main() -> None:
    try:
        test_basic_run()
        test_ast_refusals()
        test_syntax_and_caps()
        test_timeout()
        test_runtime_error()
        test_approval_wiring()
        test_server_protocol()
    finally:
        pass
    print(f"test_sandbox_server.py: {CHECKS} checks passed")


if __name__ == "__main__":
    main()
