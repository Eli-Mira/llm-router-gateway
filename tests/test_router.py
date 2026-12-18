import pytest

from routing.circuit_breaker import CircuitBreaker
from routing.provider import ProviderError, StubProvider
from routing.router import AllProvidersFailed, ProviderRouter, parse_sse_usage


def make_router(providers, redis, clock, threshold=3):
    breaker = CircuitBreaker(redis, failure_threshold=threshold, cooldown_seconds=30.0, clock=clock)
    return ProviderRouter(providers, breaker)


async def test_fallback_to_second_provider_on_429(fake_redis, clock):
    primary = StubProvider("primary", failure_status=429)
    fallback = StubProvider("fallback")
    router = make_router([primary, fallback], fake_redis, clock)
    response, provider, fallback_used = await router.complete(
        {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
    )
    assert provider == "fallback"
    assert fallback_used is True
    assert response["choices"][0]["message"]["content"].startswith("stub reply")


async def test_all_providers_failed(fake_redis, clock):
    router = make_router(
        [StubProvider("a", failure_status=500), StubProvider("b", failure_status=503)],
        fake_redis,
        clock,
    )
    with pytest.raises(AllProvidersFailed) as excinfo:
        await router.complete({"model": "m", "messages": [{"role": "user", "content": "hi"}]})
    assert [a["provider"] for a in excinfo.value.attempts] == ["a", "b"]


async def test_open_circuit_skips_provider(fake_redis, clock):
    bad = StubProvider("bad", failure_status=500)
    good = StubProvider("good")
    router = make_router([bad, good], fake_redis, clock, threshold=1)
    await router.breaker.record_failure("bad")
    _, provider, fallback_used = await router.complete(
        {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
    )
    assert provider == "good"
    assert fallback_used is True
    assert bad.calls == 0


async def test_non_retryable_error_does_not_fail_over(fake_redis, clock):
    class BadRequestProvider(StubProvider):
        async def complete(self, payload):
            raise ProviderError("bad request", 400, False, "p1")

    router = make_router([BadRequestProvider("p1"), StubProvider("p2")], fake_redis, clock)
    with pytest.raises(ProviderError):
        await router.complete({"model": "m", "messages": [{"role": "user", "content": "hi"}]})


async def test_stream_failover_before_first_chunk(fake_redis, clock):
    primary = StubProvider("primary", failure_status=429)
    fallback = StubProvider("fallback")
    router = make_router([primary, fallback], fake_redis, clock)
    stream, provider, fallback_used = await router.open_stream(
        {"model": "m", "messages": [{"role": "user", "content": "hi"}], "stream": True}
    )
    chunks = [c async for c in stream]
    assert provider == "fallback" and fallback_used is True
    assert b"[DONE]" in b"".join(chunks)


def test_parse_sse_usage():
    chunks = [
        b'data: {"usage": {"prompt_tokens": 3, "completion_tokens": 4}}\n\n',
        b"data: [DONE]\n\n",
    ]
    assert parse_sse_usage(chunks) == (3, 4)
    assert parse_sse_usage([b"garbage"]) == (0, 0)
