"""Settings via environment. Every var is documented in .env.example."""

from __future__ import annotations

import json
import os
from typing import Any

from pydantic_settings import BaseSettings, SettingsConfigDict

from routing.provider import OpenAICompatibleProvider, ProviderAdapter, StubProvider


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    redis_url: str = "redis://localhost:6379/0"
    use_fake_redis: bool = False
    database_path: str = "gateway.db"
    cache_ttl_seconds: int = 300
    cache_enabled: bool = True
    breaker_failure_threshold: int = 3
    breaker_cooldown_seconds: float = 30.0
    upstream_timeout_seconds: float = 30.0
    guardrails_enabled: bool = True
    # JSON list, e.g. [{"name":"primary","type":"openai",
    # "base_url":"https://api.openai.com/v1","api_key_env":"OPENAI_API_KEY",
    # "model_prefix":"openai/"}]. Empty -> two stub providers (local dev).
    providers_json: str = ""
    models_csv: str = ""
    log_level: str = "INFO"


def build_providers(settings: Settings) -> list[ProviderAdapter]:
    if not settings.providers_json.strip():
        return [StubProvider("stub-primary"), StubProvider("stub-fallback")]
    raw: Any = json.loads(settings.providers_json)
    if not isinstance(raw, list) or not raw:
        raise ValueError("PROVIDERS_JSON must be a non-empty JSON array")
    providers: list[ProviderAdapter] = []
    for index, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ValueError(f"provider #{index} must be an object")
        kind = entry.get("type", "openai")
        name = entry.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"provider #{index} is missing required field 'name'")
        if kind == "stub":
            failure = entry.get("failure_status")
            providers.append(
                StubProvider(
                    name,
                    failure_status=int(failure) if failure is not None else None,
                    fail_times=int(entry["fail_times"]) if "fail_times" in entry else None,
                )
            )
        elif kind == "openai":
            base_url = entry.get("base_url")
            if not isinstance(base_url, str) or not base_url.strip():
                raise ValueError(
                    f"provider {name!r} of type 'openai' is missing required field 'base_url'"
                )
            api_key = str(entry.get("api_key") or "")
            env_name = entry.get("api_key_env")
            if env_name:
                api_key = os.environ.get(str(env_name), api_key)
            providers.append(
                OpenAICompatibleProvider(
                    name=name,
                    base_url=base_url.strip(),
                    api_key=api_key,
                    model_prefix=str(entry.get("model_prefix") or ""),
                    timeout_seconds=float(
                        entry.get("timeout_seconds") or settings.upstream_timeout_seconds
                    ),
                )
            )
        else:
            raise ValueError(f"unknown provider type: {kind!r}")
    return providers
