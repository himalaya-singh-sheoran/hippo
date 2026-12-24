"""Checks for cached spoken filler cues, turn timing, playback and titles.

No audio devices, TTS server or real database are used. Timers and clocks are
driven by a fake scheduler; synthesis is a tiny deterministic byte generator.

Run: python tests/test_filler_audio.py
"""

from __future__ import annotations

import heapq
import json
import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "vendor" / "speech-to-speech" / "src"))

_TMP = Path(tempfile.mkdtemp(prefix="hippo-filler-"))
os.environ["HIPO_FILLER_CACHE_DIR"] = str(_TMP / "filler-cache")
os.environ.setdefault("HIPO_DB_PATH", str(_TMP / "hippo.db"))
os.environ["HIPO_JOBS_DB"] = str(_TMP / "jobs.db")
os.environ["HIPO_KNOWLEDGE_DB"] = str(_TMP / "knowledge.db")
os.environ["HIPO_METRICS_PATH"] = str(_TMP / "metrics.jsonl")
os.environ["HIPO_TOOLS_LOCAL"] = str(_TMP / "tools.local.yaml")

from orchestrator import filler_audio  # noqa: E402
from orchestrator.filler_audio import (  # noqa: E402
    FILLER_PHRASES,
    FillerCache,
    FillerController,
    FillerSettings,
    TurnTiming,
    build_narration,
    domain_for_tool,
    extract_tool_arguments,
    is_hidden_lookup,
    parse_mcplink_call,
)
from orchestrator.tool_cancel import ToolCanceller  # noqa: E402


def pcm(ms: int = 80, value: int = 1000) -> bytes:
    samples = int(24000 * ms / 1000)
    return value.to_bytes(2, "little", signed=True) * samples


class FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeScheduler:
    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self._heap: list[tuple[float, int, object]] = []
        self._seq = 0

    def schedule(self, delay_s: float, callback):
        self._seq += 1
        handle = FakeHandle()

        def wrapped() -> None:
            if not handle.cancelled:
                callback()

        heapq.heappush(
            self._heap, (self.clock.now + max(0.0, float(delay_s)), self._seq, wrapped, handle)
        )
        return handle

    def advance(self, seconds: float) -> None:
        target = self.clock.now + seconds
        while self._heap and self._heap[0][0] <= target:
            due, _seq, callback, _handle = heapq.heappop(self._heap)
            self.clock.now = due
            callback()
        self.clock.now = target


class FakeHandle:
    def __init__(self) -> None:
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True


class FakePlayback:
    def __init__(self) -> None:
        self.played: list[tuple[bytes, float]] = []
        self.stops: list[float] = []

    def play_filler(self, audio: bytes, volume: float = 1.0) -> None:
        self.played.append((bytes(audio), float(volume)))

    def stop_filler(self, fade_ms: float = 0.0) -> None:
        self.stops.append(float(fade_ms))


def build_controller(
    *,
    delay_ms: int = 1100,
    tool_delay_ms: int = 250,
    followup_ms: int = 6500,
    cooldown_ms: int = 4000,
    synth=None,
    cache_root: Path | None = None,
    narration_runner=None,
):
    clock = FakeClock()
    scheduler = FakeScheduler(clock)
    playback = FakePlayback()
    settings = FillerSettings(
        enabled=True,
        delay_ms=delay_ms,
        tool_delay_ms=tool_delay_ms,
        followup_ms=followup_ms,
        cooldown_ms=cooldown_ms,
        volume=0.75,
        fade_ms=35,
    )
    root = cache_root if cache_root is not None else _TMP / f"cache-{id(settings)}"
    cache = FillerCache(
        settings,
        cache_root=root,
        synthesize_fn=synth or (lambda text: pcm(80, 1200)),
    )
    cache.prewarm(background=False)
    if narration_runner is None:
        # Deterministic default: synthesise narration inline through the same
        # fake synth the cache uses.
        def narration_runner(text: str, done) -> None:
            done(cache.get_or_synthesize(text, 2.5))
    controller = FillerController(
        settings,
        cache=cache,
        clock=clock,
        scheduler=scheduler,
        playback=playback,
        narration_runner=narration_runner,
    )
    return controller, clock, scheduler, playback


def tool_call(action: str, name: str, call_id: str = "c1", query: str = "x") -> dict:
    arguments = (
        '{"action": "%s", "name": "%s", "arguments": {"query": "%s"}}'
        % (action, name, query)
    )
    return {
        "type": "tool_call",
        "name": "mcplink",
        "arguments": arguments,
        "call_id": call_id,
    }


class MappingTests(unittest.TestCase):
    def test_domain_mapping(self):
        self.assertEqual(domain_for_tool("web_search"), "web")
        self.assertEqual(domain_for_tool("kg_search"), "knowledge")
        self.assertEqual(domain_for_tool("expense_add"), "expenses")
        self.assertEqual(domain_for_tool("fs_read_file"), "filesystem")
        self.assertEqual(domain_for_tool("doc_build"), "documents")
        self.assertEqual(domain_for_tool("email_draft"), "email")
        self.assertEqual(domain_for_tool("job_search_run"), "jobs")
        self.assertEqual(domain_for_tool("browser_click"), "browser")
        self.assertEqual(domain_for_tool("git_status"), "git")
        self.assertEqual(domain_for_tool("unknown_tool"), "thinking")

    def test_parse_mcplink(self):
        self.assertEqual(
            parse_mcplink_call(
                "mcplink", '{"action":"execute","name":"web_search","arguments":{}}'
            ),
            ("execute", "web_search"),
        )
        aliases, target = parse_mcplink_call("mcplink", '{"action":"call","tool":"kg_search"}')
        self.assertEqual((aliases, target), ("execute", "kg_search"))
        self.assertTrue(is_hidden_lookup("mcplink", '{"action":"search","query":"web"}'))
        self.assertTrue(is_hidden_lookup("mcplink", '{"action":"describe","name":"x"}'))
        self.assertFalse(
            is_hidden_lookup("mcplink", '{"action":"execute","name":"web_search"}')
        )
        self.assertFalse(is_hidden_lookup("web_search", "{}"))


class TimingStateTests(unittest.TestCase):
    def test_fast_turn_skips_filler(self):
        controller, clock, scheduler, playback = build_controller()
        controller.handle_event("speech_stopped")
        controller.handle_event("response_started")
        scheduler.advance(0.9)
        controller.handle_event("assistant_delta", {"delta": "Hi"})
        controller.handle_event("playback_started")
        controller.handle_event("response_done", {"status": "completed"})
        scheduler.advance(10)
        self.assertEqual(playback.played, [])

        fresh, clock, scheduler, playback = build_controller()
        fresh.handle_event("speech_stopped")
        scheduler.advance(1.0)  # response arrives before the 1.1 s delay
        fresh.handle_event("response_started")
        fresh.handle_event("playback_started")
        scheduler.advance(10)
        self.assertEqual(playback.played, [])

    def test_generic_cue_then_real_audio_stops_it(self):
        controller, _clock, scheduler, playback = build_controller()
        controller.handle_event("speech_stopped")
        scheduler.advance(1.1)
        self.assertEqual(len(playback.played), 1)
        self.assertIn(controller.played[0]["text"], FILLER_PHRASES["thinking"])
        self.assertAlmostEqual(playback.played[0][1], 0.75)
        controller.handle_event("playback_started")
        self.assertGreaterEqual(len(playback.stops), 1)
        scheduler.advance(12)
        self.assertEqual(len(playback.played), 1)

    def test_tool_narration_then_followup_then_cap(self):
        controller, _clock, scheduler, playback = build_controller()
        controller.handle_event("speech_stopped")
        scheduler.advance(0.1)
        controller.handle_event("tool_call", tool_call("execute", "web_search"))
        scheduler.advance(0.25)
        self.assertEqual(len(playback.played), 1)
        self.assertEqual(controller.played[0]["domain"], "web")
        self.assertEqual(controller.played[0]["reason"], "narration")
        self.assertEqual(controller.played[0]["text"], "Searching the web for x.")
        # The generic initial cue was replaced by the narration.
        scheduler.advance(1.0)
        self.assertEqual(len(playback.played), 1)
        # The follow-up check-in may still fill a long silent stretch.
        scheduler.advance(6.5)
        self.assertEqual(len(playback.played), 2)
        self.assertEqual(controller.played[1]["domain"], "followup")
        # A second tool call: narration is once-per-turn, and the cached
        # domain cue is blocked by the cooldown right after the follow-up.
        controller.handle_event("tool_call", tool_call("execute", "expense_list", "c2"))
        scheduler.advance(0.3)
        self.assertEqual(len(playback.played), 2)
        scheduler.advance(30)
        self.assertLessEqual(len(playback.played), 3)  # ambient cap + one narration

    def test_slow_first_pass_keeps_ambient_cues_then_narration(self):
        """The measured 9.6 s pass-1 turn: the generic cue and the follow-up
        fill the silent stretch, and the late tool call still gets its own
        specific narration (the narration slot is separate from the ambient
        cap, so the check-in can never eat it)."""
        controller, _clock, scheduler, playback = build_controller()
        controller.handle_event("speech_stopped")
        scheduler.advance(1.1)  # generic "thinking" cue (ambient 1)
        self.assertEqual(len(playback.played), 1)
        self.assertEqual(controller.played[0]["domain"], "thinking")
        scheduler.advance(5.4)  # t=6.5 s: follow-up check-in (ambient 2)
        self.assertEqual(len(playback.played), 2)
        self.assertEqual(controller.played[1]["domain"], "followup")
        scheduler.advance(2.1)  # t=8.6 s: the model finally calls a tool
        controller.handle_event(
            "tool_call", tool_call("execute", "web_search", query="latest gym near me")
        )
        self.assertEqual(len(playback.played), 3)  # inline synth: instant
        self.assertEqual(controller.played[2]["domain"], "web")
        self.assertEqual(controller.played[2]["reason"], "narration")
        self.assertEqual(
            controller.played[2]["text"], "Searching the web for latest gym near me."
        )
        scheduler.advance(20)
        self.assertEqual(len(playback.played), 3)  # caps hold

    def test_generic_stays_armed_when_domain_cue_not_ready(self):
        """A domain cue that cannot play (PCM not cached yet) must not
        cancel the generic cue: the turn still gets one."""
        def synth(text: str) -> bytes:
            if text in FILLER_PHRASES["web"] or "web" in text.lower():
                return b""  # web cues + web narration unavailable
            return pcm(80, 1200)

        controller, _clock, scheduler, playback = build_controller(synth=synth)
        controller.handle_event("speech_stopped")
        controller.handle_event("tool_call", tool_call("execute", "web_search"))
        scheduler.advance(0.25)  # narration failed; cached web cue not ready
        self.assertEqual(playback.played, [])
        scheduler.advance(1.5)  # last-resort generic cue (~1.6 s) still runs
        self.assertEqual(len(playback.played), 1)
        self.assertEqual(controller.played[0]["domain"], "thinking")

    def test_hidden_lookup_gets_no_domain_cue(self):
        controller, _clock, scheduler, playback = build_controller()
        controller.handle_event("speech_stopped")
        controller.handle_event("tool_call", tool_call("search", ""))
        scheduler.advance(0.25)
        self.assertEqual(playback.played, [])  # search itself gets no cue
        scheduler.advance(0.85)  # generic thinking cue at 1.1 s still runs
        self.assertEqual(len(playback.played), 1)
        self.assertEqual(controller.played[0]["domain"], "thinking")
        controller.handle_event("playback_started")
        scheduler.advance(10)
        self.assertEqual(len(playback.played), 1)

    def test_no_immediate_repeat_and_cooldown(self):
        controller, _clock, scheduler, playback = build_controller()
        controller.handle_event("speech_stopped")
        controller.handle_event("tool_call", tool_call("execute", "web_search"))
        scheduler.advance(0.3)
        first = controller.played[0]["text"]
        controller.handle_event("response_done", {"status": "completed"})
        controller.handle_event("speech_started")
        controller.handle_event("speech_stopped")
        controller.handle_event("tool_call", tool_call("execute", "web_search"))
        scheduler.advance(0.3)
        self.assertEqual(len(playback.played), 1)  # cooldown blocks this one
        controller.handle_event("response_done", {"status": "completed"})
        scheduler.advance(5.0)
        controller.handle_event("speech_started")
        controller.handle_event("speech_stopped")
        controller.handle_event("tool_call", tool_call("execute", "web_search"))
        scheduler.advance(0.3)
        self.assertEqual(len(playback.played), 2)
        second = controller.played[1]["text"]
        self.assertNotEqual(first, second)
        self.assertEqual(controller.played[1]["domain"], "web")

    def test_approval_suppresses_cues_and_stops_current(self):
        controller, _clock, scheduler, playback = build_controller()
        controller.handle_event("speech_stopped")
        scheduler.advance(1.1)
        self.assertEqual(len(playback.played), 1)
        stops_before = len(playback.stops)
        controller.handle_event("approval_requested", {"tool_name": "send_email"})
        self.assertGreater(len(playback.stops), stops_before)
        scheduler.advance(20)
        self.assertEqual(len(playback.played), 1)

        controller.handle_event("speech_started")
        controller.handle_event("approval_requested", {"tool_name": "send_email"})
        controller.handle_event("speech_stopped")
        scheduler.advance(20)
        self.assertEqual(len(playback.played), 1)  # suppressed while waiting
        controller.handle_event("approval_resolved", {"tool_name": "send_email"})
        scheduler.advance(0.5)
        self.assertEqual(len(playback.played), 2)  # resumes after resolution

    def test_barge_in_cancellation_hook(self):
        controller, _clock, scheduler, playback = build_controller()
        controller.handle_event("speech_stopped")
        scheduler.advance(1.1)
        stops_before = len(playback.stops)
        controller.handle_event("speech_started")
        self.assertGreater(len(playback.stops), stops_before)
        scheduler.advance(20)
        self.assertEqual(len(playback.played), 1)

    def test_tool_canceller_manual_cancel_runs_hook(self):
        canceller = ToolCanceller()
        controller, _clock, scheduler, playback = build_controller()
        controller._canceller = canceller
        canceller.add_cancel_hook(controller._on_cancel_hook)
        controller.handle_event("speech_stopped")
        scheduler.advance(1.1)
        stops_before = len(playback.stops)
        canceller.cancel_pending("barge-in")
        self.assertGreater(len(playback.stops), stops_before)
        scheduler.advance(20)
        self.assertEqual(len(playback.played), 1)

    def test_set_enabled_false_suppresses_cues(self):
        controller, _clock, scheduler, playback = build_controller()
        controller.set_enabled(False)
        controller.handle_event("speech_stopped")
        scheduler.advance(10)
        self.assertEqual(playback.played, [])

    def test_mute_and_offline_suppress_cues(self):
        controller, _clock, scheduler, playback = build_controller()
        controller.set_muted(True)
        controller.handle_event("speech_stopped")
        scheduler.advance(10)
        self.assertEqual(playback.played, [])
        controller.set_muted(False)
        controller.handle_event("status", {"state": "disconnected"})
        controller.handle_event("speech_stopped")
        scheduler.advance(10)
        self.assertEqual(playback.played, [])
        controller.handle_event("status", {"state": "connected"})
        controller.handle_event("speech_stopped")
        scheduler.advance(1.1)
        self.assertEqual(len(playback.played), 1)


class NarrationTests(unittest.TestCase):
    def test_build_narration_variants(self):
        self.assertEqual(
            build_narration("web_search", {"query": "latest gym near me"}),
            "Searching the web for latest gym near me.",
        )
        self.assertEqual(
            build_narration("kb_search", {"query": "gym membership"}),
            "Searching your notes for gym membership.",
        )
        self.assertIsNone(build_narration("web_search", {"query": "   "}))
        self.assertIsNone(build_narration("fs_read_file", {"path": "x.txt"}))
        self.assertIsNone(build_narration("web_fetch", {"url": "https://x"}))
        # Long queries are truncated so the spoken cue stays quick.
        self.assertEqual(
            build_narration(
                "web_search",
                {"query": "best gyms near me with pool and sauna and free trial"},
            ),
            "Searching the web for best gyms near me with pool and.",
        )

    def test_extract_tool_arguments(self):
        raw = '{"action": "execute", "name": "web_search", "arguments": {"query": "abc"}}'
        self.assertEqual(extract_tool_arguments("mcplink", raw), {"query": "abc"})
        nested = json.dumps(
            {
                "action": "execute",
                "name": "web_search",
                "arguments": '{"query": "abc"}',  # arguments as a JSON string
            }
        )
        self.assertEqual(extract_tool_arguments("mcplink", nested), {"query": "abc"})
        self.assertEqual(
            extract_tool_arguments("web_search", '{"query": "abc"}'), {"query": "abc"}
        )
        # Truncated event JSON still salvages a short query.
        truncated = (
            '{"action": "execute", "name": "web_search", "arguments": {"query": "latest gym'
        )
        self.assertEqual(
            extract_tool_arguments("mcplink", truncated), {"query": "latest gym"}
        )

    def test_narration_falls_back_to_cached_when_synthesis_slow(self):
        captured: list[tuple[str, object]] = []

        def runner(text: str, done) -> None:
            captured.append((text, done))  # synthesis never finishes in time

        controller, _clock, scheduler, playback = build_controller(narration_runner=runner)
        controller.handle_event("speech_stopped")
        controller.handle_event(
            "tool_call", tool_call("execute", "web_search", query="latest gym")
        )
        self.assertEqual(len(captured), 1)
        self.assertEqual(playback.played, [])
        scheduler.advance(1.2)  # fallback deadline: cached domain cue speaks
        self.assertEqual(len(playback.played), 1)
        self.assertEqual(controller.played[0]["reason"], "tool")
        self.assertEqual(controller.played[0]["text"], "Searching the web.")
        _text, done = captured[0]
        done(pcm(50, 900))  # a late narration must be dropped, never doubled
        self.assertEqual(len(playback.played), 1)

    def test_narration_falls_back_immediately_on_failure(self):
        def runner(text: str, done) -> None:
            done(None)  # TTS is down

        controller, _clock, _scheduler, playback = build_controller(narration_runner=runner)
        controller.handle_event("speech_stopped")
        controller.handle_event("tool_call", tool_call("execute", "web_search"))
        self.assertEqual(len(playback.played), 1)  # cached cue without waiting
        self.assertEqual(controller.played[0]["reason"], "tool")
        self.assertEqual(controller.played[0]["domain"], "web")

    def test_narration_once_per_turn(self):
        controller, _clock, scheduler, playback = build_controller()
        controller.handle_event("speech_stopped")
        controller.handle_event(
            "tool_call", tool_call("execute", "web_search", "c1", query="latest gym near me")
        )
        self.assertEqual(controller.played[0]["reason"], "narration")
        controller.handle_event("response_done", {"status": "completed"})  # tool round
        scheduler.advance(5.0)
        controller.handle_event(
            "tool_call", tool_call("execute", "web_search", "c2", query="gyms in goa")
        )
        scheduler.advance(0.3)
        narrations = [p for p in controller.played if p["reason"] == "narration"]
        self.assertEqual(len(narrations), 1)
        self.assertEqual(len(playback.played), 2)  # second call: cached domain cue
        self.assertEqual(controller.played[1]["reason"], "tool")

    def test_narration_suppressed_after_real_audio(self):
        controller, _clock, scheduler, playback = build_controller()
        controller.handle_event("speech_stopped")
        controller.handle_event("playback_started")
        controller.handle_event("tool_call", tool_call("execute", "web_search"))
        scheduler.advance(5)
        self.assertEqual(playback.played, [])

    def test_narration_suppressed_during_approval(self):
        controller, _clock, scheduler, playback = build_controller()
        controller.handle_event("speech_stopped")
        controller.handle_event("approval_requested", {"tool_name": "send_email"})
        controller.handle_event("tool_call", tool_call("execute", "web_search"))
        scheduler.advance(5)
        self.assertEqual(playback.played, [])


class CacheTests(unittest.TestCase):
    def test_disk_cache_reused_and_fail_open(self):
        root = _TMP / "disk-cache"
        calls: list[str] = []

        def synth(text: str) -> bytes:
            calls.append(text)
            return pcm(60, 900)

        settings = FillerSettings()
        first = FillerCache(settings, cache_root=root, synthesize_fn=synth)
        first.prewarm(background=False)
        self.assertGreater(first.ready_count(), 0)
        self.assertEqual(len(calls), first.ready_count())
        self.assertTrue(list((root).rglob("*.pcm")))

        def broken(_text: str) -> bytes:
            raise RuntimeError("TTS is offline")

        second = FillerCache(settings, cache_root=root, synthesize_fn=broken)
        second.prewarm(background=False)
        self.assertEqual(second.ready_count(), first.ready_count())
        self.assertIsNotNone(second.audio_for("One moment."))

        empty = FillerCache(
            settings, cache_root=_TMP / "empty-cache", synthesize_fn=broken
        )
        empty.prewarm(background=False)  # must not raise
        self.assertEqual(empty.ready_count(), 0)

    def test_prewarm_retry_when_tts_boots_late(self):
        """A TTS server that starts after the session still gets its cues:
        retries are throttled, and force=True bypasses the throttle."""
        state = {"up": False}

        def synth(text: str) -> bytes:
            if not state["up"]:
                raise RuntimeError("TTS is offline")
            return pcm(40, 800)

        cache = FillerCache(
            FillerSettings(),
            cache_root=_TMP / "retry-cache",
            synthesize_fn=synth,
            retry_interval_s=0.0,
        )
        cache.prewarm(background=False)
        self.assertEqual(cache.ready_count(), 0)
        state["up"] = True
        cache.prewarm(background=False)  # retry interval 0 -> tries again
        self.assertGreater(cache.ready_count(), 0)

        state["up"] = False
        throttled = FillerCache(
            FillerSettings(),
            cache_root=_TMP / "throttle-cache",
            synthesize_fn=synth,
            retry_interval_s=999.0,
        )
        throttled.prewarm(background=False)  # fails, records the attempt
        state["up"] = True
        throttled.prewarm(background=False)  # inside the throttle window
        self.assertEqual(throttled.ready_count(), 0)
        throttled.prewarm(background=False, force=True)  # session start forces
        self.assertGreater(throttled.ready_count(), 0)

    def test_timing_log_is_count_only(self):
        clock = FakeClock()
        timeline = TurnTiming(clock)

        def at(seconds: float, kind: str, payload: dict | None = None) -> None:
            clock.now = seconds
            timeline.observe(kind, payload)

        at(0.0, "speech_stopped")
        at(0.1, "user_transcript", {"text": "secret transcript words"})
        at(0.3, "response_started")
        at(0.7, "assistant_delta", {"delta": "private text"})
        at(0.9, "tool_call", tool_call("execute", "web_search", "c1"))
        at(1.0, "tool_result", {"call_id": "c1", "duration_ms": 700})
        at(1.1, "response_done", {"status": "completed"})
        at(1.2, "response_started")
        at(1.5, "assistant_delta", {"delta": "answer"})
        at(2.0, "playback_started")
        at(2.5, "response_done", {"status": "completed"})
        with self.assertLogs("orchestrator.filler_audio", level=logging.INFO) as captured:
            timeline.finalize("completed")
        output = "\n".join(captured.output)
        for expected in (
            "stt_ms=100",
            "llm_passes=2",
            "llm_pass1_ttft_ms=400",
            "llm_pass1_total_ms=800",
            "mcplink_action=execute",
            "tool=web_search",
            "tool_exec_ms=700",
            "llm_pass2_ttft_ms=300",
            "tts_first_audio_ms=800",
            "total_silence_ms=2000",
        ):
            self.assertIn(expected, output)
        self.assertNotIn("secret transcript words", output)
        self.assertNotIn("private text", output)


class PlaybackAndConfigTests(unittest.TestCase):
    def test_config_accepts_filler_fields(self):
        from speech_to_speech.api.openai_realtime.audio_client import (
            PlaybackBuffer,
            RealtimeAudioClientConfig,
        )

        config = RealtimeAudioClientConfig(
            filler_enabled=True,
            filler_delay_ms=1100,
            filler_tool_delay_ms=250,
            filler_followup_ms=6500,
            filler_cooldown_ms=4000,
            filler_volume=0.5,
            filler_fade_ms=35,
        )
        self.assertTrue(config.filler_enabled)
        self.assertEqual(config.filler_volume, 0.5)
        with self.assertRaises(ValueError):
            RealtimeAudioClientConfig(filler_cooldown_ms=-1)
        with self.assertRaises(ValueError):
            RealtimeAudioClientConfig(filler_volume=3.0)

        buffer = PlaybackBuffer(24000, 0.0)
        filler = pcm(20, 2000)
        buffer.play_filler(filler, 1.0)
        self.assertFalse(buffer.is_active())  # filler is not assistant audio
        outdata = bytearray(960)
        buffer.write(outdata)
        self.assertEqual(bytes(outdata[: len(filler)]), filler)
        self.assertEqual(buffer.played_ms, 0)

        # Real assistant audio takes priority and clears the filler track.
        buffer.play_filler(filler, 1.0)
        assistant = pcm(10, 500)
        buffer.append(assistant)
        self.assertEqual(buffer.filler_buffered_bytes, 0)
        buffer.finish()
        outdata = bytearray(len(assistant))
        buffer.write(outdata)
        self.assertEqual(bytes(outdata), assistant)

        # Fade stop removes filler after the fade window without touching audio.
        buffer2 = PlaybackBuffer(24000, 0.0)
        buffer2.play_filler(pcm(50, 1000), 1.0)
        buffer2.stop_filler(5.0)
        buffer2.write(bytearray(24000))  # far longer than the 5 ms fade
        self.assertEqual(buffer2.filler_buffered_bytes, 0)
        silent = bytearray(2400)
        buffer2.write(silent)
        self.assertTrue(all(byte == 0 for byte in silent))

        # A stale cue arriving after real answer audio is dropped by the
        # buffer, so it can never resurface in a streaming gap under the
        # answer. reset_played() (new response item) re-arms cues again.
        buffer3 = PlaybackBuffer(24000, 0.0)
        buffer3.append(pcm(10, 500))
        buffer3.play_filler(pcm(20), 1.0)  # answer audio is buffered -> stale
        self.assertEqual(buffer3.filler_buffered_bytes, 0)
        buffer3.write(bytearray(2048))  # drain the answer audio
        buffer3.reset_played()  # a new response item starts a new wait
        buffer3.play_filler(pcm(20), 1.0)
        self.assertGreater(buffer3.filler_buffered_bytes, 0)


class ConfigPersistenceTests(unittest.TestCase):
    def test_filler_toggle_updates_yaml_text(self):
        import yaml

        from orchestrator import pipeline_config

        text = (ROOT / "configs" / "hippo.yaml").read_text(encoding="utf-8")
        updated = pipeline_config._update_yaml_text(
            text, [(["runtime", "client", "filler_enabled"], False)]
        )
        client = yaml.safe_load(updated)["runtime"]["client"]
        self.assertIs(client["filler_enabled"], False)
        self.assertEqual(client["tool_module"], "orchestrator.voice_tools")


class WakeTitleTests(unittest.TestCase):
    def test_wake_prefix_typos_and_bare_name(self):
        from hippo_gui.backend import _auto_session_title

        titles = {
            "Hi Po. Uh check my expenses": "Check my expenses",
            "Hi Pope. Uh open the files": "Open the files",
            "Hi Hippo, what is the weather": "What is the weather",
            "Pope Francis visited India": "Pope Francis visited India",
        }
        for source, expected in titles.items():
            self.assertEqual(_auto_session_title(source, set()), expected)


if __name__ == "__main__":
    unittest.main(verbosity=2)
