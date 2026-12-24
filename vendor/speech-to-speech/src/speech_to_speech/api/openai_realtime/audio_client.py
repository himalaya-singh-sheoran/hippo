"""Native Python microphone/speaker client used by the ``talk`` and ``local`` commands.

The browser demo has separate browser-native WebSocket and WebRTC clients under
``demo/``. Those clients share the Realtime protocol with this module, but not
its OpenAI Python SDK, ``sounddevice``, or process-signal implementation.
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import logging
import math
import multiprocessing
import signal
import sys
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import dataclass, field
from importlib import import_module
from ipaddress import ip_address
from queue import Empty, Full, Queue
from threading import Event, Lock, Thread
from typing import Any, NoReturn, Optional
from urllib.parse import urlsplit, urlunsplit

from jsonschema import SchemaError, ValidationError
from jsonschema.validators import validator_for
from openai import AsyncOpenAI
from rich.console import Console
from websockets.exceptions import ConnectionClosed

from speech_to_speech.api.openai_realtime.echo_canceller import EchoCanceller
from speech_to_speech.api.openai_realtime.tool_followup import (
    TOOL_FOLLOWUP_COVERED,
    TOOL_FOLLOWUP_METADATA_KEY,
    TOOL_FOLLOWUP_WAIT,
    TOOL_INPUT_METADATA_KEY,
    tool_call_ids,
)
from speech_to_speech.api.openai_realtime.voice_controls import VoiceSelection, arrow_steps, has_terminal_arrows
from speech_to_speech.pause_controller import UtteranceCollector, classify_interruption, transcribe_pcm
from speech_to_speech.pipeline.transcript_logging import log_exception

logger = logging.getLogger(__name__)

_MAX_HELD_BYTES = 640_000
_AssistantTranscriptStream = tuple[str | None, str | None, int | None, int | None]
ToolExecutor = Callable[[str, dict[str, Any]], Awaitable[Any]]
_TOOL_CREATE_ID_METADATA_KEY = "s2s_local_tool_create_id"
_PLAYBACK_START_BUFFER_MS = 0.0


@dataclass(frozen=True)
class ToolResult:
    """A local tool output with a per-call follow-up response policy."""

    output: Any
    create_response: bool = True


@dataclass
class RealtimeAudioClientConfig:
    """Configuration for the packaged microphone/speaker Realtime client."""

    url: str = "ws://127.0.0.1:8765/v1/realtime"
    model: str = "local"
    api_key: Optional[str] = None
    send_rate: int = 16000
    recv_rate: int = 16000
    playback_buffer_ms: float = _PLAYBACK_START_BUFFER_MS
    chunk_size: int = 1024
    input_device: Optional[int] = None
    output_device: Optional[int] = None
    instructions: Optional[str] = None
    voice: Optional[str] = None
    voice_choices: list[str] = field(default_factory=list)
    print_json: bool = False
    verbose: bool = False
    block_mic_during_playback: bool = False
    vad_threshold: Optional[float] = None
    interrupt_response: bool = True
    echo_cancellation: bool = False
    cue_enabled: bool = False
    cue_model_dir: str = "models/cue-v5"
    # Cue runs on the GPU. On the CPU it needs 2.8 s per 10 s of audio, which
    # stalls the microphone path and delays or loses the word "stop".
    cue_device: str = "cuda"
    cue_stop_p: float = 0.93
    cue_hold: int = 2
    cue_cooldown_ms: int = 1500
    cue_pause_auto_resume_ms: float = 20000.0
    cue_false_stop_ms: float = 2000.0
    cue_pause_fade_ms: float = 30.0
    cue_pause_stt_url: str = "http://127.0.0.1:8090/v1/audio/transcriptions"
    cue_pause_stt_model: str = "parakeet-tdt-0.6b-v3-int8"
    # Spoken filler cue settings. The tool module owns synthesis/cache and the
    # turn state machine; these values only reach it through hippo.yaml and
    # let validate_config accept the runtime.client keys.
    filler_enabled: bool = True
    filler_delay_ms: int = 1100
    filler_tool_delay_ms: int = 250
    filler_followup_ms: int = 6500
    filler_cooldown_ms: int = 4000
    filler_volume: float = 0.75
    filler_fade_ms: int = 35
    log_transcripts: bool = False
    connection_retry_timeout_s: float = 30.0
    tools: list[dict[str, Any]] = field(default_factory=list)
    tool_executor: ToolExecutor | None = None
    tool_response_create: bool = True

    def __post_init__(self) -> None:
        if not 0 <= self.playback_buffer_ms < float("inf"):
            raise ValueError("playback_buffer_ms must be a finite non-negative number")
        if self.vad_threshold is not None and not 0 <= self.vad_threshold <= 1:
            raise ValueError("vad_threshold must be a number between 0 and 1")
        if self.echo_cancellation and self.block_mic_during_playback:
            raise ValueError("Echo cancellation cannot be combined with blocking the microphone during playback")
        if min(self.cue_pause_auto_resume_ms, self.cue_false_stop_ms, self.cue_pause_fade_ms) < 0:
            raise ValueError("cue pause timers must be non-negative")
        if min(
            self.filler_delay_ms,
            self.filler_tool_delay_ms,
            self.filler_followup_ms,
            self.filler_cooldown_ms,
            self.filler_fade_ms,
        ) < 0:
            raise ValueError("filler timers must be non-negative")
        if not 0 <= self.filler_volume <= 2:
            raise ValueError("filler_volume must be a number between 0 and 2")
        if any(not isinstance(voice, str) or not voice.strip() for voice in self.voice_choices):
            raise ValueError("voice_choices must contain non-empty voice names")
        self.voice_choices = list(dict.fromkeys(self.voice_choices))
        if self.voice_choices:
            if self.voice and self.voice not in self.voice_choices:
                self.voice_choices.insert(0, self.voice)
            self.voice = self.voice or self.voice_choices[0]

    @property
    def conversation_only(self) -> bool:
        """Use the clean display unless diagnostics or raw events were requested."""
        return not (self.verbose or self.print_json)


def load_realtime_tool_module(module_name: str) -> tuple[list[dict[str, Any]], ToolExecutor, bool]:
    """Load the explicit tool contract used by the ``talk`` and ``local`` CLIs."""

    if not module_name or not module_name.strip():
        raise ValueError("Tool module name must not be empty")
    module = import_module(module_name)
    try:
        tools = list(module.TOOLS)
    except AttributeError as exc:
        raise ValueError(f"Tool module {module_name!r} must define TOOLS") from exc
    executor = getattr(module, "execute_tool", None)
    if not callable(executor):
        raise ValueError(f"Tool module {module_name!r} must define callable execute_tool(name, arguments)")
    create_response = getattr(module, "CREATE_RESPONSE", True)
    if not isinstance(create_response, bool):
        raise ValueError(f"Tool module {module_name!r} CREATE_RESPONSE must be a boolean")
    _validate_tool_config(tools, executor)
    return tools, executor, create_response


def _validate_tool_config(tools: list[dict[str, Any]], executor: ToolExecutor | None) -> dict[str, Any]:
    if tools and executor is None:
        raise ValueError("A tool_executor is required when tools are configured")
    if tools and not callable(executor):
        raise ValueError("tool_executor must be callable")
    validators: dict[str, Any] = {}
    for tool in tools:
        if not isinstance(tool, dict) or tool.get("type") != "function":
            raise ValueError("Each local client tool must be a function tool definition")
        name = tool.get("name")
        if not isinstance(name, str) or not name:
            raise ValueError("Each local client tool must have a non-empty name")
        if name in validators:
            raise ValueError(f"Duplicate local client tool name: {name}")
        parameters = tool.get("parameters", {})
        if not isinstance(parameters, dict):
            raise ValueError(f"Tool {name!r} parameters must be a JSON Schema object")
        validator_class = validator_for(parameters)
        try:
            validator_class.check_schema(parameters)
        except SchemaError as exc:
            raise ValueError(f"Tool {name!r} parameters are not a valid JSON Schema: {exc}") from exc
        validators[name] = validator_class(parameters)
    return validators


def normalize_realtime_url(url: str) -> tuple[str, str]:
    """Convert a full Realtime endpoint into the base URLs expected by the SDK."""

    parsed = urlsplit(url.strip())
    if parsed.scheme not in {"ws", "wss", "http", "https"} or not parsed.netloc:
        raise ValueError("--url must be an absolute ws://, wss://, http://, or https:// URL")
    if parsed.query or parsed.fragment:
        raise ValueError("--url must not include a query string or fragment")

    path = parsed.path.rstrip("/")
    if not path.endswith("/realtime"):
        raise ValueError("--url must be the full Realtime endpoint ending in /realtime")

    sdk_path = path[: -len("/realtime")]
    websocket_scheme = "wss" if parsed.scheme in {"wss", "https"} else "ws"
    http_scheme = "https" if websocket_scheme == "wss" else "http"
    websocket_base_url = urlunsplit((websocket_scheme, parsed.netloc, sdk_path, "", ""))
    base_url = urlunsplit((http_scheme, parsed.netloc, sdk_path, "", ""))
    return base_url, websocket_base_url


def _make_client(config: RealtimeAudioClientConfig) -> AsyncOpenAI:
    base_url, websocket_base_url = normalize_realtime_url(config.url)
    client_kwargs: dict[str, Any] = {
        "base_url": base_url,
        "websocket_base_url": websocket_base_url,
    }
    api_key = config.api_key
    if api_key is None:
        hostname = urlsplit(config.url.strip()).hostname
        try:
            is_loopback = hostname == "localhost" or (hostname is not None and ip_address(hostname).is_loopback)
        except ValueError:
            is_loopback = False
        if is_loopback:
            api_key = "local"
    # Omitting the key for non-loopback endpoints lets the SDK read OPENAI_API_KEY.
    if api_key is not None:
        client_kwargs["api_key"] = api_key
    return AsyncOpenAI(**client_kwargs)


def build_session_update(config: RealtimeAudioClientConfig) -> dict[str, Any]:
    """Build the Realtime session update used by local and standalone clients."""

    _validate_tool_config(config.tools, config.tool_executor)

    def maybe_pcm_format(rate: int) -> Optional[dict[str, Any]]:
        # The OpenAI SDK models only validate explicit PCM formats at 24 kHz.
        # Omitting the format selects this server's native 16 kHz pipeline rate.
        if rate == 16000:
            return None
        if rate == 24000:
            return {"type": "audio/pcm", "rate": 24000}
        raise ValueError(
            f"Unsupported rate {rate}. Use 16000 for the local pipeline default "
            "or 24000 for the OpenAI Realtime PCM schema."
        )

    turn_detection: dict[str, Any] = {"type": "server_vad", "interrupt_response": config.interrupt_response}
    if config.vad_threshold is not None:
        turn_detection["threshold"] = config.vad_threshold
    input_config: dict[str, Any] = {"turn_detection": turn_detection}
    output_config: dict[str, Any] = {}

    input_format = maybe_pcm_format(config.send_rate)
    output_format = maybe_pcm_format(config.recv_rate)
    if input_format is not None:
        input_config["format"] = input_format
    if output_format is not None:
        output_config["format"] = output_format
    if config.voice:
        output_config["voice"] = config.voice

    session: dict[str, Any] = {
        "type": "realtime",
        "extensions": [
            "speech_to_speech.input_audio_transcription.snapshot",
            "speech_to_speech.playback.progress",
        ],
        "audio": {
            "input": input_config,
            "output": output_config,
        },
    }
    if config.instructions:
        session["instructions"] = config.instructions
    if config.tools:
        session["tools"] = config.tools
        session["tool_choice"] = "auto"
    return {"type": "session.update", "session": session}


class PlaybackBuffer:
    """Thread-safe audio state shared by the Realtime loop and sounddevice callbacks."""

    def __init__(self, recv_rate: int, startup_buffer_ms: float = _PLAYBACK_START_BUFFER_MS) -> None:
        if recv_rate <= 0:
            raise ValueError("recv_rate must be positive")
        if not 0 <= startup_buffer_ms < float("inf"):
            raise ValueError("startup_buffer_ms must be a finite non-negative number")
        self.recv_rate = recv_rate
        self._startup_buffer_bytes = int(recv_rate * 2 * startup_buffer_ms / 1000)
        self._startup_buffer_bytes -= self._startup_buffer_bytes % 2
        self._audio = bytearray()
        self._lock = Lock()
        self._active_until = 0.0
        self._playing = False
        self._input_complete = False
        self._paused = False
        self._gain = 1.0
        self._fade_samples = 0
        # Filler PCM is a separate low-priority track: it plays only while no
        # assistant audio is playing and never changes assistant progress.
        self._filler = bytearray()
        self._filler_gain = 1.0
        self._filler_fade_samples = 0
        self._filler_stopping = False
        # Samples handed to the speaker since the counter was last reset. The
        # client reports this so a cancelled answer keeps only the heard text.
        self._played_bytes = 0

    def clear(self) -> None:
        with self._lock:
            self._active_until = 0.0
            self._audio.clear()
            self._playing = False
            self._input_complete = False
            self._paused = False
            self._gain = 1.0
            self._fade_samples = 0
            self._filler.clear()
            self._filler_gain = 1.0
            self._filler_fade_samples = 0
            self._filler_stopping = False

    def reset_played(self) -> None:
        """Start counting the heard audio of one assistant item from zero."""
        with self._lock:
            self._played_bytes = 0

    def pause(self, fade_ms: float = 0.0) -> None:
        """Stop the speaker and keep the unplayed answer for a later resume."""
        with self._lock:
            self._fade_samples = int(self.recv_rate * max(0.0, fade_ms) / 1000)
            if self._fade_samples <= 0:
                self._gain = 0.0
            self._paused = True

    def resume(self, fade_ms: float = 0.0) -> None:
        """Continue the preserved answer with a short fade-in."""
        with self._lock:
            self._fade_samples = int(self.recv_rate * max(0.0, fade_ms) / 1000)
            self._gain = 0.0 if self._fade_samples > 0 else 1.0
            self._paused = False

    def _stop_filler_locked(self, fade_ms: float) -> None:
        if not self._filler:
            self._filler_stopping = False
            self._filler_fade_samples = 0
            return
        fade = int(self.recv_rate * max(0.0, float(fade_ms)) / 1000)
        if fade <= 0 or self._playing or self._audio:
            self._filler.clear()
            self._filler_stopping = False
            self._filler_fade_samples = 0
            self._filler_gain = 1.0
        else:
            self._filler_stopping = True
            self._filler_fade_samples = fade
            self._filler_gain = 1.0

    def play_filler(self, audio: bytes, volume: float = 1.0) -> None:
        """Queue a short spoken cue on the low-priority filler track."""
        if not audio:
            return
        pcm = bytes(audio)
        if len(pcm) % 2:
            pcm = pcm[:-1]
        if not pcm:
            return
        gain = max(0.0, min(2.0, float(volume)))
        scaled = self._scale(pcm, gain, gain)
        with self._lock:
            if self._paused:
                return
            # Local patch (Hippo filler cues): a cue is stale once the answer
            # has started. If real audio is buffered or has played, accepting
            # this cue would let it resurface in a streaming gap underneath
            # the answer. Drop it instead; reset_played() (new response item)
            # and clear() re-arm cues for the next wait.
            if self._audio or self._played_bytes > 0:
                return
            self._filler = bytearray(scaled)
            self._filler_gain = 1.0
            self._filler_fade_samples = 0
            self._filler_stopping = False

    def stop_filler(self, fade_ms: float = 0.0) -> None:
        """Fade and drop the filler track; never touches assistant audio."""
        with self._lock:
            self._stop_filler_locked(fade_ms)

    def _write_filler(self, outdata: Any, needed: int) -> None:
        if not self._filler or not needed:
            return
        take = min(needed, len(self._filler))
        if take <= 0:
            return
        chunk = bytes(self._filler[:take])
        if self._filler_stopping and self._filler_fade_samples > 0:
            start = self._filler_gain
            end = max(0.0, start - take / self._filler_fade_samples)
            chunk = self._scale(chunk, start, end)
            self._filler_gain = end
            if end <= 0.0:
                self._filler.clear()
                self._filler_stopping = False
                self._filler_fade_samples = 0
        outdata[:take] = chunk
        del self._filler[:take]

    def append(self, audio: bytes) -> None:
        if not audio:
            return
        with self._lock:
            # Real assistant audio always wins: drop the cue at once so the two
            # tracks never talk over each other.
            self._stop_filler_locked(0.0)
            if self._input_complete and not self._audio:
                self._playing = False
            self._input_complete = False
            self._audio.extend(audio)
            self._active_until = time.monotonic() + max(0.15, len(audio) / (2 * self.recv_rate))

    def finish(self) -> None:
        """Allow a completed short response to play before reaching the startup target."""

        with self._lock:
            self._input_complete = True

    def is_active(self) -> bool:
        with self._lock:
            return bool(self._audio) or time.monotonic() < self._active_until

    @staticmethod
    def _scale(samples: bytes, start_gain: float, end_gain: float) -> bytes:
        if start_gain >= 0.999 and end_gain >= 0.999:
            return samples
        import numpy as np

        block = np.frombuffer(samples, dtype="<i2").astype(np.float32)
        gains = np.linspace(start_gain, end_gain, block.size, dtype=np.float32, endpoint=False)
        return np.clip(block * gains, -32768, 32767).astype("<i2").tobytes()

    def _write_fade_in(self, outdata: Any, available: int) -> None:
        start = self._gain
        end = min(1.0, start + (available / self._fade_samples if self._fade_samples else 1.0))
        outdata[:available] = self._scale(bytes(self._audio[:available]), start, end)
        self._gain = end

    def write(self, outdata: Any) -> None:
        needed = len(outdata)
        with self._lock:
            if self._paused:
                if self._gain > 0.0:
                    take = min(needed, len(self._audio))
                    if take:
                        start = self._gain
                        end = max(0.0, start - (take / self._fade_samples if self._fade_samples else 1.0))
                        outdata[:take] = self._scale(bytes(self._audio[:take]), start, end)
                        del self._audio[:take]
                        self._played_bytes += take
                        self._gain = end
                    if take < needed:
                        outdata[take:] = b"\x00" * (needed - take)
                else:
                    outdata[:] = b"\x00" * needed
                return
            if not self._playing:
                ready = len(self._audio) >= self._startup_buffer_bytes
                if not ready and not (self._input_complete and self._audio):
                    outdata[:] = b"\x00" * needed
                    if not self._audio:
                        self._write_filler(outdata, needed)
                    return
                self._playing = True
            available = min(needed, len(self._audio))
            if available:
                # No overlap: any leftover filler is dropped once assistant
                # audio reaches the speaker callback.
                self._stop_filler_locked(0.0)
                if self._gain < 1.0:
                    self._write_fade_in(outdata, available)
                else:
                    outdata[:available] = self._audio[:available]
                del self._audio[:available]
                self._played_bytes += available
            if available < needed:
                outdata[available:] = b"\x00" * (needed - available)
                self._playing = False
            if not self._audio and self._input_complete:
                self._playing = False
            if available == 0 and not self._audio:
                self._write_filler(outdata, needed)

    @property
    def buffered_bytes(self) -> int:
        with self._lock:
            return len(self._audio)

    @property
    def filler_buffered_bytes(self) -> int:
        with self._lock:
            return len(self._filler)

    @property
    def played_ms(self) -> int:
        """Length of the audio this item already sent to the speaker."""
        with self._lock:
            return round(self._played_bytes / 2 / self.recv_rate * 1000)


class PlaybackProgress:
    """Tracks the assistant audio item that plays and the part that was heard.

    The client reports its heard position while an answer plays, so the server
    can keep only the spoken words in the conversation when a barge-in cuts the
    answer. Reports are monotonic per item and stop when the item changes.
    """

    REPORT_INTERVAL_S = 0.25

    def __init__(self) -> None:
        self._lock = Lock()
        self.item_id: str | None = None
        self.sent_ms = -1

    def start(self, item_id: str) -> bool:
        """Track a new assistant item; True when the item changed."""
        with self._lock:
            if self.item_id == item_id:
                return False
            self.item_id = item_id
            self.sent_ms = -1
            return True

    def reset(self) -> None:
        with self._lock:
            self.item_id = None
            self.sent_ms = -1

    def report(self, played_ms: int) -> dict[str, Any] | None:
        """One progress frame when more of the item reached the speaker."""
        with self._lock:
            item_id = self.item_id
            if item_id is None or played_ms <= self.sent_ms:
                return None
            self.sent_ms = played_ms
            return {
                "type": "speech_to_speech.playback.progress",
                "item_id": item_id,
                "audio_end_ms": played_ms,
            }


class _FriendlyEventRenderer:
    def __init__(self, *, conversation_only: bool = False, console: Console | None = None) -> None:
        self.conversation_only = conversation_only
        self.console = console or Console(highlight=False, markup=False, soft_wrap=True)
        self.ready_announced = False
        # Input transcription events can arrive out of order across items.
        self.user_transcript_by_item: dict[str | None, str] = {}
        self.user_snapshot_by_item: dict[str | None, str] = {}
        self.live_user_width = 0
        self.saw_user_speech = False
        self.live_assistant_stream: _AssistantTranscriptStream | None = None
        self.streamed_assistant_transcripts: set[_AssistantTranscriptStream] = set()
        self.status = ""
        self.status_visible = False
        # Set only when an event sink observes playback; keeps the terminal path untouched.
        self.playback_active = False

    def print_conversation(self, text: str, *, style: str, end: str = "\n") -> None:
        self._clear_status()
        if self.conversation_only:
            self.console.print(text, style=style, end=end, markup=False, highlight=False, soft_wrap=True)
        else:
            print(text, end=end, flush=True)
        if end == "\n":
            self._draw_status()

    def show_status(self, text: str) -> None:
        """Keep one status line below the conversation, rewritten in place on a terminal."""
        if not (self.conversation_only and self.console.is_terminal):
            self.print_conversation(text, style="cyan")
            return
        # A wrapped line could not be cleared in place.
        self.status = text[: max(1, self.console.width - 1)]
        self._draw_status()

    def clear_status(self) -> None:
        self._clear_status()
        self.status = ""

    def _clear_status(self) -> None:
        if self.status_visible:
            self.console.file.write("\r\x1b[2K")
            self.console.file.flush()
            self.status_visible = False

    def _draw_status(self) -> None:
        # Wait for a streamed assistant line to finish before taking the cursor line.
        if not self.status or self.live_assistant_stream is not None:
            return
        self._clear_status()
        self.console.print(self.status, style="cyan", end="", markup=False, highlight=False, soft_wrap=True)
        self.status_visible = True

    def announce_ready(self) -> None:
        if self.conversation_only and not self.ready_announced:
            self.print_conversation("Ready — start speaking.", style="cyan")
            self.ready_announced = True

    def render_live_user_text(self, text: str, *, final: bool = False) -> None:
        line = f"USER: {text}"
        if self.conversation_only:
            if final:
                self.print_conversation(line, style="yellow")
            return
        padded = line + (" " * max(0, self.live_user_width - len(line)))
        if final:
            print(f"\r{padded}", flush=True)
            self.live_user_width = 0
            return
        print(f"\r{padded}", end="", flush=True)
        self.live_user_width = len(line)

    def clear_live_user_text(self) -> None:
        if self.live_user_width == 0:
            return
        print("\r" + (" " * self.live_user_width) + "\r", end="", flush=True)
        self.live_user_width = 0

    @staticmethod
    def _assistant_stream_key(event: Any) -> _AssistantTranscriptStream:
        return (
            getattr(event, "response_id", None),
            getattr(event, "item_id", None),
            getattr(event, "output_index", None),
            getattr(event, "content_index", None),
        )

    def render_assistant_text_delta(self, event: Any) -> None:
        delta = event.delta or ""
        if not delta:
            return
        self.clear_live_user_text()
        stream_key = self._assistant_stream_key(event)
        if self.live_assistant_stream != stream_key:
            self.finish_live_assistant_text()
            delta = delta.lstrip()
            if not delta:
                return
            self.print_conversation("ASSISTANT: ", style="green", end="")
            self.live_assistant_stream = stream_key
        self.streamed_assistant_transcripts.add(stream_key)
        self.print_conversation(delta, style="green", end="")

    def render_assistant_text_done(self, event: Any) -> None:
        stream_key = self._assistant_stream_key(event)
        if self.live_assistant_stream == stream_key:
            self.finish_live_assistant_text()
        if stream_key in self.streamed_assistant_transcripts:
            self.streamed_assistant_transcripts.remove(stream_key)
            return
        self.clear_live_user_text()
        self.finish_live_assistant_text()
        self.print_conversation(f"ASSISTANT: {event.transcript or ''}", style="green")

    def finish_live_assistant_text(self) -> None:
        if self.live_assistant_stream is not None:
            self.live_assistant_stream = None
            self.print_conversation("", style="green")

    def reset_assistant_text(self) -> None:
        self.finish_live_assistant_text()
        self.streamed_assistant_transcripts.clear()

    def finish_assistant_response(self, response_id: str | None) -> None:
        self.finish_live_assistant_text()
        self.streamed_assistant_transcripts = {
            stream_key for stream_key in self.streamed_assistant_transcripts if stream_key[0] != response_id
        }


def _flush_playback_progress(
    playback: PlaybackBuffer | _PlaybackCommands,
    progress: PlaybackProgress | None,
    pending_sends: list[dict[str, Any]] | None,
) -> None:
    """Send the final heard position before the client drops playback."""
    if progress is None:
        return
    if pending_sends is not None and isinstance(playback, PlaybackBuffer):
        frame = progress.report(playback.played_ms)
        if frame is not None:
            pending_sends.append(frame)
    progress.reset()


def _make_event_emitter(
    event_sink: Callable[[dict[str, Any]], None] | None,
) -> Callable[..., None] | None:
    """Wrap an optional observer so sink failures can never break the audio session."""
    if event_sink is None:
        return None

    def emit(kind: str, **payload: Any) -> None:
        event: dict[str, Any] = {"type": kind}
        event.update(payload)
        try:
            event_sink(event)
        except Exception:
            logger.exception("Realtime event sink failed")

    return emit


def _mark_playback_stopped(renderer: _FriendlyEventRenderer, emit: Callable[..., None] | None) -> None:
    if not renderer.playback_active:
        return
    renderer.playback_active = False
    if emit is not None:
        emit("playback_stopped")


def handle_server_event(
    event: Any,
    *,
    playback: PlaybackBuffer | _PlaybackCommands,
    renderer: _FriendlyEventRenderer,
    print_json: bool,
    interrupt_response: bool = True,
    progress: PlaybackProgress | None = None,
    pending_sends: list[dict[str, Any]] | None = None,
    emit: Callable[..., None] | None = None,
) -> None:
    """Apply one Realtime lifecycle event to local playback and console state."""

    if print_json:
        renderer.finish_live_assistant_text()
        try:
            print(f"EVENT: {event.model_dump_json()}", flush=True)
        except Exception:
            print(f"EVENT: {event}", flush=True)

    if renderer.conversation_only and event.type in {
        "speech_to_speech.input_audio_transcription.snapshot",
        "conversation.item.input_audio_transcription.delta",
    }:
        # Only the final transcript belongs in this display. Hidden partials must
        # not end an assistant line or leave drafts in redirected terminal output.
        return

    if event.type == "session.created":
        renderer.finish_live_assistant_text()
        if not renderer.conversation_only:
            print("Connected.", flush=True)
        if emit is not None:
            emit("status", state="connected")
    elif event.type == "session.updated":
        if renderer.conversation_only:
            renderer.announce_ready()
        else:
            renderer.finish_live_assistant_text()
            print(f"EVENT: {event.type}", flush=True)
        if emit is not None:
            emit("listening")
    elif event.type == "input_audio_buffer.speech_started":
        renderer.finish_live_assistant_text()
        # Without barge-in the server keeps the response, so its queued audio must keep playing.
        if interrupt_response:
            _flush_playback_progress(playback, progress, pending_sends)
            playback.clear()
            _mark_playback_stopped(renderer, emit)
        if renderer.saw_user_speech and not renderer.conversation_only:
            print("", flush=True)
        renderer.saw_user_speech = True
        if emit is not None:
            emit("speech_started")
    elif event.type == "input_audio_buffer.speech_stopped":
        if emit is not None:
            emit("speech_stopped")
        return
    elif event.type == "speech_to_speech.input_audio_transcription.snapshot":
        renderer.finish_live_assistant_text()
        item_id = getattr(event, "item_id", None)
        transcript = getattr(event, "transcript", "") or ""
        renderer.user_snapshot_by_item[item_id] = transcript
        display_text = transcript.strip()
        if display_text:
            renderer.render_live_user_text(display_text)
    elif event.type == "conversation.item.input_audio_transcription.delta":
        renderer.finish_live_assistant_text()
        item_id = getattr(event, "item_id", None)
        transcript = renderer.user_transcript_by_item.get(item_id, "") + (event.delta or "")
        renderer.user_transcript_by_item[item_id] = transcript
        snapshot = renderer.user_snapshot_by_item.get(item_id)
        display_text = (snapshot if snapshot is not None else transcript).strip()
        if display_text:
            renderer.render_live_user_text(display_text)
    elif event.type == "conversation.item.input_audio_transcription.completed":
        renderer.finish_live_assistant_text()
        item_id = getattr(event, "item_id", None)
        transcript = event.transcript or ""
        renderer.render_live_user_text(transcript.strip(), final=True)
        renderer.user_transcript_by_item.pop(item_id, None)
        renderer.user_snapshot_by_item.pop(item_id, None)
        if emit is not None and transcript.strip():
            emit("user_transcript", text=transcript.strip())
    elif event.type == "conversation.item.input_audio_transcription.failed":
        renderer.clear_live_user_text()
        renderer.finish_live_assistant_text()
        item_id = getattr(event, "item_id", None)
        renderer.user_transcript_by_item.pop(item_id, None)
        renderer.user_snapshot_by_item.pop(item_id, None)
        error = getattr(event, "error", None)
        err_type = getattr(error, "type", "transcription_error") if error else "transcription_error"
        err_msg = (
            getattr(error, "message", "Input audio transcription failed")
            if error
            else "Input audio transcription failed"
        )
        renderer.print_conversation(f"ERROR: {err_type}: {err_msg}", style="red")
        if emit is not None:
            emit("error", message=f"{err_type}: {err_msg}")
    elif event.type == "response.created":
        renderer.clear_live_user_text()
        renderer.finish_live_assistant_text()
        if progress is not None:
            progress.reset()
        if isinstance(playback, PlaybackBuffer):
            playback.reset_played()
        if not renderer.conversation_only:
            print("ASSISTANT: <response started>", flush=True)
        if emit is not None:
            emit("response_started")
    elif event.type in {"response.output_item.added", "response.output_item.done"}:
        return
    elif event.type == "response.output_audio.delta":
        playback.append(base64.b64decode(event.delta))
        if emit is not None and not renderer.playback_active:
            renderer.playback_active = True
            emit("playback_started")
        if progress is not None and getattr(event, "item_id", None):
            if progress.start(event.item_id) and isinstance(playback, PlaybackBuffer):
                playback.reset_played()
    elif event.type == "response.output_audio.done":
        playback.finish()
        renderer.finish_live_assistant_text()
        if not renderer.conversation_only:
            print("ASSISTANT: <audio done>", flush=True)
    elif event.type == "response.output_audio_transcript.delta":
        renderer.render_assistant_text_delta(event)
        delta = event.delta or ""
        if emit is not None and delta:
            emit("assistant_delta", delta=delta)
    elif event.type == "response.output_audio_transcript.done":
        renderer.render_assistant_text_done(event)
        if emit is not None:
            emit("assistant_text", text=event.transcript or "")
    elif event.type == "response.function_call_arguments.done":
        if emit is not None:
            arguments = event.arguments if isinstance(event.arguments, str) else str(event.arguments or "")
            emit(
                "tool_call",
                name=getattr(event, "name", "") or "",
                arguments=arguments[:800],
                call_id=getattr(event, "call_id", "") or "",
            )
        if not renderer.conversation_only:
            renderer.finish_live_assistant_text()
            print(
                f"TOOL: {event.name} call_id={event.call_id} arguments={event.arguments}",
                flush=True,
            )
    elif event.type == "response.done":
        renderer.finish_assistant_response(getattr(event.response, "id", None))
        if event.response.status == "cancelled":
            _flush_playback_progress(playback, progress, pending_sends)
            playback.clear()
        else:
            playback.finish()
        if not renderer.conversation_only:
            print(f"ASSISTANT: <response {event.response.status}>", flush=True)
        elif event.response.status not in {"completed", "cancelled"}:
            renderer.print_conversation(f"ERROR: response {event.response.status}", style="red")
        if emit is not None:
            emit("response_done", status=event.response.status)
            if event.response.status not in {"completed", "cancelled"}:
                emit("error", message=f"response {event.response.status}")
        _mark_playback_stopped(renderer, emit)
    elif event.type == "output_audio_buffer.cleared":
        playback.clear()
        _mark_playback_stopped(renderer, emit)
    elif event.type == "error":
        renderer.clear_live_user_text()
        renderer.finish_live_assistant_text()
        renderer.print_conversation(f"ERROR: {event.error.type}: {event.error.message}", style="red")
        if emit is not None:
            emit("error", message=f"{event.error.type}: {event.error.message}")
    else:
        if not renderer.conversation_only:
            renderer.clear_live_user_text()
            renderer.finish_live_assistant_text()
            print(f"EVENT: {event.type}", flush=True)


@dataclass(frozen=True)
class _ToolExecutionResult:
    call_id: str
    output: str
    create_response: bool


@dataclass
class _ToolResponseBatch:
    """Execution and delivery state scoped to one Realtime response."""

    call_ids: set[str] = field(default_factory=set)
    execution_tasks: set[asyncio.Task[None]] = field(default_factory=set)
    output_indices: dict[str, int] = field(default_factory=dict)
    authoritative_call_ids: set[str] = field(default_factory=set)
    ordered_call_ids: list[str] = field(default_factory=list)
    delivered_call_ids: set[str] = field(default_factory=set)
    results: dict[str, _ToolExecutionResult] = field(default_factory=dict)
    pending_deliveries: int = 0
    completed: bool = False
    successful: bool = False
    cancelled: bool = False
    create_response: bool = False


class _ToolCoordinatorError(RuntimeError):
    """Raised when the server rejects a tool follow-up response permanently."""


def _call_local_hook(hook: Any, label: str) -> None:
    """Tell an injected executor that a response started or ended."""
    if not callable(hook):
        return
    try:
        hook()
    except Exception:
        logger.exception("A local tool %s hook failed", label)


class _ToolCallCoordinator:
    """Execute declared tools without blocking event reception or racing responses."""

    def __init__(
        self,
        conn: Any,
        config: RealtimeAudioClientConfig,
        emit: Callable[..., None] | None = None,
    ) -> None:
        self._conn = conn
        self._emit = emit
        self._executor = config.tool_executor
        self._tool_validators = _validate_tool_config(config.tools, self._executor)
        self._default_create_response = config.tool_response_create
        self._notify_user_transcript = getattr(self._executor, "on_user_transcript", None)
        self._notify_response_started = getattr(self._executor, "on_response_started", None)
        self._notify_response_done = getattr(self._executor, "on_response_done", None)
        self._active_response_id: str | None = None
        self._pending_tool_flushes = 0
        self._pending_create_id: str | None = None
        self._pending_create_saw_response = False
        self._waiting_for_response_after_collision = False
        # Keep results in history while speech can still reopen.
        self._user_turn_open = False
        self._user_turn_item_id: str | None = None
        self._queued_tool_results: dict[str, set[str]] = {}
        self._pending_create_call_ids: set[str] = set()
        self._pending_create_marked_call_ids: set[str] = set()
        self._answered_tool_call_ids: set[str] = set()
        self._next_create_sequence = 0
        self._tool_batches: dict[str, _ToolResponseBatch] = {}
        self._tool_batch_order: list[str] = []
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._delivery_lock = asyncio.Lock()
        self._follow_up_lock = asyncio.Lock()
        self._failure: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._closing = False

    def handle_event(self, event: Any) -> None:
        if self._closing:
            return
        if event.type == "response.created":
            response = event.response
            self._active_response_id = getattr(response, "id", None)
            _call_local_hook(self._notify_response_started, "response started")
            metadata = getattr(response, "metadata", None)
            create_id = metadata.get(_TOOL_CREATE_ID_METADATA_KEY) if isinstance(metadata, Mapping) else None
            if create_id and create_id == self._pending_create_id:
                self._pending_create_id = None
                self._pending_create_saw_response = False
                self._consume_tool_results(self._pending_create_call_ids)
                self._pending_create_call_ids.clear()
                self._pending_create_marked_call_ids.clear()
            elif self._pending_create_id is not None:
                self._pending_create_saw_response = True
        elif event.type == "response.output_item.added":
            item = getattr(event, "item", None)
            if getattr(item, "type", None) == "function_call":
                response_id = getattr(event, "response_id", None) or self._active_response_id
                output_index = getattr(event, "output_index", None)
                call_id = getattr(item, "call_id", None)
                if (
                    isinstance(response_id, str)
                    and response_id
                    and isinstance(output_index, int)
                    and isinstance(call_id, str)
                    and call_id
                ):
                    self._register_call_order(response_id, call_id, output_index)
        elif event.type == "response.function_call_arguments.done":
            response_id = getattr(event, "response_id", None) or self._active_response_id
            if isinstance(response_id, str) and response_id:
                self._schedule_call(response_id, event)
        elif event.type == "response.done":
            self._handle_response_done(event.response)
        elif event.type == "error":
            self._handle_error(event.error)
        elif event.type == "input_audio_buffer.speech_started":
            self._user_turn_open = True
            self._user_turn_item_id = getattr(event, "item_id", None)
        elif event.type == "input_audio_buffer.committed":
            if self._user_turn_open and self._user_turn_item_id in (None, getattr(event, "item_id", None)):
                self._user_turn_open = False
                self._kick_follow_up()
        elif event.type == "conversation.item.input_audio_transcription.completed":
            self._notify_transcript(getattr(event, "transcript", "") or "")
            if self._waiting_for_response_after_collision:
                self._waiting_for_response_after_collision = False
                self._kick_follow_up()

    async def start(self) -> None:
        """Give an injected executor a chance to warm up before the first call."""
        # Let an executor send events (tool trace, desktop permission cards).
        sink_setter = getattr(self._executor, "set_event_sink", None)
        if callable(sink_setter):
            try:
                sink_setter(self._emit)
            except Exception:
                logger.exception("A local tool event hook failed")
        # The link lets an executor speak on its own, e.g. when the user sends
        # a mail from the browser preview page.
        notifier = getattr(self._executor, "on_connection", None)
        if callable(notifier):
            try:
                notifier(self._conn)
            except Exception:
                logger.exception("A local tool connection hook failed")
        starter = getattr(self._executor, "on_session_start", None)
        if not callable(starter):
            return
        try:
            pending = starter()
            if inspect.isawaitable(pending):
                await pending
        except Exception:
            logger.exception("A local tool session hook failed")

    def _notify_transcript(self, text: str) -> None:
        """Let an executor see user speech, e.g. to confirm a spoken URL."""
        if not callable(self._notify_user_transcript):
            return
        try:
            self._notify_user_transcript(text)
        except Exception:
            logger.exception("A local tool transcript hook failed")

    async def _execute_tool(self, call_id: str, name: Any, raw_arguments: Any) -> _ToolExecutionResult:
        display_name = name if isinstance(name, str) and name else "<unnamed>"
        create_response = self._default_create_response
        ok = True
        started = time.monotonic()
        try:
            if not isinstance(name, str) or name not in self._tool_validators:
                raise ValueError(f"unknown tool {display_name!r}")
            if not isinstance(raw_arguments, str):
                raise ValueError("arguments must be a JSON string")
            try:
                arguments = json.loads(raw_arguments)
            except json.JSONDecodeError as exc:
                raise ValueError(f"arguments are not valid JSON: {exc.msg}") from exc
            if not isinstance(arguments, dict):
                raise ValueError("arguments must decode to a JSON object")
            try:
                self._tool_validators[name].validate(arguments)
            except ValidationError as exc:
                raise ValueError(f"arguments do not match the declared schema: {exc.message}") from exc

            assert self._executor is not None
            pending_result = self._executor(name, arguments)
            if not inspect.isawaitable(pending_result):
                raise TypeError("tool_executor must return an awaitable")
            result = await pending_result
            if isinstance(result, ToolResult):
                if not isinstance(result.create_response, bool):
                    raise TypeError("ToolResult.create_response must be a boolean")
                create_response = result.create_response
                result = result.output
            if isinstance(result, str):
                output = result
            else:
                try:
                    output = json.dumps(result)
                except (TypeError, ValueError) as exc:
                    raise ValueError("tool result is not JSON serializable") from exc
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            ok = False
            message = f"{type(exc).__name__}: {exc}"
            log_exception(logger, f"Local tool {display_name} failed", exc, level=logging.DEBUG)
            print(f"TOOL ERROR: {display_name} call_id={call_id}: {message}", flush=True)
            output = json.dumps({"error": message})
            create_response = True
        if self._emit is not None:
            status = output if isinstance(output, str) else str(output)
            denied = status.strip().startswith(
                (
                    "The user denied approval.",
                    "The approval request expired before the user answered.",
                )
            )
            self._emit(
                "tool_result",
                name=display_name,
                ok=bool(ok and not denied),
                status=status[:800],
                call_id=call_id,
                duration_ms=int((time.monotonic() - started) * 1000),
            )
        return _ToolExecutionResult(call_id=call_id, output=output, create_response=create_response)

    def _handle_response_done(self, response: Any) -> None:
        response_id = getattr(response, "id", None)
        if response_id == self._active_response_id:
            self._active_response_id = None
        self._waiting_for_response_after_collision = False
        status = getattr(response, "status", None)
        metadata = getattr(response, "metadata", None)
        if status == "completed" and getattr(response, "output", None) and isinstance(metadata, Mapping):
            self._answered_tool_call_ids.update(tool_call_ids(metadata.get(TOOL_INPUT_METADATA_KEY)))
            self._consume_tool_results(self._answered_tool_call_ids)
            outstanding = set().union(*(batch.call_ids for batch in self._tool_batches.values()))
            self._answered_tool_call_ids.intersection_update(outstanding)
        if isinstance(response_id, str) and response_id and status == "completed":
            output = getattr(response, "output", None) or []
            calls = [
                (output_index, item)
                for output_index, item in enumerate(output)
                if getattr(item, "type", None) == "function_call"
            ]
            batch = self._tool_batches.get(response_id)
            if calls and batch is None:
                batch = self._batch(response_id)
            for output_index, call in calls:
                call_id = getattr(call, "call_id", None)
                if isinstance(call_id, str) and call_id:
                    self._register_call_order(response_id, call_id, output_index, kick=False)
                self._schedule_call(response_id, call)
            if batch is not None:
                batch.completed = True
                batch.successful = True
                self._kick_delivery()
        elif isinstance(response_id, str) and response_id:
            batch = self._tool_batches.get(response_id)
            if batch is not None:
                self._cancel_batch(response_id, batch)
        _call_local_hook(self._notify_response_done, "response done")
        self._kick_follow_up()

    def _batch(self, response_id: str) -> _ToolResponseBatch:
        batch = self._tool_batches.get(response_id)
        if batch is None:
            batch = _ToolResponseBatch()
            self._tool_batches[response_id] = batch
            self._tool_batch_order.append(response_id)
        return batch

    def _register_call_order(
        self,
        response_id: str,
        call_id: str,
        output_index: int,
        *,
        kick: bool = True,
    ) -> None:
        batch = self._batch(response_id)
        if call_id in batch.delivered_call_ids:
            return
        batch.output_indices[call_id] = output_index
        batch.authoritative_call_ids.add(call_id)
        batch.ordered_call_ids = sorted(
            batch.authoritative_call_ids,
            key=batch.output_indices.__getitem__,
        )
        if kick:
            self._kick_delivery()

    def _schedule_call(self, response_id: str, call: Any) -> None:
        call_id = getattr(call, "call_id", None)
        if not isinstance(call_id, str) or not call_id:
            print("TOOL ERROR: received a call without call_id; cannot return an output", flush=True)
            return
        batch = self._batch(response_id)
        if call_id in batch.call_ids:
            return
        batch.call_ids.add(call_id)
        output_index = getattr(call, "output_index", None)
        if isinstance(output_index, int):
            batch.output_indices.setdefault(call_id, output_index)
        batch.pending_deliveries += 1
        self._pending_tool_flushes += 1

        async def execute() -> None:
            result = await self._execute_tool(
                call_id,
                getattr(call, "name", None),
                getattr(call, "arguments", None),
            )
            if not batch.cancelled:
                batch.results[call_id] = result
                self._kick_delivery()

        execution = asyncio.create_task(execute())
        batch.execution_tasks.add(execution)
        execution.add_done_callback(batch.execution_tasks.discard)
        self._track(execution, report_errors=True)

    def _kick_delivery(self) -> None:
        task = asyncio.create_task(self._deliver_ready_results())
        self._track(task, report_errors=True)

    async def _deliver_ready_results(self) -> None:
        async with self._delivery_lock:
            while self._tool_batch_order:
                response_id = self._tool_batch_order[0]
                batch = self._tool_batches.get(response_id)
                if batch is None or batch.cancelled:
                    self._tool_batch_order.pop(0)
                    continue
                if batch.ordered_call_ids:
                    call_id = batch.ordered_call_ids[0]
                    result = batch.results.get(call_id)
                    if result is None:
                        return
                    await self._conn.send(
                        {
                            "type": "conversation.item.create",
                            "item": {
                                "type": "function_call_output",
                                "call_id": result.call_id,
                                "output": result.output,
                            },
                        }
                    )
                    # response.done can cancel the batch while send() is
                    # suspended on transport backpressure. _cancel_batch()
                    # already releases its counters, so do not account for the
                    # same delivery a second time when the send resumes.
                    if batch.cancelled:
                        return
                    batch.ordered_call_ids.pop(0)
                    batch.authoritative_call_ids.discard(call_id)
                    batch.delivered_call_ids.add(call_id)
                    batch.results.pop(call_id, None)
                    batch.pending_deliveries -= 1
                    self._pending_tool_flushes -= 1
                    batch.create_response = batch.create_response or result.create_response
                    continue
                if batch.completed and batch.pending_deliveries == 0:
                    self._finalize_batch_if_ready(response_id, batch)
                    continue
                return

    def _finalize_batch_if_ready(self, response_id: str, batch: _ToolResponseBatch) -> None:
        if not batch.completed or batch.pending_deliveries > 0:
            return
        if self._tool_batches.get(response_id) is batch:
            self._tool_batches.pop(response_id, None)
        if response_id in self._tool_batch_order:
            self._tool_batch_order.remove(response_id)
        if batch.successful and not batch.cancelled and batch.create_response:
            remaining = batch.delivered_call_ids - self._answered_tool_call_ids
            self._answered_tool_call_ids.difference_update(batch.delivered_call_ids)
            if remaining:
                self._queued_tool_results[response_id] = remaining
        self._kick_follow_up()

    def _consume_tool_results(self, call_ids: set[str]) -> None:
        for response_id, pending in list(self._queued_tool_results.items()):
            pending.difference_update(call_ids)
            if not pending:
                del self._queued_tool_results[response_id]

    def _cancel_batch(self, response_id: str, batch: _ToolResponseBatch) -> None:
        batch.cancelled = True
        self._pending_tool_flushes -= batch.pending_deliveries
        batch.pending_deliveries = 0
        self._tool_batches.pop(response_id, None)
        if response_id in self._tool_batch_order:
            self._tool_batch_order.remove(response_id)
        for task in tuple(batch.execution_tasks):
            task.cancel()
        self._kick_delivery()

    def _handle_error(self, error: Any) -> None:
        if getattr(error, "event_id", None) != self._pending_create_id:
            return
        is_collision = "conversation_already_has_active_response" in {
            getattr(error, "type", None),
            getattr(error, "code", None),
        }
        if self._pending_create_id is None:
            return
        rejected_create_id = self._pending_create_id
        self._pending_create_id = None

        if TOOL_FOLLOWUP_COVERED in {getattr(error, "type", None), getattr(error, "code", None)}:
            self._consume_tool_results(self._pending_create_marked_call_ids)
            self._pending_create_call_ids.clear()
            self._pending_create_marked_call_ids.clear()
            self._pending_create_saw_response = False
            self._kick_follow_up()
            return
        self._pending_create_call_ids.clear()
        self._pending_create_marked_call_ids.clear()
        if TOOL_FOLLOWUP_WAIT in {getattr(error, "type", None), getattr(error, "code", None)}:
            self._pending_create_saw_response = False
            self._user_turn_open = True
            return
        if not is_collision:
            self._pending_create_saw_response = False
            self._closing = True
            message = getattr(error, "message", None) or "unknown error"
            error_type = getattr(error, "type", None) or "unknown_error"
            code = getattr(error, "code", None)
            detail = f"{error_type}/{code}" if code else error_type
            if not self._failure.done():
                self._failure.set_exception(
                    _ToolCoordinatorError(
                        f"Tool follow-up response.create {rejected_create_id!r} was rejected ({detail}): {message}"
                    )
                )
            return

        response_already_finished = self._pending_create_saw_response and self._active_response_id is None
        self._waiting_for_response_after_collision = not self._pending_create_saw_response
        self._pending_create_saw_response = False
        if response_already_finished:
            self._kick_follow_up()

    def _kick_follow_up(self) -> None:
        task = asyncio.create_task(self._maybe_send_follow_up())
        self._track(task, report_errors=True)

    async def _maybe_send_follow_up(self) -> None:
        async with self._follow_up_lock:
            if (
                self._closing
                or self._pending_tool_flushes > 0
                or not self._queued_tool_results
                or self._active_response_id is not None
                or self._pending_create_id is not None
                or self._waiting_for_response_after_collision
                or self._user_turn_open
            ):
                return
            pending_call_ids = set().union(*self._queued_tool_results.values())
            call_ids: set[str] = set()
            for call_id in sorted(pending_call_ids):
                candidate = call_ids | {call_id}
                if len(json.dumps(sorted(candidate), separators=(",", ":"))) > 512:
                    break
                call_ids = candidate
            metadata = {_TOOL_CREATE_ID_METADATA_KEY: f"tool_{self._next_create_sequence + 1}"}
            # Omit the marker when no provider call IDs fit within its budget.
            if call_ids:
                metadata[TOOL_FOLLOWUP_METADATA_KEY] = json.dumps(sorted(call_ids), separators=(",", ":"))
            # Acceptance covers the full snapshot; an already-answered rejection covers only marked IDs.
            self._pending_create_call_ids = pending_call_ids
            self._pending_create_marked_call_ids = call_ids
            self._next_create_sequence += 1
            create_id = f"tool_{self._next_create_sequence}"
            self._pending_create_id = create_id
            self._pending_create_saw_response = False
            try:
                await self._conn.send(
                    {
                        "event_id": create_id,
                        "type": "response.create",
                        "response": {"metadata": metadata},
                    }
                )
            except BaseException:
                self._pending_create_id = None
                self._pending_create_call_ids.clear()
                self._pending_create_marked_call_ids.clear()
                self._pending_create_saw_response = False
                raise

    def _track(self, task: asyncio.Task[Any], *, report_errors: bool = False) -> None:
        self._background_tasks.add(task)

        def done(completed: asyncio.Task[Any]) -> None:
            self._background_tasks.discard(completed)
            if report_errors and not completed.cancelled():
                exception = completed.exception()
                if exception is not None and not self._failure.done():
                    self._failure.set_exception(exception)

        task.add_done_callback(done)

    async def wait_for_failure(self) -> None:
        await asyncio.shield(self._failure)

    async def close(self) -> None:
        self._closing = True
        tasks = list(self._background_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if not self._failure.done():
            self._failure.cancel()
        closer = getattr(self._executor, "aclose", None)
        if callable(closer):
            try:
                pending = closer()
                if inspect.isawaitable(pending):
                    await pending
            except Exception:
                logger.exception("A local tool session close hook failed")


async def _wait_for_stop(stop_event: Event) -> None:
    while not stop_event.is_set():
        await asyncio.to_thread(stop_event.wait, 0.1)


def _stream_clock_offset(stream: Any) -> float:
    """Map a PortAudio stream's time base to the common monotonic clock."""
    estimates = []
    for _ in range(5):
        before = time.monotonic()
        stream_time = stream.time
        after = time.monotonic()
        estimates.append((after - before, (before + after) / 2 - stream_time))
    # Use the shortest read so thread scheduling cannot skew the clock mapping.
    return min(estimates)[1]


@contextmanager
def _open_audio_streams(
    config: RealtimeAudioClientConfig, playback: PlaybackBuffer, mic_queue: Any, played_queue: Any = None
) -> Iterator[None]:
    import sounddevice as sd

    input_device, output_device = config.input_device, config.output_device
    stream_options: dict[str, Any] = {}
    if config.echo_cancellation and sys.platform == "win32":
        host_apis = sd.query_hostapis()
        wasapi = next((index for index, api in enumerate(host_apis) if api["name"] == "Windows WASAPI"), None)
        if wasapi is None:
            raise ValueError("Echo cancellation on Windows requires WASAPI audio devices")
        if input_device is None:
            input_device = host_apis[wasapi]["default_input_device"]
        if output_device is None:
            output_device = host_apis[wasapi]["default_output_device"]
        for device, kind in ((input_device, "input"), (output_device, "output")):
            if sd.query_devices(device, kind)["hostapi"] != wasapi:
                raise ValueError(
                    "Echo cancellation on Windows requires WASAPI input and output devices; "
                    "leave --input-device and --output-device unset or select WASAPI devices"
                )
        # MME has no capture timestamps. WASAPI supplies them, while shared-mode
        # conversion keeps the device's mix format compatible with 16 kHz PCM.
        stream_options["extra_settings"] = sd.WasapiSettings(auto_convert=True)

    echo_canceller = EchoCanceller(config.send_rate, config.recv_rate) if config.echo_cancellation else None

    input_clock_offset = output_clock_offset = 0.0

    def callback_recv(outdata: Any, _frames: int, time_info: Any, status: Any) -> None:
        if status:
            logger.warning("Speaker status: %s", status)
        playback.write(outdata)
        if played_queue is not None:
            try:
                played_queue.put_nowait(bytes(outdata))
            except Full:
                # Keep the reference clock near the speaker instead of preserving stale audio.
                try:
                    played_queue.get_nowait()
                except Empty:
                    pass
                try:
                    played_queue.put_nowait(bytes(outdata))
                except Full:
                    pass
        if echo_canceller is not None:
            echo_canceller.render(bytes(outdata), time_info.outputBufferDacTime + output_clock_offset)

    def callback_send(indata: Any, _frames: int, time_info: Any, status: Any) -> None:
        if status:
            logger.warning("Microphone status: %s", status)
        if config.block_mic_during_playback and playback.is_active():
            return
        chunk = bytes(indata)
        if echo_canceller is not None:
            chunk = echo_canceller.capture(
                chunk,
                time_info.inputBufferAdcTime + input_clock_offset,
                lost_input=bool(status and status.input_overflow),
            )
            if not chunk:
                return
        try:
            mic_queue.put_nowait(chunk)
        except Full:
            logger.debug("Dropping local microphone chunk because the send queue is full")

    opened_streams: list[Any] = []
    started_streams: list[Any] = []
    try:
        input_stream = sd.RawInputStream(
            samplerate=config.send_rate,
            channels=1,
            dtype="int16",
            blocksize=config.chunk_size,
            callback=callback_send,
            device=input_device,
            **stream_options,
        )
        opened_streams.append(input_stream)
        output_stream = sd.RawOutputStream(
            samplerate=config.recv_rate,
            channels=1,
            dtype="int16",
            blocksize=config.chunk_size,
            callback=callback_recv,
            device=output_device,
            **stream_options,
        )
        opened_streams.append(output_stream)

        if echo_canceller is not None:
            input_clock_offset = _stream_clock_offset(input_stream)
            output_clock_offset = _stream_clock_offset(output_stream)

        for stream in opened_streams:
            stream.start()
            started_streams.append(stream)

        yield
    finally:
        for stream in reversed(started_streams):
            try:
                stream.stop()
            except Exception:
                logger.exception("Failed to stop local audio stream")
        for stream in reversed(opened_streams):
            try:
                stream.close()
            except Exception:
                logger.exception("Failed to close local audio stream")


class _PlaybackCommands:
    """Forward playback changes to the process that owns the audio device."""

    def __init__(self, commands: Any, recv_rate: int) -> None:
        self._commands = commands
        self._recv_rate = recv_rate
        # The worker owns the device, so estimate playback from here instead of
        # asking it for state: seconds of audio appended, spent at real time.
        self._pending_s = 0.0
        self._clock = time.monotonic()
        self._paused = False

    def _advance(self) -> None:
        now = time.monotonic()
        # A paused response keeps its audio, so its time left must not run out.
        if not self._paused:
            self._pending_s = max(0.0, self._pending_s - (now - self._clock))
        self._clock = now

    def is_active(self) -> bool:
        self._advance()
        return self._pending_s > 0.0

    def append(self, audio: bytes) -> None:
        if audio:
            self._commands.put_nowait(("append", audio))
            self._advance()
            self._pending_s += len(audio) / (2 * self._recv_rate)

    def play_filler(self, audio: bytes, volume: float = 1.0) -> None:
        if audio:
            self._commands.put_nowait(("play_filler", (bytes(audio), float(volume))))

    def stop_filler(self, fade_ms: float = 0.0) -> None:
        self._commands.put_nowait(("stop_filler", float(fade_ms)))

    def clear(self) -> None:
        self._pending_s = 0.0
        self._clock = time.monotonic()
        self._paused = False
        self._commands.put_nowait(("clear", b""))

    def finish(self) -> None:
        self._commands.put_nowait(("finish", b""))

    def pause(self, fade_ms: float = 0.0) -> None:
        self._advance()
        self._paused = True
        self._commands.put_nowait(("pause", float(fade_ms)))

    def resume(self, fade_ms: float = 0.0) -> None:
        self._paused = False
        self._clock = time.monotonic()
        self._commands.put_nowait(("resume", float(fade_ms)))


def _run_audio_worker(
    config: RealtimeAudioClientConfig,
    mic_queue: Any,
    commands: Any,
    stop_event: Any,
    errors: Any,
    ready: Any,
    played_queue: Any = None,
) -> None:
    # The parent handles Ctrl-C and requests orderly stream shutdown.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    if stop_event.is_set():
        mic_queue.cancel_join_thread()
        errors.close()
        return
    playback = PlaybackBuffer(config.recv_rate, config.playback_buffer_ms)

    def receive_playback() -> None:
        while not stop_event.is_set():
            try:
                command, audio = commands.get(timeout=0.1)
            except Empty:
                continue
            if command == "append":
                playback.append(audio)
            elif command == "clear":
                playback.clear()
            elif command == "finish":
                playback.finish()
            elif command == "pause":
                playback.pause(audio)
            elif command == "resume":
                playback.resume(audio)
            elif command == "play_filler":
                pcm, volume = audio
                playback.play_filler(pcm, volume)
            elif command == "stop_filler":
                playback.stop_filler(audio)

    receiver = Thread(target=receive_playback, daemon=True)
    receiver.start()
    try:
        with _open_audio_streams(config, playback, mic_queue, played_queue):
            ready.set()
            parent = multiprocessing.parent_process()
            while not stop_event.wait(0.1):
                if parent is not None and not parent.is_alive():
                    break
    except Exception as exc:
        errors.send(str(exc))
        raise
    finally:
        stop_event.set()
        receiver.join(timeout=1)
        # The parent stops consuming microphone audio during shutdown.
        mic_queue.cancel_join_thread()
        if played_queue is not None:
            played_queue.cancel_join_thread()
        errors.close()


class _AudioWorker:
    """Keep device callbacks independent of model and tool code's Python GIL."""

    def __init__(self, config: RealtimeAudioClientConfig, played_queue: Any = None) -> None:
        context = multiprocessing.get_context("spawn")
        self.mic_queue = context.Queue(maxsize=128)
        self.played_queue = context.Queue(maxsize=128) if played_queue is not None else None
        self._commands = context.Queue()
        # Pending playback can be discarded when the worker exits.
        self._commands._ignore_epipe = True  # type: ignore[attr-defined]
        self._stop = context.Event()
        self._ready = context.Event()
        self.playback = _PlaybackCommands(self._commands, config.recv_rate)
        self._errors, self._error_sender = context.Pipe(duplex=False)
        # Keep executors and their state in the parent; the worker only needs
        # hardware settings and audio, not models, tools or network credentials.
        worker_config = RealtimeAudioClientConfig(
            send_rate=config.send_rate,
            recv_rate=config.recv_rate,
            chunk_size=config.chunk_size,
            playback_buffer_ms=config.playback_buffer_ms,
            input_device=config.input_device,
            output_device=config.output_device,
            echo_cancellation=True,
        )
        self._process = context.Process(
            target=_run_audio_worker,
            args=(worker_config, self.mic_queue, self._commands, self._stop, self._error_sender, self._ready,
                  self.played_queue),
            name="realtime-audio",
        )

    def __enter__(self) -> _AudioWorker:
        try:
            self._process.start()
        except Exception:
            self.__exit__(None, None, None)
            raise
        # Only the child writes microphone PCM. Keeping this duplicate open would
        # leave a read of a partial queue message blocked if the child dies.
        self.mic_queue._writer.close()  # type: ignore[attr-defined]
        # Only the child reads playback. Close our duplicate so its exit also
        # releases the queue feeder when it is blocked writing pending audio.
        self._commands._reader.close()  # type: ignore[attr-defined]
        self._error_sender.close()
        return self

    async def wait_for_failure(self) -> NoReturn:
        while self._process.is_alive():
            await asyncio.sleep(0.1)
        message = "Audio process stopped unexpectedly"
        try:
            if self._errors.poll():
                message = self._errors.recv()
        except (EOFError, OSError):
            pass
        logger.error("Local audio process failed: %s", message)
        raise RuntimeError(message)

    def __exit__(self, _type: Any, _value: Any, _traceback: Any) -> None:
        self._stop.set()
        if self._process.pid is not None:
            self._process.join(timeout=5)
            if self._process.is_alive():
                logger.warning("Stopping an unresponsive local audio process")
                self._process.terminate()
                self._process.join(timeout=5)
        self._commands.cancel_join_thread()
        self._commands.close()
        self.mic_queue.close()
        if self.played_queue is not None:
            self.played_queue.close()
        self._errors.close()
        self._error_sender.close()


@dataclass
class _PauseState:
    """A barge-in that stopped the speaker and kept the answer available."""

    collector: UtteranceCollector
    last_activity: float
    held: bytearray


async def _run_audio_session(
    conn: Any,
    config: RealtimeAudioClientConfig,
    stop_event: Event,
    *,
    event_sink: Callable[[dict[str, Any]], None] | None = None,
    controls: Any = None,
) -> None:
    raw_emit = _make_event_emitter(event_sink)
    np = None
    if raw_emit is not None:
        try:
            import numpy as np
        except Exception:
            raw_emit = None
    executor = config.tool_executor

    def emit(kind: str, **payload: Any) -> None:
        if raw_emit is not None:
            raw_emit(kind, **payload)
        notifier = getattr(executor, "on_client_event", None)
        if callable(notifier):
            try:
                notifier(kind, **payload)
            except Exception:
                logger.exception("A local tool event hook failed")
    muted = Event()
    played_queue: Any = Queue(maxsize=128) if config.cue_enabled else None
    worker = _AudioWorker(config, played_queue) if config.echo_cancellation else None
    if worker is not None:
        played_queue = worker.played_queue
    mic_queue: Any = worker.mic_queue if worker is not None else Queue(maxsize=128)
    playback: PlaybackBuffer | _PlaybackCommands
    audio_context: AbstractContextManager[Any]
    if worker is None:
        playback = PlaybackBuffer(config.recv_rate, config.playback_buffer_ms)
        audio_context = _open_audio_streams(config, playback, mic_queue, played_queue)
    else:
        playback = worker.playback
        audio_context = worker
    if executor is not None:
        playback_setter = getattr(executor, "set_playback", None)
        if callable(playback_setter):
            try:
                playback_setter(playback)
            except Exception:
                logger.exception("A local tool playback hook failed")
    renderer = _FriendlyEventRenderer(conversation_only=config.conversation_only)
    progress = PlaybackProgress()
    tool_calls = _ToolCallCoordinator(conn, config, emit=emit)
    # Warm MCP children while microphones and playback come up. This task must
    # not join the FIRST_COMPLETED wait set or a fast startup would end the session.
    tool_start_task = asyncio.create_task(tool_calls.start(), name="tools:start")
    cue_gate = None
    if config.cue_enabled:
        from speech_to_speech.cue_gate import CueGate

        try:
            cue_gate = CueGate(
                config.cue_model_dir,
                device=config.cue_device,
                sample_rate=config.send_rate,
                agent_sample_rate=config.recv_rate,
                settings={"stop_p": config.cue_stop_p, "hold": config.cue_hold,
                          "cooldown_ms": config.cue_cooldown_ms},
            )
        except Exception:
            # A missing model or device must not deafen the session: the server
            # VAD still stops the answer when the user speaks.
            logger.exception("Cue is unavailable; server VAD still stops the answer")
        else:
            logger.info("Cue semantic barge-in enabled (%s)", config.cue_device)

    voices = VoiceSelection(conn, config, renderer.show_status) if len(config.voice_choices) > 1 else None

    async def select_voices() -> None:
        assert voices is not None
        try:
            keys = arrow_steps()
            try:
                async for step in keys:
                    await voices.select(step)
            finally:
                await keys.aclose()
        except (OSError, ValueError, NotImplementedError):
            logger.debug("Terminal arrow controls unavailable", exc_info=True)
        # No terminal or stdin EOF must not disconnect a working audio session.
        await _wait_for_stop(stop_event)

    async def send_audio() -> None:
        played_pending = bytearray()
        barge_in_latched = False
        pause_state: _PauseState | None = None
        # Keep the last ~320 ms of microphone audio so a barge-in phrase is not cut in half.
        pre_roll: deque[bytes] = deque(maxlen=5)

        def drain_mic_queue() -> None:
            while True:
                try:
                    mic_queue.get_nowait()
                except (Empty, OSError):
                    return

        async def begin_pause(chunk: bytes) -> None:
            nonlocal pause_state, barge_in_latched
            now = time.monotonic()
            pause_state = _PauseState(
                collector=UtteranceCollector(sample_rate=config.send_rate),
                last_activity=now,
                held=bytearray(chunk),
            )
            barge_in_latched = True
            played_pending.clear()
            playback.pause(config.cue_pause_fade_ms)
            logger.info("Cue interruption: holding the answer")

        async def end_pause(resume: bool, reason: str) -> None:
            nonlocal pause_state, barge_in_latched
            state = pause_state
            pause_state = None
            barge_in_latched = False
            if state is None:
                return
            held = bytes(state.held)
            if resume:
                playback.resume(config.cue_pause_fade_ms)
                # The acknowledgement ("go on", "haan") is not a user turn.
                drain_mic_queue()
                while played_queue is not None:
                    try:
                        played_queue.get_nowait()
                    except Empty:
                        break
                logger.info("Resumed the held answer (%s)", reason)
                return
            playback.clear()
            try:
                await conn.send({"type": "response.cancel"})
            except Exception:
                logger.debug("Response cancellation was not accepted", exc_info=True)
            if held:
                await conn.send(
                    {
                        "type": "input_audio_buffer.append",
                        "audio": base64.b64encode(held).decode("ascii"),
                    }
                )
            logger.info("Interruption became a new turn (%s)", reason)

        while not stop_event.is_set():
            if pause_state is not None:
                now = time.monotonic()
                if (
                    not pause_state.collector.has_speech
                    and now - pause_state.last_activity >= config.cue_false_stop_ms / 1000
                ):
                    await end_pause(True, "no speech after the stop")
                elif now - pause_state.last_activity >= config.cue_pause_auto_resume_ms / 1000:
                    await end_pause(True, "pause timeout")
            try:
                chunk = await asyncio.to_thread(mic_queue.get, True, 0.1)
            except Empty:
                continue
            except (EOFError, OSError):
                if worker is None:
                    raise
                await worker.wait_for_failure()
            if muted.is_set():
                continue
            if pause_state is not None:
                pre_roll.append(chunk)
                pause_state.held.extend(chunk)
                if len(pause_state.held) > _MAX_HELD_BYTES:
                    del pause_state.held[:-_MAX_HELD_BYTES]
                utterance = pause_state.collector.push(chunk, time.monotonic())
                if utterance is None:
                    continue
                pause_state.last_activity = time.monotonic()
                text = ""
                stt_failed = False
                if utterance:
                    try:
                        text = await asyncio.to_thread(
                            transcribe_pcm,
                            utterance,
                            config.cue_pause_stt_url,
                            config.cue_pause_stt_model,
                            config.send_rate,
                        )
                    except Exception:
                        stt_failed = True
                        logger.warning("Could not transcribe the pause utterance", exc_info=True)
                if stt_failed:
                    # Never drop the answer because the local STT service hiccuped.
                    await end_pause(True, "pause transcription unavailable")
                    continue
                decision = classify_interruption(text)
                if decision == "wait":
                    logger.info("User asked Hippo to wait: %r", text)
                    pause_state.collector = UtteranceCollector(sample_rate=config.send_rate)
                    pause_state.held.clear()
                    continue
                if decision == "resume":
                    await end_pause(True, f"heard {text!r}")
                else:
                    await end_pause(False, f"heard {text!r}" if text else "only noise")
                continue
            speaking = playback.is_active()
            if not speaking:
                barge_in_latched = False
                played_pending.clear()
                while played_queue is not None:
                    try:
                        played_queue.get_nowait()
                    except Empty:
                        break
            if cue_gate is not None and speaking and not barge_in_latched:
                while played_queue is not None:
                    try:
                        played_pending.extend(played_queue.get_nowait())
                    except Empty:
                        break
                mic_samples = len(chunk) // 2
                played_bytes = (mic_samples * config.recv_rate // config.send_rate) * 2
                played_pcm = bytes(played_pending[:played_bytes])
                del played_pending[:played_bytes]
                decisions = await asyncio.to_thread(
                    cue_gate.feed, chunk, assistant_speaking=True, played_pcm=played_pcm
                )
                action = CueGate.interruption(decisions)
                if action is not None:
                    logger.info("Cue %s: holding the current response", action)
                    await begin_pause(b"".join(pre_roll) + chunk)
                    continue
                # Cue said nothing: still send the audio. Server VAD must hear the
                # user while an answer plays, or "stop" never cancels the answer.
            pre_roll.append(chunk)
            await conn.send(
                {
                    "type": "input_audio_buffer.append",
                    "audio": base64.b64encode(chunk).decode("ascii"),
                }
            )

    async def receive_events() -> None:
        while worker is not None and not worker._ready.is_set():
            await asyncio.sleep(0.01)
        while not stop_event.is_set():
            event = await conn.recv()
            tool_calls.handle_event(event)
            if voices is not None:
                await voices.handle_event(event)
            pending_sends: list[dict[str, Any]] = []
            handle_server_event(
                event,
                playback=playback,
                renderer=renderer,
                print_json=config.print_json,
                interrupt_response=config.interrupt_response,
                progress=progress,
                pending_sends=pending_sends,
                emit=emit,
            )
            for frame in pending_sends:
                await conn.send(frame)

    async def report_playback_progress() -> None:
        """Tell the server how much of the playing answer reached the speaker."""
        while not stop_event.is_set():
            await asyncio.sleep(PlaybackProgress.REPORT_INTERVAL_S)
            if not isinstance(playback, PlaybackBuffer):
                continue
            frame = progress.report(playback.played_ms)
            if frame is not None:
                await conn.send(frame)

    async def process_controls() -> None:
        """Apply outbound GUI commands on the event loop that owns the socket."""
        while not stop_event.is_set():
            try:
                action, payload = controls.get_nowait()
            except Empty:
                await asyncio.sleep(0.02)
                continue
            if action == "send":
                try:
                    await conn.send(payload)
                except Exception as exc:
                    logger.exception("Could not send a client control frame")
                    if emit is not None:
                        emit("error", message=f"Could not send: {exc}")
            elif action == "set_muted":
                if payload:
                    muted.set()
                else:
                    muted.clear()
                muted_hook = getattr(executor, "on_muted", None)
                if callable(muted_hook):
                    try:
                        muted_hook(bool(payload))
                    except Exception:
                        logger.exception("A local tool mute hook failed")
            elif action == "set_turn_origin":
                setter = getattr(getattr(config, "tool_executor", None), "set_turn_origin", None)
                if callable(setter):
                    setter(str(payload or "voice"))
            elif action == "resolve_approval":
                request = payload if isinstance(payload, Mapping) else {}
                resolver = getattr(
                    getattr(config, "tool_executor", None), "resolve_gui_approval", None
                )
                if callable(resolver):
                    resolver(
                        str(request.get("approval_id") or ""),
                        str(request.get("decision") or "deny"),
                    )
            else:
                logger.warning("Unknown client control action: %r", action)

    streams = ExitStack()
    tasks: set[asyncio.Task[Any]] = set()
    try:
        streams.enter_context(audio_context)
        tasks = {
            asyncio.create_task(send_audio()),
            asyncio.create_task(receive_events()),
            asyncio.create_task(report_playback_progress()),
            asyncio.create_task(_wait_for_stop(stop_event)),
            asyncio.create_task(tool_calls.wait_for_failure()),
        }
        if controls is not None:
            tasks.add(asyncio.create_task(process_controls()))
        if voices is not None:
            voices.announce()
            if has_terminal_arrows():
                renderer.print_conversation(
                    "Use ←/→ or ↑/↓ to change voice; changes apply between replies. Ctrl+C stops.", style="cyan"
                )
                tasks.add(asyncio.create_task(select_voices()))

        if worker is not None:
            tasks.add(asyncio.create_task(worker.wait_for_failure()))

        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        server_closed = False
        for task in done:
            if task.cancelled() or task.exception() is None:
                continue
            if not isinstance(task.exception(), ConnectionClosed):
                raise task.exception()  # type: ignore[misc]
            server_closed = True
        # Shutdown closes the local server too; only report an unrequested close.
        if server_closed and not stop_event.is_set():
            renderer.clear_live_user_text()
            renderer.finish_live_assistant_text()
            renderer.print_conversation("Server closed the connection.", style="red")
            if emit is not None:
                emit("status", state="disconnected")
                emit("error", message="Server closed the connection.")
        stop_event.set()
    except asyncio.CancelledError:
        stop_event.set()
        raise
    finally:
        for task in tasks:
            task.cancel()
        tool_start_task.cancel()
        await asyncio.gather(*tasks, tool_start_task, return_exceptions=True)
        try:
            await tool_calls.close()
        finally:
            streams.close()
            renderer.clear_live_user_text()
            renderer.reset_assistant_text()
            renderer.clear_status()


async def listen_and_play_realtime(
    config: RealtimeAudioClientConfig,
    *,
    stop_event: Event | None = None,
    event_sink: Callable[[dict[str, Any]], None] | None = None,
    controls: Any = None,
) -> None:
    """Connect microphone/speaker audio to a Realtime server over WebSocket."""

    owned_stop_event = stop_event is None
    stop_event = stop_event or Event()
    emit = _make_event_emitter(event_sink)
    client = _make_client(config)
    connected = False
    attempts = 0
    retry_started = time.monotonic()

    try:
        while not stop_event.is_set():
            if emit is not None:
                emit("status", state="connecting" if attempts == 0 else "reconnecting")
            attempts += 1
            try:
                async with client.realtime.connect(model=config.model) as conn:
                    connected = True
                    await conn.send(build_session_update(config))  # type: ignore[arg-type]
                    await _run_audio_session(
                        conn,
                        config,
                        stop_event,
                        event_sink=event_sink,
                        controls=controls,
                    )
                    return
            except asyncio.CancelledError:
                raise
            except _ToolCoordinatorError:
                if emit is not None:
                    emit("status", state="disconnected")
                raise
            except Exception as exc:
                if stop_event.is_set():
                    return
                if connected or time.monotonic() - retry_started >= config.connection_retry_timeout_s:
                    if emit is not None:
                        emit("status", state="disconnected")
                    raise
                logger.debug("Realtime loopback server is not ready yet: %s", exc)
                await asyncio.sleep(0.1)
    finally:
        if owned_stop_event:
            stop_event.set()
        if emit is not None:
            emit("status", state="stopped")
        await client.close()


def run_realtime_audio_client(config: RealtimeAudioClientConfig) -> None:
    """Run the audio client until SIGINT, SIGTERM, disconnect, or an error."""

    from speech_to_speech.pipeline.console import conversation_output

    if not config.conversation_only:
        logging.basicConfig(level=logging.INFO)
    stop_event = Event()
    previous_handlers: dict[signal.Signals, Any] = {}

    def request_shutdown(_sig: int, _frame: Any) -> None:
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        previous_handlers[sig] = signal.getsignal(sig)
        signal.signal(sig, request_shutdown)

    try:
        with conversation_output(config.conversation_only):
            asyncio.run(listen_and_play_realtime(config, stop_event=stop_event))
    except KeyboardInterrupt:
        stop_event.set()
    finally:
        for sig, handler in previous_handlers.items():
            signal.signal(sig, handler)


class RealtimeAudioClient:
    """ThreadManager handler that embeds the packaged client for ``local``."""

    def __init__(self, stop_event: Event, config: RealtimeAudioClientConfig) -> None:
        self.stop_event = stop_event
        self.config = config

    def run(self) -> None:
        try:
            asyncio.run(
                listen_and_play_realtime(
                    self.config,
                    stop_event=self.stop_event,
                )
            )
        except Exception:
            logger.exception("Local Realtime audio client stopped unexpectedly")
            self.stop_event.set()
