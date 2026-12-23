"""Checks for the browser MCP server (no real Chrome, no network).

Run with ``./.venv/Scripts/python.exe test_browser_server.py``.
"""

from __future__ import annotations

import base64
import json
import shutil
import struct
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TEMP_DIR = Path(tempfile.mkdtemp(prefix="hippo-browser-"))

import os  # noqa: E402

os.environ["HIPO_SCREENSHOTS_DIR"] = str(TEMP_DIR / "shots")
os.environ["HIPO_MACROS_DIR"] = str(TEMP_DIR / "macros")

from mcp_servers import browser_server as bs  # noqa: E402
from orchestrator import macros  # noqa: E402

CHECKS = 0


def ok(condition: bool, label: str) -> None:
    global CHECKS
    CHECKS += 1
    assert condition, f"FAILED: {label}"


def result_of(reply: str) -> dict:
    return json.loads(reply)


PNG = base64.b64encode(b"\x89PNG fake image bytes").decode()


class FakeTab:
    """Stands in for CdpTab; answers evaluate/command from canned values."""

    instances: list["FakeTab"] = []

    def __init__(self, target_id: str):
        self.target_id = target_id
        self.sent: list[tuple[str, dict]] = []
        self.closed = False
        FakeTab.instances.append(self)

    def evaluate(self, expression: str):
        if "document.querySelector" in expression and "innerText" in expression:
            return None  # selector not found
        if "location.href" in expression:
            return "https://example.com/page"
        if "document.title" in expression:
            return "Example Page"
        if "document.readyState" in expression:
            return "complete"
        if "#ghost" in expression:
            return "missing"
        if "el.click()" in expression:
            return "clicked"
        if "el.value" in expression:
            return "typed"
        return "body text line one\nbody text line two"

    def current_url(self) -> str:
        return self.evaluate("location.href") or ""

    def title(self) -> str:
        return self.evaluate("document.title") or ""

    def command(self, method: str, params: dict) -> dict:
        self.sent.append((method, params))
        if method == "Page.captureScreenshot":
            return {"data": PNG}
        if method == "Page.navigate":
            return {}
        raise AssertionError(f"unexpected CDP command {method}")

    def wait_ready(self):
        pass

    def close(self):
        self.closed = True


FakeTab._real_evaluate = FakeTab.evaluate


def patch_tab(monkey_cdp=None):
    """Point the server at the fake tab (and optional /json replies)."""
    FakeTab.instances = []
    bs.CdpTab = FakeTab  # type: ignore[assignment]
    bs._find_tab = lambda tab_id=None: {"id": tab_id or "t1"}  # type: ignore[assignment]
    if monkey_cdp is not None:
        bs._cdp_http = monkey_cdp  # type: ignore[assignment]


def restore():
    import importlib

    FakeTab.evaluate = FakeTab._real_evaluate  # type: ignore[attr-defined]
    importlib.reload(bs)


def test_ws_frames() -> None:
    mask = b"\x01\x02\x03\x04"
    payload = json.dumps({"id": 1, "method": "x"}).encode()
    frame = bs._encode_client_frame(payload, 0x1, mask=mask)
    ok(frame[0] == 0x81, "client frame sets FIN+text opcode")
    ok(frame[1] == 0x80 | len(payload), "small frames carry a masked 7-bit length")
    ok(frame[2:6] == mask, "client frame carries the mask")
    body = bytes(b ^ mask[i % 4] for i, b in enumerate(frame[6:]))
    ok(body == payload, "unmasking the body returns the payload")

    # A long frame (126+ length) round-trips through _read_frame.
    long_payload = b"x" * 300
    server_frame = bytes([0x81, 126]) + struct.pack(">H", len(long_payload)) + long_payload
    cursor = {"pos": 0}

    def read_exact(n: int) -> bytes:
        data = server_frame[cursor["pos"]: cursor["pos"] + n]
        cursor["pos"] += n
        return data

    opcode, got = bs._read_frame(read_exact)
    ok(opcode == 0x1, "read_frame returns the opcode")
    ok(got == long_payload, "read_frame reassembles a 2-byte-length frame")

    # A ping is skipped; the next text frame is returned.
    ping_then_text = bytes([0x89, 0x00]) + bytes([0x81, 0x02]) + b"hi"
    cursor["pos"] = 0
    read_exact2_source = ping_then_text

    def read_exact2(n: int) -> bytes:
        data = read_exact2_source[cursor["pos"]: cursor["pos"] + n]
        cursor["pos"] += n
        return data

    opcode, got = bs._read_frame(read_exact2)
    ok(opcode == 0x1 and got == b"hi", "ping frames are skipped")


def test_no_cdp_message() -> None:
    def boom(path, method="GET"):
        raise bs.BrowserError(
            "I can't reach the browser. Run scripts/start-browser.ps1 to start it."
        )

    patch_tab(boom)
    reply = result_of(bs.call_tool("browser_tabs", {}))
    ok(not reply["ok"], "tabs without CDP refuse")
    ok("start-browser.ps1" in str(reply["error"]), "refusal names start-browser.ps1")
    restore()


def test_url_guards() -> None:
    patch_tab()
    reply = result_of(bs.call_tool("browser_open", {"url": "http://127.0.0.1/x"}))
    ok(not reply["ok"], "local URL refused by the SSRF guard")
    ok("link" in str(reply["error"]), "refusal speaks about the link")
    reply = result_of(bs.call_tool("browser_open", {"url": "ftp://example.com"}))
    ok(not reply["ok"], "non-http scheme refused")
    bs.SETTINGS["cdp_url"] = "http://10.0.0.5:9222"
    try:
        bs._cdp_parts()
        ok(False, "non-loopback cdp_url should raise")
    except bs.BrowserError:
        ok(True, "non-loopback cdp_url refused")
    bs.SETTINGS["cdp_url"] = bs.DEFAULTS["cdp_url"]
    restore()


def test_tabs_and_open() -> None:
    def cdp(path, method="GET"):
        if path == "/json/list":
            return [
                {"id": "t1", "type": "page", "title": "One", "url": "https://a.example"},
                {"id": "svc", "type": "service_worker", "title": "ignore"},
            ]
        if path.startswith("/json/new?"):
            return {"id": "t9"}
        raise AssertionError(f"unexpected {method} {path}")

    patch_tab(cdp)
    reply = result_of(bs.call_tool("browser_tabs", {}))
    ok(reply["ok"] and reply["result"]["count"] == 1, "tabs lists only page targets")
    ok(reply["result"]["tabs"][0]["tab_id"] == "t1", "tab id is returned")

    reply = result_of(bs.call_tool("browser_open", {"url": "https://example.com"}))
    ok(reply["ok"] and reply["result"]["tab_id"] == "t9", "open makes a new tab")
    ok(FakeTab.instances and FakeTab.instances[-1].closed, "the CDP socket is closed after use")

    FakeTab.instances = []
    reply = result_of(
        bs.call_tool("browser_open", {"url": "https://example.com", "tab_id": "t1"})
    )
    ok(reply["ok"] and reply["result"]["url"] == "https://example.com/page", "open navigates an existing tab")
    ok(FakeTab.instances[-1].sent and FakeTab.instances[-1].sent[0][0] == "Page.navigate",
       "navigate uses Page.navigate")
    restore()


def test_read_click_type_screenshot() -> None:
    patch_tab()
    reply = result_of(bs.call_tool("browser_read", {}))
    ok(reply["ok"] and "body text line one" in reply["result"]["text"], "read returns page text")

    long_text = "x" * 9000
    bs.CdpTab.evaluate = lambda self, expr: long_text  # type: ignore[assignment]
    reply = result_of(bs.call_tool("browser_read", {}))
    ok(len(reply["result"]["text"]) <= bs.SETTINGS["max_text_chars"] + 1, "read clips long text")
    ok(reply["result"]["text"].endswith("\u2026"), "clipped text ends with an ellipsis")

    bs.CdpTab.evaluate = FakeTab._real_evaluate  # type: ignore[assignment]
    reply = result_of(bs.call_tool("browser_read", {"selector": "#ghost"}))
    ok(not reply["ok"] and "can't find anything" in str(reply["error"]), "missing selector refuses")

    reply = result_of(bs.call_tool("browser_click", {"selector": "button.ok"}))
    ok(reply["ok"] and reply["result"]["clicked"] == "button.ok", "click reports the selector")

    reply = result_of(bs.call_tool("browser_click", {"selector": "#ghost"}))
    ok(not reply["ok"], "click on a missing element refuses")

    reply = result_of(bs.call_tool("browser_type", {"selector": "#q", "text": "hello"}))
    ok(reply["ok"] and reply["result"]["chars"] == 5, "type reports the length")

    reply = result_of(bs.call_tool("browser_type", {"selector": "#q", "text": "y" * 501}))
    ok(not reply["ok"] and "too long" in str(reply["error"]), "type over max_type_chars refuses")

    reply = result_of(bs.call_tool("browser_screenshot", {}))
    ok(reply["ok"], str(reply.get("error")) or "screenshot ok")
    saved = Path(reply["result"]["path"])
    ok(saved.exists() and saved.parent == TEMP_DIR / "shots", "screenshot lands under HIPO_SCREENSHOTS_DIR")
    ok(saved.read_bytes().startswith(b"\x89PNG"), "screenshot file holds the PNG bytes")
    ok(saved.name.startswith("page-") and saved.suffix == ".png", "screenshot name pattern")
    restore()


def test_close_and_contract() -> None:
    def cdp(path, method="GET"):
        if path == "/json/list":
            return [{"id": "t1", "type": "page", "title": "One", "url": "https://a.example"}]
        if path.startswith("/json/close/"):
            return "Target is closing"
        raise AssertionError(f"unexpected {path}")

    patch_tab(cdp)
    reply = result_of(bs.call_tool("browser_close", {"tab_id": "t1"}))
    ok(reply["ok"] and reply["result"]["closed"] == "t1", "close reports the tab id")

    ok(set(bs.TOOL_NAMES) == set(bs.HANDLERS), "tools/list matches handlers")
    init = bs.handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}
    )
    ok(init["result"]["serverInfo"]["name"] == "hippo-browser", "serverInfo name")
    listed = bs.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    schema_names = [t["name"] for t in listed["result"]["tools"]]
    ok(set(schema_names) == set(bs.HANDLERS), "tools/list matches handlers")
    for tool in listed["result"]["tools"]:
        ok(tool["inputSchema"]["type"] == "object", f"{tool['name']} schema is an object")
    restore()


def test_registry_gating() -> None:
    from orchestrator.mcp_client import McpClientManager

    from orchestrator.voice_tools import build_tool_registry

    registry = build_tool_registry(McpClientManager())
    click = registry.get("browser_click")
    ok(click is not None and click.requires_approval, "browser_click is approval-gated")
    ok(
        registry.approval_prompt("browser_click", {"selector": "#buy"})
        == "Click #buy on the page? Say yes or no.",
        "click prompt names the selector",
    )
    type_tool = registry.get("browser_type")
    ok(type_tool is not None and type_tool.requires_approval, "browser_type is approval-gated")
    ok(
        registry.approval_prompt("browser_type", {"selector": "#q", "text": "hi"})
        == "Type into #q? Say yes or no.",
        "type prompt names the selector",
    )
    for name in (
        "browser_tabs",
        "browser_open",
        "browser_read",
        "browser_search",
        "browser_screenshot",
        "browser_close",
    ):
        tool = registry.get(name)
        ok(tool is not None and not tool.requires_approval, f"{name} runs without approval")
        ok(tool.category == "browser", f"{name} is in the browser category")


def test_macros_block_browser_tools() -> None:
    for name in bs.TOOL_NAMES:
        try:
            macros.save("block test", [{"tool": name, "args": {}}])
            ok(False, f"{name} should be refused inside a macro")
        except macros.MacroError:
            ok(True, f"{name} is blocked inside macros")


def main() -> None:
    try:
        test_ws_frames()
        test_no_cdp_message()
        test_url_guards()
        test_tabs_and_open()
        test_read_click_type_screenshot()
        test_close_and_contract()
        test_registry_gating()
        test_macros_block_browser_tools()
    finally:
        shutil.rmtree(TEMP_DIR, ignore_errors=True)
    print(f"test_browser_server.py: {CHECKS} checks passed")


if __name__ == "__main__":
    main()
