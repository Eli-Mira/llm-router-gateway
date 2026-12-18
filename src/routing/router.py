"""Fallback chain across providers, gated by the circuit breaker.

Non-retryable upstream errors (4xx other than 429) propagate
immediately — failing over would just re-send a bad request.
Retryable errors (429 / 5xx / timeout / unreachable) record a breaker
failure and try the next provider. If every provider is skipped or
fails retryably, raise ``AllProvidersFailed`` (proxy maps it to 503).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

from routing.circuit_breaker import CircuitBreaker
from routing.provider import ProviderAdapter, ProviderError


class AllProvidersFailed(Exception):
    def __init__(self, attempts: list[dict[str, Any]]) -> None:
        super().__init__("all providers failed or circuit-open")
        self.attempts = attempts


class ProviderRouter:
    def __init__(self, providers: list[ProviderAdapter], breaker: CircuitBreaker) -> None:
        if not providers:
            raise ValueError("at least one provider is required")
        self.providers = providers
        self.breaker = breaker

    async def complete(
        self, payload: dict[str, Any]
    ) -> tuple[dict[str, Any], str, bool]:
        attempts: list[dict[str, Any]] = []
        for index, provider in enumerate(self.providers):
            if not await self.breaker.allow(provider.name):
                attempts.append({"provider": provider.name, "error": "circuit_open"})
                continue
            try:
                response = await provider.complete(payload)
            except ProviderError as exc:
                attempts.append(
                    {"provider": provider.name, "status_code": exc.status_code, "error": str(exc)}
                )
                if not exc.retryable:
                    raise
                await self.breaker.record_failure(provider.name)
                continue
            await self.breaker.record_success(provider.name)
            return response, provider.name, index > 0 or len(attempts) > 0
        raise AllProvidersFailed(attempts)

    async def open_stream(
        self, payload: dict[str, Any]
    ) -> tuple[AsyncIterator[bytes], str, bool]:
        """Peek the first chunk so failover works before anything is sent.

        Once the first chunk has been returned to the client, a
        mid-stream failure cannot fail over (the client already saw
        partial output) — that error propagates to the SSE handler.
        """
        attempts: list[dict[str, Any]] = []
        for index, provider in enumerate(self.providers):
            if not await self.breaker.allow(provider.name):
                attempts.append({"provider": provider.name, "error": "circuit_open"})
                continue
            gen = provider.stream(payload)
            try:
                first = await gen.__anext__()
            except StopAsyncIteration:
                attempts.append({"provider": provider.name, "error": "empty_stream"})
                continue
            except ProviderError as exc:
                attempts.append(
                    {"provider": provider.name, "status_code": exc.status_code, "error": str(exc)}
                )
                if not exc.retryable:
                    raise
                await self.breaker.record_failure(provider.name)
                continue
            await self.breaker.record_success(provider.name)
            fallback_used = index > 0 or len(attempts) > 0

            async def _combined(
                _first: bytes = first, _gen: AsyncIterator[bytes] = gen
            ) -> AsyncIterator[bytes]:
                yield _first
                async for chunk in _gen:
                    yield chunk

            return _combined(), provider.name, fallback_used
        raise AllProvidersFailed(attempts)


def parse_sse_usage(chunks: list[bytes]) -> tuple[int, int]:
    """Best-effort usage extraction from SSE bodies (final chunk wins)."""
    prompt_tokens = completion_tokens = 0
    text = b"".join(chunks).decode("utf-8", errors="ignore")
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            continue
        try:
            obj = json.loads(data)
        except ValueError:
            continue
        usage = obj.get("usage") if isinstance(obj, dict) else None
        if isinstance(usage, dict):
            prompt_tokens = int(usage.get("prompt_tokens") or 0)
            completion_tokens = int(usage.get("completion_tokens") or 0)
    return prompt_tokens, completion_tokens
