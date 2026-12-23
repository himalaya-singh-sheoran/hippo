#!/usr/bin/env python3
"""Store the SMTP account and app password in Windows Credential Manager.

Run it through ``scripts/set-email-password.ps1``. The email server reads
service ``hippo-email`` through keyring. Nothing is written to the repository,
the YAML or the SQLite database.

This is a file, not ``python -c``: PowerShell removes the inner double quotes
of a one-line ``-c`` argument on Windows, so the code arrived broken.
"""

from __future__ import annotations

import os
import sys
from hippo_env import get_env

SERVICE = "hippo-email"


def main() -> int:
    address = get_env("EMAIL_ADDRESS", "").strip()
    password = get_env("EMAIL_PASSWORD", "").strip()
    if not address or not password:
        print("Email address and app password are both required.", file=sys.stderr)
        return 2
    try:
        import keyring
    except ImportError:
        print("keyring is missing. Run uv sync first.", file=sys.stderr)
        return 2
    try:
        keyring.set_password(SERVICE, address, password)
        credential = keyring.get_credential(SERVICE, None)
    except Exception as exc:  # noqa: BLE001 - keyring backends raise many types
        print(f"Could not save the credential: {exc}", file=sys.stderr)
        return 2
    if credential is None or credential.username != address:
        print("Could not read the saved credential back.", file=sys.stderr)
        return 2
    print(f"Saved {address} in Windows Credential Manager (service {SERVICE}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
