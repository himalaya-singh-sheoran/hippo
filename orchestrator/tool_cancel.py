"""Cancel pending tool calls when the user barges in.

A tool may wait up to 15 s. If the user says "stop" in that time, the answer is
no longer wanted, so the call must stop too and not speak later.

Usage inside the voice loop::

    canceller = ToolCanceller()
    result = await canceller.run(registry, "fs_read_file", {"path": path})
    ...
    if user_said_stop:
        canceller.cancel_pending("barge-in")

``run`` returns the normal ``{ok, result, error}`` dict. A cancelled call
returns ``{"ok": False, "result": None, "error": "Cancelled.", "cancelled": True}``
so the caller can stay silent instead of speaking a failure.

Hooks let the same barge-in stop filler speech. Each hook gets the reason.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable

from orchestrator.tool_registry import ToolRegistry

logger = logging.getLogger(__name__)

CancelHook = Callable[[str], None]
CANCELLED_RESULT: dict[str, Any] = {
    "ok": False,
    "result": None,
    "error": "Cancelled.",
    "cancelled": True,
}


@dataclass
class PendingToolCall:
    id: str
    name: str
    task: asyncio.Task[dict[str, Any]]
    started_at: float

    def elapsed_ms(self, now: float | None = None) -> float:
        return round(((now or time.monotonic()) - self.started_at) * 1000.0, 1)


class ToolCanceller:
    """Track running tool calls so one barge-in can stop all of them."""

    def __init__(self) -> None:
        self._calls: dict[str, PendingToolCall] = {}
        self._cancelled: set[str] = set()
        self._hooks: list[CancelHook] = []

    # -- hooks ------------------------------------------------------------
    def add_cancel_hook(self, hook: CancelHook) -> None:
        """Call ``hook(reason)`` on each barge-in. Use it to stop filler speech."""
        if hook not in self._hooks:
            self._hooks.append(hook)

    def remove_cancel_hook(self, hook: CancelHook) -> None:
        if hook in self._hooks:
            self._hooks.remove(hook)

    # -- state ------------------------------------------------------------
    def pending(self) -> list[PendingToolCall]:
        return [call for call in self._calls.values() if not call.task.done()]

    def pending_names(self) -> list[str]:
        return [call.name for call in self.pending()]

    def is_pending(self, call_id: str) -> bool:
        call = self._calls.get(call_id)
        return call is not None and not call.task.done()

    # -- execution --------------------------------------------------------
    async def run(
        self,
        registry: ToolRegistry,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        approved: bool = False,
        call_id: str | None = None,
    ) -> dict[str, Any]:
        """Run one registry call and keep it stoppable until it returns."""
        identifier = call_id or f"{name}-{uuid.uuid4().hex[:8]}"
        task = asyncio.create_task(
            registry.dispatch(name, dict(arguments or {}), approved=approved),
            name=f"tool:{identifier}",
        )
        self._calls[identifier] = PendingToolCall(
            id=identifier,
            name=name,
            task=task,
            started_at=time.monotonic(),
        )
        try:
            return await task
        except asyncio.CancelledError:
            if identifier in self._cancelled:
                # The barge-in stopped this call; the turn itself is still alive.
                logger.info("Tool %s (%s) stopped by a barge-in", name, identifier)
                return dict(CANCELLED_RESULT)
            raise
        finally:
            self._calls.pop(identifier, None)
            self._cancelled.discard(identifier)

    def cancel_pending(self, reason: str = "barge-in") -> list[str]:
        """Cancel every running tool call. Returns the tool names it stopped."""
        stopped: list[str] = []
        for call in self.pending():
            call.task.cancel()
            self._cancelled.add(call.id)
            stopped.append(call.name)
        if stopped:
            logger.info("Cancelled %d tool call(s) (%s)", len(stopped), reason)
        for hook in tuple(self._hooks):
            try:
                hook(reason)
            except Exception:
                logger.exception("A tool cancel hook failed")
        return stopped

    async def close(self) -> None:
        """Stop all calls at shutdown and wait for them to finish."""
        tasks = [call.task for call in self.pending()]
        self.cancel_pending("shutdown")
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._calls.clear()
        self._cancelled.clear()
