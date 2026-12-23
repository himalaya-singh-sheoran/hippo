#!/usr/bin/env python3
"""Local browser preview for email drafts.

The email MCP server starts this server inside its own process. It serves one
editable page per draft, with Save and Send buttons, so the user can fix the
address or the wording and send the mail with a click. The page also polls the
draft state, so when the voice agent sends or edits the draft the page shows it.

Security: the server binds 127.0.0.1 only, and every path carries a random
token that a page on another site cannot guess. Nothing is sent until a person
or the agent presses a button or calls the send tool.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import urlsplit

HOST = "127.0.0.1"
MAX_REQUEST_BYTES = 200_000

logger = logging.getLogger("hippo.email.preview")

Draft = dict[str, Any]
GetDraft = Callable[[str], "Draft | None"]
SaveDraft = Callable[[str, str, str, str], Draft]
SendDraft = Callable[[str], dict[str, Any]]

PAGE_PATH = re.compile(r"^/p/([A-Za-z0-9_-]+)/draft/([A-Za-z0-9]+)$")
API_PATH = re.compile(r"^/p/([A-Za-z0-9_-]+)/api/draft/([A-Za-z0-9]+)$")
SEND_PATH = re.compile(r"^/p/([A-Za-z0-9_-]+)/api/draft/([A-Za-z0-9]+)/send$")

_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Hippo email preview</title>
<style>
  :root { color-scheme: light dark; }
  body { font-family: system-ui, "Segoe UI", sans-serif; margin: 0; padding: 24px;
         background: #f5f6f8; color: #1b1d21; }
  main { max-width: 760px; margin: 0 auto; background: #fff; border-radius: 12px;
         padding: 24px 28px 28px; box-shadow: 0 2px 14px rgba(0,0,0,.08); }
  h1 { font-size: 18px; margin: 0 0 4px; }
  p.hint { margin: 0 0 20px; color: #5a606b; font-size: 13px; }
  label { display: block; font-size: 12px; font-weight: 600; color: #5a606b;
          text-transform: uppercase; letter-spacing: .04em; margin: 14px 0 6px; }
  input, textarea { width: 100%; box-sizing: border-box; font: inherit; padding: 10px 12px;
                    border: 1px solid #ccd2da; border-radius: 8px; background: #fff; color: inherit; }
  textarea { min-height: 260px; resize: vertical; line-height: 1.5; }
  .row { display: flex; gap: 10px; align-items: center; margin-top: 20px; flex-wrap: wrap; }
  button { font: inherit; font-weight: 600; padding: 10px 18px; border-radius: 8px;
           border: 1px solid #ccd2da; background: #fff; cursor: pointer; }
  button.primary { background: #1f6feb; border-color: #1f6feb; color: #fff; }
  button:disabled { opacity: .55; cursor: not-allowed; }
  #status { margin-left: auto; font-size: 13px; color: #5a606b; }
  #status.error { color: #b42318; }
  #status.ok { color: #1a7f37; }
</style>
</head>
<body>
<main>
  <h1>Email draft</h1>
  <p class="hint">Edit the mail, then press Send. Hippo sees the result. The voice agent can also send this draft.</p>
  <label for="to">To</label>
  <input id="to" autocomplete="off" spellcheck="false">
  <label for="subject">Subject</label>
  <input id="subject" autocomplete="off">
  <label for="body">Message</label>
  <textarea id="body"></textarea>
  <div class="row">
    <button class="primary" id="send">Send</button>
    <button id="save">Save draft</button>
    <span id="status"></span>
  </div>
</main>
<script>
const draft = __DRAFT_JSON__;
const base = "/p/__TOKEN__/api/draft/__DRAFT_ID__";
const to = document.getElementById("to");
const subject = document.getElementById("subject");
const body = document.getElementById("body");
const statusLine = document.getElementById("status");
const sendButton = document.getElementById("send");
const saveButton = document.getElementById("save");
let busy = false;
let sent = draft.status === "sent";

to.value = draft.to || "";
subject.value = draft.subject || "";
body.value = draft.body || "";

function setStatus(text, kind) {
  statusLine.textContent = text || "";
  statusLine.className = kind || "";
}

function lockPage() {
  sent = true;
  sendButton.disabled = true;
  saveButton.disabled = true;
  to.disabled = true;
  subject.disabled = true;
  body.disabled = true;
}

async function request(url, options) {
  const response = await fetch(url, options || {});
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error(payload.error || "The request failed.");
  }
  return payload;
}

async function saveDraft() {
  if (busy || sent) return null;
  busy = true;
  setStatus("Saving...");
  try {
    const payload = await request(base, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({to: to.value, subject: subject.value, body: body.value}),
    });
    setStatus("Saved.", "ok");
    return payload;
  } catch (error) {
    setStatus(error.message, "error");
    return null;
  } finally {
    busy = false;
  }
}

saveButton.addEventListener("click", saveDraft);

sendButton.addEventListener("click", async () => {
  if (busy || sent) return;
  const saved = await saveDraft();
  if (saved === null) return;
  busy = true;
  sendButton.disabled = true;
  setStatus("Sending...");
  try {
    const payload = await request(base + "/send", {method: "POST"});
    setStatus(payload.message || "Sent.", "ok");
    lockPage();
  } catch (error) {
    setStatus(error.message, "error");
    sendButton.disabled = false;
  } finally {
    busy = false;
  }
});

async function refresh() {
  if (busy) return;
  try {
    const payload = await request(base);
    if (payload.status === "sent") {
      setStatus(payload.sent_by === "agent"
        ? "Hippo sent this mail. It is done."
        : "Sent. It is done.", "ok");
      lockPage();
    } else if (payload.last_error && !sent) {
      setStatus(payload.last_error, "error");
    }
  } catch (error) {
    setStatus(error.message, "error");
  }
}

setInterval(refresh, 2500);
if (sent) {
  setStatus("This draft was already sent.", "ok");
  lockPage();
}
</script>
</body>
</html>
"""


def _page(draft: Draft, token: str) -> bytes:
    payload = json.dumps(
        {
            "id": draft.get("id"),
            "to": draft.get("to"),
            "subject": draft.get("subject"),
            "body": draft.get("body"),
            "status": draft.get("status"),
            "sent_by": draft.get("sent_by"),
            "last_error": draft.get("last_error"),
        },
        ensure_ascii=False,
    ).replace("<", "\\u003c")
    html = (
        _PAGE.replace("__DRAFT_JSON__", payload)
        .replace("__TOKEN__", token)
        .replace("__DRAFT_ID__", str(draft.get("id") or ""))
    )
    return html.encode("utf-8")


class _Handler(BaseHTTPRequestHandler):
    server_version = "HippoEmailPreview/1.0"
    protocol_version = "HTTP/1.1"

    @property
    def owner(self) -> "PreviewServer":
        return getattr(self.server, "owner")

    def log_message(self, fmt: str, *args: Any) -> None:
        logger.debug("%s - %s", self.address_string(), fmt % args)

    # -- helpers ----------------------------------------------------------
    def _send(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
        self.send_response(int(status))
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _error(self, status: HTTPStatus, message: str) -> None:
        self._json(status, {"ok": False, "error": message})

    def _read_json(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        if length <= 0 or length > MAX_REQUEST_BYTES:
            return {}
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {}
        return payload if isinstance(payload, dict) else {}

    def _authorised(self, token: str) -> bool:
        return secrets.compare_digest(token, self.owner.token)

    # -- routes -----------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802 (BaseHTTPRequestHandler API)
        path = urlsplit(self.path).path
        match = PAGE_PATH.match(path)
        if match:
            token, message_id = match.groups()
            if not self._authorised(token):
                self._error(HTTPStatus.FORBIDDEN, "Bad preview link.")
                return
            draft = self.owner.get_draft(message_id)
            if draft is None:
                self._send(HTTPStatus.NOT_FOUND, b"No such draft.", "text/plain; charset=utf-8")
                return
            self._send(HTTPStatus.OK, _page(draft, token), "text/html; charset=utf-8")
            return
        match = API_PATH.match(path)
        if match:
            token, message_id = match.groups()
            if not self._authorised(token):
                self._error(HTTPStatus.FORBIDDEN, "Bad preview link.")
                return
            draft = self.owner.get_draft(message_id)
            if draft is None:
                self._error(HTTPStatus.NOT_FOUND, "I couldn't find that draft.")
                return
            self._json(HTTPStatus.OK, draft)
            return
        self._error(HTTPStatus.NOT_FOUND, "Not found.")

    def do_POST(self) -> None:  # noqa: N802 (BaseHTTPRequestHandler API)
        path = urlsplit(self.path).path
        match = SEND_PATH.match(path)
        if match:
            token, message_id = match.groups()
            if not self._authorised(token):
                self._error(HTTPStatus.FORBIDDEN, "Bad preview link.")
                return
            result = self.owner.send_draft(message_id)
            if result.get("ok"):
                self._json(HTTPStatus.OK, {"ok": True, "message": result.get("message") or "Sent."})
            else:
                self._error(HTTPStatus.BAD_REQUEST, str(result.get("message") or "The send failed."))
            return
        match = API_PATH.match(path)
        if match:
            token, message_id = match.groups()
            if not self._authorised(token):
                self._error(HTTPStatus.FORBIDDEN, "Bad preview link.")
                return
            payload = self._read_json()
            try:
                draft = self.owner.save_draft(
                    message_id,
                    str(payload.get("to") or ""),
                    str(payload.get("subject") or ""),
                    str(payload.get("body") or ""),
                )
            except ValueError as exc:
                self._error(HTTPStatus.BAD_REQUEST, str(exc))
                return
            self._json(HTTPStatus.OK, draft)
            return
        self._error(HTTPStatus.NOT_FOUND, "Not found.")


class PreviewServer:
    """One loopback HTTP server that serves the draft pages.

    ``get_draft``, ``save_draft`` and ``send_draft`` come from the email
    server, so this module holds no database code.
    """

    def __init__(
        self,
        *,
        get_draft: GetDraft,
        save_draft: SaveDraft,
        send_draft: SendDraft,
        port: int = 8765,
    ) -> None:
        self.get_draft = get_draft
        self.save_draft = save_draft
        self.send_draft = send_draft
        self.token = secrets.token_urlsafe(18)
        self.port = 0
        self._requested_port = int(port) if isinstance(port, int) and port > 0 else 0
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return self._server is not None

    def start(self) -> int:
        """Start the server on the configured port, else any free port."""
        if self._server is not None:
            return self.port
        errors: list[str] = []
        for candidate in (self._requested_port, 0):
            try:
                server = ThreadingHTTPServer((HOST, candidate), _Handler)
            except OSError as exc:
                errors.append(str(exc))
                continue
            server.daemon_threads = True
            server.owner = self  # type: ignore[attr-defined]
            self._server = server
            self.port = int(server.server_address[1])
            break
        if self._server is None:
            raise OSError("Could not start the email preview: " + "; ".join(errors))
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="email-preview", daemon=True
        )
        self._thread.start()
        logger.info("Email preview listening on http://%s:%s", HOST, self.port)
        return self.port

    def url(self, message_id: str) -> str:
        self.start()
        return f"http://{HOST}:{self.port}/p/{self.token}/draft/{message_id}"

    def stop(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            try:
                server.shutdown()
            except Exception:  # noqa: BLE001 - shutdown must never raise
                logger.debug("The email preview did not shut down cleanly")
            try:
                server.server_close()
            except Exception:  # noqa: BLE001
                logger.debug("The email preview socket did not close cleanly")
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=2)
