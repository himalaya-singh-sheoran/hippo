#!/usr/bin/env python3
"""Start each enabled MCP server from the config, list its tools, then stop it.

MCP servers speak JSON-RPC over stdio, so the voice server owns their input and
output. There is no separate server to keep open: this script is the startup
check that each configured server answers the handshake and offers its tools.

Exit code 0 means every enabled server answered. Exit code 1 means at least one
server did not start or did not list its tools.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from orchestrator.mcp_client import McpClientManager, McpError  # noqa: E402

CONFIG_PATH = ROOT / "configs" / "hippo.yaml"


def load_servers() -> list[tuple[str, str, list[str]]]:
    try:
        config = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise SystemExit(f"Could not read {CONFIG_PATH}: {exc}") from exc
    entries = config.get("mcp_servers") or {}
    servers: list[tuple[str, str, list[str]]] = []
    for name, settings in entries.items():
        if not isinstance(settings, dict) or not settings.get("enabled", True):
            continue
        command = str(settings.get("command") or "python")
        if command in {"python", "python3"}:
            # Use this interpreter, so the server sees the same installed packages.
            command = sys.executable
        args = [str(item) for item in settings.get("args") or []]
        servers.append((str(name), command, args))
    return servers


async def check_servers(timeout: float, as_json: bool) -> int:
    configured = load_servers()
    if not configured:
        print("No enabled MCP servers in configs/hippo.yaml.")
        return 0
    manager = McpClientManager()
    for name, command, args in configured:
        manager.add_server(name, command, args, request_timeout=timeout)
    status = await manager.start()
    rows: list[dict[str, Any]] = []
    failures = 0
    for server in manager.servers():
        state = status.get(server.name, "unknown")
        tools: list[str] = []
        detail = ""
        if state == "ok":
            try:
                tools = [tool.name for tool in await server.list_tools()]
            except McpError as exc:
                state = "list failed"
                detail = str(exc)
        if state != "ok":
            failures += 1
            detail = detail or state
            tail = server.stderr_tail().strip().splitlines()
            if tail:
                detail = f"{detail} ({tail[-1]})"
        rows.append({"name": server.name, "status": state, "tools": tools, "detail": detail})
    await manager.close()
    if as_json:
        import json

        print(json.dumps({"servers": rows, "failures": failures}, indent=2))
    else:
        for row in rows:
            if row["status"] == "ok":
                print(f"[ok]   {row['name']}: {len(row['tools'])} tools — {', '.join(row['tools'])}")
            else:
                print(f"[fail] {row['name']}: {row['detail']}")
        print(f"\n{len(rows) - failures} of {len(rows)} enabled servers ready.")
    return 1 if failures else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Check the configured MCP servers.")
    parser.add_argument("--timeout", type=float, default=20.0, help="Seconds per server start.")
    parser.add_argument("--json", action="store_true", help="Print machine-readable output.")
    args = parser.parse_args()
    return asyncio.run(check_servers(max(1.0, args.timeout), args.json))


if __name__ == "__main__":
    raise SystemExit(main())
