"""Tool registry, schema checks and dispatch.

Follows ``docs/specs/TOOL_REGISTRY.md``:

- each tool has a name, a voice-friendly description and a JSON schema;
- ``dispatch`` checks the arguments, asks for approval when the tool needs it,
  runs the handler with a 15 s hard timeout, and screens the text before the
  model sees it;
- every call returns ``{"ok": bool, "result": str | None, "error": str | None}``.
  An approval refusal also carries ``"approval_required": True``.

Handlers may be ``async def handler(args) -> Any`` or a plain function. A plain
function runs in a worker thread, so a slow file read cannot stall the voice
loop. The result is turned into text, because the model speaks it.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from orchestrator.guardrails import MAX_TOOL_RESULT_CHARS, screen_tool_output

TOOL_TIMEOUT_SECONDS = 15.0
MAX_ARGS_CHARS = 8000

logger = logging.getLogger(__name__)

Handler = Callable[[dict[str, Any]], "Awaitable[Any] | Any"]
ApprovalPrompt = Callable[[dict[str, Any]], "Awaitable[str] | str"]


class ToolFailure(Exception):
    """A tool handler refusal that is already phrased for the user to hear."""


@dataclass
class Tool:
    """One callable tool and the schema the model reads."""

    name: str
    description: str
    parameters: dict[str, Any]
    handler: Handler
    requires_approval: bool = False
    approval_prompt: str | None = None
    approval_prompt_fn: ApprovalPrompt | None = None
    # Let an explicit yes in the current user turn approve the call. Only for a
    # tool whose request the user just heard and confirmed in the same breath.
    preapprove_with_consent: bool = False
    category: str = "general"
    # Hard timeout for this tool, in seconds. ``None`` uses the registry
    # default. A zero-argument callable is resolved at dispatch time, so a
    # Tools-panel change applies to the next call without a restart; a call
    # already running keeps the timeout it started with. The voice path uses a
    # callable to read the per-tool override; the workbench passes a number.
    timeout_seconds: float | Callable[[], float | None] | None = None

    def schema(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
        }

    def function_schema(self) -> dict[str, Any]:
        """Shape used by the Responses API ``tools`` field."""
        return {"type": "function", "function": self.schema()}


def _type_ok(value: Any, expected: str) -> bool:
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    return True


def _example_value(rule: dict[str, Any]) -> Any:
    choices = rule.get("enum")
    if isinstance(choices, list) and choices:
        return choices[0]
    kind = rule.get("type")
    if kind == "integer" or kind == "number":
        return 1
    if kind == "boolean":
        return True
    if kind == "array":
        return []
    if kind == "object":
        return {}
    return "value"


def _argument_hint(schema: dict[str, Any]) -> str:
    """Name the allowed fields and one example so the model can fix one call."""
    properties = schema.get("properties") or {}
    names = [str(key) for key in properties][:20]
    example: dict[str, Any] = {}
    keys = [str(key) for key in (schema.get("required") or ())]
    if not keys:
        keys = names[:2]
    for key in keys:
        rule = properties.get(key)
        if isinstance(rule, dict):
            example[key] = _example_value(rule)
    if names:
        allowed = f"Allowed fields: {', '.join(names)}."
    else:
        allowed = "This tool takes no fields."
    body = json.dumps(example, ensure_ascii=False, separators=(",", ":"))[:200]
    return (
        f"{allowed} Example: {body}. "
        "Fix the arguments using the allowed fields and call again once."
    )


def _validate_arguments(schema: dict[str, Any], arguments: dict[str, Any]) -> str | None:
    if not isinstance(arguments, dict):
        return "Invalid input: arguments must be an object."
    properties = schema.get("properties") or {}
    for key in schema.get("required") or ():
        value = arguments.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            return f"Invalid input: {key} is required."
    if schema.get("additionalProperties") is False:
        for key in arguments:
            if key not in properties:
                return f"Invalid input: unknown field {key}."
    for key, value in arguments.items():
        rule = properties.get(key)
        if not isinstance(rule, dict) or value is None:
            continue
        expected = rule.get("type")
        if expected and not _type_ok(value, expected):
            return f"Invalid input: {key} must be a {expected}."
        choices = rule.get("enum")
        if choices is not None and value not in choices:
            allowed = ", ".join(str(choice) for choice in choices)
            return f"Invalid input: {key} must be one of {allowed}."
        if expected == "object" and isinstance(value, dict):
            nested = _validate_arguments(rule, value)
            if nested:
                return nested
        if expected == "array" and isinstance(value, list):
            items = rule.get("items")
            if isinstance(items, dict) and items.get("type"):
                for index, item in enumerate(value):
                    if not _type_ok(item, items["type"]):
                        return f"Invalid input: {key}[{index}] must be a {items['type']}."
    return None


def validate_arguments(schema: dict[str, Any], arguments: dict[str, Any]) -> str | None:
    """Return a spoken input error, or ``None`` when the arguments fit.

    The error carries the allowed field names and one example object so a
    model can repair the call on its first retry. Validation stays strict.
    """
    error = _validate_arguments(schema, arguments)
    if error is None:
        return None
    hint = _argument_hint(schema)
    return f"{error} {hint}" if hint else error


class ToolRegistry:
    """Holds the tools and runs one call at a time per request."""

    def __init__(
        self,
        *,
        timeout_seconds: float = TOOL_TIMEOUT_SECONDS,
        max_result_chars: int = MAX_TOOL_RESULT_CHARS,
        screen_outputs: bool = True,
    ) -> None:
        self.timeout_seconds = max(0.1, float(timeout_seconds))
        self.max_result_chars = max(1, int(max_result_chars))
        self.screen_outputs = screen_outputs
        self._tools: dict[str, Tool] = {}

    # -- registration -----------------------------------------------------
    def register(self, tool: Tool) -> None:
        if not tool.name:
            raise ValueError("A tool needs a name.")
        if tool.name in self._tools:
            raise ValueError(f"Tool already registered: {tool.name!r}")
        if (tool.parameters or {}).get("type") != "object":
            raise ValueError(f"Tool {tool.name!r} needs an object schema.")
        self._tools[tool.name] = tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return sorted(self._tools)

    def schemas(self) -> list[dict[str, Any]]:
        return [self._tools[name].schema() for name in self.names()]

    def function_schemas(self) -> list[dict[str, Any]]:
        return [self._tools[name].function_schema() for name in self.names()]

    def approval_prompt(self, name: str, arguments: dict[str, Any] | None = None) -> str | None:
        tool = self._tools.get(name)
        if tool is None or not tool.requires_approval:
            return None
        template = tool.approval_prompt or "Do that?"
        try:
            return template.format(**(arguments or {}))
        except (KeyError, IndexError, ValueError):
            return template

    async def approval_question(self, name: str, arguments: dict[str, Any] | None = None) -> str | None:
        """Return the plain question for a tool that needs approval, or ``None``."""
        tool = self._tools.get(name)
        if tool is None or not tool.requires_approval:
            return None
        return await self._approval_prompt(tool, dict(arguments or {}))

    async def _approval_prompt(self, tool: Tool, arguments: dict[str, Any]) -> str:
        """Build the spoken question, using the dynamic builder when there is one."""
        builder = tool.approval_prompt_fn
        if builder is not None:
            try:
                built = builder(arguments)
                if inspect.isawaitable(built):
                    built = await asyncio.wait_for(built, timeout=self.timeout_seconds)
                if isinstance(built, str) and built.strip():
                    return built.strip()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("The approval question for %s failed", tool.name)
        return self.approval_prompt(tool.name, arguments) or "Do that?"

    # -- execution --------------------------------------------------------
    def _resolve_timeout(self, tool: Tool) -> float:
        """The hard timeout for one call, resolved now (a callable may read settings).

        A per-tool override wins over the registry default. A resolver that
        raises or returns junk falls back to the default so a settings hiccup
        can never break a call.
        """
        spec = tool.timeout_seconds
        if callable(spec):
            try:
                spec = spec()
            except Exception:  # noqa: BLE001 - a bad resolver must not break dispatch
                logger.debug("Timeout resolver for %s failed", tool.name, exc_info=True)
                spec = None
        if spec is None:
            return self.timeout_seconds
        try:
            return max(0.1, float(spec))
        except (TypeError, ValueError):
            return self.timeout_seconds

    async def dispatch(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        approved: bool = False,
    ) -> dict[str, Any]:
        tool = self._tools.get(name)
        if tool is None:
            return _error(f"I don't have a tool called {name!r}.")
        args = dict(arguments or {})
        if len(json.dumps(args, ensure_ascii=False, default=str)) > MAX_ARGS_CHARS:
            return _error("Invalid input: the arguments are too long.")
        invalid = validate_arguments(tool.parameters, args)
        if invalid:
            return _error(invalid)
        if tool.requires_approval and not approved:
            prompt = await self._approval_prompt(tool, args)
            return _error(prompt, approval_required=True)
        timeout = self._resolve_timeout(tool)
        try:
            if inspect.iscoroutinefunction(tool.handler):
                raw = await asyncio.wait_for(tool.handler(args), timeout=timeout)
            else:
                raw = await asyncio.wait_for(
                    asyncio.to_thread(tool.handler, args), timeout=timeout
                )
        except asyncio.TimeoutError:
            logger.warning("Tool %s timed out", name)
            return _error("That took too long — let me try again.")
        except ToolFailure as exc:
            logger.info("Tool %s refused: %s", name, exc)
            return _error(str(exc) or "I couldn't do that.")
        except asyncio.CancelledError:
            logger.info("Tool %s was cancelled", name)
            raise
        except Exception:
            logger.exception("Tool %s failed", name)
            return _error("Something went wrong. Let me try again.")
        return {"ok": True, "result": self._render(raw), "error": None}

    def _render(self, raw: Any) -> str:
        if isinstance(raw, str):
            text = raw
        else:
            try:
                text = json.dumps(raw, ensure_ascii=False, default=str)
            except (TypeError, ValueError):
                text = str(raw)
        limit = self.max_result_chars
        if self.screen_outputs:
            return screen_tool_output(text, limit)
        if len(text) > limit:
            return text[: limit - 1].rstrip() + "…"
        return text


def _error(message: str, *, approval_required: bool = False) -> dict[str, Any]:
    payload: dict[str, Any] = {"ok": False, "result": None, "error": message}
    if approval_required:
        payload["approval_required"] = True
    return payload
