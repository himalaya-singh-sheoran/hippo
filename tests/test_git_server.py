"""Checks for the voice-friendly git server (PENDING 2.7).

Run with ``./.venv/Scripts/python.exe test_git_server.py``.
Builds a real throwaway git repository in a temp folder; the git CLI must
be on PATH.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TEMP_DIR = Path(tempfile.mkdtemp(prefix="hippo-git-"))
PROJECTS_DIR = TEMP_DIR / "projects"
PROJECTS_DIR.mkdir()
os.environ["HIPO_GIT_ROOTS"] = str(PROJECTS_DIR)

from mcp_servers import git_server as server  # noqa: E402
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


def git(args: list[str], cwd: Path) -> str:
    result = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, f"git {args} failed: {result.stderr}"
    return str(result.stdout)


def make_repo(name: str) -> Path:
    repo = PROJECTS_DIR / name
    repo.mkdir()
    git(["init", "-b", "main"], repo)
    git(["config", "user.email", "test@hippo.local"], repo)
    git(["config", "user.name", "Hippo Test"], repo)
    (repo / "README.md").write_text("# Hippo test repo\n", encoding="utf-8")
    git(["add", "--", "README.md"], repo)
    git(["commit", "-m", "initial commit"], repo)
    return repo


REPO = make_repo("demo")


def test_read_tools() -> None:
    reply = call("git_status", path=str(REPO))
    ok(reply["ok"] and "clean" in text(reply), "clean status")
    ok("main" in text(reply), "status names the branch")

    reply = call("git_log", path=str(REPO))
    ok(reply["ok"] and "initial commit" in text(reply), "log shows the commit")

    reply = call("git_branch_list", path=str(REPO))
    ok(reply["ok"] and "main" in text(reply), "branch list shows main")

    reply = call("git_diff", path=str(REPO))
    ok(reply["ok"] and "no difference" in text(reply).lower(), "clean diff says so")

    (REPO / "notes.txt").write_text("hello\n", encoding="utf-8")
    reply = call("git_status", path=str(REPO))
    ok(reply["ok"] and "notes.txt" in text(reply), "status sees the new file")
    (REPO / "README.md").write_text("# Hippo test repo\n\nA line.\n", encoding="utf-8")
    reply = call("git_diff", path=str(REPO))
    ok(reply["ok"] and "A line." in text(reply), "diff shows the tracked change")

    reply = call("git_status")
    ok(not reply["ok"] and "which repository" in text(reply),
       "no repo at the root itself asks which one")


def test_write_tools() -> None:
    reply = call("git_stage", path=str(REPO), files=["notes.txt"])
    ok(reply["ok"] and "Staged" in text(reply), "stage works")
    reply = call("git_diff", path=str(REPO), staged=True)
    ok(reply["ok"] and "hello" in text(reply), "staged diff shows the file")

    reply = call("git_commit", path=str(REPO), message="add notes")
    ok(reply["ok"] and "Committed" in text(reply), "commit works")
    reply = call("git_log", path=str(REPO), limit=2)
    ok(reply["ok"] and "add notes" in text(reply), "log shows the new commit")

    reply = call("git_branch_create", path=str(REPO), name="feature/login")
    ok(reply["ok"] and "feature/login" in text(reply), "branch create works")
    reply = call("git_branch_list", path=str(REPO))
    ok(reply["ok"] and "feature/login" in text(reply), "new branch is listed")
    reply = call("git_status", path=str(REPO))
    ok(reply["ok"] and "main" in text(reply), "the branch was not switched to")


def test_refusals() -> None:
    outside = TEMP_DIR / "outside"
    outside.mkdir()
    git(["init", "-b", "main"], outside)
    git(["config", "user.email", "t@hippo.local"], outside)
    git(["config", "user.name", "T"], outside)
    (outside / "x.txt").write_text("x", encoding="utf-8")
    git(["add", "--", "x.txt"], outside)
    git(["commit", "-m", "x"], outside)

    reply = call("git_status", path=str(outside))
    ok(not reply["ok"] and "roots" in text(reply), "repo outside roots refused")
    reply = call("git_status", path=str(outside / "nested"))
    ok(not reply["ok"], "subfolder of an outside repo refused")

    reply = call("git_status", path="relative/path")
    ok(not reply["ok"], "relative path refused")
    reply = call("git_status", path=str(REPO / ".." / "demo"))
    ok(not reply["ok"], "dot-dot path refused")
    reply = call("git_status", path=str(PROJECTS_DIR / "missing"))
    ok(not reply["ok"], "missing folder refused")

    reply = call("git_stage", path=str(REPO), files=["../secret.txt"])
    ok(not reply["ok"], "dot-dot file refused")
    reply = call("git_stage", path=str(REPO), files=["-f"])
    ok(not reply["ok"], "leading-dash file refused")
    reply = call("git_stage", path=str(REPO), files=["C:\\Windows\\x.txt"])
    ok(not reply["ok"], "absolute file refused")
    reply = call("git_stage", path=str(REPO), files=[])
    ok(not reply["ok"], "empty file list refused")
    reply = call("git_stage", path=str(REPO), files=["missing-file.txt"])
    ok(not reply["ok"] and "Git could not" in text(reply), "missing file refused by git")

    reply = call("git_commit", path=str(REPO), message="")
    ok(not reply["ok"], "empty message refused")
    reply = call("git_commit", path=str(REPO), message="x" * 201)
    ok(not reply["ok"], "over-long message refused")

    for bad in ("-main", "feature..login", "has space", "", "a" * 62):
        reply = call("git_branch_create", path=str(REPO), name=bad)
        ok(not reply["ok"], f"branch name {bad!r} refused")
    reply = call("git_branch_create", path=str(REPO), name="main")
    ok(not reply["ok"] and "Git could not" in text(reply), "existing branch refused by git")


def test_never_registered() -> None:
    names = {tool["name"] for tool in server.TOOLS}
    forbidden = {
        "git_push", "git_pull", "git_reset", "git_clean", "git_rebase",
        "git_checkout", "run_git",
    }
    ok(not (names & forbidden), "no network or history-rewriting tools exist")
    ok(
        names
        == {
            "git_status", "git_log", "git_diff", "git_branch_list",
            "git_stage", "git_commit", "git_branch_create",
        },
        "exactly the seven git tools",
    )


def test_approval_wiring() -> None:
    gated = {"git_stage", "git_commit", "git_branch_create"}
    ok(gated <= tool_settings.MANDATORY_APPROVAL_TOOLS, "writes need approval")
    ok(gated <= set(tool_settings.APPROVAL_PROMPTS), "prompts exist")
    ok(gated <= macros.BLOCKED_TOOLS, "macros cannot chain the writes")
    ungated = {"git_status", "git_log", "git_diff", "git_branch_list"}
    ok(not (ungated & tool_settings.MANDATORY_APPROVAL_TOOLS), "reads are ungated")
    ok(not (ungated & macros.BLOCKED_TOOLS), "reads are not blocked")


def test_server_protocol() -> None:
    listed = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    ok(len(listed["result"]["tools"]) == 7, "tools/list has seven tools")
    init = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {}})
    ok(init["result"]["serverInfo"]["name"] == "hippo-git", "server identity")
    ok(server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "ping"})["result"] == {},
       "ping works")


def main() -> None:
    try:
        test_read_tools()
        test_write_tools()
        test_refusals()
        test_never_registered()
        test_approval_wiring()
        test_server_protocol()
    finally:
        shutil.rmtree(TEMP_DIR, ignore_errors=True)
    print(f"test_git_server.py: {CHECKS} checks passed")


if __name__ == "__main__":
    main()
