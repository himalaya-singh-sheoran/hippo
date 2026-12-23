#!/usr/bin/env python3
"""Code sandbox MCP server over stdio: one approval-gated tool, ``sandbox_run``.

**What this is:** restricted Python with a short timeout, run in a separate
interpreter inside a Windows Job Object. **What it is not:** a kernel-enforced
security boundary. The approval question, the AST check and the isolation are
guardrails that stop accidents and casual misuse; a determined attacker with
the user's rights should not use this tool at all. A stronger version would be
an AppContainer worker (or ``wincage``/``pysandbox`` once Python 3.11 wheels
exist); this is the pragmatic first version from docs/PENDING.md §2.6, and it
says so in the tool description too.

Defence layers, in order:

1. Mandatory spoken approval (``tool_settings.MANDATORY_APPROVAL_TOOLS``) and
   the macro block list (``macros.BLOCKED_TOOLS``).
2. An AST check before any process starts: imports limited to a small safe
   allowlist (relative imports refused), calls to ``open``, ``exec``,
   ``eval``, ``compile``, ``__import__``, ``input``, ``breakpoint``,
   ``globals``, ``locals``, ``vars``, ``getattr``, ``setattr``, ``delattr``,
   ``dir``, ``memoryview`` and ``object`` refused — including those names used
   as plain values (``f = open``), and any attribute starting with ``_``
   (blocks ``().__class__`` style escapes).
3. A separate interpreter: ``python -I -S -B -`` with a minimal environment
   (SystemRoot, TEMP/TMP pointing at one fresh temp directory, PYTHONIOENCODING),
   the code on stdin, captured stdout/stderr, a hard timeout.
4. A Windows Job Object (``ctypes``): kill-on-close, two active processes
   (the venv redirector plus the real interpreter), per-process and per-job
   memory limits. The job handle stays open until the child exits; assignment
   happens right after creation, so a few milliseconds of the child's life are
   unaccounted for — one more reason this is labelled restricted Python, not
   a cage.

Caps: code ≤ ``tools.sandbox.max_code_chars`` (6000), timeout
``tools.sandbox.timeout_seconds`` (5, clamped 1-10), output
``tools.sandbox.max_output_chars`` (4000), memory
``tools.sandbox.memory_limit_mb`` (256).

Only JSON-RPC replies go to stdout; stdout is the MCP channel.
"""

from __future__ import annotations

import ast
import ctypes
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
from ctypes import wintypes
from pathlib import Path
from typing import Any, Callable

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from orchestrator import ext_store  # noqa: E402

CONFIG_PATH = ext_store.config_path()
IS_WINDOWS = os.name == "nt"

ALLOWED_IMPORTS = frozenset(
    {
        "math", "statistics", "datetime", "json", "re", "random", "collections",
        "itertools", "functools", "decimal", "fractions", "string", "textwrap",
        "unicodedata", "heapq", "bisect", "array", "base64", "hashlib", "csv",
        "io", "operator", "typing", "dataclasses", "enum", "copy",
    }
)
BANNED_NAMES = frozenset(
    {
        "open", "exec", "eval", "compile", "__import__", "input", "breakpoint",
        "globals", "locals", "vars", "getattr", "setattr", "delattr", "dir",
        "memoryview", "object",
    }
)

logger = logging.getLogger("hippo.sandbox")


class SandboxError(Exception):
    """A refusal the user can hear as one short sentence."""


def _settings() -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "timeout_seconds": 5.0,
        "max_code_chars": 6000,
        "max_output_chars": 4000,
        "memory_limit_mb": 256,
    }
    try:
        config = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        config = {}
    section = ((config.get("tools") or {}).get("sandbox") or {}) if isinstance(config, dict) else {}
    if isinstance(section, dict):
        for key in defaults:
            if section.get(key) is not None:
                defaults[key] = section[key]
    try:
        defaults["timeout_seconds"] = max(1.0, min(10.0, float(defaults["timeout_seconds"])))
    except (TypeError, ValueError):
        defaults["timeout_seconds"] = 5.0
    try:
        defaults["max_code_chars"] = max(200, min(20000, int(defaults["max_code_chars"])))
    except (TypeError, ValueError):
        defaults["max_code_chars"] = 6000
    try:
        defaults["max_output_chars"] = max(200, min(20000, int(defaults["max_output_chars"])))
    except (TypeError, ValueError):
        defaults["max_output_chars"] = 4000
    try:
        defaults["memory_limit_mb"] = max(32, min(2048, int(defaults["memory_limit_mb"])))
    except (TypeError, ValueError):
        defaults["memory_limit_mb"] = 256
    return defaults


# ---------------------------------------------------------------------------
# AST check (runs before any process starts)
# ---------------------------------------------------------------------------

def _check_ast(code: str) -> None:
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        raise SandboxError(f"That code is not valid Python: {exc.msg}") from None
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root not in ALLOWED_IMPORTS:
                    raise SandboxError(
                        f"The import {alias.name!r} is not allowed in the sandbox. "
                        "Only a small set of safe standard modules can run."
                    )
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                raise SandboxError("Relative imports are not allowed in the sandbox.")
            root = str(node.module or "").split(".")[0]
            if root not in ALLOWED_IMPORTS:
                raise SandboxError(
                    f"The import {root!r} is not allowed in the sandbox."
                )
        elif isinstance(node, ast.Name):
            if node.id in BANNED_NAMES:
                raise SandboxError(
                    f"The name {node.id!r} cannot be used in the sandbox."
                )
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("_"):
                raise SandboxError(
                    "Hidden (underscore) attributes cannot be used in the sandbox."
                )


# ---------------------------------------------------------------------------
# Windows Job Object (best effort; the timeout and AST check carry the rest)
# ---------------------------------------------------------------------------

class _BasicLimitInformation(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _IoCounters(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _ExtendedLimitInformation(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimitInformation),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
_JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
_JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000


def _create_job(memory_limit_mb: int) -> int | None:
    """A Job Object with kill-on-close, two processes and memory caps, or None.

    The process limit is 2, not 1: inside a virtualenv ``sys.executable`` is
    a redirector that spawns the real interpreter, so the job holds both. A
    sandboxed snippet still cannot start a third process.
    """
    if not IS_WINDOWS:
        return None
    try:
        kernel32 = ctypes.windll.kernel32
    except (AttributeError, OSError):
        return None
    try:
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        limits = _ExtendedLimitInformation()
        limits.BasicLimitInformation.LimitFlags = (
            _JOB_OBJECT_LIMIT_ACTIVE_PROCESS
            | _JOB_OBJECT_LIMIT_PROCESS_MEMORY
            | _JOB_OBJECT_LIMIT_JOB_MEMORY
            | _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        )
        limits.BasicLimitInformation.ActiveProcessLimit = 2
        limit_bytes = int(memory_limit_mb) * 1024 * 1024
        limits.ProcessMemoryLimit = limit_bytes
        limits.JobMemoryLimit = limit_bytes
        if not kernel32.SetInformationJobObject(
            job,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(limits),
            ctypes.sizeof(limits),
        ):
            kernel32.CloseHandle(job)
            return None
        return int(job)
    except (AttributeError, OSError, ValueError):
        logger.debug("Job Object setup failed", exc_info=True)
        return None


def _assign_to_job(job: int, process_handle: int) -> bool:
    if not IS_WINDOWS or not job or not process_handle:
        return False
    try:
        kernel32 = ctypes.windll.kernel32
        return bool(
            kernel32.AssignProcessToJobObject(
                wintypes.HANDLE(job), wintypes.HANDLE(process_handle)
            )
        )
    except (AttributeError, OSError, ValueError):
        logger.debug("Job Object assignment failed", exc_info=True)
        return False


# ---------------------------------------------------------------------------
# The tool
# ---------------------------------------------------------------------------

def _child_env(temp_dir: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    for key in ("SystemRoot", "WINDIR", "PATH", "PATHEXT"):
        value = os.environ.get(key)
        if value:
            env[key] = value
    env["TEMP"] = str(temp_dir)
    env["TMP"] = str(temp_dir)
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _clip(text: str, limit: int) -> str:
    text = str(text or "")
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "… (cut off)"


def sandbox_run(args: dict[str, Any]) -> str:
    settings = _settings()
    code = str(args.get("code") or "")
    if not code.strip():
        raise SandboxError("Tell me the code to run.")
    if len(code) > int(settings["max_code_chars"]):
        raise SandboxError(
            f"The code is too long; the sandbox takes "
            f"{settings['max_code_chars']} characters at most."
        )
    _check_ast(code)
    temp_dir = Path(tempfile.mkdtemp(prefix="hippo-sandbox-"))
    command = [sys.executable, "-I", "-S", "-B", "-"]
    creationflags = 0
    if IS_WINDOWS:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    try:
        process = subprocess.Popen(
            command,
            cwd=str(temp_dir),
            env=_child_env(temp_dir),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=creationflags,
        )
    except OSError:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise SandboxError("I couldn't start the sandbox.") from None
    job = _create_job(int(settings["memory_limit_mb"]))
    if job:
        # The job handle must stay open until the child exits, otherwise
        # kill-on-close fires immediately. Popen keeps the process handle in
        # _handle on Windows; assignment happens right after creation, so a
        # few milliseconds of the child's life are unaccounted for.
        handle = getattr(process, "_handle", None)
        if handle:
            _assign_to_job(job, int(handle))
    timed_out = False
    try:
        stdout, stderr = process.communicate(
            input=code, timeout=float(settings["timeout_seconds"])
        )
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            process.kill()
        except OSError:
            pass
        try:
            stdout, stderr = process.communicate(timeout=2)
        except (subprocess.TimeoutExpired, ValueError, OSError):
            stdout, stderr = "", ""
    finally:
        if job:
            try:
                ctypes.windll.kernel32.CloseHandle(wintypes.HANDLE(job))
            except (AttributeError, OSError):
                pass
        shutil.rmtree(temp_dir, ignore_errors=True)
    if timed_out:
        raise SandboxError(
            f"The code ran past the {settings['timeout_seconds']:g} second limit and was stopped."
        )
    limit = int(settings["max_output_chars"])
    out = _clip(str(stdout or ""), limit)
    err = str(stderr or "").strip()
    if process.returncode == 0:
        if out.strip():
            return out
        return "The code ran without printing anything."
    tail = " ".join(err.splitlines()[-3:]) if err else f"exit code {process.returncode}"
    raise SandboxError(f"The code failed: {_clip(tail, 400)}")


HANDLERS: dict[str, Callable[[dict[str, Any]], str]] = {"sandbox_run": sandbox_run}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "sandbox_run",
        "description": (
            "Run a short Python snippet in a restricted local sandbox and return "
            "what it printed. The user confirms out loud first. Only safe standard "
            "modules can run, there are no files or network, and it stops after a "
            "few seconds. This is restricted Python, not a security cage: never "
            "run untrusted or hostile code with it."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": "A short Python snippet, up to 6000 characters",
                }
            },
            "required": ["code"],
            "additionalProperties": False,
        },
    },
]


def _ok(text: str) -> dict[str, Any]:
    return {
        "ok": True,
        "result": text,
        "error": None,
        "content": [{"type": "text", "text": text}],
        "isError": False,
    }


def _fail(text: str) -> dict[str, Any]:
    return {
        "ok": False,
        "result": None,
        "error": text,
        "content": [{"type": "text", "text": text}],
        "isError": True,
    }


def call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    handler = HANDLERS.get(name)
    if handler is None:
        return _fail(f"I don't have a tool called {name!r}.")
    try:
        return _ok(handler(arguments))
    except SandboxError as exc:
        return _fail(str(exc))
    except Exception:  # a tool must never kill the server
        logger.exception("Sandbox tool %s failed", name)
        return _fail("Something went wrong with the sandbox. Let me try again.")


def handle_message(message: dict[str, Any]) -> dict[str, Any] | None:
    method = message.get("method")
    request_id = message.get("id")
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": str(
                    message.get("params", {}).get("protocolVersion") or "2024-11-05"
                ),
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "hippo-sandbox", "version": "1.0"},
            },
        }
    if method in {"notifications/initialized", "notifications/cancelled"}:
        return None
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = message.get("params") or {}
        name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32602, "message": "arguments must be an object"},
            }
        return {"jsonrpc": "2.0", "id": request_id, "result": call_tool(name, arguments)}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if request_id is None:
        return None
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": -32601, "message": f"Unknown method {method}"},
    }


def main() -> None:
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(message, dict):
            continue
        response = handle_message(message)
        if response is not None:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
