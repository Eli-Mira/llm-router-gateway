# LLM Router Gateway

OpenAI-compatible `/v1/chat/completions` in front of several upstreams, with the boring machinery a second provider forces on you: failover, a circuit breaker per provider, a cache that only fires when the answer is supposed to be deterministic, guardrails that scrub PII before it leaves the building, and a per-key token budget with a ledger behind it.

[![CI](https://github.com/Eli-Mira/llm-router-gateway/actions/workflows/ci.yml/badge.svg)](https://github.com/Eli-Mira/llm-router-gateway/actions/workflows/ci.yml) ![License](https://img.shields.io/badge/license-MIT-green) ![Python](https://img.shields.io/badge/python-3.12%2B-blue)

## Why this exists

One upstream is a dependency you do not control. When it returns 429 at the worst moment, your users get the error and your retries get nothing. This gateway sits where the official OpenAI base URL used to go, keeps a list of providers in order, and moves to the next one when the first misbehaves — without the client changing a line. On the way through it also strips emails, phone numbers and key-shaped strings out of prompts, refuses the well-known injection shapes, meters tokens per API key, and writes all of that down in a ledger that stores no prompt content.

## What it does

- `POST /v1/chat/completions`, non-streaming and SSE streaming, request and response shapes following OpenAI's. Extra fields (`tools`, `response_format`, …) pass through to the upstream untouched.
- Providers are an ordered chain. A generic OpenAI-compatible HTTP adapter handles any provider that speaks that API (configurable `base_url`, API key from an env var, optional model prefix that is stripped before dispatch), and a deterministic in-process stub provider covers tests, benchmarks and running the whole thing with no upstream keys at all.
- Failover on 429, 5xx, timeouts and connection errors. A Redis-backed circuit breaker per provider (CLOSED → OPEN → HALF_OPEN) stops hammering a dead upstream; every request that succeeded on a later provider is marked `fallback_used` in the ledger. If the whole chain is down the answer is a structured 503.
- Response cache in Redis for `temperature == 0` non-streaming requests only, keyed on the full outbound payload (transport-only fields excluded), TTL configurable. Streaming and warm requests are never cached.
- Guardrails before dispatch: prompt-injection patterns get a structured 400; emails, phone numbers and secret-shaped strings in messages are replaced with `[REDACTED:…]` in the outbound copy. Only redaction counts are ever logged.
- Bearer auth against SHA-256 key hashes (plaintext keys exist once, when `scripts/seed_key.py` prints them). Per-key daily token limit checked before dispatch and reconciled from upstream `usage` afterwards; optional per-key model allow-list.
- SQLite usage ledger (stdlib `sqlite3`, WAL mode): one row per request with provider, model, token counts, latency, `fallback_used` and status code.
- `GET /healthz` (includes a Redis ping) and `GET /v1/models` (static list from `MODELS_CSV`, auth required).

## Architecture

```mermaid
flowchart LR
    client[Client<br/>OpenAI SDK / curl] -->|"Bearer key"| proxy["proxy<br/>FastAPI handler"]
    proxy --> auth["auth + model<br/>allow-list"]
    auth --> budget["daily token<br/>budget check"]
    budget --> inj["injection<br/>pre-filter"]
    inj --> red["PII redactor"]
    red --> cache{"temperature == 0<br/>and not streaming?"}
    cache -->|"hit"| resp["cached response<br/>X-Cache: HIT"]
    cache -->|"miss / streaming"| router["routing<br/>fallback chain"]
    router --> cb{"circuit<br/>breaker"}
    cb -->|"closed / half-open"| p1["provider 1<br/>OpenAI-compatible"]
    cb -->|"open"| p2["provider 2<br/>OpenAI-compatible / stub"]
    p1 -->|"429 / 5xx / timeout"| router
    p2 -->|"429 / 5xx / timeout"| router
    router -->|"all down"| err503["503 provider_unavailable"]
    resp --> ledger[("SQLite ledger<br/>usage_logs")]
    p1 --> ledger
    p2 --> ledger
    err503 --> ledger
    cb <--> redis[("Redis<br/>breaker state + cache")]
    cache <--> redis
```

Request path, in order: authenticate the bearer key by hash, check the model allow-list, check the key's daily token usage against its limit, run the injection patterns (match → 400, upstream never called), redact a copy of the messages, consult the cache when eligible, then walk the provider chain — skipping circuit-open providers, recording breaker success/failure per attempt — and finally write the ledger row. For streaming, the router peeks at the first chunk before committing to a provider, so a provider that dies immediately still fails over; once chunks have reached the client, failover is impossible and a mid-stream failure ends the stream with an SSE error event instead.

## Quickstart

From a clean clone, with Docker for Redis (no Docker? see the fake-Redis note below):

```bash
make install
docker compose up -d redis
make seed            # prints the API key once — copy it
make run             # second terminal: gateway on http://127.0.0.1:8000
```

```bash
export GATEWAY_KEY=sk-gw-...   # the key printed by make seed
curl -s http://127.0.0.1:8000/healthz
curl -s http://127.0.0.1:8000/v1/chat/completions \
  -H "Authorization: Bearer $GATEWAY_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"stub-model","messages":[{"role":"user","content":"say hi"}],"temperature":0}'
```

With no provider configured the gateway routes to two stub providers, so the curl above returns a stub completion and writes a ledger row. To point it at real upstreams, set `PROVIDERS_JSON` (see `.env.example`):

```json
[
  {"name": "primary", "type": "openai", "base_url": "https://api.openai.com/v1", "api_key_env": "OPENAI_API_KEY", "model_prefix": "openai/"},
  {"name": "fallback", "type": "stub"}
]
```

With `model_prefix` set, a client asking for `openai/gpt-4o-mini` causes an upstream request for `gpt-4o-mini` on that provider. Providers are tried in array order.

Full Docker path (gateway + Redis):

```bash
cp .env.example .env   # optional: set PROVIDERS_JSON / OPENAI_API_KEY
docker compose up --build
docker compose exec gateway python scripts/seed_key.py
```

No Redis server handy? `USE_FAKE_REDIS=true make run` swaps in fakeredis (dev dependency). That is for local demos only; the breaker state then lives in one process's memory and dies with it.

## API / usage

Create a key (plaintext shown once, only its SHA-256 hash is stored):

```bash
make seed                                   # any model, 100000 tokens/day
.venv/bin/python scripts/seed_key.py --limit 5000 --models stub-model,gpt-x
```

Non-streaming completion (headers `X-Provider`, `X-Fallback-Used`, `X-Cache` are set on every response):

```bash
curl -si http://127.0.0.1:8000/v1/chat/completions \
  -H "Authorization: Bearer $GATEWAY_KEY" -H "Content-Type: application/json" \
  -d '{"model":"stub-model","messages":[{"role":"user","content":"say hi"}],"temperature":0.7}'
```

Deterministic requests are cached — the second identical `temperature: 0` call returns `X-Cache: HIT` and never reaches the upstream:

```bash
curl -si http://127.0.0.1:8000/v1/chat/completions \
  -H "Authorization: Bearer $GATEWAY_KEY" -H "Content-Type: application/json" \
  -d '{"model":"stub-model","messages":[{"role":"user","content":"say hi"}],"temperature":0}'
```

Streaming (`-N` disables curl's buffering; `data: [DONE]` terminates the stream):

```bash
curl -sN http://127.0.0.1:8000/v1/chat/completions \
  -H "Authorization: Bearer $GATEWAY_KEY" -H "Content-Type: application/json" \
  -d '{"model":"stub-model","messages":[{"role":"user","content":"say hi"}],"stream":true}'
```

PII is scrubbed before dispatch — the upstream receives `[REDACTED:EMAIL]`, never the address:

```bash
curl -s http://127.0.0.1:8000/v1/chat/completions \
  -H "Authorization: Bearer $GATEWAY_KEY" -H "Content-Type: application/json" \
  -d '{"model":"stub-model","messages":[{"role":"user","content":"contact alice@example.com"}]}'
```

Errors are OpenAI-shaped on every path (`401` bad key, `403` model not allowed for the key, `429` daily budget exhausted, `400` validation failure or blocked injection, `503` all providers down):

```json
{"error": {"message": "daily token budget exceeded for this API key", "type": "rate_limit_error", "code": "token_budget_exceeded", "param": null}}
```

Configuration is entirely environment variables with validated defaults; `.env.example` lists every one (`REDIS_URL`, `DATABASE_PATH`, `BREAKER_*`, `CACHE_*`, `PROVIDERS_JSON`, `GUARDRAILS_ENABLED`, …).

## Design decisions and trade-offs

**Inline guardrails over async auditing — the main trade.** Redaction and the injection check run synchronously before dispatch. For typical prompt sizes that regex pass is a design estimate of roughly 10–30ms added before time-to-first-token; the benchmark table below reports the *measured* total proxy overhead in-process, which is a different number (it includes the ledger and breaker round-trips). What the inline latency buys is a guarantee: an email address cannot reach an upstream provider, because it is removed from the outbound copy first. Asynchronous auditing would be faster and would only tell you afterwards what leaked. `docs/adr/0001-inline-guardrails.md` records the full reasoning, including re-visiting the decision.

**Regex guardrails, with a known ceiling.** Five injection patterns and three redaction shapes (email, phone, secret-shaped strings) catch the copy-paste cases. A phone number spelled out in words, or a credential format nobody has seen, sails through. There is deliberately no classifier and no extra model call in the path.

**SQLite ledger, single writer.** Stdlib `sqlite3` behind one lock, WAL mode, async callers offloaded to threads. It is the simplest thing that gives durable per-key accounting, and it serializes writes — under heavy concurrency the ledger lock, not the guardrails, is the visible cost in the benchmark below. Postgres is the upgrade path when write volume demands it; the schema (`api_keys`, `usage_logs`) maps over directly.

**Per-request HTTP clients.** The OpenAI adapter builds a fresh `httpx.AsyncClient` per call. No connection pooling, no shared transport cleverness — simpler, and it is what lets tests intercept upstreams with respx. At real traffic levels pooling is the first optimisation to make.

**Budget check is a pre-check, not a reservation.** The daily limit compares tokens already in the ledger before dispatch; concurrent in-flight requests can each pass the check, and one large request can overshoot its key's limit by its own usage, which is then reconciled afterwards. Closing that hole needs reservations or per-model token estimation — noted, not built.

**Streaming failover stops at the first chunk.** Peek-then-commit covers a provider that fails immediately. After bytes have gone to the client there is nothing sensible to fail over to, so a mid-stream upstream failure produces an SSE error event and ends the stream.

**Cache only where determinism is claimed.** `temperature == 0` and non-streaming, keyed on the full outbound payload minus transport-only fields. A cache hit is ledgered with provider `cache` and zero tokens, so repeats neither consume upstream budget nor hide from the audit trail.

### Limitations

- Real-time token estimation before dispatch is not done (see budget trade-off above).
- `GET /v1/models` returns the static `MODELS_CSV` list; it does not ask upstreams what they serve.
- The ledger has no admin UI and no key-management API; keys are created with `scripts/seed_key.py` and revoked by editing/deleting rows.
- Redis is a hard dependency for the breaker and cache in normal operation (`/healthz` reports degraded without it); `USE_FAKE_REDIS=true` is dev-only.
- Redaction and injection scanning cover every forwarded string field (content, `name`, tool-call arguments, extra passthrough fields) except structural protocol tokens and opaque binary references; a text field hidden inside an unrecognised rich part outside those keys is not rewritten.

## Evaluation / benchmarks

In-process benchmark only. The command, and what it measures: a stub primary that returns 429 on every request, a stub fallback that always succeeds, fakeredis, ASGI transport, 100 requests at concurrency 10, breaker threshold raised so every request pays the 429 attempt. No sockets, no real provider — do not read these numbers as network latency.

```bash
make bench   # .venv/bin/python scripts/load_test.py
```

Environment: WSL2 (Linux 6.18.58.1-microsoft-standard-WSL2 x86_64), Python 3.13.5, repository on the `/mnt/d` mount. "Proxy overhead (approx)" is the gateway mean minus a direct in-process stub call mean, computed by the script.

The table below is one example run on that machine, not a guarantee: expect run-to-run variance (roughly ±10%, most of it in the overhead figure, which is a difference of two small numbers). Re-run `make bench` for current numbers.

| Metric | Measured value |
|---|---|
| Requests / concurrency | 100 / 10 |
| Success rate | 1.00 (100/100) |
| Fallback rate | 1.00 (every request used the fallback) |
| Gateway latency mean | 65.282 ms |
| Gateway latency p95 | 77.53 ms |
| Direct stub call mean | 0.008 ms |
| Proxy overhead mean (approx) | 65.274 ms |
| Primary 429 attempts / fallback calls | 100 / 100 |

Read the overhead number with its context: at concurrency 10 it is dominated by the single-connection SQLite ledger serializing commits on this filesystem (the same script at concurrency 1, 50 requests, measured a 10.274 ms mean) plus per-request breaker/cache Redis operations. It is evidence that failover works under a 429 spike, not a claim about production latency. For real deployments, `scripts/k6_load_test.js` drives a running gateway over HTTP:

```bash
docker compose up --build -d
k6 run -e BASE_URL=http://localhost:8000 -e GATEWAY_API_KEY=sk-gw-... scripts/k6_load_test.js
```

## Failure modes

| Failure | Detection | Behaviour | Recovery |
|---|---|---|---|
| Upstream 429 / 5xx / timeout / unreachable | HTTP status or `httpx` exception in the adapter | Breaker failure recorded; next provider tried; `fallback_used` set in the ledger | Breaker opens after the threshold, then half-open trials after the cooldown |
| All providers fail or are circuit-open | Fallback chain exhausted | Structured `503 provider_unavailable`, ledger row with status 503 | Next request retries the chain; half-open trial after cooldown |
| Upstream returns other 4xx (e.g. 400) | Non-retryable status in the adapter | No failover; the status is passed back as a structured `upstream_error` | Fix the request; breaker is not tripped by client errors |
| Mid-stream upstream failure | Exception while iterating chunks | Stream ends with an SSE `upstream_error` event; ledger row status 502 | Client reconnects (next request fails over from the first chunk) |
| Redis unavailable | `/healthz` ping fails; breaker/cache calls raise | Requests fail rather than silently bypassing the breaker | Restore Redis; no state is kept in-process to reconcile |
| Daily budget exhausted | Ledger sum for the key today ≥ limit, checked pre-dispatch | `429 token_budget_exceeded`, upstream never called | Wait for the next UTC day or raise the key's limit |
| Prompt-injection pattern match | Regex pre-filter | `400 prompt_injection_blocked`, upstream never called | Rewrite the prompt |
| PII in prompt | Redaction patterns | Outbound copy has `[REDACTED:…]`; only counts logged | Nothing to recover — the raw value never left the gateway |
| Bad/missing API key | SHA-256 lookup miss | `401 invalid_api_key` | Seed or fix the key |
| Model not in key's allow-list | `allowed_models` check | `403 model_not_allowed` | Use an allowed model or re-seed the key |

## Testing

```bash
make test    # pytest with coverage (same command CI runs)
make lint    # ruff check src tests scripts
```

42 tests, all offline: no Docker daemon and no network needed. Upstreams are faked three ways — respx-mocked HTTP for the OpenAI adapter (success, 429, 5xx, timeout, SSE passthrough, model-prefix stripping), the deterministic stub provider, and fakeredis for breaker and cache state. A controllable fake clock drives breaker transitions (closed → open → half-open → closed, half-open failure reopens) without sleeping. Coverage from the last full run: 90% overall, with `routing` at 87–100% per module and `guardrails` at 87% (injection) / 96% (redactor). The Docker image build is exercised in CI (`.github/workflows/ci.yml`), not in the local test run.

## Project layout

```
src/
  proxy/        FastAPI app factory, /v1/chat/completions handler, schemas, settings, provider config
  routing/      Provider adapters (OpenAI-compatible + stub), circuit breaker, fallback router, response cache
  guardrails/   PII/secret redactor, prompt-injection pre-filter
  accounting/   SHA-256 API-key auth, SQLite ledger (api_keys, usage_logs), daily budgets
tests/          pytest suite (respx + fakeredis + stub providers, ASGI transport)
scripts/        load_test.py (in-process benchmark), k6_load_test.js, seed_key.py
docs/adr/       0001-inline-guardrails.md
```

## License

MIT — see [LICENSE](LICENSE). Copyright (c) 2026 EliMira Builds.
