from conftest import create_key

from accounting.auth import generate_api_key, hash_key
from routing.cache import ResponseCache, cache_key, is_cacheable


async def test_ledger_records_and_sums_daily_usage(ledger):
    key_id, _plain = await create_key(ledger)
    await ledger.record_usage(
        key_id=key_id, provider="p1", model="m", prompt_tokens=10, completion_tokens=5,
        latency_ms=12, fallback_used=True, status_code=200,
    )
    await ledger.record_usage(
        key_id=key_id, provider="p1", model="m", prompt_tokens=3, completion_tokens=2,
        latency_ms=9, fallback_used=False, status_code=503,
    )
    assert await ledger.daily_usage(key_id) == 20
    logs = await ledger.list_logs(key_id)
    assert len(logs) == 2
    assert logs[0].fallback_used is True and logs[0].latency_ms == 12


async def test_no_plaintext_key_stored(ledger):
    plain = generate_api_key()
    key_id = await ledger.create_key(hash_key(plain), 1000, ("m1",))
    record = await ledger.get_by_hash(hash_key(plain))
    assert record is not None and record.id == key_id
    assert record.key_hash == hash_key(plain)
    assert plain not in record.key_hash
    assert record.allowed_models == ("m1",)
    assert await ledger.get_by_hash(hash_key("nope")) is None


def test_cache_eligibility_rules():
    base = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
    assert is_cacheable({**base, "temperature": 0}) is True
    assert is_cacheable({**base, "temperature": 0.7}) is False
    assert is_cacheable({**base}) is False
    assert is_cacheable({**base, "temperature": 0, "stream": True}) is False


def test_cache_key_changes_with_params_not_key_order():
    a = {"model": "m", "temperature": 0, "messages": [{"role": "user", "content": "hi"}]}
    b = {"messages": [{"role": "user", "content": "hi"}], "temperature": 0, "model": "m"}
    c = {**a, "temperature": 0, "max_tokens": 5}
    assert cache_key(a) == cache_key(b)
    assert cache_key(a) != cache_key(c)


async def test_response_cache_roundtrip(fake_redis):
    cache = ResponseCache(fake_redis, ttl_seconds=60)
    payload = {"model": "m", "temperature": 0, "messages": [{"role": "user", "content": "hi"}]}
    assert await cache.get(payload) is None
    await cache.set(payload, {"response": {"id": "x"}, "provider": "p1"})
    assert (await cache.get(payload))["provider"] == "p1"
    ttl = await fake_redis.ttl(cache_key(payload))
    assert 0 < ttl <= 60
    # non-deterministic payloads are never stored
    hot = {**payload, "temperature": 1.0}
    await cache.set(hot, {"response": {"id": "y"}, "provider": "p1"})
    assert await cache.get(hot) is None


def test_cache_key_covers_all_response_shaping_fields():
    base = {"model": "m", "temperature": 0, "messages": [{"role": "user", "content": "hi"}]}
    variants = [
        {"stop": ["\n"]},
        {"n": 2},
        {"logit_bias": {"50256": -100}},
        {"user": "alice"},
        {"some_future_field": {"nested": True}},
    ]
    keys = {cache_key(base)} | {cache_key({**base, **v}) for v in variants}
    assert len(keys) == len(variants) + 1


def test_cache_key_ignores_transport_only_fields():
    base = {"model": "m", "temperature": 0, "messages": [{"role": "user", "content": "hi"}]}
    assert cache_key({**base, "stream": False}) == cache_key(base)
    assert cache_key({**base, "stream_options": {"include_usage": True}}) == cache_key(base)
