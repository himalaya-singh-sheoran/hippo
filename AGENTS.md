# Hippo — local voice assistant

Fully local voice + tools assistant: PySide6 desktop GUI, a tuned
speech-to-speech pipeline (VAD→STT→LLM→TTS, voice server :8770) and stdio
MCP tool servers. The LLM is bring-your-own: any OpenAI-compatible endpoint
(local llama.cpp/Ollama/vLLM or a cloud API). Everything runs on loopback.

## Commands

From the repo root. Always use the venv python: `.venv\Scripts\python.exe`
(Windows) or `.venv/bin/python` (Linux/macOS).

| Task | Command |
|---|---|
| Install dependencies (once) | `uv sync --python 3.11` |
| Start the voice server | `.\scripts\start-hippo.ps1` (needs STT/TTS/LLM up first) |
| Start STT / TTS | `.\scripts\start-stt.ps1` / `.\scripts\start-tts.ps1` |
| Download models | `scripts\download-parakeet.ps1`, `scripts\download-goonj.ps1`, `scripts\download-cue.ps1` |
| Stop everything | `.\scripts\stop-all.ps1` |
| Run one test | `.venv\Scripts\python.exe tests\test_<area>.py` |
| Config gate (hippo.yaml + voice-client schema) | `.venv\Scripts\python.exe scripts\verify_config.py` |
| Python compile check | `.venv\Scripts\python.exe -m compileall -q orchestrator mcp_servers hippo_gui` |
| Latency benchmark | `.venv\Scripts\python.exe scripts\benchmark.py` |

Tests are standalone scripts — there is no pytest in the venv. Never run
`tests/live_voice/*` unless asked: they need a microphone and a live voice
client.

## Map

| Topic | Where |
|---|---|
| Agent runtime, tool registry/link, MCP client, sessions | `orchestrator/` |
| Voice tool wiring, spoken approvals, macros, job notices | `orchestrator/voice_tools.py` |
| Skill packages (`SKILL.md`), starter seeding | `orchestrator/skills.py`, `skills/`, `mcp_servers/skills_server.py` |
| Stdio MCP tool servers (one per domain) | `mcp_servers/` |
| Voice pipeline — vendored fork of huggingface/speech-to-speech | `vendor/speech-to-speech/` |
| Desktop GUI (PySide6) + in-process engine | `hippo_gui/` |
| Pipeline, models, tools, MCP server config | `configs/hippo.yaml` |
| Service start/stop scripts (Windows; `scripts/windows/` for extras) | `scripts/` |
| Architecture, features | `docs/ARCHITECTURE.md`, `docs/FEATURES.md` |

## Invariants (the code cannot tell you these)

- The voice server port must stay **8770**; a clash leaves the GUI on
  "Reconnecting..." forever with no error.
- The LLM is configured only through `blocks.llm.settings` in
  `configs/hippo.yaml` (`responses_api_base_url` / `responses_api_api_key` /
  `model_name`); both `chat-completions` and `responses-api` backends share
  these keys. Hippo never starts or bundles an LLM server — the user points
  it at their own OpenAI-compatible endpoint.
- Tests point `HIPO_*` env vars at temp files — keep it that way; tests must
  never touch the real `data/hippo.db`.
- Secrets (API keys, email credentials) live in Windows DPAPI / Credential
  Manager. Never put keys in `configs/`, logs, or committed files.
- `data/`, `logs/`, `models/`, `.venv/` are gitignored runtime state — do
  not commit them.

## Boundaries

- Never: weaken mandatory approval gates (`web_fetch`, `send_email`, file
  writes, `browser_click`/`browser_type`, vault, git write ops,
  `sandbox_run`, `screen_ocr`, `clipboard_set`); commit secrets.
- Keep changes to `vendor/speech-to-speech/` minimal and explained; it is a
  pinned fork, not upstream.
- Ask the user first: `pyproject.toml` dependency pins (torch CUDA, the
  vendored s2s, the cue git rev); anything under `vendor/speech-to-speech/`.

## Verification tiers

| Change | Run | Done means |
|---|---|---|
| Docs only | — | Text accurate, no stale references |
| `orchestrator/` / `mcp_servers/` code | compileall + the relevant `tests/test_<area>.py` | All pass |
| `configs/hippo.yaml` | `verify_config.py`, then restart the services | Gate passes, stack healthy |
| `hippo_gui/` | compileall + `test_progress_ui.py` / `test_attachments.py` as relevant; launch the GUI | GUI opens, no errors in `logs\hippo-gui*.log` |

Any change is done when its tier passes **and** the docs describing the
behavior were updated in the same change.