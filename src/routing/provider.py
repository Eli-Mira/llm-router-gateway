"""Provider adapters.

Two implementations, deliberately boring:

* ``OpenAICompatibleProvider`` — POSTs to any OpenAI-compatible
  ``/chat/completions`` endpoint. Per-request ``httpx.AsyncClient``
  (simple, and lets respx intercept it in tests; pooling is a
  documented gap, not a hidden one).
* ``StubProvider`` — deterministic in-process fake for tests, the
  load benchmark, and running the gateway with no upstream keys.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any, Protocol

import httpx


class ProviderError(Exception):
    """Upstream failure. ``retryable`` drives failover + breaker trips."""

    def __init__(
        self,
        message: str,
        status_code: int = 502,
        retryable: bool = True,
        provider: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable
        self.provider = provider


def _is_retryable_status(status: int) -> bool:
    return status == 429 or status >= 500


def _estimate_tokens(text: str) -> int:
    # ponytail: ~4 chars/token heuristic for the stub only. Real
    # providers report usage; we never estimate for them.
    return max(1, len(text) // 4)


def _last_user_text(payload: dict[str, Any]) -> str:
    for msg in reversed(payload.get("messages", [])):
        content = msg.get("content")
        if isinstance(content, str):
            return content
    return ""


def _upstream_model(payload: dict[str, Any], prefix: str) -> str:
    model = str(payload.get("model", ""))
    if prefix and model.startswith(prefix):
        return model[len(prefix) :]
    return model


class ProviderAdapter(Protocol):
    name: str

    async def complete(self, payload: dict[str, Any]) -> dict[str, Any]: ...

    def stream(self, payload: dict[str, Any]) -> AsyncIterator[bytes]: ...


class OpenAICompatibleProvider:
    def __init__(
        self,
        name: str,
        base_url: str,
        api_key: str = "",
        model_prefix: str = "",
        timeout_seconds: float = 30.0,
    ) -> None:
        self.name = name
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model_prefix = model_prefix
        self.timeout_seconds = timeout_seconds

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _outbound(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {**payload, "model": _upstream_model(payload, self.model_prefix)}

    async def complete(self, payload: dict[str, Any]) -> dict[str, Any]:
        url = f"{self.base_url}/chat/completions"
        try:
            async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                resp = await client.post(url, json=self._outbound(payload), headers=self._headers())
        except httpx.TimeoutException as exc:
            raise ProviderError(
                f"provider {self.name} timed out", 504, True, self.name
            ) from exc
        except httpx.HTTPError as exc:
            raise ProviderError(
                f"provider {self.name} unreachable", 502, True, self.name
            ) from exc
        if resp.status_code >= 400:
            raise ProviderError(
                f"provider {self.name} returned {resp.status_code}",
                resp.status_code,
                _is_retryable_status(resp.status_code),
                self.name,
            )
        try:
            data = resp.json()
        except ValueError as exc:
            raise ProviderError(
                f"provider {self.name} returned invalid JSON", 502, True, self.name
            ) from exc
        if not isinstance(data, dict):
            raise ProviderError(
                f"provider {self.name} returned non-object JSON", 502, True, self.name
            )
        return data

    async def stream(self, payload: dict[str, Any]) -> AsyncIterator[bytes]:
        url = f"{self.base_url}/chat/completions"
        outbound = {**self._outbound(payload), "stream": True}
        try:
            async with httpx.AsyncClient(timeout=self.timeout_seconds) as client, client.stream(
                "POST", url, json=outbound, headers=self._headers()
            ) as resp:
                if resp.status_code >= 400:
                    await resp.aread()
                    raise ProviderError(
                        f"provider {self.name} returned {resp.status_code}",
                        resp.status_code,
                        _is_retryable_status(resp.status_code),
                        self.name,
                    )
                async for chunk in resp.aiter_bytes():
                    if chunk:
                        yield chunk
        except httpx.TimeoutException as exc:
            raise ProviderError(
                f"provider {self.name} timed out", 504, True, self.name
            ) from exc
        except httpx.HTTPError as exc:
            raise ProviderError(
                f"provider {self.name} unreachable", 502, True, self.name
            ) from exc


class StubProvider:
    """Deterministic fake. ``failure_status``/``fail_times`` inject errors."""

    def __init__(
        self,
        name: str = "stub",
        failure_status: int | None = None,
        fail_times: int | None = None,
    ) -> None:
        self.name = name
        self.failure_status = failure_status
        # None = fail forever when failure_status set; else fail N times.
        self.fail_times = fail_times
        self.calls = 0

    def _maybe_fail(self) -> None:
        self.calls += 1
        if self.failure_status is None:
            return
        if self.fail_times is not None and self.calls > self.fail_times:
            return
        status = self.failure_status
        if status == 504:
            raise ProviderError(f"provider {self.name} timed out", 504, True, self.name)
        raise ProviderError(
            f"provider {self.name} returned {status}",
            status,
            _is_retryable_status(status),
            self.name,
        )

    def _response(self, payload: dict[str, Any]) -> dict[str, Any]:
        prompt_text = " ".join(
            str(m.get("content")) for m in payload.get("messages", [])
        )
        reply = f"stub reply to: {_last_user_text(payload)[:120]}"
        return {
            "id": f"chatcmpl-stub-{uuid.uuid4().hex[:12]}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": payload.get("model", "stub-model"),
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": reply},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": _estimate_tokens(prompt_text),
                "completion_tokens": _estimate_tokens(reply),
                "total_tokens": _estimate_tokens(prompt_text) + _estimate_tokens(reply),
            },
        }

    async def complete(self, payload: dict[str, Any]) -> dict[str, Any]:
        self._maybe_fail()
        return self._response(payload)

    async def stream(self, payload: dict[str, Any]) -> AsyncIterator[bytes]:
        self._maybe_fail()
        base = self._response(payload)
        content = base["choices"][0]["message"]["content"]
        chunks = [
            {
                "id": base["id"],
                "object": "chat.completion.chunk",
                "created": base["created"],
                "model": base["model"],
                "choices": [
                    {
                        "index": 0,
                        "delta": {"role": "assistant", "content": content[:20]},
                        "finish_reason": None,
                    }
                ],
            },
            {
                "id": base["id"],
                "object": "chat.completion.chunk",
                "created": base["created"],
                "model": base["model"],
                "choices": [
                    {"index": 0, "delta": {"content": content[20:]}, "finish_reason": "stop"}
                ],
                "usage": base["usage"],
            },
        ]
        for chunk in chunks:
            yield f"data: {json.dumps(chunk)}\n\n".encode()
        yield b"data: [DONE]\n\n"
