"""Browser MCP server: a small stdlib-only CDP (Chrome DevTools Protocol) client.

Tools:
    browser_tabs        -- list open tabs
    browser_open        -- open a URL in a new or existing tab
    browser_read        -- read page text (optionally one CSS selector)
    browser_search      -- search the web and read the results page
    browser_click       -- click an element (approval gated)
    browser_type        -- type text into an element (approval gated)
    browser_screenshot  -- save a PNG screenshot
    browser_close       -- close a tab

The server talks HTTP + WebSocket to a local Chrome started with
--remote-debugging-port (see scripts/start-browser.ps1).  Read-only by
default; click/type need spoken approval wired in voice_tools.

Run: python -m mcp_servers.browser_server
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import socket
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from mcp_servers.web_search_server import validate_url
from orchestrator import ext_store

REPO = Path(__file__).resolve().parent.parent

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class BrowserError(Exception):
    """One spoken sentence about what went wrong."""


def _ok(result):
    return json.dumps({"ok": True, "result": result})


def _fail(error):
    return json.dumps({"ok": False, "error": error})


SETTINGS = {}
DEFAULTS = {
    "cdp_url": "http://127.0.0.1:9222",
    "max_text_chars": 5000,
    "timeout_seconds": 10,
    "load_wait_seconds": 8,
    "max_type_chars": 500,
}


def load_browser_settings():
    """Read tools.browser from configs/hippo.yaml (simple subset of YAML)."""
    global SETTINGS
    cfg_path = REPO / "configs" / "hippo.yaml"
    tools = {}
    try:
        in_tools = False
        in_browser = False
        for line in cfg_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("tools:"):
                in_tools = True
                continue
            if in_tools:
                if line and not line.startswith((" ", "\t", "#")):
                    in_tools = False
                elif line.strip().startswith("browser:"):
                    in_browser = True
                elif in_browser:
                    if line.startswith("  ") and not line.startswith("   "):
                        in_browser = False
                    elif ":" in line:
                        key, _, value = line.strip().partition(":")
                        value = value.strip().strip("\"'")
                        if value:
                            tools[key] = value
    except OSError:
        pass
    merged = dict(DEFAULTS)
    merged.update(tools)
    merged["max_text_chars"] = int(merged["max_text_chars"])
    merged["timeout_seconds"] = float(merged["timeout_seconds"])
    merged["load_wait_seconds"] = float(merged["load_wait_seconds"])
    merged["max_type_chars"] = int(merged["max_type_chars"])
    SETTINGS = merged
    return SETTINGS


def _cdp_parts():
    """(host, port) of the debug port; loopback only."""
    url = urllib.parse.urlsplit(SETTINGS["cdp_url"])
    host = url.hostname or "127.0.0.1"
    port = url.port or 9222
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise BrowserError("The browser control port must stay on this computer.")
    return host, port


def _cdp_http(path, method="GET"):
    """Call one /json HTTP endpoint and return the parsed JSON (or raw text)."""
    host, port = _cdp_parts()
    url = "http://%s:%d%s" % (host, port, path)
    try:
        req = urllib.request.Request(url, method=method)
        with urllib.request.urlopen(req, timeout=SETTINGS["timeout_seconds"]) as resp:
            body = resp.read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError):
        raise BrowserError(
            "I can't reach the browser. Run scripts/start-browser.ps1 to start it."
        )
    try:
        return json.loads(body)
    except ValueError:
        return body


def _tabs():
    raw = _cdp_http("/json/list")
    if isinstance(raw, dict):
        raw = raw.get("tabs", [])
    if not isinstance(raw, list):
        raise BrowserError("The browser gave a strange tab list.")
    return [t for t in raw if isinstance(t, dict) and t.get("type") == "page"]


def _encode_client_frame(payload: bytes, opcode: int, mask: bytes = None) -> bytes:
    """One masked client frame (RFC 6455).  ``mask`` is for tests."""
    header = bytes([0x80 | opcode])
    length = len(payload)
    if length < 126:
        header += bytes([0x80 | length])
    elif length < 65536:
        header += bytes([0x80 | 126]) + struct.pack(">H", length)
    else:
        header += bytes([0x80 | 127]) + struct.pack(">Q", length)
    if mask is None:
        mask = os.urandom(4)
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return header + mask + masked


def _read_exact(read_exact, n: int) -> bytes:
    """Read exactly n bytes through a ``read_exact(n) -> bytes`` helper."""
    data = read_exact(n)
    if len(data) < n:
        raise BrowserError("The browser connection closed early.")
    return data


def _read_frame(read_exact) -> tuple:
    """One unmasked server frame -> (opcode, payload).  Handles fragmentation
    and skips pings."""
    fragments = []
    while True:
        b1, b2 = _read_exact(read_exact, 2)
        opcode = b1 & 0x0F
        fin = bool(b1 & 0x80)
        length = b2 & 0x7F
        if length == 126:
            length = struct.unpack(">H", _read_exact(read_exact, 2))[0]
        elif length == 127:
            length = struct.unpack(">Q", _read_exact(read_exact, 8))[0]
        payload = _read_exact(read_exact, length) if length else b""
        if opcode == 0x9:  # ping: our sessions are short, no pong needed
            continue
        if opcode == 0x8:  # close
            raise BrowserError("The browser closed the connection.")
        if opcode in (0x0, 0x1, 0x2):  # continuation, text, binary
            fragments.append(payload)
            if fin:
                return opcode or 0x1, b"".join(fragments)


class CdpTab:
    """One WebSocket connection to a page target."""

    def __init__(self, target_id: str):
        host, port = _cdp_parts()
        self._host = host
        self._ws_host = "127.0.0.1" if host in ("127.0.0.1", "localhost") else "::1"
        self._sock = None
        self._next_id = 1
        self.target_id = target_id
        self._connect(port)

    def _connect(self, port: int):
        path = "/devtools/page/%s" % self.target_id
        try:
            self._sock = socket.create_connection(
                (self._ws_host, port), timeout=SETTINGS["timeout_seconds"]
            )
        except OSError:
            raise BrowserError(
                "I can't reach the browser. Run scripts/start-browser.ps1 to start it."
            )
        key = base64.b64encode(os.urandom(16)).decode()
        handshake = (
            "GET %s HTTP/1.1\r\nHost: %s:%d\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n"
            % (path, self._ws_host, port, key)
        )
        self._sock.sendall(handshake.encode())
        response = b""
        while b"\r\n\r\n" not in response:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise BrowserError("The browser refused the devtools link.")
            response += chunk
        head = response.split(b"\r\n\r\n", 1)[0].decode("latin-1")
        if " 101 " not in head.split("\r\n", 1)[0]:
            raise BrowserError("The browser refused the devtools link.")
        expected = base64.b64encode(
            hashlib.sha1((key + _GUID).encode()).digest()
        ).decode()
        if expected not in head:
            raise BrowserError("The browser gave a bad devtools handshake.")
        leftover = response.split(b"\r\n\r\n", 1)[1]
        self._buffer = leftover

    def _read_exact(self, n: int) -> bytes:
        data = self._buffer
        while len(data) < n:
            self._sock.settimeout(SETTINGS["timeout_seconds"])
            chunk = self._sock.recv(4096)
            if not chunk:
                raise BrowserError("The browser closed the connection.")
            data += chunk
        self._buffer = data[n:]
        return data[:n]

    def _send(self, obj: dict):
        frame = _encode_client_frame(json.dumps(obj).encode(), 0x1)
        self._sock.sendall(frame)

    def command(self, method: str, params: dict) -> dict:
        """Send one CDP command and wait for its reply (events skipped)."""
        cmd_id = self._next_id
        self._next_id += 1
        self._send({"id": cmd_id, "method": method, "params": params})
        deadline = time.time() + SETTINGS["timeout_seconds"]
        while time.time() < deadline:
            _, payload = _read_frame(self._read_exact)
            try:
                message = json.loads(payload.decode("utf-8", "replace"))
            except ValueError:
                continue
            if message.get("id") == cmd_id:
                if "error" in message:
                    raise BrowserError("The browser said: %s" % message["error"].get("message", "error"))
                return message.get("result", {})
        raise BrowserError("The browser took too long to answer.")

    def evaluate(self, expression: str):
        result = self.command(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": False},
        )
        if result.get("exceptionDetails"):
            text = result["exceptionDetails"].get("exception", {}).get("description", "page error")
            raise BrowserError("The page said: %s" % text.split("\n")[0][:120])
        return result.get("result", {}).get("value")

    def current_url(self) -> str:
        return self.evaluate("location.href") or ""

    def title(self) -> str:
        return self.evaluate("document.title") or ""

    def wait_ready(self):
        """Poll document.readyState until complete or the load wait runs out."""
        deadline = time.time() + SETTINGS["load_wait_seconds"]
        while time.time() < deadline:
            state = self.evaluate("document.readyState")
            if state == "complete":
                return
            time.sleep(0.25)

    def close(self):
        try:
            if self._sock:
                self._sock.close()
        except OSError:
            pass


_TAB_LOCK = threading.Lock()


def _find_tab(tab_id: str = None):
    """The tab to work on: the given id, else the most recently active page."""
    tabs = _tabs()
    if not tabs:
        raise BrowserError("The browser has no open tabs.")
    if tab_id:
        for tab in tabs:
            if tab.get("id") == tab_id:
                return tab
        raise BrowserError("I can't find that tab id.")
    return tabs[0]


def _with_tab(tab_id=None):
    """Open a CdpTab, yield it, always close (context manager)."""
    tab = _find_tab(tab_id)
    cdp = CdpTab(tab["id"])
    try:
        yield cdp
    finally:
        cdp.close()


class _TabContext:
    def __init__(self, tab_id=None):
        self.tab_id = tab_id

    def __enter__(self):
        self._gen = _with_tab(self.tab_id)
        return next(self._gen)

    def __exit__(self, *exc):
        try:
            next(self._gen)
        except StopIteration:
            pass
        return False


def _navigate_tab(cdp, url: str, wait_seconds: float | None = None) -> None:
    """Navigate *cdp* to *url* and wait until the page reports complete."""
    cdp.command("Page.navigate", {"url": url})
    deadline = time.time() + float(wait_seconds or SETTINGS["load_wait_seconds"])
    while time.time() < deadline:
        try:
            href = cdp.current_url()
            state = cdp.evaluate("document.readyState")
        except BrowserError:
            time.sleep(0.25)
            continue
        if href and href != "about:blank" and state == "complete":
            return
        time.sleep(0.25)


def _clip(text, limit=None):
    """Cut text to max_text_chars with an ellipsis."""
    if text is None:
        return ""
    text = str(text).strip()
    limit = limit or SETTINGS["max_text_chars"]
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "\u2026"


def _read_js(selector=None):
    if selector:
        return (
            "(() => { const el = document.querySelector(%s); "
            "return el ? el.innerText : null; })()" % json.dumps(selector)
        )
    return "document.body ? document.body.innerText : document.documentElement.innerText"


def _screenshots_dir() -> Path:
    override = ext_store.get_env("SCREENSHOTS_DIR")
    directory = Path(override) if override else REPO / "data" / "screenshots"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _screenshot_path() -> Path:
    directory = _screenshots_dir()
    stem = "page-" + time.strftime("%Y%m%d-%H%M%S")
    path = directory / (stem + ".png")
    counter = 1
    while path.exists():
        counter += 1
        path = directory / ("%s-%d.png" % (stem, counter))
    return path


# ---------------------------------------------------------------- handlers --


def handle_tabs(args: dict) -> str:
    tabs = _tabs()
    listing = [
        {
            "tab_id": t.get("id"),
            "title": t.get("title", ""),
            "url": t.get("url", ""),
        }
        for t in tabs
    ]
    return _ok({"tabs": listing, "count": len(listing)})


def handle_open(args: dict) -> str:
    url = str(args.get("url") or "")
    tab_id = args.get("tab_id")
    try:
        validate_url(url)
    except Exception as exc:
        return _fail("I can't open that link: %s" % exc)
    with _TAB_LOCK:
        if tab_id:
            with _TabContext(tab_id) as cdp:
                cdp.command("Page.navigate", {"url": url})
                cdp.wait_ready()
                return _ok(
                    {
                        "tab_id": tab_id,
                        "url": cdp.current_url(),
                        "title": _clip(cdp.title(), 200),
                    }
                )
        raw = None
        for method in ("PUT", "GET"):
            try:
                raw = _cdp_http(
                    "/json/new?%s" % urllib.parse.urlencode({"url": url}), method=method
                )
                break
            except BrowserError:
                continue
        if raw is None:
            raise BrowserError("I couldn't open a new tab in the browser.")
        new_id = raw.get("id") if isinstance(raw, dict) else raw
        if not new_id:
            raise BrowserError("I couldn't open a new tab in the browser.")
        with _TabContext(new_id) as cdp:
            # Newer Chrome opens /json/new as about:blank and ignores the URL
            # query, so navigate the new target over CDP instead.
            if url and cdp.current_url() != url:
                _navigate_tab(cdp, url)
            return _ok(
                {
                    "tab_id": new_id,
                    "url": cdp.current_url(),
                    "title": _clip(cdp.title(), 200),
                }
            )


def handle_read(args: dict) -> str:
    selector = args.get("selector")
    with _TAB_LOCK:
        with _TabContext(args.get("tab_id")) as cdp:
            text = cdp.evaluate(_read_js(selector))
            if selector and text is None:
                return _fail("I can't find anything at '%s' on the page." % selector)
            return _ok(
                {
                    "url": cdp.current_url(),
                    "title": _clip(cdp.title(), 200),
                    "text": _clip(text),
                }
            )


def handle_search(args: dict) -> str:
    query = str(args.get("query") or "").strip()
    if not query:
        return _fail("Tell me what to search for.")
    url = "https://duckduckgo.com/html/?q=" + urllib.parse.quote_plus(query)
    try:
        validate_url(url)
    except Exception as exc:
        return _fail("I can't run that search: %s" % exc)
    with _TAB_LOCK:
        raw = None
        for method in ("PUT", "GET"):
            try:
                raw = _cdp_http(
                    "/json/new?%s" % urllib.parse.urlencode({"url": url}), method=method
                )
                break
            except BrowserError:
                continue
        if raw is None:
            raise BrowserError("I couldn't open a new tab in the browser.")
        new_id = raw.get("id") if isinstance(raw, dict) else raw
        try:
            with _TabContext(new_id) as cdp:
                _navigate_tab(cdp, url)
                text = cdp.evaluate(_read_js())
                return _ok(
                    {
                        "tab_id": new_id,
                        "url": cdp.current_url(),
                        "text": _clip(text),
                    }
                )
        except BrowserError:
            try:
                _cdp_http("/json/close/%s" % new_id)
            except BrowserError:
                pass
            raise


def handle_click(args: dict) -> str:
    selector = str(args.get("selector") or "")
    if not selector:
        return _fail("Tell me which element to click.")
    with _TAB_LOCK:
        with _TabContext(args.get("tab_id")) as cdp:
            js = (
                "(() => { const el = document.querySelector(%s); "
                "if (!el) return 'missing'; el.click(); return 'clicked'; })()"
                % json.dumps(selector)
            )
            outcome = cdp.evaluate(js)
            if outcome != "clicked":
                return _fail("I can't find anything at '%s' to click." % selector)
            return _ok({"clicked": selector})


def handle_type(args: dict) -> str:
    selector = str(args.get("selector") or "")
    text = str(args.get("text") or "")
    if not selector:
        return _fail("Tell me which field to type into.")
    if not text:
        return _fail("Tell me what to type.")
    if len(text) > SETTINGS["max_type_chars"]:
        return _fail("That text is too long for one field.")
    with _TAB_LOCK:
        with _TabContext(args.get("tab_id")) as cdp:
            js = (
                "(() => { const el = document.querySelector(%s); "
                "if (!el) return 'missing'; el.focus(); "
                "el.value = %s; "
                "el.dispatchEvent(new Event('input', {bubbles: true})); "
                "el.dispatchEvent(new Event('change', {bubbles: true})); "
                "return 'typed'; })()"
                % (json.dumps(selector), json.dumps(text))
            )
            outcome = cdp.evaluate(js)
            if outcome != "typed":
                return _fail("I can't find a field at '%s' to type into." % selector)
            return _ok({"typed": selector, "chars": len(text)})


def handle_screenshot(args: dict) -> str:
    with _TAB_LOCK:
        with _TabContext(args.get("tab_id")) as cdp:
            result = cdp.command(
                "Page.captureScreenshot", {"format": "png", "captureBeyondViewport": False}
            )
    data = result.get("data")
    if not data:
        return _fail("The browser didn't return a picture.")
    path = _screenshot_path()
    path.write_bytes(base64.b64decode(data))
    return _ok({"path": str(path), "bytes": path.stat().st_size})


def handle_close(args: dict) -> str:
    tab_id = args.get("tab_id")
    if not tab_id:
        return _fail("Tell me which tab to close.")
    with _TAB_LOCK:
        raw = _cdp_http("/json/close/%s" % tab_id)
    if isinstance(raw, str) and "closing" in raw.lower():
        return _ok({"closed": tab_id})
    if isinstance(raw, dict) and raw.get("error"):
        return _fail("I can't close that tab: %s" % raw["error"])
    return _ok({"closed": tab_id})


# ------------------------------------------------------------------ tools --


_TAB_ID_PROP = {"tab_id": {"type": "string", "description": "Tab id from browser_tabs; default is the active tab."}}


def _schema(props, required=None):
    return {
        "type": "object",
        "properties": props,
        "required": required or [],
        "additionalProperties": False,
    }


TOOLS = [
    {
        "name": "browser_tabs",
        "description": "List the open browser tabs with id, title and url.",
        "inputSchema": _schema({}),
    },
    {
        "name": "browser_open",
        "description": "Open a web page in a new tab, or navigate an existing tab.",
        "inputSchema": _schema(
            {"url": {"type": "string", "description": "Page URL to open."}, **_TAB_ID_PROP},
            required=["url"],
        ),
    },
    {
        "name": "browser_read",
        "description": "Read the visible text of a tab, or of one CSS selector on it.",
        "inputSchema": _schema(
            {
                **_TAB_ID_PROP,
                "selector": {"type": "string", "description": "Optional CSS selector to read instead of the whole page."},
            }
        ),
    },
    {
        "name": "browser_search",
        "description": "Search the web in the browser and return the results page text.",
        "inputSchema": _schema({"query": {"type": "string", "description": "Search words."}}, required=["query"]),
    },
    {
        "name": "browser_click",
        "description": "Click an element on the page by CSS selector.",
        "inputSchema": _schema(
            {
                "selector": {"type": "string", "description": "CSS selector of the element to click."},
                **_TAB_ID_PROP,
            },
            required=["selector"],
        ),
    },
    {
        "name": "browser_type",
        "description": "Type text into a form field on the page by CSS selector.",
        "inputSchema": _schema(
            {
                "selector": {"type": "string", "description": "CSS selector of the field."},
                "text": {"type": "string", "description": "Text to type."},
                **_TAB_ID_PROP,
            },
            required=["selector", "text"],
        ),
    },
    {
        "name": "browser_screenshot",
        "description": "Save a PNG screenshot of a tab under data/screenshots and return its path.",
        "inputSchema": _schema({**_TAB_ID_PROP}),
    },
    {
        "name": "browser_close",
        "description": "Close one browser tab by id.",
        "inputSchema": _schema({"tab_id": {"type": "string", "description": "Tab id to close."}}, required=["tab_id"]),
    },
]

TOOL_NAMES = {tool["name"] for tool in TOOLS}

HANDLERS = {
    "browser_tabs": handle_tabs,
    "browser_open": handle_open,
    "browser_read": handle_read,
    "browser_search": handle_search,
    "browser_click": handle_click,
    "browser_type": handle_type,
    "browser_screenshot": handle_screenshot,
    "browser_close": handle_close,
}


def call_tool(name: str, args: dict) -> str:
    handler = HANDLERS.get(name)
    if handler is None:
        return _fail("I don't know the tool '%s'." % name)
    try:
        load_browser_settings()
        return handler(args or {})
    except BrowserError as exc:
        return _fail(str(exc))
    except Exception:
        return _fail("The browser tool hit an unexpected error.")


def handle_message(message: dict) -> dict:
    method = message.get("method")
    msg_id = message.get("id")
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": message.get("params", {}).get(
                    "protocolVersion", "2024-11-05"
                ),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "hippo-browser", "version": "1.0.0"},
            },
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = message.get("params", {})
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "content": [
                    {"type": "text", "text": call_tool(params.get("name"), params.get("arguments") or {})}
                ]
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    if msg_id is not None:
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32601, "message": "Method not found"},
        }
    return {}


def main():
    load_browser_settings()
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            message = json.loads(raw)
        except ValueError:
            continue
        response = handle_message(message)
        if response:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
