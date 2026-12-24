# Hippo — Features

What is built and working today, grouped by area. For layout and data flow
see [ARCHITECTURE.md](ARCHITECTURE.md).

---

## 1. Model stack

| Component | Default | Notes |
|---|---|---|
| LLM | Bring your own | Any OpenAI-compatible chat endpoint: local llama.cpp/Ollama/vLLM on `127.0.0.1:8080`, or a cloud API (OpenAI, Groq, Together, …) with an optional API key |
| STT | NVIDIA Parakeet TDT 0.6B v3 int8 ONNX via sherpa-onnx | CPU, served by the bundled OpenAI-compatible adapter on `:8090` (`scripts/hippo_stt_server.py`) |
| TTS | goonj-1-82M (Kokoro) | CPU by design, `en_priya` voice, PCM 24 kHz, OpenAI-compatible adapter on `:8091` (`scripts/hippo_tts_server.py`) |
| Turn taking | Silero VAD + Smart Turn | Threshold and timing configurable in `configs/hippo.yaml` |
| Barge-in gate | Cue v5 (`models/cue-v5/`) | STOP / PAUSE / RESPOND classification every 40 ms; CPU or CUDA |
| Echo cancellation | WebRTC AEC3 | WASAPI shared mode on Windows |
| Model routing | Optional second endpoint | Task→endpoint map with fallback; disabled by default |

Model files live under `models/` and are downloaded by the
`scripts/download-*.ps1` scripts.

## 2. Voice pipeline

- **Full loop**: mic → VAD → Smart Turn → STT → LLM → TTS → speaker. No
  cloud calls unless you point the LLM at one.
- **Barge-in on server VAD** (`interrupt_response: true`): sustained speech
  above a loudness floor cancels the current answer; every decision is logged.
- **Cue semantic gate**: pauses or cancels the answer when it hears stop
  commands, while ignoring backchannels and side-talk. Microphone audio is
  always forwarded so server VAD still hears "stop".
- **Heard-audio memory**: the client reports playback progress; on a barge-in
  the server keeps only the part of the assistant turn the user actually
  heard, cut on a word boundary.
- **Early speech start**: each finished sentence goes to TTS as soon as it
  completes (`stream_batch_sentences: 1`).
- **Spoken filler cues**: short cues hide slow tool/LLM waits so a question
  never drops into dead silence. Static cues ("One moment.", "Searching the
  web.") are pre-rendered at session start into `data/filler_cache/` and
  retried in the background (throttled) while any are missing, so a TTS
  server that boots after the session still gets its cues; failures fail
  open to silence. When a real tool call starts, Hippo also narrates it
  specifically — "Searching the web for latest gyms near you." — synthesised
  on the spot through the same local TTS endpoint (disk-cached like the
  static cues), with the cached domain cue as an instant fallback when
  synthesis is slow or fails. A turn plays at most three short cues: two
  ambient ones (the generic thinking cue and a "Still working on it."
  check-in that fills a long silent stretch) plus one tool narration, spaced
  by a cooldown with no immediate repeats. Cues play on a separate
  low-priority track through the same speaker, never overlap real answer
  audio (a stale cue is dropped once answer audio has started), and stop with
  a short fade on barge-in, mute, approval prompts and offline states. Fast
  turns under `filler_delay_ms` play nothing. Cue and narration text never
  enter chat history, events or the LLM prompt.
- **Turn timing logs**: one count-only `turn_timing` log line per voice turn
  records STT, both LLM passes, tool execution, first audio and total silence
  in milliseconds (no transcripts or query text).
- **Rolling compaction**: voice history compacts every `chat_size` turns into
  a short summary so context stays small.
- **Provider failure fallback**: an LLM timeout or error ends the turn with a
  short spoken fallback line instead of hanging.
- **Live transcription** is available but off by default (it delays the final
  answer on slow CPUs).

## 3. Desktop GUI (`hippo_gui/`, PySide6)

- Runs with no console window; logs go to `logs/hippo-gui*.log`.
- **Chat view** with user, assistant, and tool bubbles; mic level bar; voice
  on/off; stop; new chat.
- **Activity trace**: each user turn has one collapsible trace above the
  reply, across all tool rounds of that turn. It shows only visible actions
  (heard text, initial thinking, real tool calls, `Reviewed results` for later
  rounds, spoke); internal `mcplink` search/list/describe lookups and empty
  zero-second thinking phases are not shown, and a hidden-only lookup keeps
  the follow-up pass as `Thinking` rather than `Reviewing results`. Running
  tool rows use plain labels such as `Searching web for “query”`. While running, the header shows a
  live spinner and the current action; when the turn ends it collapses to a
  short summary such as `Called web_search · Spoke` with the
  total time at the right. Clicking the header pins it open; steps with detail
  open their own payload (arguments, result or spoken text).
- **Text composer**: typed text becomes a normal user turn and is spoken back.
- **Workspace panel**: each chat has its own workspace folder; the filesystem
  and document tools get it as an extra allowed root, and the prompts carry
  its path so the model knows where files land.
- **Permission cards**: approval-gated tools show a card with the tool name,
  a plain question, key arguments (secret-looking values masked), Allow once
  / Always allow / Deny, and a countdown. Voice turns keep the spoken
  approval path. "Always allow" never weakens a mandatory gate.
- **Attachments**: attach text, PDF, Word, HTML or image files (button or
  drag-and-drop). Text is extracted locally and sent to the model; images
  have a local-OCR "Read text" button.
- **Settings overlay**: General, Models, Pipeline, Tools, Skills, Memory,
  System, Integrations, Engine, About — including live engine status (port,
  PID, uptime, last error) and health cards for services and MCP servers.
  The Tools badge shows `Loading…` while MCP servers start; Refresh and the
  MCP server toggles reload the live catalogue immediately. General also has
  a **Spoken thinking cues** switch that writes
  `runtime.client.filler_enabled` and updates the live voice executor without
  a restart.
- **Readable controls**: themed text selection, a visible off-state toggle
  switch, word-wrapped prompt and skill editors, and elided sidebar rows and
  pipeline lines so long names never overflow.
- **Chat names**: a new chat is titled from the first real user message
  (bare greetings keep the default `New chat` name), wake-word typos such as
  `Hi Po. Uh …` are stripped, and attachment-only turns take the file name.
- **Engine recovery**: bounded auto-reconnect when the voice server drops the
  WebSocket, and bounded restart of a failed voice-server start; New chat /
  Apply & Restart retry on demand.
- **Keyboard shortcuts**: Ctrl+N new chat, Ctrl+F search, Ctrl+, settings,
  Esc stop/dismiss.

## 4. Tool layer

### Tool-link catalogue

- The model receives **one** function schema (`tool-link`) and discovers the
  rest on demand: `list`, `search`, `describe`, `call`.
- The search index is built from the live MCP `tools/list`, not a
  hand-written catalogue, and ranks with `tool_search.py` (Hinglish-aware,
  stopwords dropped, light stemming, domain synonyms, fuzzy names).
- The voice `mcplink` gateway uses the same ranking, lists macro and skill
  tools, returns compact argument specs with each match, and honours the
  Settings → Tools switches (master, per-server, per-tool, approval policy).
- General questions that name no tool keyword (for example "best place to
  eat dosa in Hyderabad") still rank `web_search` as a fallback match.
- Tool instructions are added to the prompt only when tools are available.
  The prompt stays short: it names `mcplink` (or `tool-link` in typed chat),
  its actions, and the rule to search it first for requests that need a tool.
- A master **Tools enabled** switch removes `tool-link` from the model
  request without deleting settings.
- Argument errors name the allowed fields and give one repair chance per call.

### Approvals

- Approval-gated tools wait for an explicit yes/no (a GUI card for typed
  chats, spoken yes/no in voice mode) with a timeout; expiry denies safely.
- Stop or a server restart expires pending approvals — they are never
  executed later.
- Outcomes are logged with tool name and result only, never the arguments.

### Guardrails

- `guardrails.py` screens every tool result for prompt-injection phrases
  before the model sees it.
- Results are truncated to the configured limit, and the model is told to
  treat tool and page text as untrusted data.

## 5. MCP tool servers

One stdio server per domain, registered in `configs/hippo.yaml`
(`mcp_servers`), started on demand by whichever host owns the tool registry
(the voice server for the voice path, the GUI backend for typed chats):

| Server | Tools | Notes |
|---|---|---|
| `filesystem` | list/read/search/open, approval-gated create/append | Roots configured in `tools.filesystem.roots` |
| `windows_apps` | launch allow-listed Windows apps | Windows only |
| `web_search` | web search and page fetch | Approval-gated fetch |
| `email` | draft/preview/send | Gmail API or SMTP; sending is approval-gated |
| `jobs` | background job queue status/cancel | Queue lives in `data/hippo.db` |
| `job_hunt` | job search across public boards and career APIs | Resume path and scoring configured in `tools.job_hunt` |
| `knowledge` | local notes search (SQLite FTS5), pinned preferences | |
| `expenses` | personal expense log | Local SQLite |
| `assistant` | personalization profile, proactive hints | Local only |
| `documents` | text extraction (PDF/DOCX/HTML), media transcription, approval-gated screen OCR | |
| `clipboard` | clipboard history, approval-gated set | Private items from password managers are never recorded |
| `git` | status/log/diff read-only; approval-gated stage/commit/branch | No network commands |
| `sandbox` | short Python snippets in a restricted subprocess | Approval-gated; not a security cage |
| `vault` | encrypted local secrets (Fernet + DPAPI) | Reveal/add/delete/import are approval-gated |
| `macros` | named tool-step lists | Blocked tools are refused at save time |
| `skills` | SKILL.md workflow guides | Save/delete/import are approval-gated |
| `browser` | Chrome over the DevTools port | Read-only by default; click/type need approval |

Plus two built-ins that are not MCP servers: `invoke_subagent` (bounded
delegation to another configured model endpoint) and `macro_run` (plays macro
steps through the registry with the same blocked-tool rules).

## 6. Skills

Reusable `SKILL.md` workflow guides under `data/skills/` (starters ship in
`skills/` and are seeded when missing). Enabled skills add one short guidance
block to the prompts; full steps are fetched on demand via `skill_get`. The
GUI Skills page edits, previews, imports and exports skills; changes from
chat are approval-gated because skill text becomes instructions.

## 7. Sessions, memory & background jobs

- **Sessions**: chat history in `data/hippo.db` with search over message
  text (SQLite FTS5), rename, export to Markdown/text, and forget.
- **Pinned preferences**: short personal facts (name, city, signature) that
  survive compaction; DPAPI-sealed on Windows.
- **Background jobs**: a SQLite queue with a runner in the voice process;
  completions are announced in chat.
- **Knowledge**: Markdown/text/PDF/DOCX under configured roots indexed into
  FTS5 in slices, searchable via `kb_search`.
- **Clipboard history**, **expenses**, and the **vault** all live in the same
  local database — one backup of `data/` covers everything.

## 8. Configuration & ops

- Single config file: `configs/hippo.yaml` (schema-validated by
  `scripts/verify_config.py`, which also runs the voice-client schema check).
- Per-tool overrides are UI-managed in `configs/tools.local.yaml`.
- Secrets live in Windows DPAPI / Credential Manager (`keyring`), never in
  config files or logs.
- Latency/WER benchmarking: `scripts/benchmark.py`.
- Everything binds to loopback only.