import asyncio

from routing.circuit_breaker import BreakerState, CircuitBreaker


def make_breaker(redis, clock, threshold=3, cooldown=30.0):
    return CircuitBreaker(
        redis, failure_threshold=threshold, cooldown_seconds=cooldown, clock=clock
    )


async def test_opens_after_threshold_and_blocks(fake_redis, clock):
    breaker = make_breaker(fake_redis, clock, threshold=3)
    assert await breaker.allow("p1") is True
    for _ in range(3):
        await breaker.record_failure("p1")
    assert await breaker.get_state("p1") is BreakerState.OPEN
    assert await breaker.allow("p1") is False


async def test_half_open_after_cooldown_then_success_closes(fake_redis, clock):
    breaker = make_breaker(fake_redis, clock, threshold=2, cooldown=30.0)
    await breaker.record_failure("p1")
    await breaker.record_failure("p1")
    assert await breaker.allow("p1") is False
    clock.advance(29)
    assert await breaker.allow("p1") is False
    clock.advance(2)
    assert await breaker.get_state("p1") is BreakerState.HALF_OPEN
    assert await breaker.allow("p1") is True
    await breaker.record_success("p1")
    assert await breaker.get_state("p1") is BreakerState.CLOSED
    # failures reset: one new failure must not reopen with threshold=2
    await breaker.record_failure("p1")
    assert await breaker.get_state("p1") is BreakerState.CLOSED


async def test_half_open_failure_reopens(fake_redis, clock):
    breaker = make_breaker(fake_redis, clock, threshold=1, cooldown=10.0)
    await breaker.record_failure("p1")
    clock.advance(11)
    assert await breaker.get_state("p1") is BreakerState.HALF_OPEN
    await breaker.record_failure("p1")
    assert await breaker.get_state("p1") is BreakerState.OPEN
    assert await breaker.allow("p1") is False


async def test_providers_are_independent(fake_redis, clock):
    breaker = make_breaker(fake_redis, clock, threshold=1)
    await breaker.record_failure("bad")
    assert await breaker.allow("bad") is False
    assert await breaker.allow("good") is True


async def test_half_open_allows_only_one_concurrent_probe(fake_redis, clock):
    breaker = make_breaker(fake_redis, clock, threshold=1, cooldown=30.0)
    await breaker.record_failure("p1")
    clock.advance(31)
    results = await asyncio.gather(*(breaker.allow("p1") for _ in range(10)))
    assert sum(results) == 1
    # while the probe is outstanding everyone else is treated as open
    assert await breaker.allow("p1") is False
    # recording the probe outcome releases the claim
    await breaker.record_success("p1")
    assert await breaker.allow("p1") is True
