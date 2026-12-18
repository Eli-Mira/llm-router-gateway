from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator

import httpx
import pytest
import pytest_asyncio
from fakeredis.aioredis import FakeRedis

from accounting.auth import generate_api_key, hash_key
from accounting.store import Ledger
from proxy.app import create_app
from proxy.config import Settings


class FakeClock:
    def __init__(self, start: float = 1_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest_asyncio.fixture
async def fake_redis() -> AsyncIterator[FakeRedis]:
    client = FakeRedis(decode_responses=True)
    yield client
    await client.aclose()


@pytest_asyncio.fixture
async def ledger(tmp_path) -> AsyncIterator[Ledger]:
    store = Ledger(str(tmp_path / "ledger.db"))
    yield store
    store.close()


def make_settings(tmp_path, **overrides) -> Settings:
    kwargs: dict = {
        "database_path": str(tmp_path / "app.db"),
        "breaker_failure_threshold": 3,
        "breaker_cooldown_seconds": 30.0,
        "cache_ttl_seconds": 300,
    }
    kwargs.update(overrides)
    return Settings(_env_file=None, **kwargs)


@contextlib.asynccontextmanager
async def asgi_client(app) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


async def create_key(ledger: Ledger, limit: int = 100_000, models: tuple[str, ...] = ()):
    plain = generate_api_key()
    key_id = await ledger.create_key(hash_key(plain), limit, models)
    return key_id, plain


def auth_headers(plain: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {plain}"}


def build_app(tmp_path, ledger, fake_redis, providers, clock=None, **settings_overrides):
    settings = make_settings(tmp_path, **settings_overrides)
    return create_app(
        settings=settings,
        redis_client=fake_redis,
        ledger=ledger,
        providers=providers,
        breaker_clock=clock,
    )
