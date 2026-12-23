# Hippo — Local Voice Assistant

A fully local voice + tools assistant for your desktop. Hippo runs a tuned
speech-to-speech pipeline (VAD → STT → LLM → TTS) with a PySide6 desktop GUI,
stdio MCP tool servers, and a bring-your-own-LLM design that works with any
OpenAI-compatible endpoint.

Everything runs on loopback. No cloud dependency unless you choose one.

## Features

- **Voice conversation** — speak naturally; Hippo listens, thinks, and speaks back
- **Barge-in** — say "stop" or start talking to interrupt mid-answer (powered by [Cue](https://github.com/IOTEverythin/cue))
- **Bring your own LLM** — point at llama.cpp, Ollama, vLLM, OpenAI, Groq, Together, or any OpenAI-compatible endpoint
- **Tool use via MCP** — filesystem, web search, email drafts, browser automation, git, clipboard, vault, and more
- **Desktop GUI** — PySide6 window with settings, model connections, pipeline config, and chat
- **Background jobs** — long-running tasks (web search, job matching) run asynchronously
- **Knowledge & memory** — local notes search (SQLite FTS5), pinned facts, expense tracking

## Architecture

```
┌─────────────┐     ┌──────────────┐     ┌─────────────┐     ┌─────────────┐
│  Microphone │────▶│  VAD (Silero)│────▶│  STT (:8090)│────▶│  LLM (:8080)│
└─────────────┘     └──────────────┘     └─────────────┘     └──────┬──────┘
                                                                     │
┌─────────────┐     ┌──────────────┐     ┌─────────────┐            │
│   Speaker   │◀────│  TTS (:8091) │◀────│  Response   │◀───────────┘
└─────────────┘     └──────────────┘     └─────────────┘

Voice server (:8770) orchestrates the pipeline via OpenAI Realtime protocol.
Desktop GUI (PySide6) connects to the voice server over WebSocket.
MCP tool servers run as stdio subprocesses managed by the orchestrator.
```

| Component | Where |
|---|---|
| Agent runtime, tool registry, MCP client | `orchestrator/` |
| Stdio MCP tool servers | `mcp_servers/` |
| Desktop GUI (PySide6) | `hippo_gui/` |
| Voice pipeline (vendored fork) | `vendor/speech-to-speech/` |
| Config | `configs/hippo.yaml` |
| Setup/start scripts | `scripts/` |

## Requirements

- **Python 3.11** (3.12 works; 3.13+ not tested)
- **[uv](https://docs.astral.sh/uv/)** for dependency management
- **Windows 10/11** (primary target; Linux/macOS support is partial)
- **GPU optional** — CUDA speeds up the Cue barge-in gate; CPU works but is slower

## Quick Start

### 1. Install dependencies

```powershell
uv sync --python 3.11
```

### 2. Download models

```powershell
# STT (Parakeet, ~500 MB)
.\scripts\download-parakeet.ps1

# TTS (goonj/Kokoro, ~320 MB)
.\scripts\download-goonj.ps1

# Cue barge-in gate (~200 MB)
.\scripts\download-cue.ps1

# Offline NLTK data (required for sentence tokenization)
.\scripts\prepare-offline.ps1
```

### 3. Set up an LLM

Hippo needs an OpenAI-compatible chat endpoint. The simplest option is
[llama.cpp](https://github.com/ggml-org/llama.cpp) with a GGUF model:

```powershell
# Example: start llama-server with a Qwen model
llama-server.exe --model models\qwen35-4b\Qwen3.5-4B-UD-Q4_K_XL.gguf `
  --ctx-size 8192 --n-predict 512 --no-mmproj --n-gpu-layers 99 `
  --alias local-qwen35-4b --host 127.0.0.1 --port 8080 --parallel 1 `
  --reasoning off
```

Or use Ollama, vLLM, or a cloud API. See [Configuration](#configuration) below.

### 4. Start everything

```powershell
.\start.ps1
```

One command starts the STT server (:8090) and the TTS server (:8091), waits
for them, then launches the desktop GUI (which starts the voice server on
:8770 itself). From cmd: `powershell -ExecutionPolicy Bypass -File start.ps1`.

Prefer running the pieces yourself? Use `scripts\start-stt.ps1`,
`scripts\start-tts.ps1` and `scripts\start-hippo.ps1` in separate terminals.
The GUI connects to the voice server on :8770 and starts listening.

## Configuration

All settings live in `configs/hippo.yaml`. The most important section is
`blocks.llm.settings`:

```yaml
blocks:
  llm:
    kind: llm
    backend: chat-completions   # or "responses-api"
    settings:
      model_name: local-qwen35-4b          # must match your server's model name
      responses_api_base_url: http://127.0.0.1:8080/v1  # any OpenAI-compatible endpoint
      responses_api_api_key: ""            # leave empty for local servers
      responses_api_stream: true
```

### Supported LLM backends

| Endpoint | `backend` | `base_url` example |
|---|---|---|
| llama.cpp | `chat-completions` | `http://127.0.0.1:8080/v1` |
| Ollama | `chat-completions` | `http://127.0.0.1:11434/v1` |
| vLLM | `chat-completions` | `http://127.0.0.1:8000/v1` |
| OpenAI | `chat-completions` | `https://api.openai.com/v1` |
| Groq | `chat-completions` | `https://api.groq.com/openai/v1` |
| Together | `chat-completions` | `https://api.together.xyz/v1` |

### Verify your config

```powershell
.\.venv\Scripts\python.exe scripts\verify_config.py
```

## MCP Tool Servers

Hippo ships with 17 stdio MCP servers. Each runs as a subprocess and exposes
tools to the voice agent:

| Server | Domain | Notes |
|---|---|---|
| `filesystem` | File read/write | Approval-gated writes |
| `windows_apps` | Launch apps | Windows only |
| `web_search` | Web search | Requires search API key |
| `email` | Draft/send email | Gmail OAuth or SMTP |
| `jobs` | Background jobs | Local queue |
| `job_hunt` | Job search | Multiple portals |
| `knowledge` | Notes search | SQLite FTS5 |
| `expenses` | Expense log | Local SQLite |
| `assistant` | Personalization | Profile & hints |
| `documents` | File extraction | PDF, DOCX, OCR |
| `clipboard` | Clipboard history | Local SQLite |
| `git` | Git operations | Read + approval-gated writes |
| `sandbox` | Python snippets | Restricted subprocess |
| `vault` | Secret storage | DPAPI-encrypted |
| `macros` | Tool macros | Named step lists |
| `skills` | Skill packages | SKILL.md workflows |
| `browser` | Chrome automation | CDP, approval-gated clicks |

Enable/disable servers in `configs/hippo.yaml` under `mcp_servers`.

## Testing

Tests are standalone scripts (no pytest):

```powershell
# Run individual tests
.\.venv\Scripts\python.exe tests\test_context_manager.py
.\.venv\Scripts\python.exe tests\test_filesystem_server.py
.\.venv\Scripts\python.exe tests\test_skills.py

# Compile check
.\.venv\Scripts\python.exe -m compileall -q orchestrator mcp_servers hippo_gui

# Config validation
.\.venv\Scripts\python.exe scripts\verify_config.py
```

Tests in `tests/live_voice/` require a microphone and a running voice client.

## Project Structure

```
hippo/
├── orchestrator/       # Agent runtime, tool registry, MCP client
├── mcp_servers/        # Stdio MCP tool servers (one per domain)
├── hippo_gui/          # PySide6 desktop GUI
├── vendor/
│   └── speech-to-speech/  # Vendored voice pipeline fork
├── configs/
│   └── hippo.yaml      # Main configuration
├── scripts/            # Setup, start/stop, download, benchmark scripts
├── skills/             # Bundled skill packages (docx, pdf, pptx, xlsx)
├── tests/              # Standalone test scripts
├── docs/               # Architecture and feature docs
└── pyproject.toml      # Dependencies (managed by uv)
```

## License

Apache-2.0. See [LICENSE](LICENSE).

The vendored `vendor/speech-to-speech/` is a fork of
[huggingface/speech-to-speech](https://github.com/huggingface/speech-to-speech)
(Apache-2.0) with local patches for the Cue gate and barge-in tuning.

<tool_call>
Now update the todo list and do a final verification pass. Let me also update the AGENTS.md for the public repo.
</think>

<tool_call>

Now let me update the AGENTS.md for the public repo and do a final compile check:
</think>

<tool_call>
Now update AGENTS.md for the public repo and run a final compile check:
</think>

<tool_call>
Now update AGENTS.md for the public repo:
</think>

<tool_call>
Now update AGENTS.md for the public repo:
</think>
