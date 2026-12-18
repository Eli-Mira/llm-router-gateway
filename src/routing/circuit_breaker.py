"""Redis-backed circuit breaker, one per provider.

States: CLOSED -> OPEN (after ``failure_threshold`` consecutive
failures) -> HALF_OPEN (after ``cooldown_seconds``, exactly one
claimed probe) -> CLOSED on probe success, OPEN on probe failure.

Keys: ``cb:<provider>:state|failures|opened_at`` — always with TTL
cooldown+60 so dead providers cannot pin keys forever.
The clock is injectable so tests advance time without sleeping.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from enum import StrEnum
from typing import Any


class BreakerState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreaker:
    def __init__(
        self,
        redis_client: Any,
        failure_threshold: int = 3,
        cooldown_seconds: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.redis = redis_client
        self.failure_threshold = failure_threshold
        self.cooldown_seconds = cooldown_seconds
        self.clock = clock

    def _keys(self, provider: str) -> tuple[str, str, str]:
        return (
            f"cb:{provider}:state",
            f"cb:{provider}:failures",
            f"cb:{provider}:opened_at",
        )

    def _probe_key(self, provider: str) -> str:
        return f"cb:{provider}:probe"

    async def get_state(self, provider: str) -> BreakerState:
        state_key, _, opened_key = self._keys(provider)
        raw = await self.redis.get(state_key)
        if raw is None:
            return BreakerState.CLOSED
        state = BreakerState(str(raw))
        if state is BreakerState.OPEN:
            opened_at_raw = await self.redis.get(opened_key)
            opened_at = float(opened_at_raw) if opened_at_raw else 0.0
            if self.clock() - opened_at >= self.cooldown_seconds:
                await self.redis.set(state_key, BreakerState.HALF_OPEN)
                return BreakerState.HALF_OPEN
        return state

    async def allow(self, provider: str) -> bool:
        state = await self.get_state(provider)
        if state is BreakerState.OPEN:
            return False
        if state is BreakerState.HALF_OPEN:
            # Exactly one concurrent half-open trial: the claim is a single
            # atomic SET NX. Losers are treated as open until the outcome is
            # recorded. The TTL keeps a crashed probe from wedging the breaker.
            ttl = max(1, int(self.cooldown_seconds))
            claimed = await self.redis.set(self._probe_key(provider), "1", nx=True, ex=ttl)
            return bool(claimed)
        return True

    async def record_success(self, provider: str) -> None:
        state_key, failures_key, opened_key = self._keys(provider)
        pipe = self.redis.pipeline()
        pipe.set(state_key, BreakerState.CLOSED)
        pipe.delete(failures_key, opened_key, self._probe_key(provider))
        await pipe.execute()

    async def record_failure(self, provider: str) -> None:
        state_key, failures_key, opened_key = self._keys(provider)
        state = await self.get_state(provider)
        ttl = int(self.cooldown_seconds) + 60
        if state is BreakerState.HALF_OPEN:
            await self._open(provider, ttl)
            return
        pipe = self.redis.pipeline()
        pipe.incr(failures_key)
        pipe.expire(failures_key, ttl)
        failures, _ = await pipe.execute()
        if int(failures) >= self.failure_threshold:
            await self._open(provider, ttl)

    async def _open(self, provider: str, ttl: int) -> None:
        state_key, _, opened_key = self._keys(provider)
        pipe = self.redis.pipeline()
        pipe.set(state_key, BreakerState.OPEN)
        pipe.set(opened_key, str(self.clock()))
        pipe.expire(state_key, ttl)
        pipe.expire(opened_key, ttl)
        pipe.delete(self._probe_key(provider))
        await pipe.execute()
