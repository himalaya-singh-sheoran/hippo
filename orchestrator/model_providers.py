"""OpenAI-compatible Chat Completions provider for the browser UI.

Every configured connection, including the built-in local llama.cpp server,
uses ``POST {base_url}/chat/completions`` with streaming. The optional API key
is sent only as ``Authorization: Bearer ...``; redirects are not followed so a
key cannot leak to another host.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Awaitable, Callable

import httpx

from orchestrator.model_connections import connection_secret, is_local_url

logger = logging.getLogger(__name__)

CONNECT_TIMEOUT = 10.0
WRITE_TIMEOUT = 30.0
READ_TIMEOUT = 180.0
TEST_TIMEOUT = 10.0

DeltaCallback = Callable[[str], Awaitable[None]]


class ProviderError(Exception):
    """A model endpoint problem phrased for the UI (never includes secrets)."""


def _headers(row: dict[str, Any]) -> dict[str, str]:
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
    secret = connection_secret(row)
    if secret:
        headers["Authorization"] = f"Bearer {secret}"
    return headers


def _timeout(read: float = READ_TIMEOUT) -> httpx.Timeout:
    return httpx.Timeout(connect=CONNECT_TIMEOUT, read=read, write=WRITE_TIMEOUT, pool=CONNECT_TIMEOUT)


async def stream_chat(
    connection: dict[str, Any],
    messages: list[dict[str, Any]],
    *,
    tools: list[dict[str, Any]] | None = None,
    max_output_tokens: int | None = None,
    on_delta: DeltaCallback | None = None,
    timeout: float = READ_TIMEOUT,
) -> dict[str, Any]:
    """Stream one Chat Completions answer and return its final shape.

    Returns ``{"content", "tool_calls", "reasoning", "usage", "finish_reason"}``.
    Tool calls are assembled from streamed deltas and have the Chat Completions
    shape ``{"id", "type", "function": {"name", "arguments"}}``.
    """
    base_url = str(connection.get("base_url") or "").strip().rstrip("/")
    if not base_url:
        raise ProviderError("The selected model connection has no base URL.")
    url = base_url + "/chat/completions"
    payload: dict[str, Any] = {
        "model": str(connection.get("model_name") or ""),
        "messages": messages,
        "stream": True,
    }
    if tools:
        payload["tools"] = tools
    if max_output_tokens:
        payload["max_tokens"] = int(max_output_tokens)

    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls: dict[int, dict[str, Any]] = {}
    usage: dict[str, Any] = {}
    finish_reason: str | None = None

    async with httpx.AsyncClient(
        timeout=_timeout(timeout), follow_redirects=False
    ) as client:
        try:
            async with client.stream(
                "POST", url, json=payload, headers=_headers(connection)
            ) as response:
                if response.status_code >= 400:
                    body = (await response.aread()).decode("utf-8", errors="replace")
                    detail = " ".join(body.split())[:200]
                    logger.warning(
                        "Model endpoint %s answered %s: %s",
                        url,
                        response.status_code,
                        detail,
                    )
                    raise ProviderError(
                        f"The model endpoint answered with error {response.status_code}."
                    )
                async for line in response.aiter_lines():
                    if not line:
                        continue
                    text = line.strip()
                    if not text.startswith("data:"):
                        continue
                    data = text[5:].strip()
                    if not data:
                        continue
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except ValueError:
                        continue
                    if isinstance(chunk.get("usage"), dict):
                        usage = chunk["usage"]
                    choices = chunk.get("choices") or []
                    if not choices or not isinstance(choices[0], dict):
                        continue
                    choice = choices[0]
                    if choice.get("finish_reason"):
                        finish_reason = str(choice["finish_reason"])
                    delta = choice.get("delta") or {}
                    reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                    if isinstance(reasoning, str) and reasoning:
                        reasoning_parts.append(reasoning)
                    content = delta.get("content")
                    if isinstance(content, str) and content:
                        content_parts.append(content)
                        if on_delta is not None:
                            await on_delta(content)
                    for part in delta.get("tool_calls") or []:
                        if not isinstance(part, dict):
                            continue
                        index = int(part.get("index") or 0)
                        entry = tool_calls.setdefault(
                            index,
                            {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                        )
                        if part.get("id"):
                            entry["id"] = str(part["id"])
                        function = part.get("function") or {}
                        if function.get("name"):
                            entry["function"]["name"] += str(function["name"])
                        if function.get("arguments"):
                            entry["function"]["arguments"] += str(function["arguments"])
        except httpx.TimeoutException as exc:
            raise ProviderError("The model endpoint took too long to answer.") from exc
        except httpx.HTTPError as exc:
            raise ProviderError("I could not reach the model endpoint.") from exc

    assembled = [tool_calls[index] for index in sorted(tool_calls)]
    for index, call in enumerate(assembled):
        if not call.get("id"):
            call["id"] = f"call_{index + 1}"
    return {
        "content": "".join(content_parts),
        "tool_calls": assembled,
        "reasoning": "".join(reasoning_parts),
        "usage": usage,
        "finish_reason": finish_reason,
    }


async def test_connection(connection: dict[str, Any], api_key: str | None = None) -> dict[str, Any]:
    """Check ``GET {base_url}/models`` with a short timeout.

    A successful response does not prove chat, streaming, or tool support; the
    result says so.
    """
    base_url = str(connection.get("base_url") or "").strip().rstrip("/")
    if not base_url:
        return {"ok": False, "error": "This connection has no base URL."}
    headers: dict[str, str] = {"Accept": "application/json"}
    secret = api_key if api_key else connection_secret(connection)
    if secret:
        headers["Authorization"] = f"Bearer {secret}"
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(TEST_TIMEOUT), follow_redirects=False
        ) as client:
            response = await client.get(base_url + "/models", headers=headers)
    except httpx.TimeoutException:
        return {"ok": False, "error": "The endpoint did not answer in time."}
    except httpx.HTTPError:
        return {"ok": False, "error": "Could not reach the endpoint."}
    models: list[str] = []
    if response.status_code < 400:
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        items = payload.get("data") if isinstance(payload, dict) else None
        if isinstance(items, list):
            models = [str(item.get("id")) for item in items if isinstance(item, dict) and item.get("id")][:30]
    return {
        "ok": response.status_code < 400,
        "status_code": response.status_code,
        "models": models,
        "is_local": is_local_url(base_url),
        "note": (
            "The /models endpoint answered. This does not prove chat, streaming, "
            "or tool support."
        ),
        **({"error": f"The endpoint answered with error {response.status_code}."} if response.status_code >= 400 else {}),
    }
