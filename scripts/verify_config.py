#!/usr/bin/env python3
"""Verify configs/hippo.yaml has all required sections and valid YAML."""

import yaml
from pathlib import Path

CONFIG_PATH = Path(__file__).resolve().parents[1] / "configs" / "hippo.yaml"

REQUIRED_SECTIONS = [
    "schema_version",
    "models",
    "runtime",
    "blocks",
    "pipelines",
    "tools",
    "mcp_servers",
    "background_jobs",
]

REQUIRED_TOOLS = [
    "filesystem",
    "windows_apps",
    "web",
    "email",
    "background_jobs",
]

REQUIRED_MCP_SERVERS = [
    "filesystem",
    "windows_apps",
    "web_search",
    "email",
    "jobs",
]


def main() -> int:
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        config = yaml.safe_load(f)

    print("[OK] YAML parses correctly")

    # Check top-level sections
    missing = [s for s in REQUIRED_SECTIONS if s not in config]
    if missing:
        print(f"✗ Missing top-level sections: {missing}")
        return 1
    print("[OK] All top-level sections present")

    # Check tools subsections
    tools = config.get("tools", {})
    missing_tools = [t for t in REQUIRED_TOOLS if t not in tools]
    if missing_tools:
        print(f"✗ Missing tools sections: {missing_tools}")
        return 1
    print("[OK] All tools sections present")

    # Check filesystem roots
    fs_roots = tools.get("filesystem", {}).get("roots", [])
    if not fs_roots:
        print("✗ filesystem.roots is empty")
        return 1
    print(f"[OK] filesystem.roots: {fs_roots}")

    # Check windows_apps allowlist
    app_allowlist = tools.get("windows_apps", {}).get("allowlist", [])
    if not app_allowlist:
        print("✗ windows_apps.allowlist is empty")
        return 1
    print(f"[OK] windows_apps.allowlist: {app_allowlist}")

    # Check MCP servers
    mcp = config.get("mcp_servers", {})
    missing_mcp = [s for s in REQUIRED_MCP_SERVERS if s not in mcp]
    if missing_mcp:
        print(f"✗ Missing MCP servers: {missing_mcp}")
        return 1
    print("[OK] All MCP servers configured")

    # Check background_jobs
    bg = config.get("background_jobs", {})
    if not bg:
        print("✗ background_jobs section missing")
        return 1
    print("[OK] background_jobs section present")

    # Check Cue config present
    client = config.get("runtime", {}).get("client", {})
    cue_keys = ["cue_enabled", "cue_model_dir", "cue_stop_p", "cue_hold", "cue_cooldown_ms",
                "cue_pause_auto_resume_ms", "cue_false_stop_ms", "cue_pause_fade_ms"]
    missing_cue = [k for k in cue_keys if k not in client]
    if missing_cue:
        print(f"⚠ Missing Cue config keys: {missing_cue}")
    else:
        print("[OK] Cue config complete")

    # Run the same schema check that the voice client uses at startup.
    try:
        from speech_to_speech.config import ConfigurationError, load_config, validate_config
    except ImportError as exc:
        print(f"✗ Cannot import speech_to_speech.config: {exc}")
        return 1
    try:
        validate_config(load_config(CONFIG_PATH))
    except ConfigurationError as exc:
        print(f"✗ Voice client config error: {exc}")
        return 1
    print("[OK] Voice client config schema valid")

    print("\n[OK] Config verification passed!")
    return 0


if __name__ == "__main__":
    exit(main())