"""Headless checks for the P1 voice-engine recovery (hippo_gui/engine.py).

Covers the bounded auto-reconnect after the server closes the WebSocket while
the server process is still alive (issue #1), the bounded retry for a failed
voice-server start (issue #36), the dead-thread revival through New chat /
Apply & Restart, and the window's reconnecting banner with the attempt count.

The vendor ``speech_to_speech`` modules are replaced with fakes in
``sys.modules`` so the engine loop runs without the real (heavy) audio stack;
the server process handling is patched on the Engine instance.

Run: python test_engine_recovery.py
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path

# Keep the test off the real data/ and off the screen. The DB env vars must be
# set before the backend/session-store modules are imported.
_TMP_DIR = Path(tempfile.mkdtemp(prefix="hippo-engine-"))
os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ["HIPO_DB_PATH"] = str(_TMP_DIR / "hippo.db")
os.environ["HIPO_KNOWLEDGE_DB"] = str(_TMP_DIR / "knowledge.db")
os.environ["HIPO_JOBS_DB"] = str(_TMP_DIR / "jobs.db")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import QObject, Qt, Slot
from PySide6.QtWidgets import QApplication

import hippo_gui.engine as engine_mod
from hippo_gui.engine import Engine

APP = QApplication.instance() or QApplication([])

_VENDOR_MODULES = (
    "speech_to_speech",
    "speech_to_speech.api",
    "speech_to_speech.api.openai_realtime",
    "speech_to_speech.api.openai_realtime.audio_client",
    "speech_to_speech.config",
    "speech_to_speech.configured_runtime",
    "speech_to_speech.pipeline",
    "speech_to_speech.pipeline.transcript_logging",
)


class FakeServerProcess:
    """Stand-in for the voice-server subprocess (always alive unless killed)."""

    def __init__(self) -> None:
        self.pid = 4321
        self.returncode = None
        self.alive = True

    def poll(self):
        return None if self.alive else self.returncode


class FakeSession:
    """Stand-in for ``listen_and_play_realtime`` with per-call behaviour.

    ``drop``  — the server closed the WebSocket mid-session (the vendor emits
                disconnected + error + stopped, then returns).
    ``hold``  — a working session that blocks until the engine stops it.
    ``listening-hold`` — emits ``listening`` (ready), then holds.
    ``hold-then-drop`` — emits ``listening``, holds ~0.2 s, then drops.
    """

    def __init__(self, behaviours) -> None:
        self.behaviours = list(behaviours)
        self.calls = 0
        self._lock = threading.Lock()

    async def __call__(self, config, *, stop_event, event_sink, controls):
        with self._lock:
            index = self.calls
            self.calls += 1
        behaviour = (
            self.behaviours[index] if index < len(self.behaviours) else self.behaviours[-1]
        )
        if behaviour in ("hold", "listening-hold"):
            if behaviour == "listening-hold":
                event_sink({"type": "listening"})
            while not stop_event.is_set():
                await asyncio.sleep(0.02)
            return
        if behaviour == "hold-then-drop":
            event_sink({"type": "listening"})
            held = 0.0
            while held < 0.2 and not stop_event.is_set():
                await asyncio.sleep(0.02)
                held += 0.02
            if stop_event.is_set():
                return
            self._drop(event_sink)
            return
        # "drop"
        self._drop(event_sink)

    @staticmethod
    def _drop(event_sink) -> None:
        # Mirror the vendor: an unrequested close reports disconnected + error,
        # and the client's finally block always reports stopped.
        event_sink({"type": "status", "state": "disconnected"})
        event_sink({"type": "error", "message": "Server closed the connection."})
        event_sink({"type": "status", "state": "stopped"})


class _FakeResolved:
    def __init__(self) -> None:
        self.runtime = {"server": {"port": 8770}}


class _FakeClientConfig:
    def __init__(self) -> None:
        self.cue_enabled = False
        self.connection_retry_timeout_s = 30.0
        self.log_transcripts = False


class FakeVendor:
    """Installs fake ``speech_to_speech`` modules so Engine._run stays light."""

    def __init__(self, session: FakeSession) -> None:
        self.session = session
        self.load_config_error: Exception | None = None
        self._saved: dict[str, object] = {}

    def install(self) -> None:
        for name in _VENDOR_MODULES:
            self._saved[name] = sys.modules.get(name)

        def load_config(path):
            if self.load_config_error is not None:
                raise self.load_config_error
            return {"fake": True}

        pkg = types.ModuleType("speech_to_speech")
        pkg.__path__ = []  # type: ignore[attr-defined]
        api = types.ModuleType("speech_to_speech.api")
        api.__path__ = []  # type: ignore[attr-defined]
        ort = types.ModuleType("speech_to_speech.api.openai_realtime")
        ort.__path__ = []  # type: ignore[attr-defined]
        ac = types.ModuleType("speech_to_speech.api.openai_realtime.audio_client")
        ac.listen_and_play_realtime = self.session  # type: ignore[attr-defined]
        cfg = types.ModuleType("speech_to_speech.config")
        cfg.load_config = load_config  # type: ignore[attr-defined]
        cfg.resolve_config = lambda document, include_client=True: _FakeResolved()  # type: ignore[attr-defined]
        rt = types.ModuleType("speech_to_speech.configured_runtime")
        rt.build_configured_client = lambda resolved, local=True: _FakeClientConfig()  # type: ignore[attr-defined]
        pipe = types.ModuleType("speech_to_speech.pipeline")
        pipe.__path__ = []  # type: ignore[attr-defined]
        tl = types.ModuleType("speech_to_speech.pipeline.transcript_logging")
        tl.set_log_transcripts = lambda fn: None  # type: ignore[attr-defined]

        sys.modules["speech_to_speech"] = pkg
        sys.modules["speech_to_speech.api"] = api
        sys.modules["speech_to_speech.api.openai_realtime"] = ort
        sys.modules["speech_to_speech.api.openai_realtime.audio_client"] = ac
        sys.modules["speech_to_speech.config"] = cfg
        sys.modules["speech_to_speech.configured_runtime"] = rt
        sys.modules["speech_to_speech.pipeline"] = pipe
        sys.modules["speech_to_speech.pipeline.transcript_logging"] = tl

    def restore(self) -> None:
        for name, module in self._saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module
        self._saved.clear()


class EventCollector(QObject):
    """Records engine events synchronously (direct connection, no event loop)."""

    def __init__(self) -> None:
        super().__init__()
        self._events: list[dict] = []
        self._lock = threading.Lock()

    @Slot(dict)
    def record(self, event: dict) -> None:
        with self._lock:
            self._events.append(dict(event))

    def events(self) -> list[dict]:
        with self._lock:
            return list(self._events)

    def wait_for(self, predicate, timeout: float = 8.0) -> list[dict]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            found = [e for e in self.events() if predicate(e)]
            if found:
                return found
            time.sleep(0.02)
        return []

    def wait_for_count(self, predicate, count: int, timeout: float = 8.0) -> list[dict]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            found = [e for e in self.events() if predicate(e)]
            if len(found) >= count:
                return found
            time.sleep(0.02)
        return [e for e in self.events() if predicate(e)]


def _is_reconnecting(event: dict, attempt: int | None = None) -> bool:
    if event.get("type") != "status" or event.get("state") != "reconnecting":
        return False
    if attempt is None:
        return True
    return event.get("attempt") == attempt


class EngineRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="hippo-engine-root-"))
        self.session = FakeSession(["drop"])
        self.vendor = FakeVendor(self.session)
        self.vendor.install()
        # Tiny backoffs so the bounded sequences finish fast.
        self._saved_constants = (
            engine_mod.RECONNECT_BACKOFF_S,
            engine_mod.SERVER_START_BACKOFF_S,
            engine_mod.SERVER_START_MAX_ATTEMPTS,
            engine_mod.RECONNECT_MAX_ATTEMPTS,
        )
        engine_mod.RECONNECT_BACKOFF_S = (0.01, 0.01, 0.01)
        engine_mod.SERVER_START_BACKOFF_S = (0.01, 0.01, 0.01, 0.01, 0.01)
        self.engine = Engine(self.root)
        self.collector = EventCollector()
        self.engine.event.connect(self.collector.record, Qt.DirectConnection)
        # Fake the server process handling (no real subprocess, no taskkill).
        self.server = FakeServerProcess()
        self.engine._start_server = lambda: self.server  # type: ignore[method-assign]
        self.engine._wait_for_server = lambda srv, port: None  # type: ignore[method-assign]
        self.engine._stop_server = lambda srv: None  # type: ignore[method-assign]
        self._cwd = Path.cwd()

    def tearDown(self) -> None:
        self.engine.stop()
        os.chdir(self._cwd)
        (
            engine_mod.RECONNECT_BACKOFF_S,
            engine_mod.SERVER_START_BACKOFF_S,
            engine_mod.SERVER_START_MAX_ATTEMPTS,
            engine_mod.RECONNECT_MAX_ATTEMPTS,
        ) = self._saved_constants
        self.vendor.restore()

    # -- issue #1: bounded auto-reconnect after a WebSocket drop ------------

    def test_session_drop_auto_reconnects_then_falls_back(self):
        self.engine.start()
        # One initial session + three reconnect attempts, then the cap.
        third = self.collector.wait_for(lambda e: _is_reconnecting(e, 3), timeout=10)
        self.assertTrue(third, "the third reconnect attempt was never emitted")
        cap_error = self.collector.wait_for(
            lambda e: e.get("type") == "error"
            and "Press New chat to reconnect" in str(e.get("message")),
            timeout=5,
        )
        self.assertTrue(cap_error, "no New-chat fallback error after the cap")
        attempts = [
            e.get("attempt")
            for e in self.collector.events()
            if _is_reconnecting(e)
        ]
        self.assertEqual(attempts, [1, 2, 3])
        self.assertEqual(self.session.calls, 4)  # initial + 3 reconnects
        # Idle after the cap: no further sessions, but the thread stays alive.
        time.sleep(0.3)
        self.assertEqual(self.session.calls, 4)
        self.assertTrue(self.engine._thread.is_alive())

    def test_reconnect_succeeds_and_stays_connected(self):
        self.session.behaviours = ["drop", "listening-hold"]
        self.engine.start()
        first = self.collector.wait_for(lambda e: _is_reconnecting(e, 1), timeout=10)
        self.assertTrue(first, "no reconnect attempt after the drop")
        self.collector.wait_for(lambda e: e.get("type") == "listening", timeout=10)
        time.sleep(0.3)
        self.assertEqual(self.session.calls, 2)
        caps = [
            e
            for e in self.collector.events()
            if e.get("type") == "error" and "Press New chat" in str(e.get("message"))
        ]
        self.assertEqual(caps, [], "a successful reconnect must not fall back")
        self.assertTrue(self.engine._thread.is_alive())

    def test_listening_resets_the_reconnect_budget(self):
        # s1 drops -> attempt 1; s2 reaches listening (reset) then drops ->
        # attempt 1 again; s3 holds. Two attempt-1 events prove the reset.
        self.session.behaviours = ["drop", "hold-then-drop", "listening-hold"]
        self.engine.start()
        self.collector.wait_for(lambda e: _is_reconnecting(e, 1), timeout=10)
        second = self.collector.wait_for_count(lambda e: _is_reconnecting(e, 1), 2, timeout=10)
        self.assertEqual(len(second), 2, "the budget did not reset after listening")
        # Wait for the third (holding) session to start before asserting.
        deadline = time.monotonic() + 10
        while self.session.calls < 3 and time.monotonic() < deadline:
            time.sleep(0.02)
        attempts = [e.get("attempt") for e in self.collector.events() if _is_reconnecting(e)]
        self.assertEqual(attempts, [1, 1])
        self.assertEqual(self.session.calls, 3)

    # -- issue #36: bounded retry for a failed server start -----------------

    def test_failed_server_start_retries_and_recovers(self):
        self.session.behaviours = ["listening-hold"]
        calls = {"n": 0}

        def flaky_wait(srv, port):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("Voice server exited with code 1.")
            return None

        self.engine._wait_for_server = flaky_wait  # type: ignore[method-assign]
        self.engine.start()
        retry_error = self.collector.wait_for(
            lambda e: e.get("type") == "error" and "attempt 1/" in str(e.get("message")),
            timeout=10,
        )
        self.assertTrue(retry_error, "no bounded-retry error after the first failure")
        self.collector.wait_for(lambda e: e.get("type") == "listening", timeout=10)
        self.assertEqual(self.session.calls, 1)
        self.assertTrue(self.engine._thread.is_alive())

    def test_start_gives_up_then_new_chat_retries(self):
        engine_mod.SERVER_START_MAX_ATTEMPTS = 2
        self.session.behaviours = ["listening-hold"]

        def always_fail(srv, port):
            raise RuntimeError("Voice server exited with code 1.")

        self.engine._wait_for_server = always_fail  # type: ignore[method-assign]
        self.engine.start()
        give_up = self.collector.wait_for(
            lambda e: e.get("type") == "error"
            and "failed to start after 2 attempts" in str(e.get("message")),
            timeout=10,
        )
        self.assertTrue(give_up, "no give-up error after the bounded attempts")
        stopped = self.collector.wait_for(
            lambda e: e.get("type") == "status" and e.get("state") == "stopped",
            timeout=5,
        )
        self.assertTrue(stopped)
        # The engine thread stays alive (idle), not dead.
        self.assertTrue(self.engine._thread.is_alive())
        self.assertEqual(self.session.calls, 0)
        # New chat triggers another round; this time the server starts.
        self.engine._wait_for_server = lambda srv, port: None  # type: ignore[method-assign]
        self.engine.new_chat()
        self.collector.wait_for(lambda e: e.get("type") == "listening", timeout=10)
        self.assertEqual(self.session.calls, 1)
        self.assertTrue(self.engine._thread.is_alive())

    # -- issue #36: a dead engine thread is revived by New chat / restart ---

    def _kill_thread_with_bad_config(self):
        self.session.behaviours = ["listening-hold"]
        self.vendor.load_config_error = RuntimeError("bad config")
        self.engine.start()
        stopped = self.collector.wait_for(
            lambda e: e.get("type") == "status" and e.get("state") == "stopped",
            timeout=10,
        )
        self.assertTrue(stopped)
        thread = self.engine._thread
        self.assertIsNotNone(thread)
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive(), "the engine thread should be dead")

    def test_new_chat_revives_a_dead_engine_thread(self):
        self._kill_thread_with_bad_config()
        self.vendor.load_config_error = None
        self.engine.new_chat()
        self.collector.wait_for(lambda e: e.get("type") == "listening", timeout=10)
        self.assertEqual(self.session.calls, 1)
        self.assertTrue(self.engine._thread.is_alive())

    def test_restart_server_revives_a_dead_engine_thread(self):
        self._kill_thread_with_bad_config()
        self.vendor.load_config_error = None
        self.engine.restart_server()
        self.collector.wait_for(lambda e: e.get("type") == "listening", timeout=10)
        self.assertEqual(self.session.calls, 1)
        self.assertTrue(self.engine._thread.is_alive())


class ReconnectingBannerTests(unittest.TestCase):
    """The window shows the attempt count and drops the New-chat hint while
    the bounded auto-reconnect is running."""

    @classmethod
    def setUpClass(cls):
        from hippo_gui.backend import LocalBackend
        from hippo_gui.window import MainWindow

        cls.backend = LocalBackend()
        cls.window = MainWindow(None, cls.backend)
        cls.window.show()
        APP.processEvents()

    @classmethod
    def tearDownClass(cls):
        cls.window._closing = True
        cls.window.close()
        cls.backend.close()

    def setUp(self):
        self.window._last_engine_error = ""
        self.window._hide_status_banner()

    def test_banner_shows_attempt_count_without_recovery_hint(self):
        w = self.window
        w._on_event({"type": "error", "message": "Server closed the connection."})
        w._on_event({"type": "status", "state": "reconnecting", "attempt": 2, "max": 3})
        text = w.status_banner_label.text()
        self.assertIn("(attempt 2/3)", text)
        self.assertIn("Server closed the connection.", text)
        self.assertNotIn("New chat", text)
        self.assertEqual(w.settings_page._engine_state_text, "Reconnecting… (2/3)")

    def test_banner_falls_back_without_attempt_info(self):
        w = self.window
        w._on_event({"type": "status", "state": "reconnecting"})
        text = w.status_banner_label.text()
        self.assertIn("Reconnecting", text)
        # No attempt info: keep the manual recovery hint (vendor-internal retry).
        self.assertIn("New chat", text)

    def test_connected_hides_the_banner(self):
        w = self.window
        w._on_event({"type": "status", "state": "reconnecting", "attempt": 1, "max": 3})
        self.assertTrue(w.status_banner.isVisible())
        w._on_event({"type": "listening"})
        self.assertFalse(w.status_banner.isVisible())


if __name__ == "__main__":
    unittest.main(verbosity=2)
