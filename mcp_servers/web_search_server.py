#!/usr/bin/env python3
"""Web search, page fetch and stock price MCP server over stdio.

Tools from ``docs/specs/TOOL_REGISTRY.md``: ``web_search``, ``web_fetch`` and
``get_stock_price``. Read-only: no POST to a page, no login, no form.

Rules from ``docs/specs/GUARDRAILS.md``:

- ``web_fetch`` accepts only ``http`` and ``https``, and only a public host. A
  private, loopback or link-local address is refused, also when a name resolves
  to one (SSRF check).
- ``robots.txt`` is checked before a page is read.
- a page gives at most 5,000 characters, and a search gives the top results
  with their links.
- one request at a time per domain, with a cache for repeated searches.

The spoken "fetch this page?" confirmation is the job of the tool registry
(``requires_approval=True``); this server always requires a full URL.
"""

from __future__ import annotations

import csv
import io
import ipaddress
import json
import os
import re
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup

import yaml

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "configs" / "hippo.yaml"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Hippo/1.0"
FETCH_MAX_CHARS = 5000
HTTP_TIMEOUT_SECONDS = 10.0
SEARCH_RESULTS = 5
MAX_SEARCH_CHARS = 2500
SEARCH_CACHE_TTL_HOURS = 24.0
RATE_LIMIT_SECONDS = 15.0
SEARCH_RATE_LIMIT_SECONDS = 2.0
STOCK_SYMBOL = re.compile(r"^[A-Za-z0-9.^=-]{1,20}$")


class WebError(Exception):
    """A refusal or a network problem the user can hear as one sentence."""


def load_web_settings() -> dict[str, float]:
    settings = {
        "fetch_max_chars": FETCH_MAX_CHARS,
        "search_cache_ttl_hours": SEARCH_CACHE_TTL_HOURS,
        "rate_limit_per_domain_seconds": RATE_LIMIT_SECONDS,
    }
    try:
        config = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        config = {}
    web = ((config.get("tools") or {}).get("web") or {}) if isinstance(config, dict) else {}
    for key, cast in (
        ("fetch_max_chars", int),
        ("search_cache_ttl_hours", float),
        ("rate_limit_per_domain_seconds", float),
    ):
        value = web.get(key)
        if isinstance(value, (int, float)) and value > 0:
            settings[key] = cast(value)
    return settings


SETTINGS = load_web_settings()
FETCH_LIMIT = int(SETTINGS["fetch_max_chars"])
SEARCH_TTL = float(SETTINGS["search_cache_ttl_hours"]) * 3600.0
RATE_LIMIT = float(SETTINGS["rate_limit_per_domain_seconds"])

_cache: dict[str, tuple[float, str]] = {}
_last_hit: dict[str, float] = {}


def _ssl_context() -> ssl.SSLContext | None:
    """Use certifi's bundle; Windows and some security tools hide the roots."""
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except (ImportError, OSError, ssl.SSLError):
        return None


def _http_get(url: str, *, timeout: float = HTTP_TIMEOUT_SECONDS) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT}, method="GET")
    try:
        with urllib.request.urlopen(
            request, timeout=timeout, context=_ssl_context()
        ) as response:
            charset = response.headers.get_content_charset() or "utf-8"
            return response.read(2 * 1024 * 1024).decode(charset, errors="replace")
    except urllib.error.HTTPError as exc:
        raise WebError(f"The page answered with error {exc.code}.") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise WebError("I can't reach the internet right now.") from exc


def _public_host(host: str) -> bool:
    lowered = host.lower().strip("[]")
    if lowered in {"localhost", "localhost.localdomain"} or lowered.endswith(".local"):
        return False
    try:
        address = ipaddress.ip_address(lowered)
    except ValueError:
        return True  # a name; resolve_public() checks its addresses
    return _public_address(address)


def _public_address(address: ipaddress._BaseAddress) -> bool:
    return not (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_multicast
        or address.is_unspecified
    )


def validate_url(raw: Any) -> str:
    """Accept only a full http(s) URL on a public host."""
    text = str(raw or "").strip().strip('"')
    if not text:
        raise WebError("I need a web address.")
    parts = urllib.parse.urlsplit(text)
    if parts.scheme.lower() not in {"http", "https"}:
        raise WebError("I can only open http and https pages.")
    host = parts.hostname or ""
    if not host:
        raise WebError("That web address has no site name.")
    if not _public_host(host):
        raise WebError("I can't open a local or private address.")
    if parts.username or parts.password:
        raise WebError("I can't open a page with a login in the address.")
    return urllib.parse.urlunsplit(parts)


def resolve_public(host: str) -> None:
    """Refuse a public name that points at a private address (SSRF check)."""
    if _is_ip(host):
        return
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise WebError("I couldn't find that site.") from exc
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if not _public_address(address):
            raise WebError("I can't open a local or private address.")


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
        return True
    except ValueError:
        return False


def _rate_limit(host: str, interval: float | None = None) -> None:
    wait_for = RATE_LIMIT if interval is None else max(0.0, float(interval))
    now = time.monotonic()
    last = _last_hit.get(host)
    if last is not None:
        wait = wait_for - (now - last)
        if wait > 0:
            time.sleep(wait)
    _last_hit[host] = time.monotonic()


def _cached(key: str) -> str | None:
    entry = _cache.get(key)
    if entry is None:
        return None
    expires, text = entry
    if expires < time.time():
        _cache.pop(key, None)
        return None
    return text


def _store(key: str, text: str) -> str:
    _cache[key] = (time.time() + SEARCH_TTL, text)
    return text


def _ddg_target(href: str) -> str:
    """DuckDuckGo wraps result links as /l/?uddg=<encoded url>."""
    if href.startswith("//"):
        href = "https:" + href
    parts = urllib.parse.urlsplit(href)
    if "duckduckgo.com" in parts.netloc and parts.path.startswith("/l/"):
        target = urllib.parse.parse_qs(parts.query).get("uddg")
        if target:
            return target[0]
    return href


def search_web(args: dict[str, Any]) -> str:
    query = str(args.get("query") or "").strip()
    if not query:
        raise WebError("I need a search phrase.")
    if len(query) > 200:
        raise WebError("That search phrase is too long.")
    key = "search:" + query.lower()
    cached = _cached(key)
    if cached is not None:
        return cached
    # The full HTML page answers 202 without results for a plain client. The
    # lite page answers 200 and keeps the same links and snippets.
    url = "https://lite.duckduckgo.com/lite/?q=" + urllib.parse.quote_plus(query)
    _rate_limit("lite.duckduckgo.com", SEARCH_RATE_LIMIT_SECONDS)
    html = _http_get(url)
    soup = BeautifulSoup(html, "html.parser")
    rows: list[str] = []
    for link in soup.select("a.result-link"):
        title = " ".join(link.get_text(" ", strip=True).split())
        href = _ddg_target(str(link.get("href") or ""))
        if not title or not href.startswith(("http://", "https://")):
            continue
        snippet = ""
        row = link.find_parent("tr")
        if row is not None:
            for sibling in row.find_next_siblings("tr"):
                if sibling.select_one("a.result-link"):
                    break
                cell = sibling.select_one("td.result-snippet")
                if cell is not None:
                    snippet = " ".join(cell.get_text(" ", strip=True).split())
                    break
        rows.append(f"{len(rows) + 1}. {title}\n   {href}\n   {snippet}".rstrip())
        if len(rows) >= SEARCH_RESULTS:
            break
    if not rows:
        return "No results."
    text = "\n".join(rows)
    if len(text) > MAX_SEARCH_CHARS:
        text = text[: MAX_SEARCH_CHARS - 1].rstrip() + "…"
    return _store(key, text)


def _robots_allows(url: str) -> bool:
    parts = urllib.parse.urlsplit(url)
    robots_url = f"{parts.scheme}://{parts.netloc}/robots.txt"
    parser = urllib.robotparser.RobotFileParser()
    try:
        parser.parse(_http_get(robots_url).splitlines())
    except WebError:
        return True  # no robots file, or it could not be read
    return parser.can_fetch(USER_AGENT, url)


def _page_text(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "template", "nav", "footer"]):
        tag.decompose()
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    body = soup.get_text("\n", strip=True)
    lines = [line for line in (part.strip() for part in body.splitlines()) if line]
    text = "\n".join(lines)
    if title:
        if text.startswith(title):
            text = text[len(title):].lstrip("\n")
        text = f"{title}\n{text}" if text else title
    return text


def fetch_page(args: dict[str, Any]) -> str:
    url = validate_url(args.get("url"))
    host = urllib.parse.urlsplit(url).hostname or ""
    resolve_public(host)
    if not _robots_allows(url):
        raise WebError("That site does not allow reading this page.")
    _rate_limit(host)
    html = _http_get(url)
    text = _page_text(html)
    if not text:
        return "The page had no readable text."
    if len(text) > FETCH_LIMIT:
        text = text[: FETCH_LIMIT - 1].rstrip() + "…"
    return text


def _stock_from_yahoo(symbol: str) -> str:
    url = (
        "https://query1.finance.yahoo.com/v8/finance/chart/"
        + urllib.parse.quote(symbol)
        + "?range=1d&interval=1m"
    )
    payload = json.loads(_http_get(url))
    meta = payload["chart"]["result"][0]["meta"]
    price = float(meta["regularMarketPrice"])
    previous = meta.get("chartPreviousClose") or meta.get("previousClose")
    currency = meta.get("currency") or ""
    name = meta.get("symbol") or symbol
    if previous:
        change = (price - float(previous)) / float(previous) * 100.0
        direction = "up" if change >= 0 else "down"
        return f"{name} is {price:.2f} {currency}, {direction} {abs(change):.2f} percent today."
    return f"{name} is {price:.2f} {currency}."


def _stock_from_stooq(symbol: str) -> str:
    ticker = symbol.lower()
    if "." not in ticker and not ticker.startswith("^"):
        ticker = ticker + ".us"
    url = f"https://stooq.com/q/l/?s={urllib.parse.quote(ticker)}&f=sd2t2ohlcv&e=csv"
    rows = list(csv.reader(io.StringIO(_http_get(url))))
    if len(rows) < 2 or len(rows[1]) < 7:
        raise WebError("I couldn't find that stock.")
    close = rows[1][6]
    if close in {"", "N/D"}:
        raise WebError("I couldn't find that stock.")
    return f"{symbol.upper()} closed at {float(close):.2f}."


def stock_price(args: dict[str, Any]) -> str:
    symbol = str(args.get("symbol") or "").strip()
    if not STOCK_SYMBOL.match(symbol):
        raise WebError("That stock symbol looks wrong.")
    key = "stock:" + symbol.upper()
    cached = _cached(key)
    if cached is not None:
        return cached
    _rate_limit("finance.yahoo.com")
    try:
        text = _stock_from_yahoo(symbol)
    except (WebError, KeyError, IndexError, TypeError, ValueError):
        try:
            text = _stock_from_stooq(symbol)
        except (WebError, IndexError, ValueError) as exc:
            raise WebError("I couldn't get that stock price.") from exc
    return _store(key, text)


HANDLERS = {
    "web_search": search_web,
    "web_fetch": fetch_page,
    "get_stock_price": stock_price,
}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "web_search",
        "description": "Search the web for information. Returns a list of result snippets.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query, e.g. remote Python jobs Bangalore"}
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "web_fetch",
        "description": "Fetch and extract main text from a single public page you explicitly name.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Full http/https URL you want summarized"}
            },
            "required": ["url"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_stock_price",
        "description": (
            "Get current stock price and change. Use ^NSEI for Nifty 50, ^BSESN for Sensex, "
            "RELIANCE.NS for Indian stocks."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "Stock symbol, e.g. ^NSEI, RELIANCE.NS, AAPL"}
            },
            "required": ["symbol"],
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
    except WebError as exc:
        return _fail(str(exc))
    except Exception:
        return _fail("Something went wrong. Let me try again.")


def handle_message(message: dict[str, Any]) -> dict[str, Any] | None:
    method = message.get("method")
    request_id = message.get("id")
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": str(message.get("params", {}).get("protocolVersion")
                                        or "2024-11-05"),
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "hippo-web", "version": "1.0"},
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
            return {"jsonrpc": "2.0", "id": request_id, "error": {
                "code": -32602, "message": "arguments must be an object"}}
        return {"jsonrpc": "2.0", "id": request_id, "result": call_tool(name, arguments)}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if request_id is None:
        return None
    return {"jsonrpc": "2.0", "id": request_id, "error": {
        "code": -32601, "message": f"Unknown method {method}"}}


def main() -> None:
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
