#!/usr/bin/env python3
"""Voice-friendly git MCP server over stdio.

Answers questions about local repositories and makes small, approved changes:

Read-only (no approval):
    ``git_status(path?)``      ``git_log(path?, limit?)``
    ``git_diff(path?, staged?)``  ``git_branch_list(path?)``
Approval gated:
    ``git_stage(path, files)``  ``git_commit(path, message)``
    ``git_branch_create(path, name)``

**Never registered:** push, pull, reset, clean, rebase, checkout and any
generic ``run_git(command)``. Network and history-rewriting commands stay out
of the voice surface on purpose.

Implementation (docs/PENDING.md §2.7): the installed ``git`` CLI with a fixed
argv — ``subprocess.run(["git", ...], shell=False)``, ``GIT_TERMINAL_PROMPT=0``
and ``GIT_PAGER=cat`` so nothing prompts or pages. Repository paths must
resolve inside ``tools.git.roots`` (default ``~/Projects``) and the real
top level (``git rev-parse --show-toplevel``) must be inside the roots too,
so a subfolder of a repository outside the roots is refused. File paths for
staging must be repo-relative, without ``..``, leading ``-`` or absolute
forms; branch names match ``[A-Za-z0-9][A-Za-z0-9._/-]{0,60}`` without ``..``
or a leading ``-``; commit messages are 1-200 characters.

**Trust boundary:** git treats repository configuration and hooks as trusted
code. Only point ``tools.git.roots`` at repositories the user trusts (or a
clean ``git clone --no-local`` for untrusted ones).

Only JSON-RPC replies go to stdout; stdout is the MCP channel.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from orchestrator import ext_store  # noqa: E402

CONFIG_PATH = ext_store.config_path()
GIT_TIMEOUT_SECONDS = 20.0
MAX_RESULT_CHARS = 4000
MAX_LOG_ROWS = 20
MAX_FILES = 20
MAX_MESSAGE_CHARS = 200
BRANCH_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,60}")

logger = logging.getLogger("hippo.git")


class GitError(Exception):
    """A refusal the user can hear as one short sentence."""


def _settings() -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "roots": ["~/Projects"],
        "timeout_seconds": GIT_TIMEOUT_SECONDS,
    }
    try:
        config = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        config = {}
    section = ((config.get("tools") or {}).get("git") or {}) if isinstance(config, dict) else {}
    if isinstance(section, dict):
        roots = section.get("roots")
        if isinstance(roots, list) and roots:
            defaults["roots"] = [str(item) for item in roots]
        try:
            defaults["timeout_seconds"] = max(
                1.0, min(60.0, float(section.get("timeout_seconds", GIT_TIMEOUT_SECONDS)))
            )
        except (TypeError, ValueError):
            pass
    override = ext_store.get_env("GIT_ROOTS")
    if override:
        defaults["roots"] = [part for part in override.split(os.pathsep) if part.strip()]
    return defaults


def _git_root() -> str:
    found = shutil.which("git")
    if not found:
        raise GitError("The git command is not on this machine.")
    return found


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_PAGER"] = "cat"
    return env


def _run_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    """One fixed-argv git call. Never a shell, never a prompt."""
    timeout = float(_settings()["timeout_seconds"])
    try:
        return subprocess.run(
            [_git_root(), *args],
            cwd=str(cwd),
            shell=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_git_env(),
            # No console window flash on Windows (the GUI has no console).
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        raise GitError("That git command took too long.") from None
    except OSError:
        raise GitError("I couldn't run git.") from None


def _check(result: subprocess.CompletedProcess[str], what: str) -> str:
    if result.returncode != 0:
        detail = " ".join(str(result.stderr or result.stdout or "").split())
        first = detail.split(". ")[0][:200]
        raise GitError(f"Git could not {what}: {first}")
    return str(result.stdout or "")


def _clip(text: str) -> str:
    text = str(text or "").strip()
    if len(text) <= MAX_RESULT_CHARS:
        return text
    return text[: MAX_RESULT_CHARS - 1].rstrip() + "… (cut off)"


def _roots() -> list[Path]:
    resolved: list[Path] = []
    for raw in _settings()["roots"]:
        path = Path(os.path.expandvars(os.path.expanduser(str(raw)))).resolve()
        if path.is_dir() and path not in resolved:
            resolved.append(path)
    return resolved


def _inside(path: Path, root: Path) -> bool:
    key = os.path.normcase(str(path))
    root_key = os.path.normcase(str(root))
    return key == root_key or key.startswith(root_key + os.sep)


def _resolve_repo(raw: Any) -> Path:
    """The repository top level for a spoken path, or the first root that is one."""
    settings_roots = _roots()
    if not settings_roots:
        raise GitError("No git roots are configured in tools.git.roots.")
    text = " ".join(str(raw or "").split()).strip().strip('"')
    if text:
        if ".." in Path(text).parts:
            raise GitError("I don't have access to that folder.")
        candidate = Path(os.path.expandvars(os.path.expanduser(text)))
        if not candidate.is_absolute():
            raise GitError("I need a full path to the repository.")
        candidate = candidate.resolve()
        if not any(_inside(candidate, root) for root in settings_roots):
            raise GitError("That repository is outside my git roots.")
        if candidate.is_file():
            candidate = candidate.parent
        top = _top_level(candidate)
        if top is None:
            raise GitError("That folder is not a git repository.")
        if not any(_inside(top, root) for root in settings_roots):
            raise GitError("That repository is outside my git roots.")
        return top
    for root in settings_roots:
        top = _top_level(root)
        if top is not None:
            return top
    raise GitError("Tell me which repository to use.")


def _top_level(folder: Path) -> Path | None:
    if not folder.is_dir():
        return None
    try:
        result = subprocess.run(
            [_git_root(), "rev-parse", "--show-toplevel"],
            cwd=str(folder),
            shell=False,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_SECONDS,
            env=_git_env(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if result.returncode != 0:
        return None
    top = Path(str(result.stdout or "").strip())
    return top if top.is_dir() else None


def _validate_rel_path(raw: Any) -> str:
    text = " ".join(str(raw or "").split()).strip().strip('"')
    if not text:
        raise GitError("Tell me which file to stage.")
    if text.startswith("-"):
        raise GitError("File paths must be inside the repository.")
    if re.match(r"^[A-Za-z]:", text):
        raise GitError("File paths must be inside the repository.")
    path = Path(text)
    if path.is_absolute() or ".." in path.parts:
        raise GitError("File paths must be inside the repository.")
    return text


def _validate_branch(name: Any) -> str:
    text = " ".join(str(name or "").split()).strip()
    if not text or text.startswith("-") or ".." in text:
        raise GitError("Use a branch name like feature/login, without dots or dashes first.")
    if not BRANCH_RE.fullmatch(text):
        raise GitError("Use a branch name like feature/login with letters, numbers, dots, slashes or hyphens.")
    return text


def _validate_message(message: Any) -> str:
    text = str(message or "")
    if not text.strip():
        raise GitError("Tell me the commit message.")
    if len(text) > MAX_MESSAGE_CHARS:
        raise GitError(f"Keep the commit message under {MAX_MESSAGE_CHARS} characters.")
    return text


# ---------------------------------------------------------------------------
# Read tools
# ---------------------------------------------------------------------------

def _branch_of(header: str) -> str:
    """Parse the ``## main...origin/main`` style status header."""
    branch = header[3:].strip() if header.startswith("## ") else header.strip()
    branch = branch.split("...")[0].strip()
    if branch.startswith("No commits yet on "):
        branch = branch[len("No commits yet on ") :]
    return branch or "not on a branch"


def git_status(args: dict[str, Any]) -> str:
    repo = _resolve_repo(args.get("path"))
    out = _check(_run_git(["status", "--short", "--branch"], repo), "check the status")
    lines = [line for line in out.splitlines() if line.strip()]
    branch = _branch_of(lines[0]) if lines else "not on a branch"
    changes = lines[1:]
    if not changes:
        return f"{repo.name} is clean on {branch}."
    shown = ", ".join(changes[:12])
    if len(changes) > 12:
        shown += f", and {len(changes) - 12} more"
    return f"{repo.name} on {branch} with {len(changes)} change(s): {shown}."


def git_log(args: dict[str, Any]) -> str:
    repo = _resolve_repo(args.get("path"))
    try:
        limit = int(args.get("limit") or 5)
    except (TypeError, ValueError):
        limit = 5
    limit = max(1, min(MAX_LOG_ROWS, limit))
    out = _check(
        _run_git(
            ["log", f"-n{limit}", "--pretty=format:%h %ad %s", "--date=short"], repo
        ),
        "read the log",
    )
    lines = [line for line in out.splitlines() if line.strip()]
    if not lines:
        return f"{repo.name} has no commits yet."
    return f"{repo.name} log:\n" + "\n".join(lines)


def git_diff(args: dict[str, Any]) -> str:
    repo = _resolve_repo(args.get("path"))
    staged = bool(args.get("staged"))
    cmd = ["diff", "--no-ext-diff", "--no-textconv", "--no-color"]
    if staged:
        cmd.append("--cached")
    cmd.append("--")
    out = _check(_run_git(cmd, repo), "read the diff")
    if not out.strip():
        return "There is no difference to show." if not staged else "Nothing is staged."
    return _clip(out)


def git_branch_list(args: dict[str, Any]) -> str:
    repo = _resolve_repo(args.get("path"))
    out = _check(_run_git(["branch", "-v"], repo), "list the branches")
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    if not lines:
        return f"{repo.name} has no branches yet."
    return f"{repo.name} branches:\n" + "\n".join(lines[:30])


# ---------------------------------------------------------------------------
# Approval-gated write tools
# ---------------------------------------------------------------------------

def git_stage(args: dict[str, Any]) -> str:
    repo = _resolve_repo(args.get("path"))
    raw_files = args.get("files")
    if isinstance(raw_files, str):
        raw_files = [raw_files]
    if not isinstance(raw_files, list) or not raw_files:
        raise GitError("Tell me which files to stage.")
    if len(raw_files) > MAX_FILES:
        raise GitError(f"Stage at most {MAX_FILES} files at once.")
    files = [_validate_rel_path(item) for item in raw_files]
    _check(_run_git(["add", "--", *files], repo), "stage the files")
    listed = ", ".join(Path(item).name for item in files)
    return f"Staged {listed} in {repo.name}."


def git_commit(args: dict[str, Any]) -> str:
    repo = _resolve_repo(args.get("path"))
    message = _validate_message(args.get("message"))
    out = _check(_run_git(["commit", "-m", message], repo), "make the commit")
    summary = " ".join(str(out).split())
    return _clip(f"Committed in {repo.name}. {summary}")


def git_branch_create(args: dict[str, Any]) -> str:
    repo = _resolve_repo(args.get("path"))
    name = _validate_branch(args.get("name"))
    _check(_run_git(["branch", name], repo), "create the branch")
    return f"Created branch {name} in {repo.name}."


HANDLERS: dict[str, Callable[[dict[str, Any]], str]] = {
    "git_status": git_status,
    "git_log": git_log,
    "git_diff": git_diff,
    "git_branch_list": git_branch_list,
    "git_stage": git_stage,
    "git_commit": git_commit,
    "git_branch_create": git_branch_create,
}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "git_status",
        "description": (
            "Show the state of a local git repository: current branch and which "
            "files changed. Read-only. The path is optional when one repository "
            "is configured under tools.git.roots."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Repository folder, optional"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "git_log",
        "description": "List the recent commits of a local repository: hash, date, subject. Read-only.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Repository folder, optional"},
                "limit": {"type": "integer", "description": "How many commits, 1-20, default 5"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "git_diff",
        "description": (
            "Show the unstaged (or staged) changes of a local repository as a "
            "unified diff. Read-only; external diff helpers are disabled."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Repository folder, optional"},
                "staged": {"type": "boolean", "description": "True shows the staged diff"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "git_branch_list",
        "description": "List the local branches of a repository with their last commit. Read-only.",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "Repository folder, optional"}},
            "additionalProperties": False,
        },
    },
    {
        "name": "git_stage",
        "description": (
            "Stage named files for the next commit with 'git add -- <files>'. "
            "The user confirms out loud first. Only repository-relative paths "
            "inside the configured roots are allowed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Repository folder, optional"},
                "files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Repository-relative file paths to stage",
                },
            },
            "required": ["files"],
            "additionalProperties": False,
        },
    },
    {
        "name": "git_commit",
        "description": (
            "Commit the staged changes with the given message. The user confirms "
            "out loud first. Nothing is pushed anywhere."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Repository folder, optional"},
                "message": {"type": "string", "description": "The commit message, up to 200 characters"},
            },
            "required": ["message"],
            "additionalProperties": False,
        },
    },
    {
        "name": "git_branch_create",
        "description": (
            "Create a new branch from the current HEAD. The user confirms out "
            "loud first. The branch is never switched to or pushed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Repository folder, optional"},
                "name": {"type": "string", "description": "The new branch name, like feature/login"},
            },
            "required": ["name"],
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
    except GitError as exc:
        return _fail(str(exc))
    except Exception:  # a tool must never kill the server
        logger.exception("Git tool %s failed", name)
        return _fail("Something went wrong with git. Let me try again.")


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
                "serverInfo": {"name": "hippo-git", "version": "1.0"},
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
