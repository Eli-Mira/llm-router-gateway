"""App factory + /v1/chat/completions handler.

Request path: auth -> model allow-list -> daily budget -> injection
check -> PII redaction -> (temp-0 cache) -> fallback chain ->
ledger. Raw message content is never logged or stored; only token
counts, provider, model and redaction counts (in logs) leave here.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import redis.asyncio as aioredis
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse

from accounting.auth import AuthError, authenticate, check_model_allowed
from accounting.store import Ledger
from guardrails.injection import InjectionBlocked, check_messages
from guardrails.redactor import redact_messages
from proxy.config import Settings, build_providers
from proxy.schemas import ChatCompletionRequest
from routing.cache import ResponseCache
from routing.circuit_breaker import CircuitBreaker
from routing.provider import ProviderAdapter, ProviderError
from routing.router import AllProvidersFailed, ProviderRouter, parse_sse_usage

log = logging.getLogger("llm-router-gateway")


def openai_error(
    message: str, code: str, status_code: int, error_type: str = "invalid_request_error"
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {"message": message, "type": error_type, "code": code, "param": None}
        },
    )


def _usage_of(response: dict[str, Any]) -> tuple[int, int]:
    usage = response.get("usage") or {}
    if not isinstance(usage, dict):
        return 0, 0
    return int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)


async def stream_with_ledger(
    stream: AsyncIterator[bytes],
    *,
    breaker: CircuitBreaker,
    provider_name: str,
    fallback_used: bool,
    record_ledger: Callable[..., Awaitable[None]],
) -> AsyncIterator[bytes]:
    """Relay an upstream SSE stream and always ledger how it ended.

    Status convention: 200 complete, 502 upstream failed mid-stream,
    499 client disconnected (nginx convention) — a cancelled stream is
    never ledgered as a success. A mid-stream failure is also reported to
    the breaker, guarded so it cannot mask the original error.
    """
    chunks: list[bytes] = []  # buffered to parse usage at the end
    status = 200
    try:
        async for chunk in stream:
            chunks.append(chunk)
            yield chunk
    except asyncio.CancelledError:
        status = 499
        raise
    except ProviderError:
        status = 502
        try:
            await breaker.record_failure(provider_name)
        except Exception:  # noqa: BLE001 - never mask the stream error
            log.exception("breaker failure not recorded after mid-stream error")
        err = {"error": {"message": "upstream stream failed", "code": "upstream_error"}}
        yield f"data: {json.dumps(err)}\n\n".encode()
    finally:
        prompt_tokens, completion_tokens = parse_sse_usage(chunks)
        await record_ledger(
            provider_name, prompt_tokens, completion_tokens, fallback_used, status
        )


def _make_redis(settings: Settings) -> Any:
    if settings.use_fake_redis:
        from fakeredis.aioredis import FakeRedis

        return FakeRedis(decode_responses=True)
    return aioredis.from_url(settings.redis_url, decode_responses=True)


def create_app(
    settings: Settings | None = None,
    redis_client: Any = None,
    ledger: Ledger | None = None,
    providers: list[ProviderAdapter] | None = None,
    breaker_clock: Callable[[], float] | None = None,
) -> FastAPI:
    settings = settings or Settings()
    owns_redis = redis_client is None
    redis_client = redis_client or _make_redis(settings)
    owns_ledger = ledger is None
    ledger = ledger or Ledger(settings.database_path)
    providers = providers or build_providers(settings)

    breaker = CircuitBreaker(
        redis_client,
        failure_threshold=settings.breaker_failure_threshold,
        cooldown_seconds=settings.breaker_cooldown_seconds,
        clock=breaker_clock or time.monotonic,
    )
    router = ProviderRouter(providers, breaker)
    cache = ResponseCache(redis_client, settings.cache_ttl_seconds, settings.cache_enabled)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        if owns_redis:
            await redis_client.aclose()
        if owns_ledger:
            ledger.close()

    app = FastAPI(title="LLM Router Gateway", version="0.1.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.redis = redis_client
    app.state.ledger = ledger
    app.state.providers = providers
    app.state.router = router
    app.state.breaker = breaker
    app.state.cache = cache

    @app.exception_handler(RequestValidationError)
    async def _validation(_req: Request, exc: RequestValidationError) -> JSONResponse:
        first = exc.errors()[0] if exc.errors() else {}
        msg = first.get("msg", "invalid request") if isinstance(first, dict) else "invalid request"
        return openai_error(f"invalid request: {msg}", "invalid_request", 400)

    @app.exception_handler(Exception)
    async def _unhandled(_req: Request, exc: Exception) -> JSONResponse:
        # Unexpected failures (Redis down, ledger error, ...) still answer in
        # the OpenAI error envelope, with no internals. Starlette re-raises
        # after sending this response so the server log keeps the traceback.
        log.exception("unhandled error: %s", exc)
        return openai_error("internal server error", "internal_error", 500, "server_error")

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        try:
            await redis_client.ping()
        except Exception:  # redis is a hard dependency for breaker+cache
            return JSONResponse(status_code=503, content={"status": "degraded", "redis": False})
        return JSONResponse(content={"status": "ok", "redis": True})

    @app.get("/v1/models")
    async def list_models(request: Request) -> Any:
        try:
            await authenticate(request.headers.get("authorization"), ledger)
        except AuthError as exc:
            return openai_error(str(exc), exc.code, exc.status_code, "authentication_error")
        if settings.models_csv.strip():
            ids = [m.strip() for m in settings.models_csv.split(",") if m.strip()]
        elif any(p.__class__.__name__ == "StubProvider" for p in providers):
            ids = ["stub-model"]
        else:
            ids = []
        return {
            "object": "list",
            "data": [{"id": m, "object": "model", "owned_by": "llm-router-gateway"} for m in ids],
        }

    @app.post("/v1/chat/completions")
    async def chat_completions(
        payload_in: ChatCompletionRequest, request: Request
    ) -> Any:
        started = time.perf_counter()

        def latency_ms() -> int:
            return int((time.perf_counter() - started) * 1000)

        # 1. Auth + model allow-list -------------------------------------
        try:
            record = await authenticate(request.headers.get("authorization"), ledger)
            check_model_allowed(record, payload_in.model)
        except AuthError as exc:
            kind = "authentication_error" if exc.status_code == 401 else "invalid_request_error"
            return openai_error(str(exc), exc.code, exc.status_code, kind)

        # 2. Daily budget (pre-check; ledger reconciles after completion)
        used_today = await ledger.daily_usage(record.id)
        if used_today >= record.daily_token_limit:
            return openai_error(
                "daily token budget exceeded for this API key",
                "token_budget_exceeded",
                429,
                "rate_limit_error",
            )

        payload = payload_in.to_payload()
        if payload_in.stream:
            # Ask upstream to report usage in the final SSE chunk; without it
            # the ledger would silently record zero tokens for the stream.
            payload["stream_options"] = {
                **(payload.get("stream_options") or {}),
                "include_usage": True,
            }
        messages = payload_in.messages_as_dicts()

        # 3. Guardrails: injection block, then redact outbound payload --
        if settings.guardrails_enabled:
            try:
                check_messages(messages)
            except InjectionBlocked:
                return openai_error(
                    "request blocked by prompt-injection guardrail",
                    "prompt_injection_blocked",
                    400,
                )
            messages, counts = redact_messages(messages)
            if any(counts.values()):
                log.info("redacted counts=%s key_id=%s", counts, record.id)
            payload["messages"] = messages

        async def record_ledger(
            provider: str,
            prompt_tokens: int,
            completion_tokens: int,
            fallback_used: bool,
            status_code: int,
        ) -> None:
            # Ledger policy: a ledger outage is logged, never allowed to
            # discard an upstream response that already succeeded.
            try:
                await ledger.record_usage(
                    key_id=record.id,
                    provider=provider,
                    model=payload_in.model,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    latency_ms=latency_ms(),
                    fallback_used=fallback_used,
                    status_code=status_code,
                )
            except Exception:  # noqa: BLE001 - see policy above
                log.exception(
                    "ledger write failed provider=%s status=%s", provider, status_code
                )

        # 4. Cache (deterministic, non-streaming only) -------------------
        if not payload_in.stream:
            cached = await cache.get(payload)
            if cached is not None:
                await record_ledger("cache", 0, 0, False, 200)
                return JSONResponse(
                    content=cached["response"],
                    headers={
                        "X-Provider": str(cached.get("provider", "cache")),
                        "X-Fallback-Used": "false",
                        "X-Cache": "HIT",
                    },
                )

        # 5a. Streaming ----------------------------------------------------
        if payload_in.stream:
            try:
                stream, provider_name, fallback_used = await router.open_stream(payload)
            except AllProvidersFailed as exc:
                provider = exc.attempts[-1]["provider"] if exc.attempts else "none"
                await record_ledger(provider, 0, 0, len(exc.attempts) > 1, 503)
                return openai_error(
                    "all upstream providers are unavailable",
                    "provider_unavailable",
                    503,
                    "server_error",
                )
            except ProviderError as exc:
                await record_ledger(exc.provider or "unknown", 0, 0, False, exc.status_code)
                return openai_error(
                    "upstream provider rejected the request",
                    "upstream_error",
                    exc.status_code,
                    "upstream_error",
                )

            return StreamingResponse(
                stream_with_ledger(
                    stream,
                    breaker=breaker,
                    provider_name=provider_name,
                    fallback_used=fallback_used,
                    record_ledger=record_ledger,
                ),
                media_type="text/event-stream",
                headers={
                    "X-Provider": provider_name,
                    "X-Fallback-Used": str(fallback_used).lower(),
                    "Cache-Control": "no-cache",
                },
            )

        # 5b. Non-streaming -------------------------------------------------
        try:
            response, provider_name, fallback_used = await router.complete(payload)
        except AllProvidersFailed as exc:
            provider = exc.attempts[-1]["provider"] if exc.attempts else "none"
            await record_ledger(provider, 0, 0, len(exc.attempts) > 1, 503)
            return openai_error(
                "all upstream providers are unavailable",
                "provider_unavailable",
                503,
                "server_error",
            )
        except ProviderError as exc:
            await record_ledger(exc.provider or "unknown", 0, 0, False, exc.status_code)
            return openai_error(
                "upstream provider rejected the request",
                "upstream_error",
                exc.status_code,
                "upstream_error",
            )

        prompt_tokens, completion_tokens = _usage_of(response)
        await record_ledger(provider_name, prompt_tokens, completion_tokens, fallback_used, 200)
        await cache.set(payload, {"response": response, "provider": provider_name})
        return JSONResponse(
            content=response,
            headers={
                "X-Provider": provider_name,
                "X-Fallback-Used": str(fallback_used).lower(),
                "X-Cache": "MISS",
            },
        )

    return app
