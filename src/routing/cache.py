"""Redis response cache for deterministic requests only.

Eligible: ``temperature == 0`` and non-streaming. Key = SHA-256 of the
canonical JSON of the whole outbound payload minus transport-only
fields (``stream``/``stream_options``) — never the API
key, never raw headers. Anything forwarded upstream is assumed
to shape the response, so unknown passthrough fields are hashed too.
Streaming responses are never cached.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

# Transport-only fields: they change how the response is framed, not its
# content. Everything else in the payload is response-shaping by default.
_NON_SEMANTIC_PARAMS = frozenset({"stream", "stream_options"})


def is_cacheable(payload: dict[str, Any]) -> bool:
    return payload.get("temperature") == 0 and not payload.get("stream")


def cache_key(payload: dict[str, Any]) -> str:
    canonical = {k: v for k, v in payload.items() if k not in _NON_SEMANTIC_PARAMS}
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
