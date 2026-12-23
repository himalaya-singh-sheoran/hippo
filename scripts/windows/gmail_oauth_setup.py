#!/usr/bin/env python3
"""Store a Gmail API sign-in token in Windows Credential Manager.

Run it through ``scripts/set-gmail-oauth.ps1``. The client secret JSON comes
from Google Cloud: Credentials -> Create credentials -> OAuth client ID. A
"Desktop app" client is the easy case: Google accepts any loopback port for it.
A "Web application" client works only on one of its registered redirect URIs,
so this script reuses that URI exactly.

The script opens a browser for the Google sign-in, then keeps the token in
Credential Manager (service ``hippo-email-gmail``). Nothing secret is written to
the repository.

This is a file, not ``python -c``: PowerShell removes the inner double quotes
of a one-line ``-c`` argument on Windows, which broke the old script.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit
from hippo_env import get_env

SCOPES = ["https://www.googleapis.com/auth/gmail.send"]
PROFILE_URL = "https://gmail.googleapis.com/gmail/v1/users/me/profile"
SERVICE = "hippo-email-gmail"
# Used when a web client has no loopback redirect URI yet. Register it first.
FALLBACK_PORT = 8791
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _fail(message: str) -> int:
    print(message, file=sys.stderr)
    return 2


def _load_client_secret(path: Path) -> tuple[str, dict]:
    """Return ("installed" or "web", the client settings)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        print(f"Could not read {path}: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    except json.JSONDecodeError as exc:
        print(f"{path} is not valid JSON: {exc.msg}", file=sys.stderr)
        raise SystemExit(2) from exc
    if not isinstance(data, dict):
        print(f"{path} is not an OAuth client secret file.", file=sys.stderr)
        raise SystemExit(2)
    kind = "installed" if isinstance(data.get("installed"), dict) else (
        "web" if isinstance(data.get("web"), dict) else ""
    )
    if not kind:
        print(
            "That JSON is not an OAuth client secret file. Download it again "
            "from Google Cloud: Credentials -> OAuth client ID.",
            file=sys.stderr,
        )
        raise SystemExit(2)
    client = data[kind]
    if not client.get("client_id") or not client.get("client_secret"):
        print(
            "The client JSON has no client_id or client_secret. Download the "
            "client secret again from Google Cloud.",
            file=sys.stderr,
        )
        raise SystemExit(2)
    return kind, client


def _loopback_redirect(client: dict) -> tuple[str, int, bool] | None:
    """The first loopback redirect URI as (host, port, trailing_slash)."""
    for raw in client.get("redirect_uris") or []:
        parts = urlsplit(str(raw).strip())
        if parts.scheme != "http" or (parts.hostname or "").lower() not in LOOPBACK_HOSTS:
            continue
        path = parts.path or ""
        if path not in {"", "/"}:
            # The local server answers only at the root.
            continue
        try:
            port = parts.port or 80
        except ValueError:
            continue
        return (parts.hostname or "localhost"), int(port), path == "/"
    return None


def _sign_in_failure(exc: Exception) -> int:
    text = str(exc).lower()
    if "access_denied" in text or "access blocked" in text:
        return _fail(
            "Google refused the sign-in: this app is still in Testing and this "
            "account is not an approved tester. Open the Google Cloud console: "
            "APIs & Services -> OAuth consent screen -> Audience. Add the exact "
            "Gmail address under Test users, or better, press Publish app (a "
            "Testing app loses this sign-in after 7 days). Then run this script "
            "again, and sign in with that same address; a private browser "
            "window avoids a cached account. After Publish app, Google may show "
            "'Google hasn't verified this app': press Advanced, then the 'Go to' "
            "link for this app (its name is whatever the Google Cloud console "
            "consent screen shows)."
        )
    if "timeout" in text or "timed out" in text:
        return _fail(
            "Google did not send the sign-in back to this computer. If the "
            "browser showed 'Access blocked', read the first line under the "
            "title and fix that in the Google Cloud console (a missing Test "
            "user is the usual cause). Then run this script again."
        )
    return _fail(f"The Google sign-in did not finish: {exc}")


def main() -> int:
    raw_path = get_env("GMAIL_CLIENT_SECRET", "").strip()
    if not raw_path:
        return _fail("Set HIPO_GMAIL_CLIENT_SECRET to the client secret JSON path.")
    secret_path = Path(raw_path).expanduser()
    if not secret_path.is_file():
        return _fail(f"Client secret JSON not found at {secret_path}.")
    kind, client = _load_client_secret(secret_path)

    try:
        import keyring
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError as exc:
        return _fail(f"A package is missing ({exc.name}). Run uv sync first.")

    host, port, trailing_slash = "localhost", 0, True
    if kind == "installed":
        print("Client type: Desktop app. Google accepts this loopback sign-in.")
    else:
        redirect = _loopback_redirect(client)
        if redirect is None:
            return _fail(
                "This is a Web application client with no loopback redirect URI, "
                "so Google will refuse the sign-in with redirect_uri_mismatch. "
                f"Either use a Desktop app client, or add http://localhost:{FALLBACK_PORT}/ "
                "to Authorized redirect URIs on this client and add the same URI "
                "to the JSON, then run this script again."
            )
        host, port, trailing_slash = redirect
        print(
            f"Client type: Web application. Using the registered redirect URI "
            f"http://{host}:{port}{'/' if trailing_slash else ''}."
        )

    flow = InstalledAppFlow.from_client_config({kind: client}, SCOPES)
    print(
        "Sign in with the Gmail account that will send the mail. If Google says "
        "'Access blocked', add that account under OAuth consent screen -> "
        "Audience -> Test users, or publish the app."
    )
    try:
        credentials = flow.run_local_server(
            host=host,
            port=port,
            prompt="consent",
            access_type="offline",
            redirect_uri_trailing_slash=trailing_slash,
            timeout_seconds=300,
            authorization_prompt_message="Open this page to sign in to Gmail: {url}",
            success_message="Gmail sign-in saved. Close this tab and return to Hippo.",
        )
    except OSError as exc:
        return _fail(
            f"Could not open the local sign-in listener on {host}:{port} ({exc}). "
            "Close the program that uses that port, or register another redirect "
            "URI for this client and add it to the JSON."
        )
    except Exception as exc:  # noqa: BLE001 - show the Google error as one line
        return _sign_in_failure(exc)

    if not credentials.refresh_token:
        return _fail(
            "Google did not return a refresh token. Remove the app's access at "
            "myaccount.google.com/permissions and run this script again."
        )

    account = ""
    try:
        request = urllib.request.Request(
            PROFILE_URL, headers={"Authorization": "Bearer " + (credentials.token or "")}
        )
        with urllib.request.urlopen(request, timeout=15) as response:
            profile = json.loads(response.read().decode("utf-8"))
        account = str(profile.get("emailAddress") or "").strip()
    except urllib.error.HTTPError as exc:
        detail = exc.read(600).decode("utf-8", errors="replace")
        if "has not been used in project" in detail.lower() or "it is disabled" in detail.lower():
            found = re.search(
                r"https://console\.developers\.google\.com/apis/api/[^\s\"']+", detail
            )
            link = (
                found.group(0).replace("\\u0026", "&")
                if found
                else "Google Cloud console: APIs and Services, then Library, then Gmail API"
            )
            return _fail(
                "The sign-in worked, but the Gmail API is turned off for this "
                f"Google Cloud project. Turn it on here: {link} Wait one minute, "
                "then run this script again."
            )
        print(f"Could not read the Gmail profile: HTTP {exc.code}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 - the token is still worth keeping
        print(f"Could not read the Gmail profile: {exc}", file=sys.stderr)
    if not account:
        account = str(client.get("client_id") or "gmail").strip()

    try:
        keyring.set_password(SERVICE, account, credentials.to_json())
        stored = keyring.get_credential(SERVICE, None)
    except Exception as exc:  # noqa: BLE001 - keyring backends raise many types
        return _fail(f"Could not save the token in Credential Manager: {exc}")
    if stored is None or stored.username != account or not stored.password:
        return _fail("Could not read the saved token back from Credential Manager.")

    print(f"Saved the Gmail sign-in for {account} (service {SERVICE}).")
    print("Hippo can now send email over HTTPS. Ask it to send the draft again.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
