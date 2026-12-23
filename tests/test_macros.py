"""Checks for voice macros: storage sandbox, MCP server, and the runner.

Run with ``./.venv/Scripts/python.exe test_macros.py``.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TEMP_DIR = Path(tempfile.mkdtemp(prefix="hippo-macros-"))

import os  # noqa: E402

os.environ["HIPO_MACROS_DIR"] = str(TEMP_DIR / "macros")

from mcp_servers import macros_server as server  # noqa: E402
from orchestrator import macros  # noqa: E402

CHECKS = 0


def ok(condition: bool, label: str) -> None:
    global CHECKS
    CHECKS += 1
    assert condition, f"FAILED: {label}"


def call(tool: str, **arguments: object) -> dict:
    return server.call_tool(tool, {**arguments})


def refused(fn, *args) -> bool:
    try:
        fn(*args)
        return False
    except macros.MacroError:
        return True


def test_storage_sandbox() -> None:
    record = macros.save(
        "morning routine",
        [
            {"tool": "app_launch", "args": {"name": "chrome"}},
            {"tool": "kb_search", "args": {"query": "todo"}},
        ],
        "Open Chrome and look at the notes",
    )
    ok(record["name"] == "morning-routine", "name becomes a slug")
    ok(len(record["steps"]) == 2, "steps kept")

    ok(refused(macros.save, "bad", [{"tool": "send_email", "args": {}}]),
       "approval-gated tool refused")

    ok(refused(macros.save, "bad2", [{"tool": "job_search_run", "args": {}}]),
       "internal helper refused")

    ok(refused(macros.save, "bad3", [{"tool": "macro_run", "args": {"name": "x"}}]),
       "macro_run refused inside a macro")

    ok(refused(macros.save, "bad4", []), "empty step list refused")

    ok(refused(macros.save, "BAD NAME!", [{"tool": "app_launch", "args": {}}]),
       "bad name refused")

    ok(refused(macros.save, "toomany", [{"tool": "app_launch", "args": {}}] * 13),
       "more than 12 steps refused")


def test_server_round_trip() -> None:
    reply = call(
        "macro_create",
        name="weekly review",
        description="Open the tracker and search notes",
        steps=[
            {"tool": "app_launch", "args": {"name": "notepad"}},
            {"tool": "kb_search", "args": {"query": "weekly"}},
        ],
    )
    ok(reply["ok"], reply["error"] or "macro_create")
    ok("weekly review" in str(reply["result"]), "create names the macro")
    ok("app_launch" in str(reply["result"]), "create lists steps")

    listing = call("macro_list")
    ok(listing["ok"] and "morning routine" in str(listing["result"]), "macro_list shows macros")

    got = call("macro_get", name="weekly review")
    ok(got["ok"] and "kb_search" in str(got["result"]), "macro_get shows steps")

    edited = call("macro_edit", name="weekly review", steps=[{"tool": "app_launch", "args": {}}])
    ok(edited["ok"] and "1 step(s)" in str(edited["result"]), "macro_edit replaces steps")

    exported = call("macro_export", name="weekly review")
    ok(exported["ok"] and '"steps"' in str(exported["result"]), "macro_export gives JSON")

    imported = call("macro_import", json_text=str(exported["result"]))
    ok(imported["ok"] and "weekly review" in str(imported["result"]), "macro_import saves it")

    broken = call("macro_import", json_text="{not json")
    ok(not broken["ok"], "macro_import refuses bad JSON")

    gone = call("macro_delete", name="weekly review")
    ok(gone["ok"], "macro_delete works")

    missing = call("macro_get", name="no such macro")
    ok(not missing["ok"] and "no macro" in str(missing["error"]), "missing macro is a refusal")

    ping = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "ping"})
    ok(ping is not None and ping.get("result") == {}, "ping answers")

    tools_msg = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    names = [t["name"] for t in tools_msg["result"]["tools"]]
    ok(set(names) == set(server.HANDLERS), "tools/list matches handlers")


def test_macro_runner() -> None:
    from orchestrator import voice_tools
    from orchestrator.mcp_client import McpClientManager
    from orchestrator.tool_registry import Tool, ToolFailure

    # A fake executor whose registry answers each step without MCP servers.
    class FakeRegistry:
        def __init__(self) -> None:
            self.tools: dict[str, Tool] = {}
            self.calls: list[tuple[str, dict]] = []

        def get(self, name: str):
            return self.tools.get(name)

        async def dispatch(self, name: str, args):
            self.calls.append((name, args))
            if name == "kb_search":
                return {"ok": False, "result": None, "error": "no notes found"}
            return {"ok": True, "result": f"{name} done", "error": None}

    class FakeExecutor:
        def __init__(self) -> None:
            self.registry = FakeRegistry()

    runner = voice_tools.MacroRunner()
    executor = FakeExecutor()
    runner.executor = executor
    executor.registry.tools["app_launch"] = Tool(
        name="app_launch", description="", parameters={"type": "object", "properties": {}},
        handler=lambda args: "ok", category="desktop",
    )
    executor.registry.tools["kb_search"] = Tool(
        name="kb_search", description="", parameters={"type": "object", "properties": {}},
        handler=lambda args: "ok", category="general",
    )

    macros.save(
        "runner test",
        [
            {"tool": "app_launch", "args": {"name": "chrome"}},
            {"tool": "app_launch", "args": {"name": "notepad"}},
        ],
    )
    result = asyncio.run(runner({"name": "runner test"}))
    ok("finished: all 2 step(s)" in str(result), f"runner reports success: {result}")
    ok(len(executor.registry.calls) == 2, "both steps dispatched in order")

    # A failing step stops the macro with the step number.
    macros.save(
        "runner fail",
        [
            {"tool": "app_launch", "args": {}},
            {"tool": "kb_search", "args": {"query": "x"}},
        ],
    )
    try:
        asyncio.run(runner({"name": "runner fail"}))
        ok(False, "failing step should raise")
    except ToolFailure as exc:
        ok("stopped at step 2 (kb_search)" in str(exc), f"failure names the step: {exc}")

    # A tool that has become approval-gated stops the macro before anything runs.
    executor.registry.calls.clear()
    executor.registry.tools["app_launch"].requires_approval = True
    try:
        asyncio.run(runner({"name": "runner test"}))
        ok(False, "approval-gated step should raise")
    except ToolFailure as exc:
        ok("needs your spoken approval" in str(exc), f"gated step refused: {exc}")
    ok(executor.registry.calls == [], "nothing ran when the gate check fired")

    # Unknown tool in a saved macro also refuses before running.
    executor.registry.tools["app_launch"].requires_approval = False
    del executor.registry.tools["app_launch"]
    try:
        asyncio.run(runner({"name": "runner test"}))
        ok(False, "unknown tool should raise")
    except ToolFailure as exc:
        ok("no longer have" in str(exc), f"unknown tool refused: {exc}")
    ok(executor.registry.calls == [], "nothing ran for an unknown tool")

    # A macro the storage does not have is a plain refusal.
    try:
        asyncio.run(runner({"name": "ghost"}))
        ok(False, "missing macro should raise")
    except ToolFailure as exc:
        ok("no macro called" in str(exc), f"missing macro refused: {exc}")

    # macro_run appears in the static catalogue with its own schema.
    names = [spec["name"] for spec in voice_tools.ALL_TOOLS]
    ok("macro_run" in names, "macro_run is in the catalogue")
    manager = McpClientManager()
    registry = voice_tools.build_tool_registry(manager)
    tool = registry.get("macro_run")
    ok(tool is not None and tool.category == "macros", "macro_run registered without approval")
    ok(tool is not None and not tool.requires_approval, "macro_run itself is not gated")


def main() -> None:
    try:
        test_storage_sandbox()
        test_server_round_trip()
        test_macro_runner()
    finally:
        shutil.rmtree(TEMP_DIR, ignore_errors=True)
    print(f"test_macros.py: {CHECKS} checks passed")


if __name__ == "__main__":
    main()
