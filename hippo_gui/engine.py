"""Voice engine: worker thread, serve subprocess and Qt event bridge."""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from queue import Queue
from typing import Any

from PySide6.QtCore import QObject, Signal

logger = logging.getLogger(__name__)

CONFIG_PATH = Path("configs") / "hippo.yaml"
SERVER_START_TIMEOUT_S = 180.0
CLIENT_RETRY_TIMEOUT_S = 120.0
# Bounded auto-reconnect after the server closes the WebSocket while the
# server process is still alive (issue #1). The counter resets whenever a
# session reaches the ready ("listening") state.
RECONNECT_MAX_ATTEMPTS = 3
RECONNECT_BACKOFF_S = (1.0, 2.0, 4.0)
# Bounded retry for a failed voice-server start (issue #36). Giving up keeps
# the engine loop alive so New chat / Apply & Restart can trigger another
# round instead of killing the thread until the whole app is restarted.
SERVER_START_MAX_ATTEMPTS = 5
SERVER_START_BACKOFF_S = (2.0, 4.0, 8.0, 16.0, 30.0)


class Engine(QObject):
    """Owns the Realtime server subprocess and the in-process audio client."""

    # Emitted from the engine thread; Qt queues it to the UI thread.
    event = Signal(dict)

    def __init__(self, project_root: Path, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.project_root = Path(project_root)
        self._stop = threading.Event()
        self._restart = threading.Event()
        self._server_restart = threading.Event()
        self._muted = threading.Event()
        self._lock = threading.Lock()
        self._controls: Queue[Any] | None = None
        self._session_stop: threading.Event | None = None
        self._last_state: str | None = None
        self._thread: threading.Thread | None = None
        self._server: subprocess.Popen[bytes] | None = None
        self._server_files: list[Any] = []
        self._last_typed_at = 0.0
        self._collision_retry = False
        self._reconnect_attempts = 0
        self._last_state_key: tuple[Any, Any] | None = None
        self._server_started_at: float | None = None
        self._last_error: str | None = None

    # -- public getters (for the Settings → Engine page) -------------------
    def server_port(self) -> int:
        """Voice server listen port from configs/hippo.yaml (default 8770)."""
        try:
            from speech_to_speech.config import load_config, resolve_config

            document = load_config(self.project_root / CONFIG_PATH)
            resolved = resolve_config(document, include_client=True)
            return int(resolved.runtime.get("server", {}).get("port", 8770))
        except Exception:  # noqa: BLE001 - fall back to the configured default
            return 8770

    def server_pid(self) -> int | None:
        """PID of the running voice server subprocess, or None."""
        server = self._server
        if server is not None:
            try:
                return int(server.pid)
            except Exception:
                return None
        return None

    def config_path(self) -> Path:
        """Path to configs/hippo.yaml."""
        return self.project_root / CONFIG_PATH

    def log_path(self) -> Path:
        """Directory holding voice server logs."""
        return self.project_root / "logs"

    def server_started_at(self) -> float | None:
        """Monotonic clock when the voice server last became ready, or None."""
        return self._server_started_at

    def last_error(self) -> str | None:
        """Last voice-server error message, or None."""
        return self._last_error

    # -- public controls --------------------------------------------------
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._restart.clear()
        self._server_restart.clear()
        self._thread = threading.Thread(target=self._run, name="hippo-engine", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            session_stop = self._session_stop
            if session_stop is not None:
                session_stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=15)
        self._thread = None

    def set_muted(self, muted: bool) -> None:
        if muted:
            self._muted.set()
        else:
            self._muted.clear()
        self._put_control(("set_muted", bool(muted)))

    def send_text(self, text: str) -> None:
        """Send a typed user turn: add the message, then ask for a response."""
        text = text.strip()
        if not text:
            return
        with self._lock:
            controls = self._controls
        if controls is None:
            self._emit({"type": "error", "message": "Not connected. Wait for Listening, then try again."})
            return
        # Typed turns show permission cards in the window; voice turns stay spoken.
        self._last_typed_at = time.monotonic()
        controls.put(("set_turn_origin", "typed"))
        controls.put(
            (
                "send",
                {
                    "type": "conversation.item.create",
                    "item": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": text}],
                    },
                },
            )
        )
        controls.put(("send", {"type": "response.create"}))

    def resolve_approval(self, approval_id: str, decision: str) -> None:
        """Answer a desktop permission card for the running tool call."""
        self._put_control(
            (
                "resolve_approval",
                {"approval_id": str(approval_id or ""), "decision": str(decision or "deny")},
            )
        )

    def cancel_response(self) -> None:
        """Stop the current answer; the server's cancelled response.done clears playback."""
        self._put_control(("send", {"type": "response.cancel"}))

    def new_chat(self) -> None:
        """End the current session; a fresh WebSocket resets conversation state."""
        self._restart.set()
        # A user-initiated new chat gets a fresh bounded reconnect budget.
        self._reconnect_attempts = 0
        with self._lock:
            session_stop = self._session_stop
            thread = self._thread
        if session_stop is not None:
            session_stop.set()
        if thread is None or not thread.is_alive():
            # The engine thread died (unexpected error); a fresh one revives it
            # so the "press New chat to reconnect" hint is always true (#36).
            self.start()

    def restart_server(self) -> None:
        """Stop the voice server and start it again with the current config.

        The engine reloads configs/hippo.yaml before it starts the new server,
        so pipeline stage changes apply without closing the app.
        """
        self._server_restart.set()
        self._restart.set()
        with self._lock:
            session_stop = self._session_stop
            thread = self._thread
        if session_stop is not None:
            session_stop.set()
        if thread is None or not thread.is_alive():
            # Revive a dead engine thread; the fresh run reloads the config and
            # starts the server, which is exactly what a restart asks for.
            self.start()

    # -- internals --------------------------------------------------------
    def _emit(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        if kind == "status":
            state = event.get("state")
            # Dedupe on state *and* attempt so each reconnect attempt reaches
            # the window ("Reconnecting… (n/N)") instead of being swallowed.
            key = (state, event.get("attempt"))
            with self._lock:
                if key == self._last_state_key:
                    return
                self._last_state_key = key
            logger.info("Engine status: %s", state)
        elif kind == "listening":
            # A session reached the ready state; the next drop gets a fresh
            # bounded reconnect budget.
            self._reconnect_attempts = 0
            logger.info("Engine listening")
        elif kind == "error":
            message = str(event.get("message") or "")
            logger.error("Engine error: %s", message)
            self._last_error = message
            self._maybe_retry_typed_response(message)
        self.event.emit(event)

    def _maybe_retry_typed_response(self, message: str) -> None:
        """Re-ask for the answer when a typed send hit an active response.

        The server rejects ``response.create`` while another response is in
        progress or pending (a Cue-held answer counts). The user's message item
        was already added, so a short delayed re-send of ``response.create``
        alone answers it once the link is free — otherwise the typed turn is
        silently lost. One retry per typed send.
        """
        if "conversation_already_has_active_response" not in message:
            return
        if self._collision_retry or time.monotonic() - self._last_typed_at > 15.0:
            return
        self._collision_retry = True

        def fire() -> None:
            self._collision_retry = False
            if self._stop.is_set():
                return
            self._put_control(("set_turn_origin", "typed"))
            self._put_control(("send", {"type": "response.create"}))

        threading.Timer(1.5, fire).start()

    def _put_control(self, item: tuple[str, Any]) -> None:
        with self._lock:
            controls = self._controls
        if controls is not None:
            controls.put(item)

    def _child_env(self) -> dict[str, str]:
        root = self.project_root
        env = os.environ.copy()
        env["NLTK_DATA"] = str(root / "data" / "nltk_data")
        env["HF_HUB_OFFLINE"] = "1"
        env["TRANSFORMERS_OFFLINE"] = "1"
        env["HF_HUB_DISABLE_TELEMETRY"] = "1"
        env["HIPO_PROJECT_ROOT"] = str(root)
        existing = env.get("PYTHONPATH")
        env["PYTHONPATH"] = f"{root}{os.pathsep}{existing}" if existing else str(root)
        env["HIPO_POWER_STATE"] = self._power_label()
        return env

    def _power_label(self) -> str:
        """Current AC/battery + power plan label, or ``unknown`` on any error."""
        try:
            from orchestrator.power_state import power_label

            return power_label()
        except Exception:  # noqa: BLE001 - the engine must start without this
            logger.debug("Could not read the power state", exc_info=True)
            return "unknown"

    def _apply_process_env(self) -> None:
        env = self._child_env()
        for key in (
            "NLTK_DATA",
            "HF_HUB_OFFLINE",
            "TRANSFORMERS_OFFLINE",
            "HF_HUB_DISABLE_TELEMETRY",
            "HIPO_PROJECT_ROOT",
            "PYTHONPATH",
        ):
            os.environ[key] = env[key]
        root = str(self.project_root)
        if root not in sys.path:
            sys.path.insert(0, root)
        try:
            os.chdir(self.project_root)
        except OSError:
            logger.exception("Could not change directory to the project root")

    def _warm_cue(self, client_config: Any) -> None:
        """Load the Cue model once before connecting.

        The client builds its Cue gate after the WebSocket handshake. The first
        model load in a fresh process can take tens of seconds (CUDA/import
        warm-up), long enough for the server's 40 s keepalive ping timeout to
        close the socket. A throwaway load makes the client's own load fast.
        """
        if not getattr(client_config, "cue_enabled", False):
            return
        import gc

        started = time.monotonic()
        try:
            from speech_to_speech.cue_gate import CueGate

            gate = CueGate(
                client_config.cue_model_dir,
                device=client_config.cue_device,
                sample_rate=client_config.send_rate,
                agent_sample_rate=client_config.recv_rate,
                settings={
                    "stop_p": client_config.cue_stop_p,
                    "hold": client_config.cue_hold,
                    "cooldown_ms": client_config.cue_cooldown_ms,
                },
            )
            del gate
            gc.collect()
            logger.info("Cue warm-up finished in %.1f s", time.monotonic() - started)
        except Exception:
            logger.exception("Cue warm-up failed; the session will load it normally")

    def _start_server(self) -> subprocess.Popen[bytes]:
        exe = self.project_root / ".venv" / "Scripts" / "speech-to-speech.exe"
        if not exe.is_file():
            raise RuntimeError(f"Speech-to-speech executable is missing: {exe}")
        logs_dir = self.project_root / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        stdout = open(logs_dir / "hippo-gui-server.out.log", "a", encoding="utf-8", buffering=1)
        stderr = open(logs_dir / "hippo-gui-server.err.log", "a", encoding="utf-8", buffering=1)
        self._server_files = [stdout, stderr]
        logger.info("Starting voice server: %s", exe)
        kwargs: dict[str, Any] = {
            "cwd": str(self.project_root),
            "env": self._child_env(),
            "stdin": subprocess.DEVNULL,
            "stdout": stdout,
            "stderr": stderr,
        }
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        config = self.project_root / CONFIG_PATH
        return subprocess.Popen([str(exe), "serve", "--file", str(config)], **kwargs)

    def _wait_for_server(self, server: subprocess.Popen[bytes], port: int) -> None:
        deadline = time.monotonic() + SERVER_START_TIMEOUT_S
        while time.monotonic() < deadline:
            if self._stop.is_set():
                return
            if server.poll() is not None:
                raise RuntimeError(
                    f"Voice server exited with code {server.returncode}. "
                    "See logs/hippo-gui-server.err.log"
                )
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                    return
            except OSError:
                time.sleep(0.25)
        raise RuntimeError(
            f"Voice server did not open 127.0.0.1:{port} within "
            f"{int(SERVER_START_TIMEOUT_S)} s. See logs/hippo-gui-server.err.log"
        )

    def _sleep_interruptible(self, seconds: float) -> bool:
        """Sleep up to ``seconds``; return ``False`` if stop/restart was requested."""
        deadline = time.monotonic() + max(0.0, seconds)
        while time.monotonic() < deadline:
            if (
                self._stop.is_set()
                or self._restart.is_set()
                or self._server_restart.is_set()
            ):
                return False
            time.sleep(0.1)
        return True

    def _start_server_with_retry(self, port: int) -> subprocess.Popen[bytes] | None:
        """Start the voice server, retrying a failed start with bounded backoff.

        Returns the running server, or ``None`` when every attempt failed. The
        caller keeps the engine loop alive in that case so New chat / Apply &
        Restart can trigger another round — a failed initial start used to kill
        the engine thread until the whole app was restarted (issue #36).
        """
        attempts = 0
        server: subprocess.Popen[bytes] | None = None
        while not self._stop.is_set():
            self._emit({"type": "status", "state": "starting"})
            try:
                server = self._start_server()
                self._server = server
                self._wait_for_server(server, port)
                self._last_error = None
                return server
            except Exception as exc:  # noqa: BLE001 - bounded retry, then surface
                attempts += 1
                logger.exception("Voice server start attempt %s failed", attempts)
                if server is not None:
                    self._stop_server(server)
                    server = None
                if self._stop.is_set():
                    return None
                if attempts >= SERVER_START_MAX_ATTEMPTS:
                    self._emit(
                        {
                            "type": "error",
                            "message": (
                                f"Voice server failed to start after {attempts} attempts: {exc}. "
                                "Press New chat or Apply & Restart to retry."
                            ),
                        }
                    )
                    self._emit({"type": "status", "state": "stopped"})
                    return None
                delay = SERVER_START_BACKOFF_S[
                    min(attempts - 1, len(SERVER_START_BACKOFF_S) - 1)
                ]
                self._emit(
                    {
                        "type": "error",
                        "message": (
                            f"Voice server failed to start "
                            f"(attempt {attempts}/{SERVER_START_MAX_ATTEMPTS}): {exc}. Retrying..."
                        ),
                    }
                )
                self._sleep_interruptible(delay)
        return None

    def _stop_server(self, server: subprocess.Popen[bytes] | None) -> None:
        if server is not None:
            logger.info("Stopping voice server (pid %s)", server.pid)
            if server.poll() is None:
                if os.name == "nt":
                    try:
                        subprocess.run(
                            ["taskkill.exe", "/PID", str(server.pid), "/T", "/F"],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            creationflags=subprocess.CREATE_NO_WINDOW,
                            timeout=10,
                        )
                    except Exception:
                        logger.exception("Could not stop the voice server tree")
                if server.poll() is None:
                    try:
                        server.terminate()
                    except OSError:
                        pass
                try:
                    server.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    logger.warning("Voice server did not exit after stop")
        for handle in self._server_files:
            try:
                handle.close()
            except OSError:
                pass
        self._server_files = []
        self._server = None

    def _run(self) -> None:
        server: subprocess.Popen[bytes] | None = None
        logger.info("Engine starting (root %s)", self.project_root)
        try:
            self._apply_process_env()
            from speech_to_speech.api.openai_realtime.audio_client import listen_and_play_realtime
            from speech_to_speech.config import load_config, resolve_config
            from speech_to_speech.configured_runtime import build_configured_client
            from speech_to_speech.pipeline.transcript_logging import set_log_transcripts

            config_path = self.project_root / CONFIG_PATH

            def load_client() -> tuple[Any, int]:
                document = load_config(config_path)
                resolved = resolve_config(document, include_client=True)
                client = build_configured_client(resolved, local=True)
                client.connection_retry_timeout_s = max(
                    client.connection_retry_timeout_s, CLIENT_RETRY_TIMEOUT_S
                )
                set_log_transcripts(client.log_transcripts)
                listen_port = int(resolved.runtime.get("server", {}).get("port", 8765))
                return client, listen_port

            client_config, port = load_client()
            logger.info("Client config ready for 127.0.0.1:%s", port)
            self._warm_cue(client_config)
            if self._stop.is_set():
                return

            while not self._stop.is_set():
                if self._server_restart.is_set():
                    self._server_restart.clear()
                    try:
                        client_config, port = load_client()
                    except Exception as exc:  # noqa: BLE001 - keep the old server on a bad config
                        logger.exception("Could not reload the voice config")
                        self._emit(
                            {
                                "type": "error",
                                "message": f"Could not reload the voice config: {exc}",
                            }
                        )
                        self._restart.clear()
                        continue
                    self._emit({"type": "status", "state": "starting"})
                    self._stop_server(server)
                    server = None
                    logger.info("Voice config reloaded for 127.0.0.1:%s", port)
                if server is None or server.poll() is not None:
                    if server is not None:
                        self._emit(
                            {
                                "type": "error",
                                "message": f"Voice server stopped (exit code {server.returncode}). Restarting...",
                            }
                        )
                        self._stop_server(server)
                        server = None
                    server = self._start_server_with_retry(port)
                    if server is None:
                        # Every start attempt failed. Keep the loop alive so
                        # New chat / Apply & Restart can retry (#36) instead of
                        # letting the exception kill the engine thread. Consume
                        # the New-chat request first: a still-set _restart makes
                        # the wait below exit at once, so without this the engine
                        # would retry forever instead of parking for the next
                        # user action. (_server_restart is left alone — it drives
                        # the config reload at the loop top, which clears it.)
                        self._restart.clear()
                        while (
                            not self._stop.is_set()
                            and not self._restart.is_set()
                            and not self._server_restart.is_set()
                        ):
                            time.sleep(0.1)
                        continue
                    if self._stop.is_set():
                        break
                    if self._server_restart.is_set():
                        continue
                    logger.info("Voice server ready (pid %s)", server.pid)
                    self._server_started_at = time.monotonic()

                self._restart.clear()
                logger.info("Starting voice session (power state: %s)", self._power_label())
                controls: Queue[Any] = Queue()
                session_stop = threading.Event()
                with self._lock:
                    self._controls = controls
                    self._session_stop = session_stop
                if self._muted.is_set():
                    controls.put(("set_muted", True))
                session_failed = False
                try:
                    asyncio.run(
                        listen_and_play_realtime(
                            client_config,
                            stop_event=session_stop,
                            event_sink=self._emit,
                            controls=controls,
                        )
                    )
                except Exception as exc:  # noqa: BLE001 - show failures in the window
                    logger.exception("Voice session failed")
                    session_failed = True
                    if not self._stop.is_set():
                        self._emit({"type": "error", "message": str(exc) or type(exc).__name__})
                finally:
                    with self._lock:
                        self._controls = None
                        self._session_stop = None

                if self._stop.is_set():
                    break
                if self._restart.is_set():
                    # New chat: keep a healthy server; the next loop makes a fresh WebSocket.
                    continue
                # The session ended on its own — the server closed the
                # WebSocket, the server process died, or the session raised.
                # Reconnect on our own a bounded number of times before
                # asking the user to press New chat (issue #1). A dead server
                # is restarted by the loop top; a live one gets a fresh
                # WebSocket. The counter resets when a session reaches
                # "listening", so only consecutive failures consume the budget.
                if self._reconnect_attempts < RECONNECT_MAX_ATTEMPTS:
                    self._reconnect_attempts += 1
                    self._emit(
                        {
                            "type": "status",
                            "state": "reconnecting",
                            "attempt": self._reconnect_attempts,
                            "max": RECONNECT_MAX_ATTEMPTS,
                        }
                    )
                    delay = RECONNECT_BACKOFF_S[
                        min(self._reconnect_attempts - 1, len(RECONNECT_BACKOFF_S) - 1)
                    ]
                    if self._sleep_interruptible(delay):
                        continue
                    if self._stop.is_set():
                        break
                    continue
                self._emit({"type": "status", "state": "disconnected"})
                if server.poll() is not None:
                    self._emit(
                        {
                            "type": "error",
                            "message": (
                                f"Voice server stopped (exit code {server.returncode}). "
                                "Press New chat to restart it."
                            ),
                        }
                    )
                elif not session_failed:
                    self._emit(
                        {
                            "type": "error",
                            "message": "Voice connection closed. Press New chat to reconnect.",
                        }
                    )
                # Keep the server alive and wait for New chat, restart or shutdown.
                while (
                    not self._stop.is_set()
                    and not self._restart.is_set()
                    and not self._server_restart.is_set()
                ):
                    time.sleep(0.1)
        except Exception as exc:  # noqa: BLE001 - show failures in the window
            logger.exception("Voice engine stopped unexpectedly")
            self._emit({"type": "error", "message": str(exc) or type(exc).__name__})
        finally:
            with self._lock:
                self._controls = None
                self._session_stop = None
            self._stop_server(server)
            self._emit({"type": "status", "state": "stopped"})
