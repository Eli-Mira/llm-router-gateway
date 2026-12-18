"""Redis response cache for deterministic requests only.

Eligible: ``temperature == 0`` and non-streaming. Key = SHA-256 of the
canonical JSON of (model, messages, sampling params) — never the API
key, never raw headers. Streaming responses are never cached.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

_CACHEABLE_PARAMS = (
    "model",
    "messages",
    "temperature",
    "max_tokens",
    "max_completion_tokens",
    "top_p",
    "presence_penalty",
    "frequency_penalty",
    "seed",
    "tools",
    "tool_choice",
    "response_format",
)


def is_cacheable(payload: dict[str, Any]) -> bool:
    return payload.get("temperature") == 0 and not payload.get("stream")


def cache_key(payload: dict[str, Any]) -> str:
    canonical = {k: payload[k] for k in _CACHEABLE_PARAMS if k in payload}
    blob = json.dumps(canonical, sort_keys=True, separators=(",", ":"), default=str)
    return "cache:chat:" + hashlib.sha256(blob.encode()).hexdigest()


class ResponseCache:
    def __init__(self, redis_client: Any, ttl_seconds: int = 300, enabled: bool = True) -> None:
        self.redis = redis_client
        self.ttl_seconds = ttl_seconds
        self.enabled = enabled

    async def get(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        if not self.enabled or not is_cacheable(payload):
            return None
        raw = await self.redis.get(cache_key(payload))
        if raw is None:
            return None
        try:
            parsed = json.loads(raw)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None

    async def set(self, payload: dict[str, Any], envelope: dict[str, Any]) -> None:
        if not self.enabled or not is_cacheable(payload):
            return
        await self.redis.setex(
            cache_key(payload), self.ttl_seconds, json.dumps(envelope)
        )
