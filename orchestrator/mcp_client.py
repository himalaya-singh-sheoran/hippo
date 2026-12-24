"""MCP stdio client manager.

Each MCP server is a child process that speaks JSON-RPC 2.0, one JSON object per
line, on stdin and stdout (see ``docs/specs/API_CONTRACTS.md``). This module
starts a server, does the ``initialize`` handshake, lists its tools and calls
them.

A call returns the same shape as the tool registry::

    {"ok": True, "result": "text for the model", "error": None}

A server tool that reports ``isError`` or an exception gives ``ok: False`` and a
short spoken error. A timeout cancels the request but leaves the server usable.

Run it inside the voice server's event loop; the reader task needs that loop.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
STREAM_LIMIT = 4 * 1024 * 1024
REQUEST_TIMEOUT_SECONDS = 15.0
STDERR_LINES = 20
MCP_CHECK_COMMAND = "scripts\\start-mcp-servers.ps1"

logger = logging.getLogger(__name__)


class McpError(RuntimeError):
    """A protocol or process error from one MCP server."""


@dataclass
class McpTool:
    server: str
    name: str
    description: str
    input_schema: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "server": self.server,
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
        }


def _one_line(value: Any, limit: int = 200) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def content_text(result: Any) -> str:
    """Pull the spoken text out of an MCP ``tools/call`` result."""
    if not isinstance(result, dict):
        return _one_line(result)
    content = result.get("content")
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
        if parts:
            return "\n".join(part for part in parts if part)
    if "ok" in result and "result" in result:
        return content_text({"content": [{"type": "text", "text": result["result"]}]})
    return json.dumps(result, ensure_ascii=False, default=str)


def _failure(message: str) -> dict[str, Any]:
    return {"ok": False, "result": None, "error": _one_line(message)}


class McpServer:
    """One MCP server child process."""

    def __init__(
        self,
        name: str,
        command: str,
        args: list[str] | tuple[str, ...] = (),
        *,
        env: dict[str, str] | None = None,
        cwd: Path | str | None = None,
        protocol_version: str = DEFAULT_PROTOCOL_VERSION,
        request_timeout: float = REQUEST_TIMEOUT_SECONDS,
        start_timeout: float = 20.0,
    ) -> None:
        self.name = name
        self.command = command
        self.args = list(args)
        self.env = dict(env or {})
        self.cwd = Path(cwd) if cwd else ROOT
        self.protocol_version = protocol_version
        self.request_timeout = max(0.1, float(request_timeout))
        self.start_timeout = max(0.1, float(start_timeout))
        self.server_info: dict[str, Any] = {}
        self._process: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._next_id = 1
        self._stderr: deque[str] = deque(maxlen=STDERR_LINES)
        self._start_error: str | None = None
        self._closed = False

    @property
    def running(self) -> bool:
        return self._process is not None and self._process.returncode is None

    def _last_error_line(self) -> str:
        if self._start_error:
            return _one_line(self._start_error, 200)
        lines = [line.strip() for line in self._stderr if line.strip()]
        return _one_line(lines[-1], 200) if lines else ""

    def _not_running_error(self) -> McpError:
        detail = self._last_error_line() or "no error detail"
        return McpError(
            f"MCP server {self.name} is not running: {detail}. "
            f"Run {MCP_CHECK_COMMAND} to check."
        )

    # -- process ----------------------------------------------------------
    async def start(self) -> None:
        if self.running:
            return
        self._closed = False
        self._start_error = None
        environment = os.environ.copy()
        environment.update({str(key): str(value) for key, value in self.env.items()})
        try:
            self._process = await asyncio.create_subprocess_exec(
                self.command,
                *self.args,
                cwd=str(self.cwd),
                env=environment,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=STREAM_LIMIT,
                # The GUI runs under pythonw (no console); without this flag
                # every server start flashes a console window on screen. The
                # servers start lazily on the first tool call, so the flash
                # lands right in the middle of a turn.
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, ValueError) as exc:
            self._start_error = str(exc)
            raise McpError(f"Could not start {self.name}: {exc}") from exc
        # The child process exists from here on. Every failure or cancellation
        # below must tear it down, or the process and its reader tasks are
        # orphaned — the "Task was destroyed but it is pending!" /
        # "coroutine ignored GeneratorExit" class of shutdown logs.
        if self._closed:
            # close() ran while the process was being created (shutdown during
            # start): the child would otherwise outlive the manager.
            await self.close()
            raise McpError(f"MCP server {self.name} was closed during start.")
        self._reader_task = asyncio.create_task(self._read_loop(), name=f"mcp:{self.name}:read")
        self._stderr_task = asyncio.create_task(self._read_stderr(), name=f"mcp:{self.name}:err")
        try:
            await self.initialize()
        except BaseException as exc:
            # The handshake failed or start() was cancelled mid-way: record the
            # error, then close the half-started server so the child and its
            # reader tasks do not leak.
            if isinstance(exc, McpError):
                self._start_error = self._start_error or str(exc)
            await self.close()
            raise

    async def initialize(self) -> None:
        result = await self._request(
            "initialize",
            {
                "protocolVersion": self.protocol_version,
                "capabilities": {},
                "clientInfo": {"name": "hippo", "version": "1.0"},
            },
            timeout=self.start_timeout,
        )
        self.server_info = result if isinstance(result, dict) else {}
        await self._notify("notifications/initialized")
        logger.info("MCP server %s ready: %s", self.name, self.server_info.get("serverInfo"))

    async def close(self) -> None:
        self._closed = True
        process = self._process
        if process is None:
            return
        self._fail_pending(McpError("The MCP server was closed."))
        if process.returncode is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(process.wait(), timeout=5)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()
        for task in (self._reader_task, self._stderr_task):
            if task is not None and not task.done():
                task.cancel()
        for task in (self._reader_task, self._stderr_task):
            if task is not None:
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        self._reader_task = None
        self._stderr_task = None
        self._process = None

    # -- protocol ---------------------------------------------------------
    async def _send(self, payload: dict[str, Any]) -> None:
        process = self._process
        if process is None or process.stdin is None or process.returncode is not None:
            raise self._not_running_error()
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        process.stdin.write(line.encode("utf-8"))
        try:
            await process.stdin.drain()
        except (ConnectionError, AttributeError) as exc:
            raise McpError(
                f"MCP server {self.name} closed its input: {exc}. "
                f"Run {MCP_CHECK_COMMAND} to check."
            ) from exc

    async def _notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        await self._send(payload)

    async def _request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        if not self.running:
            raise self._not_running_error()
        request_id = self._next_id
        self._next_id += 1
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            payload["params"] = params
        try:
            await self._send(payload)
            return await asyncio.wait_for(future, timeout=timeout or self.request_timeout)
        except asyncio.TimeoutError as exc:
            raise McpError(f"{self.name} did not answer {method} in time.") from exc
        finally:
            self._pending.pop(request_id, None)

    async def _read_loop(self) -> None:
        process = self._process
        if process is None or process.stdout is None:
            return
        while True:
            try:
                raw = await process.stdout.readline()
            except (ValueError, asyncio.LimitOverrunError) as exc:
                logger.warning("MCP %s sent a line that is too long: %s", self.name, exc)
                continue
            except asyncio.CancelledError:
                raise
            if not raw:
                break
            text = raw.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                message = json.loads(text)
            except json.JSONDecodeError:
                logger.warning("MCP %s sent non-JSON output: %s", self.name, _one_line(text))
                continue
            if not isinstance(message, dict):
                continue
            request_id = message.get("id")
            if request_id is not None and request_id in self._pending:
                future = self._pending[request_id]
                if future.done():
                    continue
                error = message.get("error")
                if error:
                    future.set_exception(
                        McpError(str(error.get("message", error)) if isinstance(error, dict) else str(error))
                    )
                else:
                    future.set_result(message.get("result"))
                continue
            if "method" in message:
                logger.debug("MCP %s request/notification: %s", self.name, message.get("method"))
        self._fail_pending(
            McpError(
                f"MCP server {self.name} exited before it answered: "
                f"{self._last_error_line() or 'no error detail'}. "
                f"Run {MCP_CHECK_COMMAND} to check."
            )
        )

    async def _read_stderr(self) -> None:
        process = self._process
        if process is None or process.stderr is None:
            return
        while True:
            try:
                raw = await process.stderr.readline()
            except asyncio.CancelledError:
                raise
            if not raw:
                return
            line = raw.decode("utf-8", errors="replace").rstrip()
            self._stderr.append(line)
            # Servers log diagnostics (for example an SMTP failure) on stderr;
            # surface them at INFO so a live session shows the reason.
            logger.info("MCP %s stderr: %s", self.name, line)

    def _fail_pending(self, error: Exception) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(error)
        self._pending.clear()

    def stderr_tail(self) -> str:
        return "\n".join(self._stderr)

    # -- tools ------------------------------------------------------------
    async def list_tools(self) -> list[McpTool]:
        result = await self._request("tools/list", {}, timeout=self.start_timeout)
        tools = result.get("tools", []) if isinstance(result, dict) else []
        collected: list[McpTool] = []
        for item in tools:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            collected.append(
                McpTool(
                    server=self.name,
                    name=str(item["name"]),
                    description=str(item.get("description", "")),
                    input_schema=dict(item.get("inputSchema") or {"type": "object", "properties": {}}),
                )
            )
        return collected

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        try:
            result = await self._request(
                "tools/call",
                {"name": name, "arguments": dict(arguments or {})},
                timeout=timeout,
            )
        except McpError as exc:
            logger.warning("MCP %s tool %s failed: %s", self.name, name, exc)
            return _failure(str(exc))
        if isinstance(result, dict) and result.get("isError"):
            return _failure(content_text(result) or "The tool reported an error.")
        return {"ok": True, "result": content_text(result), "error": None}


class McpClientManager:
    """Start several MCP servers, list their tools and route calls by name."""

    def __init__(self) -> None:
        self._servers: dict[str, McpServer] = {}
        self._tool_map: dict[str, McpServer] = {}
        # Last start error per server, and the last known server of each tool,
        # so a failed server can be named in the spoken error.
        self._server_errors: dict[str, str] = {}
        self._tool_servers: dict[str, str] = {}

    def add(self, server: McpServer) -> None:
        if server.name in self._servers:
            raise ValueError(f"MCP server already added: {server.name!r}")
        self._servers[server.name] = server

    def add_server(
        self,
        name: str,
        command: str,
        args: list[str] | tuple[str, ...] = (),
        **kwargs: Any,
    ) -> McpServer:
        server = McpServer(name, command, args, **kwargs)
        self.add(server)
        return server

    def servers(self) -> list[McpServer]:
        return list(self._servers.values())

    async def start(self) -> dict[str, str]:
        """Start every server concurrently (bounded) and return one status per server."""
        status: dict[str, str] = {}
        sem = asyncio.Semaphore(6)

        async def _boot(server: McpServer) -> None:
            async with sem:
                try:
                    await server.start()
                    status[server.name] = "ok"
                    self._server_errors.pop(server.name, None)
                except (McpError, OSError) as exc:
                    logger.warning("Could not start MCP server %s: %s", server.name, exc)
                    status[server.name] = _one_line(exc)
                    detail = getattr(server, "_last_error_line", lambda: "")()
                    self._server_errors[server.name] = detail or _one_line(exc)

        await asyncio.gather(*(_boot(server) for server in self._servers.values()))
        await self.refresh_tools()
        return status

    async def refresh_tools(self) -> list[McpTool]:
        tools: list[McpTool] = []
        self._tool_map.clear()
        for server in self._servers.values():
            if not server.running:
                continue
            try:
                server_tools = await server.list_tools()
            except McpError as exc:
                logger.warning("Could not list tools from %s: %s", server.name, exc)
                continue
            for tool in server_tools:
                if tool.name in self._tool_map:
                    logger.warning("Two MCP servers offer %s; %s wins", tool.name, server.name)
                self._tool_map[tool.name] = server
                self._tool_servers[tool.name] = server.name
            tools.extend(server_tools)
        return tools

    async def list_tools(self) -> list[McpTool]:
        tools: list[McpTool] = []
        for server in self._servers.values():
            if not server.running:
                continue
            try:
                tools.extend(await server.list_tools())
            except McpError as exc:
                logger.warning("Could not list tools from %s: %s", server.name, exc)
        return tools

    async def call(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        server = self._tool_map.get(tool_name)
        if server is None:
            await self.refresh_tools()
            server = self._tool_map.get(tool_name)
        if server is None:
            owner = self._tool_servers.get(tool_name)
            server_obj = self._servers.get(owner) if owner else None
            if server_obj is not None and not server_obj.running:
                detail = self._server_errors.get(owner or "") or server_obj._last_error_line()
                return _failure(
                    f"MCP server {owner} is not running: {detail or 'no error detail'}. "
                    f"Run {MCP_CHECK_COMMAND} to check."
                )
            if self._server_errors:
                name, detail = next(iter(self._server_errors.items()))
                return _failure(
                    f"I don't have a tool called {tool_name!r}. "
                    f"MCP server {name} did not start: {detail}. "
                    f"Run {MCP_CHECK_COMMAND} to check."
                )
            return _failure(f"I don't have a tool called {tool_name!r}.")
        return await server.call_tool(tool_name, arguments, timeout=timeout)

    async def close(self) -> None:
        for server in self._servers.values():
            try:
                await server.close()
            except Exception:
                logger.exception("Could not close MCP server %s", server.name)
        self._tool_map.clear()
