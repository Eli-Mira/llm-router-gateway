import json

import httpx
import pytest
import respx
from conftest import asgi_client, auth_headers, build_app, create_key

from proxy.config import Settings, build_providers
from routing.provider import OpenAICompatibleProvider, StubProvider


def test_build_providers_from_json(tmp_path, monkeypatch):
    monkeypatch.setenv("MY_UPSTREAM_KEY", "env-secret")
    settings = Settings(
        _env_file=None,
        database_path=str(tmp_path / "x.db"),
        providers_json=json.dumps(
            [
                {
                    "name": "primary",
                    "type": "openai",
                    "base_url": "https://api.example.com/v1/",
                    "api_key_env": "MY_UPSTREAM_KEY",
                    "model_prefix": "openai/",
                },
                {"name": "local", "type": "stub"},
            ]
        ),
    )
    providers = build_providers(settings)
    assert isinstance(providers[0], OpenAICompatibleProvider)
    assert providers[0].base_url == "https://api.example.com/v1"
    assert providers[0].api_key == "env-secret"
    assert isinstance(providers[1], StubProvider)


def test_build_providers_default_is_stubs(tmp_path):
    settings = Settings(_env_file=None, database_path=str(tmp_path / "x.db"))
    providers = build_providers(settings)
    assert [p.name for p in providers] == ["stub-primary", "stub-fallback"]


async def test_model_prefix_stripped_before_dispatch():
    provider = OpenAICompatibleProvider(
        "primary", "https://api.example.com/v1", api_key="k", model_prefix="openai/"
    )
    with respx.mock(assert_all_called=False) as router:
        route = router.post("https://api.example.com/v1/chat/completions").mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": "x",
                    "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                },
            )
        )
        await provider.complete(
            {"model": "openai/gpt-x", "messages": [{"role": "user", "content": "hi"}]}
        )
    sent = json.loads(route.calls.last.request.content)
    assert sent["model"] == "gpt-x"


async def test_models_endpoint(tmp_path, ledger, fake_redis):
    _key_id, plain = await create_key(ledger)
    app = build_app(
        tmp_path, ledger, fake_redis, [StubProvider("s")], models_csv="model-a, model-b"
    )
    async with asgi_client(app) as client:
        resp = await client.get("/v1/models", headers=auth_headers(plain))
        unauth = await client.get("/v1/models")
    assert [m["id"] for m in resp.json()["data"]] == ["model-a", "model-b"]
    assert unauth.status_code == 401


def test_build_providers_validates_required_fields(tmp_path):
    def settings_for(entries):
        return Settings(
            _env_file=None,
            database_path=str(tmp_path / "x.db"),
            providers_json=json.dumps(entries),
        )

    with pytest.raises(ValueError, match="missing required field 'name'"):
        build_providers(settings_for([{"type": "openai", "base_url": "https://x"}]))
    with pytest.raises(ValueError, match="missing required field 'base_url'"):
        build_providers(settings_for([{"name": "primary", "type": "openai"}]))
    with pytest.raises(ValueError, match="unknown provider type"):
        build_providers(settings_for([{"name": "p", "type": "wat"}]))
