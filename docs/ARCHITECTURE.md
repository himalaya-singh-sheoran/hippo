# Hippo — Architecture

How the system is put together — processes, ports, data flow, security
boundaries, and where each responsibility lives.

---

## 1. What Hippo is

Hippo is a fully local voice assistant. Speech recognition and speech
synthesis run on loopback; the language model is bring-your-own — any
OpenAI-compatible chat endpoint (a local llama.cpp/Ollama/vLLM server, or a
cloud API with an optional key). Two ways to talk to it:

- a **native desktop GUI** (PySide6) that speaks through the Realtime voice
  pipeline and also supports typed chat in-process;
- an optional **terminal voice client** for the same pipeline
  (`speech-to-speech local`).

Tools run as local **stdio MCP servers**. Nothing in the runtime calls a
hosted service unless you deliberately configure a remote model endpoint.

---

## 2. System overview

```text
┌───────────────────────────── FRONT END ───────────────────────────────┐
│  Desktop GUI (PySide6, pythonw)                                       │
│  hippo_gui/window.py · hippo_gui/engine.py (voice thread)             │
│           │                                                           │
└───────────┼───────────────────────────────────────────────────────────┘
            │ WebSocket (loopback)
            ▼
┌──────────────────────────────────────────────────────────────────────┐
│ Voice Realtime server (:8770)                                        │
│ vendor/speech-to-speech                                              │
│ VAD → Smart Turn → STT → LLM → TTS · Cue gate · AEC · barge-in       │
└──────────────┬───────────────────────────────────────────────────────┘
               │
               ▼
┌──────────────────────────────────────────────────────────────────────┐
│                      ORCHESTRATOR (orchestrator/)                    │
│  agent_runtime.py · tool_link.py · tool_registry.py                  │
│  tool_settings.py · tool_cancel.py · guardrails.py · mcp_client.py   │
│  session_store.py · background_jobs.py · preferences.py              │
│  model_connections.py · model_providers.py · model_manager.py        │
│  integrations.py · subagent.py · macros.py · skills.py · voice_tools │
└───────────────┬──────────────────────────────────────────────────────┘
                │ stdio (MCP protocol)
                ▼
┌──────────────────────────────────────────────────────────────────────┐
│                      MCP SERVERS (mcp_servers/)                      │
│  filesystem · windows_apps · web_search · email · jobs · job_hunt    │
│  knowledge · expenses · assistant · documents · clipboard · git      │
│  sandbox · vault · macros · skills · browser (CDP)                   │
└──────────────────────────────────────────────────────────────────────┘

┌──────────────────────────────────────────────────────────────────────┐
│                  LOCAL / EXTERNAL MODEL SERVICES                     │
│  LLM: your OpenAI-compatible endpoint, e.g.                          │
│       llama.cpp :8080 · Ollama :11434 · a cloud /v1 API              │
│  Parakeet STT :8090 · goonj TTS :8091 · Chrome CDP :9222 (optional)  │
└──────────────────────────────────────────────────────────────────────┘
```

---

## 3. Processes and ports

| Port | Process | Module | Role |
|------|---------|--------|------|
| 8770 | Voice Realtime server | vendored `speech-to-speech` | WebSocket `ws://127.0.0.1:8770/v1/realtime`. Owns the VAD→STT→LLM→TTS pipeline |
| 8090 | Parakeet STT adapter | `scripts/hippo_stt_server.py` | OpenAI-compatible `/v1/audio/transcriptions` |
| 8091 | goonj TTS adapter | `scripts/hippo_tts_server.py` | OpenAI-compatible `/v1/audio/speech`, PCM |
| 8080 (example) | Your LLM server | llama.cpp / Ollama / vLLM / cloud | OpenAI-compatible `/v1/chat/completions` (and `/v1/responses` for llama.cpp) |
| 9222 | Chrome DevTools Protocol | `scripts/start-browser.ps1` | Debug Chrome for the browser tools |

MCP servers hold **no ports**. They are stdio child processes of whichever
host owns the tool registry (the voice server for the voice path, the GUI
backend for typed chat).

`runtime.server.port: 8770` in `configs/hippo.yaml` is deliberate: without
the explicit voice port the server can fall back to another port, fail to
bind, and leave the desktop GUI stuck on "Reconnecting...".

---

## 4. The desktop GUI (`hippo_gui/`)

A PySide6 window run under `pythonw` (no console). It reuses the tuned voice
pipeline rather than rewriting audio capture:

- `engine.py` starts `speech-to-speech serve --file configs/hippo.yaml` as
  a hidden subprocess (the :8770 server) and runs the audio client in a
  worker thread; events cross into the UI thread only as Qt signals.
- Tool events (permission cards, trace rows) flow from
  `voice_tools.HippoToolExecutor` through an event sink installed by the
  Realtime client.
- Spoken filler cues: `orchestrator/filler_audio.py` runs inside the tool
  executor (parent process, via vendor hooks `set_playback`, `on_client_event`
  and `on_muted`). It pre-renders cue PCM from the local TTS endpoint into
  `data/filler_cache/<model>_<voice>_<speed>/` and retries synthesis in the
  background (throttled) while cues are missing, so a late-booting TTS server
  recovers mid-session. At most three cues play per slow turn on a separate
  `PlaybackBuffer` filler track that is only written while no assistant audio
  is buffered or playing: two ambient cues (the generic thinking cue and the
  follow-up check-in, cooldown-spaced) plus one tool narration. The narration
  is built from the tool call itself (`web_search`/`kb_search` queries become
  "Searching the web for …"), synthesised on the spot through the same TTS
  endpoint and disk-cached; the cached domain cue is the fallback when
  synthesis is slow (past `NARRATION_FALLBACK_MS`) or fails, and the generic
  timer is re-armed after the fallback deadline so it can never grab the slot
  first and block the specific cue via the cooldown. Barge-in, mute,
  approvals, session switch and stop cancel cues through `ToolCanceller`
  hooks with a short fade; assistant `append()` drops the track at once so
  the two never overlap, and `play_filler` rejects cues that arrive after
  answer audio has started (they would otherwise resurface in a streaming
  gap). The same module logs one count-only `turn_timing` line per voice
  turn; narration text is never logged, stored or sent anywhere.
- Live activity: `hippo_gui/progress.py` maps engine events
  (`EngineStepTracker`) onto one `ActivityTraceWidget` per user turn, placed
  directly above that turn's reply in the chat transcript. A completed
  `response_done` that made a tool call keeps the same trace open for the
  follow-up round; only the final response closes and collapses it unless the
  user pinned it open. Internal `mcplink` lookup calls and trivial thinking
  rows are skipped, a turn whose only call was a hidden lookup keeps its
  follow-up as `Thinking`, a real tool round shows as `Reviewing results`,
  running tool rows use labels like `Searching web for “query”`, and step details
  size to their text (lines × line height plus padding) while capped by
  `max_detail_height`; step details animate with `maximumHeight` and reset to
  `QWIDGETSIZE_MAX` so nested payloads can grow.
- Typed chat runs in-process through `backend.py`, which talks to the
  orchestrator modules directly (no HTTP server, no API token): sessions via
  `session_store`, model streaming via `model_providers` (chat completions),
  tools via `tool_link` + `tool_registry`.
- Settings overlay: General, Models, Pipeline, Tools, Skills, Memory,
  System, Integrations, Engine, About (`hippo_gui/settings.py`). The
  Pipeline panel edits the voice stages in `configs/hippo.yaml` (comment
  preserving, atomic write via `orchestrator/pipeline_config.py`) and can
  restart the voice server.
- A status banner under the tab bar shows the last engine error and the
  recovery step on error, disconnect, or reconnect.
- Engine recovery: bounded auto-reconnect when the server closes the
  WebSocket, and bounded restart of a failed voice-server start; New chat /
  Apply & Restart retry on demand.

---

## 5. The voice pipeline

```text
Microphone (16 kHz, echo cancellation)
    │
    ▼
Silero VAD  ── speech threshold, min silence/speech, barge-in bars
    ▼
Smart Turn  ── predicts turn end instead of waiting on silence
    ▼
STT (:8090)  ── Parakeet TDT via sherpa-onnx (default)
    ▼
LLM (your endpoint, configured in blocks.llm)
    │  tools: tool-link catalogue, spoken approvals
    ▼
TTS (:8091)  ── goonj/Kokoro; first sentence flushed as soon as it completes
    ▼
Speaker + played-text tracker
    │
    ▼
Cue gate (while Hippo speaks) ── STOP / PAUSE / RESPOND every 40 ms
```

All thresholds, timings, and endpoint URLs live in `configs/hippo.yaml`
(`blocks` + `runtime.client`).

### Key behaviours

- **Barge-in runs on server VAD** (`interrupt_response: true`). The client
  always forwards microphone audio even with the Cue gate on — holding it
  back meant the server never heard "stop" and the answer kept playing.
- **Heard-audio truncation**: the client reports playback progress; on a
  barge-in cancel the server keeps only the heard part of the assistant
  turn, cut on a word boundary. A turn with a pending tool call is dropped
  whole.
- **Spoken filler cues**: after `filler_delay_ms` of silence (or when a real
  tool starts) the client may play a short cue from a separate filler track,
  and a tool call is narrated specifically ("Searching the web for …") with
  the cached domain cue as fallback. A turn plays at most two ambient cues
  plus one tool narration; a slow first pass can no longer burn the slot a
  late tool cue needs. A cue stops on the first real audio chunk, a barge-in,
  mute, approval prompt or disconnect. Cues are never sent to the server,
  chat history or the prompt; TTS failure stays silent and is retried in the
  background while cues are missing.
- **Rolling compaction**: the voice path compacts history every `chat_size`
  turns using the vendor compactor.
- **Provider failure fallback**: an LLM timeout or error ends the turn and
  speaks a short fallback line rather than hanging the loop.

---

## 6. The tool layer

### 6.1 One schema in, many tools

The model receives a single function schema, **`tool-link`**, and discovers
everything else on demand:

| Action | Purpose |
|--------|---------|
| `list` | Page through enabled tools (`cursor`, `limit`) |
| `search` | Find tools by capability (`query`) |
| `describe` | Read schema + example for up to 3 tools (`names`) |
| `call` | Run one enabled tool (`name`, `arguments`) |

A master **Tools enabled** switch removes `tool-link` from the model request
without deleting any saved settings.

### 6.2 Dispatch chain

```text
model → tool-link → tool_settings (enable + overrides)
                     → tool_registry (schema check, approval, timeout, size cut)
                     → guardrails (output screening)
                     → mcp_client → stdio MCP server → {ok, result, error}
```

- `tool_registry.py` validates arguments, enforces the approval gate, runs
  the handler with a configurable timeout, and cuts results to the
  configured limit. A validation error names the allowed fields and one
  example object and tells the model to fix the call once.
- `tool_link.search` and the voice `mcplink` search share `tool_search.py`:
  Hinglish normalization, stopword removal, plural/verb stemming, a
  per-domain synonym map, fuzzy name matching, and `web_search` as a
  low-ranked fallback for general questions that name no tool keyword.
  `tool_link.search` writes a `tool_search` metric line (query and result
  count, no transcript) for a zero-result search. The voice prompt adds one
  short `tool_link` block only when tools are available: it says how to use
  `mcplink` and tells the model to search it first for requests that need a
  tool. The base voice prompt stays minimal; the workbench prompt has a short
  `tool-link` block under the same rule.
- `mcp_client.py` starts MCP servers concurrently (at most six at once) so
  the Tools panel loads faster. The GUI tools thread keeps its event loop
  running after startup, so Refresh and server toggles reload the catalogue
  without hanging; per-server switches also apply to the live voice path.
- `tool_cancel.py` cancels pending tool tasks on barge-in so a stopped
  answer does not keep working.
- `guardrails.py` screens tool output for prompt-injection phrases before
  the model sees it.

### 6.3 MCP servers and their tools

| Server | Tools |
|--------|-------|
| `filesystem` | `fs_list_directory`, `fs_read_file`, `fs_search_files`, `fs_open_file`, `fs_create_file`\*, `fs_append_file`\* |
| `windows_apps` | `app_launch`, `app_list_running`, `app_close` |
| `web_search` | `web_search`, `web_fetch`\*, `get_stock_price` |
| `email` | `email_draft`, `send_email`\*, `email_preview` |
| `jobs` | `background_jobs_list`, `background_jobs_status`, `background_jobs_cancel` |
| `job_hunt` | `job_profile_save`, `job_profile_read`, `job_resume_load`, `job_search_start`, `job_matches_list`, `job_status_set`, `job_export_excel`, `job_apply_draft`, `job_apply_confirm`\* |
| `knowledge` | `kb_search`, `preference_save`, `preference_read`, `kg_build`, `kg_stats`, `kg_neighbors`, `kg_path`, `kg_related_notes` |
| `macros` | `macro_create`, `macro_list`, `macro_get`, `macro_edit`, `macro_delete`, `macro_export`, `macro_import` |
| `skills` | `skill_list`, `skill_get`, `skill_save`\*, `skill_delete`\*, `skill_import`\*, `skill_enable`, `skill_disable` |
| `browser` | `browser_tabs`, `browser_open`, `browser_read`, `browser_search`, `browser_click`\*, `browser_type`\*, `browser_screenshot`, `browser_close` |
| `expenses` | `expense_add`, `expense_list`, `expense_summary`, `expense_delete` |
| `assistant` | `personalize_set`, `personalize_get`, `suggestion_list`, `suggestion_dismiss`, `hinglish_normalize` |
| `documents` | `doc_extract`, `doc_build`\*, `media_transcribe`, `screen_ocr`\* |
| `clipboard` | `clipboard_get`, `clipboard_set`\*, `clipboard_history`, `clipboard_search`, `clipboard_clear_history` |
| `git` | `git_status`, `git_log`, `git_diff`, `git_branch_list`, `git_stage`\*, `git_commit`\*, `git_branch_create`\* |
| `sandbox` | `sandbox_run`\* |
| `vault` | `vault_list`, `vault_get`\*, `vault_add`\*, `vault_delete`\*, `vault_import`\* |

\* requires approval.

Plus two built-ins that are not MCP servers: `invoke_subagent` (bounded
delegation) and `macro_run` (plays macro steps through the registry with the
same blocked-tool rules).

### 6.4 Approval gates

`tool_settings.MANDATORY_APPROVAL_TOOLS` — these always ask and cannot be
weakened by the UI:

```text
web_fetch · send_email · job_apply_confirm · fs_create_file · fs_append_file
browser_click · browser_type · screen_ocr · clipboard_set
git_stage · git_commit · git_branch_create · sandbox_run
vault_get · vault_add · vault_delete · vault_import
skill_save · skill_delete · skill_import · doc_build
```

`always ask` only *adds* approvals. In the voice path the gate is spoken:
"send it" for email, "apply to this one" for a job draft, or a plain yes/no.
A question is never consent, one yes approves exactly one call, an unclear
answer repeats the question once, and expiry denies. Approval outcomes are
logged with the tool name only — never the arguments.

Macros may chain only tools that need no approval
(`orchestrator/macros.BLOCKED_TOOLS` is refused at save time and re-checked
at run time). Skills are `SKILL.md` workflow guides; enabled ones add one
budgeted header-only guidance block to the prompts, with full steps fetched
on demand via `skill_get`. `doc_build` is the approval-gated path for
building `.docx` / `.xlsx` / `.pptx` files in-process. Both prompts carry
the active workspace path so the model knows where files land.

---

## 7. Background jobs

`orchestrator/background_jobs.py` is an in-memory + SQLite-backed queue.

- Statuses: `queued` / `running` / `completed` / `failed` / `cancelled`.
- Jobs survive a Hippo restart through the `background_jobs` table in
  `data/hippo.db`.
- The voice process runs the job runner; `claim_next` is an atomic update,
  so each queued job is claimed once.
- Completion notices are spoken **once, at a natural turn boundary**.
- Jobs older than `stale_after_days` are marked stale.

---

## 8. Model connections and routing

### 8.1 Connections

`orchestrator/model_connections.py` stores OpenAI-compatible connections:
label, base URL, model name, optional DPAPI-sealed API key, context and
max-output token limits, enabled state, role (`general` / `quick` /
`thinking`) and subagent permission.

- Remote base URLs must use HTTPS; plain HTTP is allowed only on loopback.
  TLS verification stays on, and redirects are not followed on streamed
  calls so a key cannot leak to another host.
- Keys are write-only in the API — the UI returns only `has_api_key`.
- The UI warns before a remote model is selected, because prompts and tool
  results go to that endpoint.

The voice pipeline reads its endpoint separately from
`blocks.llm.settings` (`responses_api_base_url` / `responses_api_api_key` /
`model_name`), so voice and typed chat can use different endpoints.

### 8.2 Optional second endpoint

`models.routing` in `configs/hippo.yaml` can map slow batch tasks (job
scoring, drafts) to a second endpoint (`models.tier2_cpu`). It ships
disabled; every failure falls back to the primary.

### 8.3 Bounded subagents

`invoke_subagent` delegates one bounded text task to a configured model.

- The main model picks the target by `role` or `model_id`.
- One child per base run. No parallel children. No recursion. No tools.
- It receives only `task`, `context`, and `expected_result` — never chat
  history or keys. Output is capped and time-limited; the parent is told to
  treat the child text as untrusted work.

---

## 9. Data layer

### 9.1 SQLite — `data/hippo.db`

| Table | Purpose |
|-------|---------|
| `transcript_log` | Full-fidelity voice transcripts (outside the context window) |
| `preferences` | DPAPI-sealed pinned facts |
| `applications` | Job application tracker |
| `background_jobs` | Persisted job queue |
| `fts5_knowledge` + `knowledge_sources` | FTS5 index over local notes |
| `kg_nodes` / `kg_edges` / `kg_meta` | Knowledge graph over the FTS5 chunks |
| `expenses` | Personal expense log (integer minor units) |
| `clipboard_history` | Local clipboard text history (deduped, capped, retention-limited) |
| `assistant_profile` | Explicit style preferences |
| `suggestion_feedback` | Dismissed proactive hints |
| `vault_meta` / `vault_items` | DPAPI-wrapped Fernet key + encrypted vault records |
| `chat_sessions` | Desktop chat sessions |
| `chat_events` | Ordered event journal per session (source of truth) |
| `chat_events_fts` | FTS5 index over chat message text |
| `chat_runs` | Run status, stop reason, token usage |
| `tool_settings` | Per-session tool overrides |
| `model_connections` | Model connections + base selection |
| `approvals` | Pending approvals; unresolved ones expire on restart |

`scripts/migrate_db.py` is idempotent — safe to re-run.

### 9.2 Other data paths

| Path | Contents |
|------|----------|
| `configs/hippo.yaml` | Main configuration |
| `configs/tools.local.yaml` | UI-managed global tool overrides and MCP server switches |
| `data/macros/` | Voice macros (JSON) |
| `data/screenshots/` | Browser tool screenshots |
| `data/browser-profile/` | Separate Chrome profile for the debug port |
| `logs/hippo_metrics.jsonl` | Per-turn timing/size metrics — **no transcript text** |
| `logs/mcp-servers.log` | MCP startup check output |
| `models/` | All local model files |

### 9.3 Test isolation variables

`HIPO_DB_PATH`, `HIPO_TOOLS_LOCAL`, `HIPO_EMAIL_DB`, `HIPO_JOBS_DB`,
`HIPO_JOB_HUNT_DB`, `HIPO_KNOWLEDGE_DB`, `HIPO_MACROS_DIR`,
`HIPO_SCREENSHOTS_DIR`, `HIPO_EXT_DB`, `HIPO_GIT_ROOTS`,
`HIPO_CLIPBOARD_WATCH`, `HIPO_FILESYSTEM_ROOTS`, `HIPO_KNOWLEDGE_ROOTS`
redirect storage to temporary files during tests. `orchestrator/ext_store.py`
resolves these (mirrored by `scripts/hippo_env.py`): every `HIPO_<NAME>`
value overrides a default location; defaults live under `data/`.

---

## 10. Security model

| Control | Implementation |
|---------|----------------|
| Network binding | Hippo services bind `127.0.0.1` only |
| MCP transport | stdio only — no network port, no Node/npx, no remote MCP |
| Secrets | Model API keys, pinned preferences and the vault key use Windows DPAPI (base64 fallback elsewhere); vault records are Fernet-encrypted per row; email credentials use the OS credential store. Never in YAML, logs, events, tool results, or API responses |
| File access | Whitelisted roots only; `os.path.realpath` + case-normalised prefix check; `..`, symlink/junction escapes, and absolute paths outside the roots are rejected |
| Web access | Read-only. `web_fetch` only on a URL the user named or approved; private/loopback/link-local hosts refused even after DNS resolution; `robots.txt` respected; result size capped |
| Side effects | Mandatory approval gates (§6.4) |
| Tool output | Screened for prompt injection and cut to the configured limit before the model sees it |
| Offline flags | `HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`, `HF_HUB_DISABLE_TELEMETRY=1` set before services start |

---

## 11. Configuration

`configs/hippo.yaml` is the single hand-edited config. Sections:

| Section | Contents |
|---------|----------|
| `models` | Optional second endpoint and `models.routing` task map |
| `runtime` | Logging, thread count, server host/port, client settings (AEC, Cue, interrupt, filler cues/timeouts/volume, tool module) |
| `blocks` | `vad`, `stt`, `llm`, `tts` — the pipeline, including `init_chat_prompt` and the LLM endpoint |
| `pipelines` | Pipeline options (live transcription, stage wiring) |
| `tools` | Filesystem roots, app allowlist, web limits, browser CDP, email transport, background jobs, knowledge, job hunt, expenses, assistant, documents, clipboard, git, sandbox, vault |
| `mcp_servers` | One entry per MCP server: `enabled`, `command`, `args` |
| `background_jobs` | Max concurrency, timeout, stale age, notification behaviour |

`scripts/verify_config.py` validates it (including the voice-client schema);
`scripts/check-offline.py` checks loopback endpoints, offline flags, and
local model files.

---

## 12. Repository map

```text
hippo/
├── configs/hippo.yaml              # main config
├── data/                          # runtime: hippo.db, macros, screenshots (gitignored)
├── logs/                          # metrics JSONL + rotated service logs (gitignored)
├── models/                        # downloaded model files (gitignored)
├── mcp_servers/                   # stdio MCP servers + email preview helper
├── orchestrator/                  # runtime, tool layer, routing, sessions
├── hippo_gui/                     # PySide6 desktop app
├── scripts/                       # launchers, services, checks, benchmarks
│   └── windows/                   # Windows-only extras (email OAuth, watchdogs, …)
├── skills/                        # bundled starter skills (seeded into data/skills/)
├── tests/                         # focused offline checks (tests/live_voice/ needs a mic)
├── vendor/speech-to-speech/       # pinned fork: Cue gate, pause controller, audio hooks
├── docs/                          # this document + FEATURES.md
└── pyproject.toml                 # dependencies (uv)
```

### Orchestrator module responsibilities

| Module | Responsibility |
|--------|----------------|
| `agent_runtime.py` | Typed-chat run controller (used in-process by the GUI backend): builds the prompt, streams the model, dispatches tools, records usage |
| `context_manager.py` | Token counting, structured summary validation, prompt budget |
| `job_handlers.py` | Shared `web_search` and `job_matching` job handlers |
| `tool_link.py` | The `tool-link` meta-tool: list / search / describe / call |
| `tool_search.py` | Shared natural-language tool ranking for `tool-link` and the voice `mcplink` gateway |
| `tool_registry.py` | Tool schema, approval gate, timeout, result truncation, dispatch |
| `tool_settings.py` | Global + per-session overrides, mandatory approval list |
| `tool_cancel.py` | Barge-in hook that cancels pending tool tasks |
| `filler_audio.py` | Cached spoken filler cues, filler playback state machine, count-only turn timing logs |
| `guardrails.py` | Tool-output screening before the model sees it |
| `mcp_client.py` | Starts MCP servers over stdio, handshakes, lists tools, routes calls |
| `session_store.py` | SQLite schema for sessions, events, runs, settings, connections, approvals |
| `background_jobs.py` | Job registry, SQLite persistence, async runner, cancellation, notifications |
| `preferences.py` | DPAPI-sealed pinned facts and the shared `seal_text`/`unseal_text` helpers |
| `workspace.py` | The active-workspace file tool servers read, plus the optional `HIPPO.md` workspace context block |
| `ext_store.py` | Shared storage locations: HIPO_ env overrides, default `data/hippo.db`, config path |
| `assistant.py` | Assistant profile block and proactive-suggestion candidates |
| `hinglish.py` | Curated romanized-Hindi lexicon used by tool search and `hinglish_normalize` |
| `model_connections.py` | CRUD + validation for model connections; DPAPI key sealing |
| `pipeline_config.py` | Read and update the voice pipeline stages in `configs/hippo.yaml` |
| `model_providers.py` | OpenAI-compatible chat-completions adapter with streaming |
| `model_manager.py` | Task→endpoint routing with fallback |
| `integrations.py` | Health cards for LLM, STT, TTS, Chrome, MCP servers, email, jobs, knowledge, macros |
| `subagent.py` | Bounded child-run engine and limits |
| `macros.py` | Macro model, blocked-tool sandbox, runner rules |
| `skills.py` | Skill package loader: parsing/validation, CRUD, import/export, starter seeding |
| `voice_tools.py` | Builds the voice-path tool registry and wires MCP servers into the Realtime client; honours Settings → Tools toggles |

---

## 13. Key flows

### A voice turn

1. Mic → echo cancellation → VAD → Smart Turn → STT.
2. The Realtime server builds the prompt from the session history, pinned
   preferences, and the rolling summary.
3. The model streams; each finished sentence goes to TTS immediately.
4. While the model or a tool is slow, the filler controller may play a cached
   cue on its low-priority track; real answer PCM stops it immediately.
5. TTS renders PCM; the client plays it and reports playback progress.
6. Cue watches the microphone while Hippo speaks and can emit STOP or PAUSE.
7. A STOP cancels the answer; the server keeps only the heard portion.

### A tool call

1. The model emits a `tool-link` call with `action: "call"`.
2. `tool_settings` checks the enable state and the mandatory approval list.
3. `tool_registry` validates the arguments against the MCP schema.
4. If approval is required, the call waits for a GUI card or a spoken yes
   (120 s window).
5. `mcp_client` routes the call to the right stdio server with a hard
   timeout.
6. `guardrails` screens the result; it is cut to the configured limit.
7. The result goes back to the model.

### A background job

1. The model calls e.g. `job_search_start`; the server enqueues a job and
   writes a row to `background_jobs`.
2. The voice process's runner picks it up, executes it, and writes the
   result back.
3. On completion the runner queues a one-line notice; the voice loop speaks
   it at the next turn boundary.

### The job-hunt workflow

1. `job_resume_load` reads the resume (PDF/DOCX/text) and stores extracted
   skills; `job_profile_save` stores the search profile locally.
2. `job_search_start` queues a wide search across the configured public
   boards; results are de-duplicated, filtered, and optionally scored by the
   configured LLM endpoint.
3. The workbook is written to Excel with score and fit columns.
4. `job_apply_draft` writes an application draft; `job_apply_confirm` saves
   it only after an explicit approval. **It never submits anything.**