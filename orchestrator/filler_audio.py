"""Cached spoken filler cues for slow voice turns, plus turn timing logs.

The voice pipeline can take several seconds between the end of the user's
speech and the first spoken answer word, usually while a small local model
runs a tool-discovery pass or a tool call is in flight.  Short pre-synthesised
cues ("One moment.", "Searching the web.") make the turn feel responsive.

Design rules:

* Cues are rendered once at startup in a background thread to PCM through the
  configured local TTS endpoint and cached under
  ``data/filler_cache/<model>_<voice>_<speed>/``.  A missing TTS endpoint or a
  failed request simply leaves cues silent; it never blocks startup or a turn.
  Synthesis is retried in the background (throttled) while cues are missing, so
  a TTS server that starts after the voice session still gets its cues.
* Cues play through the client's existing PCM playback queue/stream.  They are
  never sent as Realtime events, never saved to chat history, and never put in
  the LLM context.
* A fast turn (< ``filler_delay_ms``) plays nothing.  A turn can play at most
  three short cues: two "ambient" cues (the generic thinking cue and the
  follow-up check-in, spaced by the cooldown) plus one tool narration.  The
  narration is built from the tool call itself — "Searching the web for
  latest gyms near you." — synthesised on the spot through the same local TTS
  endpoint and disk-cached like the static phrases.  It falls back to the
  cached domain cue when synthesis is slow or fails, so a turn always gets a
  quick acknowledgement.  A cooldown keeps ambient cues apart, the narration
  needs a short minimum gap after any cue, and phrases do not repeat
  back-to-back.
* A cue stops cleanly (short fade) when real assistant audio arrives, or on a
  barge-in, mute, approval prompt, session switch or stop.  Playback fade/stop
  is also enforced inside the audio client's ``PlaybackBuffer`` so a cue can
  never talk over the real answer.
* Timer/selection state is independent of the audio device, so tests can drive
  it with a fake clock, fake scheduler, fake synthesiser and fake playback.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from orchestrator.tool_cancel import ToolCanceller

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[1]
SAMPLE_RATE = 24000
MCP_LINK = "mcplink"

#: Short, warm, natural cues per domain (at most four words).
FILLER_PHRASES: dict[str, tuple[str, ...]] = {
    "thinking": ("Hmm, let me see.", "One moment.", "Let me think."),
    "web": ("Searching the web.", "Looking that up."),
    "knowledge": ("Checking your notes.", "Let me check notes."),
    "expenses": ("Checking your expenses.", "Looking at expenses."),
    "filesystem": ("Checking that file.", "Reading that now."),
    "documents": ("Checking that file.", "Reading that now."),
    "email": ("Working on that email.", "Drafting that now."),
    "jobs": ("Checking your jobs.",),
    "browser": ("Checking the browser.",),
    "git": ("Checking git status.",),
    "followup": ("Still working on it.", "Almost there."),
}

#: Longest we wait for on-the-spot narration synthesis before falling back to
#: the cached domain cue.  goonj-1-82M renders a short phrase well inside this.
NARRATION_FALLBACK_MS = 1200
#: Minimum gap after any cue before a tool narration may start (avoids two
#: cues back-to-back when a tool call lands right after an ambient cue).
NARRATION_MIN_GAP_MS = 1500
#: Narration queries are truncated to this many words to keep TTS fast.
NARRATION_MAX_WORDS = 7
#: HTTP timeout for narration synthesis.
NARRATION_TIMEOUT_S = 2.5

#: Tool-name prefix/name -> cue domain.
_DOMAIN_PREFIXES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("web", ("web_", "get_stock_price")),
    ("knowledge", ("kg_", "kb_", "preference_")),
    ("expenses", ("expense_",)),
    ("filesystem", ("fs_",)),
    ("documents", ("doc_", "media_transcribe", "screen_ocr")),
    ("email", ("email_", "send_email")),
    ("jobs", ("job_", "background_jobs_")),
    ("browser", ("browser_",)),
    ("git", ("git_",)),
)


def domain_for_tool(name: str) -> str:
    """Map a real tool name to its spoken cue domain."""
    tool = str(name or "").strip()
    if not tool:
        return "thinking"
    for domain, prefixes in _DOMAIN_PREFIXES:
        for prefix in prefixes:
            if tool == prefix or tool.startswith(prefix):
                return domain
    return "thinking"


def parse_mcplink_call(raw_name: str, arguments: Any) -> tuple[str, str]:
    """Return ``(action, target_tool)`` for a tool call event.

    ``mcplink`` wraps every real tool call.  Internal lookups (search, list,
    describe) are plumbing and must not get a domain cue.
    """
    name = str(raw_name or "").strip()
    if name != MCP_LINK:
        return "", name
    if isinstance(arguments, dict):
        text = json.dumps(arguments, ensure_ascii=False)
    else:
        text = str(arguments or "")
    action = ""
    target = ""
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            action = str(data.get("action") or "").strip().lower()
            target = str(data.get("name") or data.get("tool") or "").strip()
    except ValueError:
        match = re.search(r'"action"\s*:\s*"([^"]*)"?', text)
        action = (match.group(1) if match else "").strip().lower()
        match = re.search(r'"(?:name|tool)"\s*:\s*"([^"]*)"?', text)
        target = match.group(1).strip() if match else ""
    aliases = {
        "call": "execute",
        "run": "execute",
        "invoke": "execute",
        "find": "search",
        "lookup": "search",
        "schema": "describe",
        "info": "describe",
        "inspect": "describe",
        "all": "list",
        "ls": "list",
    }
    return aliases.get(action, action), target


def is_hidden_lookup(raw_name: str, arguments: Any) -> bool:
    """True for mcplink search/list/describe (not a real user-visible tool)."""
    action, _target = parse_mcplink_call(raw_name, arguments)
    return action in {"search", "list", "describe"}


def _loads_lenient(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(str(value or ""))
    except (TypeError, ValueError):
        return None


def extract_tool_arguments(raw_name: str, arguments: Any) -> dict[str, Any]:
    """Return the real tool's arguments dict from a tool-call event payload.

    ``arguments`` arrives as a JSON string (possibly truncated). For mcplink
    the real tool's arguments are nested under ``arguments``/``args``; for a
    direct call the payload *is* the arguments object.
    """
    name = str(raw_name or "").strip()
    data = _loads_lenient(arguments)
    if not isinstance(data, dict):
        # Truncated JSON: still salvage a short quoted query when present.
        match = re.search(r'"(?:query|q)"\s*:\s*"([^"]{1,200})', str(arguments or ""))
        return {"query": match.group(1)} if match else {}
    if name == MCP_LINK:
        inner = data.get("arguments")
        if isinstance(inner, str):
            inner = _loads_lenient(inner)
        if not isinstance(inner, dict):
            inner = data.get("args")
        return inner if isinstance(inner, dict) else {}
    return data


def _clean_query(text: Any, max_words: int = NARRATION_MAX_WORDS) -> str:
    """Shorten a user query so the spoken narration stays quick and natural."""
    words = str(text or "").split()
    if not words:
        return ""
    joined = " ".join(words[:max_words])
    return joined.strip(" \t\"'`.,;:!?-–—()[]{}")


def build_narration(target: str, arguments: dict[str, Any] | None) -> str | None:
    """Build a specific spoken narration for a real tool call, or ``None``.

    Only tools whose arguments carry something worth saying get a custom
    narration; everything else falls back to the cached domain cue. The text
    never enters chat history or the LLM context — it is synthesised locally
    and played on the filler track only.
    """
    tool = str(target or "").strip()
    args = arguments if isinstance(arguments, dict) else {}
    if tool == "web_search":
        query = _clean_query(args.get("query") or args.get("q"))
        return f"Searching the web for {query}." if query else None
    if tool in {"kb_search", "kg_search"}:
        query = _clean_query(args.get("query") or args.get("q"))
        return f"Searching your notes for {query}." if query else None
    return None


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"1", "true", "yes", "on"}:
            return True
        if text in {"0", "false", "no", "off"}:
            return False
    return default


def _as_int(value: Any, default: int, minimum: int = 0) -> int:
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        number = int(default)
    return max(minimum, number)


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


@dataclass
class FillerSettings:
    enabled: bool = True
    delay_ms: int = 1100
    tool_delay_ms: int = 250
    followup_ms: int = 6500
    cooldown_ms: int = 4000
    volume: float = 0.75
    fade_ms: int = 35
    tts_base_url: str = "http://127.0.0.1:8091/v1"
    tts_model: str = "goonj-1-82M"
    tts_voice: str = "en_priya"
    tts_speed: float = 1.0
    sample_rate: int = SAMPLE_RATE

    @classmethod
    def from_config(cls, config: dict[str, Any] | None) -> "FillerSettings":
        config = config if isinstance(config, dict) else {}
        runtime = config.get("runtime") if isinstance(config.get("runtime"), dict) else {}
        client = runtime.get("client") if isinstance(runtime.get("client"), dict) else {}
        blocks = config.get("blocks") if isinstance(config.get("blocks"), dict) else {}
        tts_block = blocks.get("tts") if isinstance(blocks.get("tts"), dict) else {}
        tts = tts_block.get("settings") if isinstance(tts_block.get("settings"), dict) else {}
        base_url = str(
            tts.get("openai_tts_base_url") or "http://127.0.0.1:8091/v1"
        ).strip().rstrip("/")
        speed = _as_float(tts.get("openai_tts_speed"), 1.0)
        speed = min(2.0, max(0.5, speed))
        volume = _as_float(client.get("filler_volume"), 0.75)
        volume = min(2.0, max(0.0, volume))
        return cls(
            enabled=_as_bool(client.get("filler_enabled"), True),
            delay_ms=_as_int(client.get("filler_delay_ms"), 1100),
            tool_delay_ms=_as_int(client.get("filler_tool_delay_ms"), 250),
            followup_ms=_as_int(client.get("filler_followup_ms"), 6500),
            cooldown_ms=_as_int(client.get("filler_cooldown_ms"), 4000),
            volume=volume,
            fade_ms=_as_int(client.get("filler_fade_ms"), 35),
            tts_base_url=base_url or "http://127.0.0.1:8091/v1",
            tts_model=str(tts.get("openai_tts_model") or "goonj-1-82M").strip(),
            tts_voice=str(tts.get("openai_tts_voice") or "en_priya").strip(),
            tts_speed=speed,
            sample_rate=SAMPLE_RATE,
        )


def _variant_name(settings: FillerSettings) -> str:
    raw = f"{settings.tts_model}_{settings.tts_voice}_{settings.tts_speed:g}"
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", raw).strip("_") or "default"


def _default_cache_root() -> Path:
    override = os.environ.get("HIPO_FILLER_CACHE_DIR", "").strip()
    if override:
        return Path(override)
    return ROOT / "data" / "filler_cache"


class FillerCache:
    """Synthesised PCM cue buffers, backed by an on-disk cache."""

    def __init__(
        self,
        settings: FillerSettings,
        *,
        cache_root: str | Path | None = None,
        synthesize_fn: Callable[[str], bytes] | None = None,
        timeout_s: float = 6.0,
        retry_interval_s: float = 15.0,
    ) -> None:
        self.settings = settings
        root = Path(cache_root) if cache_root is not None else _default_cache_root()
        self.cache_dir = root / _variant_name(settings)
        self._synth_fn = synthesize_fn
        self._timeout_s = float(timeout_s)
        self._retry_interval_s = max(0.0, float(retry_interval_s))
        self._last_attempt: float | None = None
        self._lock = threading.Lock()
        self._audio: dict[str, bytes] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._load_disk()

    # -- cache files ------------------------------------------------------
    @staticmethod
    def _file_name(text: str) -> str:
        digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]
        return f"{digest}.pcm"

    def _load_disk(self) -> None:
        for phrases in FILLER_PHRASES.values():
            for text in phrases:
                path = self.cache_dir / self._file_name(text)
                if not path.is_file():
                    continue
                try:
                    data = path.read_bytes()
                except OSError:
                    continue
                if data and len(data) % 2 == 0:
                    self._audio[text] = data

    def _save_disk(self, text: str, data: bytes) -> None:
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            path = self.cache_dir / self._file_name(text)
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(data)
            tmp.replace(path)
        except OSError:
            logger.debug("Could not save filler cue cache file", exc_info=True)

    def _all_phrases(self) -> list[str]:
        seen: list[str] = []
        for phrases in FILLER_PHRASES.values():
            for text in phrases:
                if text not in seen:
                    seen.append(text)
        return seen

    # -- synthesis --------------------------------------------------------
    def _synthesize(self, text: str, timeout_s: float | None = None) -> bytes:
        if self._synth_fn is not None:
            return bytes(self._synth_fn(text))
        url = self.settings.tts_base_url.rstrip("/") + "/audio/speech"
        body = json.dumps(
            {
                "model": self.settings.tts_model,
                "input": text,
                "voice": self.settings.tts_voice,
                "response_format": "pcm",
                "speed": self.settings.tts_speed,
            }
        ).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        timeout = self._timeout_s if timeout_s is None else float(timeout_s)
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read()

    def get_or_synthesize(self, text: str, timeout_s: float | None = None) -> bytes | None:
        """Return PCM for arbitrary text (on-the-spot narration), caching it.

        Dynamic narration phrases are disk-cached like the static ones, so a
        repeated question is instant. Returns ``None`` when TTS fails; never
        raises — the caller falls back to the cached domain cue.
        """
        text = str(text or "").strip()
        if not text:
            return None
        with self._lock:
            cached = self._audio.get(text)
        if cached:
            return cached
        path = self.cache_dir / self._file_name(text)
        try:
            if path.is_file():
                data = path.read_bytes()
                if data and len(data) % 2 == 0:
                    with self._lock:
                        self._store(text, data)
                    return data
        except OSError:
            pass
        if self._stop.is_set():
            return None
        try:
            data = self._synthesize(text, timeout_s)
        except Exception:  # noqa: BLE001 - TTS may be busy or offline
            logger.debug("Narration synthesis failed", exc_info=True)
            return None
        if not data or len(data) % 2:
            return None
        with self._lock:
            self._store(text, data)
        self._save_disk(text, data)
        return data

    def _store(self, text: str, data: bytes) -> None:
        """Store PCM with a soft cap; static phrases are never evicted."""
        self._audio[text] = data
        if len(self._audio) <= 256:
            return
        static: set[str] = set()
        for phrases in FILLER_PHRASES.values():
            static.update(phrases)
        for key in list(self._audio):  # insertion order: oldest dynamic first
            if key in static:
                continue
            del self._audio[key]
            if len(self._audio) <= 192:
                break

    def prewarm(self, *, background: bool = True, force: bool = False) -> None:
        """Render missing cues.  Fail open to silent when TTS is not ready.

        Retries are throttled to ``retry_interval_s`` so a TTS server that is
        still booting is re-checked in the background without spamming it;
        ``force=True`` bypasses the throttle (settings change, new session).
        """
        missing = [text for text in self._all_phrases() if not self._audio.get(text)]
        if not missing:
            return
        now = time.monotonic()
        if (
            not force
            and self._last_attempt is not None
            and now - self._last_attempt < self._retry_interval_s
        ):
            return
        self._last_attempt = now
        if not background:
            self._synthesize_missing(missing)
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._synthesize_missing,
            args=(missing,),
            name="hippo-filler-preload",
            daemon=True,
        )
        self._thread.start()

    def _synthesize_missing(self, missing: list[str]) -> None:
        for text in missing:
            if self._stop.is_set():
                return
            if self._audio.get(text):
                continue
            try:
                data = self._synthesize(text)
            except Exception:  # noqa: BLE001 - TTS may still be starting
                logger.debug("Filler cue synthesis failed; staying silent", exc_info=True)
                return
            if not data or len(data) % 2:
                # One unusable phrase must not abort the rest of the preload.
                logger.debug("Filler cue synthesis gave empty or odd PCM")
                continue
            with self._lock:
                self._audio[text] = data
            self._save_disk(text, data)

    def close(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=0.2)

    # -- lookup -----------------------------------------------------------
    def audio_for(self, text: str) -> bytes | None:
        with self._lock:
            return self._audio.get(text)

    def ready_count(self) -> int:
        with self._lock:
            return len(self._audio)


class _TimerHandle:
    def __init__(self, timer: threading.Timer) -> None:
        self._timer = timer

    def cancel(self) -> None:
        self._timer.cancel()


class _ThreadScheduler:
    """Daemon timers; safe to call from the audio-client event loop thread."""

    def schedule(self, delay_s: float, callback: Callable[[], None]) -> _TimerHandle:
        timer = threading.Timer(max(0.0, float(delay_s)), callback)
        timer.daemon = True
        timer.start()
        return _TimerHandle(timer)


class TurnTiming:
    """Count-only per-turn latency metrics (no transcripts or query text)."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._speech_stopped: float | None = None
        self._transcript_at: float | None = None
        self._passes: list[dict[str, Any]] = []
        self._tool_calls: dict[str, tuple[float, str, str]] = {}
        self._tool_exec_ms: list[float] = []
        self._last_action = ""
        self._last_tool = ""
        self._first_audio_at: float | None = None
        self._audio_pass_start: float | None = None
        self._logged = False

    def reset(self) -> None:
        self._speech_stopped = None
        self._transcript_at = None
        self._passes = []
        self._tool_calls = {}
        self._tool_exec_ms = []
        self._last_action = ""
        self._last_tool = ""
        self._first_audio_at = None
        self._audio_pass_start = None
        self._logged = False

    def observe(self, kind: str, payload: dict[str, Any] | None = None) -> None:
        payload = payload or {}
        now = self._clock()
        if kind == "speech_stopped":
            self.reset()
            self._speech_stopped = now
        elif kind == "user_transcript":
            if self._speech_stopped is not None and self._transcript_at is None:
                self._transcript_at = now
        elif kind == "response_started":
            self._passes.append({"start": now, "first": None, "end": None, "tool": False})
        elif kind == "assistant_delta":
            if self._passes and self._passes[-1]["first"] is None:
                self._passes[-1]["first"] = now
        elif kind == "tool_call":
            if self._passes:
                if self._passes[-1]["first"] is None:
                    self._passes[-1]["first"] = now
                self._passes[-1]["tool"] = True
            raw_name = str(payload.get("name") or "")
            arguments = payload.get("arguments") or ""
            action, target = parse_mcplink_call(raw_name, arguments)
            self._last_action = action or ("call" if raw_name and raw_name != MCP_LINK else "")
            self._last_tool = target or raw_name
            call_id = str(payload.get("call_id") or "")
            if call_id:
                self._tool_calls[call_id] = (now, action, target or raw_name)
        elif kind == "tool_result":
            call_id = str(payload.get("call_id") or "")
            started = self._tool_calls.pop(call_id, None)
            duration = payload.get("duration_ms")
            if isinstance(duration, (int, float)):
                self._tool_exec_ms.append(float(duration))
            elif started is not None:
                self._tool_exec_ms.append(max(0.0, (now - started[0]) * 1000.0))
        elif kind == "playback_started":
            if self._first_audio_at is None and self._speech_stopped is not None:
                self._first_audio_at = now
                self._audio_pass_start = self._passes[-1]["start"] if self._passes else None
        elif kind == "response_done":
            if self._passes and self._passes[-1]["end"] is None:
                self._passes[-1]["end"] = now

    def finalize(self, reason: str) -> None:
        if self._logged or self._speech_stopped is None:
            return
        self._logged = True
        now = self._clock()

        def fmt_delta(start: float | None, end: float | None) -> str:
            if start is None or end is None:
                return "-"
            return str(int(round(max(0.0, (end - start) * 1000.0))))

        def fmt_abs(end: float | None) -> str:
            if end is None:
                return "-"
            return str(int(round(max(0.0, (end - self._speech_stopped) * 1000.0))))

        pass1 = self._passes[0] if self._passes else None
        pass2 = self._passes[1] if len(self._passes) > 1 else None
        pass1_ttft = fmt_delta(pass1["start"], pass1["first"]) if pass1 else "-"
        pass1_total = fmt_delta(pass1["start"], pass1["end"] or now) if pass1 else "-"
        pass2_ttft = fmt_delta(pass2["start"], pass2["first"]) if pass2 else "-"
        tts_first = (
            fmt_delta(self._audio_pass_start, self._first_audio_at)
            if self._first_audio_at is not None
            else "-"
        )
        total_silence = fmt_abs(self._first_audio_at)
        tool_exec = (
            str(int(round(sum(self._tool_exec_ms)))) if self._tool_exec_ms else "-"
        )
        logger.info(
            "turn_timing reason=%s stt_ms=%s llm_passes=%d "
            "llm_pass1_ttft_ms=%s llm_pass1_total_ms=%s mcplink_action=%s tool=%s "
            "tool_exec_ms=%s llm_pass2_ttft_ms=%s tts_first_audio_ms=%s "
            "total_silence_ms=%s",
            reason,
            fmt_delta(self._speech_stopped, self._transcript_at),
            len(self._passes),
            pass1_ttft,
            pass1_total,
            self._last_action or "-",
            self._last_tool or "-",
            tool_exec,
            pass2_ttft,
            tts_first,
            total_silence,
        )


class FillerController:
    """Turn state machine that selects and plays short spoken cues."""

    def __init__(
        self,
        settings: FillerSettings | None = None,
        *,
        cache: FillerCache | None = None,
        clock: Callable[[], float] = time.monotonic,
        scheduler: Any | None = None,
        playback: Any | None = None,
        canceller: ToolCanceller | None = None,
        narration_runner: Callable[[str, Callable[[bytes | None], None]], None] | None = None,
    ) -> None:
        self.settings = settings or FillerSettings()
        self.cache = cache or FillerCache(self.settings)
        self._clock = clock
        self._scheduler = scheduler or _ThreadScheduler()
        self._playback = playback
        self._canceller = canceller or ToolCanceller()
        self._canceller.add_cancel_hook(self._on_cancel_hook)
        self.timeline = TurnTiming(clock)
        self._lock = threading.RLock()
        self._timers: list[Any] = []
        self._turn_active = False
        self._turn_started_at = 0.0
        self._round_had_tool = False
        self._pending_calls: set[str] = set()
        self._heard_audio = False
        #: Ambient cues played this turn (generic thinking + follow-up +
        #: cached domain cues). Capped at two; the tool narration below has
        #: its own slot so a late, specific cue is never eaten by a check-in.
        self._ambient_count = 0
        #: The one tool narration allowed per turn, and whether the cached
        #: fallback for the current tool call already played.
        self._narration_used = False
        self._tool_cue_filled = False
        self._narration_token = 0
        self._narration_runner = narration_runner
        self._last_filler_at: float | None = None
        self._followup_scheduled = False
        self._initial_timer: Any | None = None
        self._tool_timer: Any | None = None
        self._last_index: dict[str, int] = {}
        self._last_text = ""
        self._approval_wait = False
        self._muted = False
        self._offline = False
        self._closed = False
        #: Recorded phrases in order (useful for tests and count-only logs).
        self.played: list[dict[str, Any]] = []

    # -- configuration / wiring -------------------------------------------
    @property
    def enabled(self) -> bool:
        return bool(self.settings.enabled)

    def apply_config(self, config: dict[str, Any] | None) -> None:
        """Reload cue settings from hippo.yaml without replacing the played set."""
        with self._lock:
            fresh = FillerSettings.from_config(config)
            old_variant = _variant_name(self.settings)
            self.settings = fresh
            if _variant_name(fresh) != old_variant:
                # Model/voice/speed changed: the old PCM files no longer match.
                self.cache = FillerCache(fresh)
                self.cache.prewarm(background=True, force=True)

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            self.settings.enabled = bool(enabled)
            if not enabled:
                self._stop_filler("disabled")
                self._cancel_timers()

    def set_playback(self, playback: Any) -> None:
        with self._lock:
            self._playback = playback

    def set_muted(self, muted: bool) -> None:
        with self._lock:
            self._muted = bool(muted)
            if muted:
                self._stop_filler("muted")
                self._cancel_timers()

    def set_awaiting_approval(self, waiting: bool) -> None:
        with self._lock:
            waiting = bool(waiting)
            if waiting == self._approval_wait:
                return
            self._approval_wait = waiting
            if waiting:
                self._stop_filler("approval")
                self._cancel_timers()
            elif self._turn_active and not self._heard_audio:
                self._schedule_timers(self._clock(), initial_delay_s=0.5)

    def on_session_start(self, config: dict[str, Any] | None = None) -> None:
        with self._lock:
            if config is not None:
                self.apply_config(config)
            self.timeline.reset()
            self._turn_active = False
            self._last_filler_at = None
            self._reset_narration()
            self._last_index.clear()
            self._last_text = ""
            self._cancel_timers()
            self._stop_filler("session-start")
            self._approval_wait = False
            # A new session is a natural retry point: TTS may have booted
            # after the last attempt (the GUI often starts before TTS).
            self.cache.prewarm(background=True, force=True)

    def on_session_end(self) -> None:
        with self._lock:
            self._cancel_timers()
            self._stop_filler("session-end")
            self.timeline.finalize("session-end")
            self._turn_active = False
            self._reset_narration()
            self._pending_calls.clear()

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            self.on_session_end()
            self.cache.close()

    # -- event entry point ------------------------------------------------
    def handle_event(self, kind: str, payload: dict[str, Any] | None = None) -> None:
        payload = payload or {}
        with self._lock:
            if self._closed:
                return
            self.timeline.observe(kind, payload)
            now = self._clock()
            if kind == "speech_started":
                if self._turn_active:
                    self.timeline.finalize("barge-in")
                self._canceller.cancel_pending("barge-in")
                self._turn_active = False
                self._reset_narration()
                self._round_had_tool = False
                self._pending_calls.clear()
                self._cancel_timers()
                self._stop_filler("speech-started")
            elif kind == "speech_stopped":
                self._start_turn(now)
            elif kind == "user_transcript":
                pass  # observed by the timeline
            elif kind == "response_started":
                self._round_had_tool = False
            elif kind == "assistant_delta":
                pass  # text delta; real audio is handled by playback_started
            elif kind == "playback_started":
                self._on_real_audio(now)
            elif kind == "playback_stopped":
                pass
            elif kind == "tool_call":
                self._on_tool_call(payload, now)
            elif kind == "tool_result":
                call_id = str(payload.get("call_id") or "")
                if call_id:
                    self._pending_calls.discard(call_id)
            elif kind == "response_done":
                self._on_response_done(payload, now)
            elif kind == "approval_requested":
                self.set_awaiting_approval(True)
            elif kind == "approval_resolved":
                self.set_awaiting_approval(False)
            elif kind == "status":
                state = str(payload.get("state") or "")
                if state in {"starting", "connecting", "disconnected", "stopped", "reconnecting"}:
                    self._offline = True
                    self._stop_filler("offline")
                    self._cancel_timers()
                    if self._turn_active:
                        self.timeline.finalize(f"status-{state}")
                        self._turn_active = False
                elif state in {"connected", "listening"}:
                    self._offline = False
            elif kind == "error":
                pass

    # -- turn lifecycle ---------------------------------------------------
    def _start_turn(self, now: float) -> None:
        self._cancel_timers()
        self._stop_filler("new-turn")
        self._turn_active = True
        self._turn_started_at = now
        self._reset_narration()
        self._round_had_tool = False
        self._pending_calls.clear()
        self._heard_audio = False
        self._ambient_count = 0
        # _last_filler_at stays across turns so the cooldown prevents back-to-back cues.
        self._followup_scheduled = False
        self._schedule_timers(now, initial_delay_s=self.settings.delay_ms / 1000.0)

    def _reset_narration(self) -> None:
        """Reset the per-turn narration slot and invalidate in-flight synthesis."""
        self._narration_used = False
        self._tool_cue_filled = False
        self._narration_token += 1

    def _schedule_timers(self, now: float, *, initial_delay_s: float | None = None) -> None:
        if initial_delay_s is not None and initial_delay_s >= 0:
            self._initial_timer = self._schedule(
                initial_delay_s, lambda: self._maybe_play("thinking", "thinking")
            )
        if self.settings.followup_ms > 0 and not self._followup_scheduled:
            delay = max(0.0, self.settings.followup_ms / 1000.0)
            self._followup_scheduled = True
            self._schedule(delay, self._followup_callback)

    def _followup_callback(self) -> None:
        with self._lock:
            if not self._turn_ready() or not self._turn_active or self._heard_audio:
                return
            now = self._clock()
            if self._last_filler_at is not None:
                gap_ms = (now - self._last_filler_at) * 1000.0
                if gap_ms < self.settings.cooldown_ms:
                    remaining = (self.settings.cooldown_ms - gap_ms) / 1000.0
                    self._followup_scheduled = True
                    self._schedule(remaining, self._followup_callback)
                    return
            # The follow-up is the turn's second ambient cue. The tool
            # narration has its own slot and is not at risk here, so the
            # check-in can safely fill a long silent stretch even after the
            # generic cue already played.
            self._maybe_play("followup", "followup")

    def _on_real_audio(self, now: float) -> None:
        self._heard_audio = True
        self._cancel_timers()
        self._stop_filler("assistant-audio")

    def _on_tool_call(self, payload: dict[str, Any], now: float) -> None:
        raw_name = str(payload.get("name") or "")
        arguments = payload.get("arguments") or ""
        call_id = str(payload.get("call_id") or "")
        action, target = parse_mcplink_call(raw_name, arguments)
        if call_id:
            self._pending_calls.add(call_id)
        self._round_had_tool = True
        if action in {"search", "list", "describe"}:
            return  # internal gateway lookup: no domain cue
        if not target:
            return
        domain = domain_for_tool(target)
        self._cancel_handle(self._tool_timer)
        self._tool_cue_filled = False  # per tool call: narration vs fallback
        narration = None
        if not self._narration_used:
            candidate = build_narration(
                target, extract_tool_arguments(raw_name, arguments)
            )
            if candidate and candidate != self._last_text:
                narration = candidate
        if narration is not None:
            # Specific narration ("Searching the web for latest gyms."):
            # synthesise on the spot; the cached domain cue is the fallback if
            # TTS is slow (NARRATION_FALLBACK_MS) or fails outright.
            self._tool_timer = self._schedule(
                NARRATION_FALLBACK_MS / 1000.0,
                lambda d=domain: self._play_cached_tool_cue(d),
            )
            # Re-arm the generic cue as the last resort *after* the fallback
            # deadline: at its original delay it would fire first, take the
            # slot and block the specific tool cue via the cooldown. It is
            # cancelled as soon as the narration or the fallback plays.
            self._cancel_handle(self._initial_timer)
            self._initial_timer = self._schedule(
                (NARRATION_FALLBACK_MS + 300) / 1000.0,
                lambda: self._maybe_play("thinking", "thinking"),
            )
            self._start_narration(narration, domain)
        else:
            self._tool_timer = self._schedule(
                self.settings.tool_delay_ms / 1000.0,
                lambda d=domain: self._play_cached_tool_cue(d),
            )

    def _start_narration(self, text: str, domain: str) -> None:
        self._narration_token += 1
        token = self._narration_token

        def done(pcm: bytes | None) -> None:
            if pcm:
                self._finish_narration(token, domain, text, pcm)
            else:
                # TTS failed: fall back to the cached domain cue now instead
                # of waiting out the fallback timer.
                self._play_cached_tool_cue(domain)

        runner = self._narration_runner or self._default_narration_runner
        try:
            runner(text, done)
        except Exception:  # noqa: BLE001 - a runner failure must not break a turn
            logger.debug("Could not start narration synthesis", exc_info=True)
            self._play_cached_tool_cue(domain)

    def _default_narration_runner(
        self, text: str, done: Callable[[bytes | None], None]
    ) -> None:
        def work() -> None:
            try:
                pcm = self.cache.get_or_synthesize(text, NARRATION_TIMEOUT_S)
            except Exception:  # noqa: BLE001
                pcm = None
            done(pcm)

        threading.Thread(target=work, daemon=True, name="hippo-filler-narration").start()

    def _finish_narration(
        self, token: int, domain: str, text: str, pcm: bytes
    ) -> None:
        with self._lock:
            if (
                token != self._narration_token
                or self._narration_used
                or self._tool_cue_filled
            ):
                return  # turn ended or the cached fallback already acknowledged
            if not self._turn_active or self._heard_audio or not self._turn_ready():
                return
            now = self._clock()
            if self._last_filler_at is not None:
                gap_ms = (now - self._last_filler_at) * 1000.0
                if gap_ms < NARRATION_MIN_GAP_MS:
                    return  # never two cues back-to-back
            playback = self._playback
            if playback is None:
                return
            try:
                playback.play_filler(pcm, float(self.settings.volume))
            except Exception:  # noqa: BLE001 - audio failure must not break a turn
                logger.debug("Could not play a narration cue", exc_info=True)
                return
            self._narration_used = True
            self._tool_cue_filled = True
            self._last_filler_at = now
            self._last_text = text
            duration_ms = round(len(pcm) / 2 / self.settings.sample_rate * 1000)
            self.played.append(
                {
                    "domain": domain,
                    "reason": "narration",
                    "text": text,
                    "duration_ms": duration_ms,
                    "at": now,
                }
            )
            logger.info(
                "filler_played domain=%s reason=narration duration_ms=%d",
                domain,
                duration_ms,
            )
            # The narration won the tool-cue slot; the cached fallback and the
            # generic cue are redundant.
            self._cancel_handle(self._tool_timer)
            self._tool_timer = None
            self._cancel_handle(self._initial_timer)
            self._initial_timer = None

    def _play_cached_tool_cue(self, domain: str) -> None:
        """Play the cached tool-domain cue (narration fallback or normal cue).

        The generic "thinking" timer stays armed unless this cue can actually
        play.  Otherwise a blocked tool cue would leave the turn with no cue.
        """
        with self._lock:
            if self._tool_cue_filled:
                return
            if not self._turn_active or self._heard_audio or not self._turn_ready():
                return
            now = self._clock()
            if not self._domain_ready(domain):
                # Nothing cached for this domain: nudge a throttled retry and
                # keep the generic timer armed so the turn stays covered.
                self.cache.prewarm(background=True)
                return
            if not self._slot_free(now):
                return
            if self._maybe_play(domain, "tool"):
                self._tool_cue_filled = True
                # The tool cue won the slot; the generic cue is redundant.
                self._cancel_handle(self._initial_timer)
                self._initial_timer = None

    def _on_response_done(self, payload: dict[str, Any], now: float) -> None:
        status = str(payload.get("status") or "completed")
        if status != "completed":
            self._stop_filler("response-cancelled")
            self._cancel_timers()
            self._end_turn("response-cancelled")
            return
        if self._round_had_tool:
            # A tool round is not the end of the turn: the model answers (or
            # calls another tool) next. Keep timers so the follow-up can still
            # cover a long second pass; the final round closes the turn.
            return
        # Final text pass.  A short answer may already be playing; cues must stop.
        self._stop_filler("response-done")
        self._cancel_timers()
        self._end_turn("completed")

    def _end_turn(self, reason: str) -> None:
        self.timeline.finalize(reason)
        self._turn_active = False
        self._reset_narration()
        self._round_had_tool = False
        self._pending_calls.clear()
        self._followup_scheduled = False

    def _cancel_turn(self) -> None:
        self._cancel_timers()
        self._turn_active = False
        self._reset_narration()
        self._round_had_tool = False
        self._pending_calls.clear()

    # -- cue selection and playback --------------------------------------
    def _turn_ready(self) -> bool:
        return (
            self.enabled
            and not self._muted
            and not self._offline
            and not self._approval_wait
        )

    def _slot_free(self, now: float) -> bool:
        """True when the ambient cap and the cooldown both allow a cue."""
        if self._ambient_count >= 2:
            return False
        if self._last_filler_at is not None:
            gap_ms = (now - self._last_filler_at) * 1000.0
            if gap_ms < self.settings.cooldown_ms:
                return False
        return True

    def _domain_ready(self, domain: str) -> bool:
        """Non-mutating check: is any PCM cached for this domain?"""
        phrases = FILLER_PHRASES.get(domain) or FILLER_PHRASES["thinking"]
        return any(self.cache.audio_for(text) for text in phrases)

    def _maybe_play(self, domain: str, reason: str) -> bool:
        with self._lock:
            if not self._turn_active or self._heard_audio or not self._turn_ready():
                return False
            now = self._clock()
            if not self._slot_free(now):
                return False
            picked = self._choose_phrase(domain)
            if picked is None:
                # Nothing cached yet (TTS still booting): nudge a throttled
                # background retry so a late TTS server recovers mid-session.
                self.cache.prewarm(background=True)
                return False
            text, audio = picked
            playback = self._playback
            if playback is None:
                return False
            try:
                playback.play_filler(audio, float(self.settings.volume))
            except Exception:  # noqa: BLE001 - audio failure must not break a turn
                logger.debug("Could not play a filler cue", exc_info=True)
                return False
            self._ambient_count += 1
            self._last_filler_at = now
            self.played.append(
                {
                    "domain": domain,
                    "reason": reason,
                    "text": text,
                    "duration_ms": round(len(audio) / 2 / self.settings.sample_rate * 1000),
                    "at": now,
                }
            )
            logger.info(
                "filler_played domain=%s reason=%s count=%d duration_ms=%d",
                domain,
                reason,
                self._ambient_count,
                round(len(audio) / 2 / self.settings.sample_rate * 1000),
            )
            return True

    def _choose_phrase(self, domain: str) -> tuple[str, bytes] | None:
        """Round-robin a cached phrase for the domain, avoiding repeats.

        Phrases are considered in rotation order starting after the domain's
        last pick; a phrase used anywhere moments ago (``_last_text``) is
        preferred to be skipped, but a single-phrase domain may repeat.
        """
        phrases = FILLER_PHRASES.get(domain) or FILLER_PHRASES["thinking"]
        last = self._last_index.get(domain, -1)
        candidates: list[tuple[int, str, bytes]] = []
        for offset in range(1, len(phrases) + 1):
            index = (last + offset) % len(phrases)
            text = phrases[index]
            audio = self.cache.audio_for(text)
            if audio:
                candidates.append((index, text, audio))
        if not candidates:
            return None
        chosen = candidates[0]
        if len(phrases) > 1:
            for candidate in candidates:
                if candidate[1] != self._last_text:
                    chosen = candidate
                    break
        index, text, audio = chosen
        self._last_index[domain] = index
        self._last_text = text
        return text, audio

    # -- timers / cancellation -------------------------------------------
    def _schedule(self, delay_s: float, callback: Callable[[], None]) -> Any:
        try:
            handle = self._scheduler.schedule(delay_s, callback)
        except Exception:  # noqa: BLE001 - timer failure must not break a turn
            logger.debug("Could not schedule a filler timer", exc_info=True)
            return None
        self._timers.append(handle)
        return handle

    @staticmethod
    def _cancel_handle(handle: Any | None) -> None:
        if handle is None:
            return
        try:
            handle.cancel()
        except Exception:
            pass

    def _cancel_timers(self) -> None:
        for handle in self._timers:
            self._cancel_handle(handle)
        self._timers.clear()
        self._initial_timer = None
        self._tool_timer = None
        self._followup_scheduled = False

    def _stop_filler(self, reason: str) -> None:
        playback = self._playback
        if playback is None:
            return
        stop = getattr(playback, "stop_filler", None)
        if not callable(stop):
            return
        try:
            stop(float(self.settings.fade_ms))
        except Exception:  # noqa: BLE001 - audio failure must not break a turn
            logger.debug("Could not stop filler audio (%s)", reason, exc_info=True)

    def _on_cancel_hook(self, reason: str) -> None:
        with self._lock:
            self._stop_filler(reason)
            self._cancel_timers()
            if reason in {"barge-in", "shutdown"}:
                if self._turn_active:
                    self.timeline.finalize(reason)
                self._cancel_turn()

    def stop(self, reason: str = "stop") -> None:
        """Cancel any playing cue; used by stop/mute/approval/session switch."""
        self._canceller.cancel_pending(reason)
