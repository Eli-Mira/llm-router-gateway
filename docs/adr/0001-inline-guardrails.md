# ADR 0001: Inline synchronous guardrails before upstream dispatch

Status: Accepted

## Context

Clients send prompts that can contain email addresses, phone numbers,
and secret-looking keys. Once a prompt is forwarded to an upstream
provider, that data has left our infrastructure and cannot be
recalled. We also want to reject obvious prompt-injection attempts
before they cost upstream tokens.

## Decision

Run guardrails inline, synchronously, in the request path, before any
upstream dispatch:

1. Prompt-injection patterns are checked first; a match returns a
   structured `400 prompt_injection_blocked` and the upstream is
   never called.
2. Email / phone / secret-shaped strings are redacted from a *copy*
   of the messages; the redacted copy is the only thing sent
   upstream. Counts per kind are logged; raw values are never
   logged or written to the ledger (the ledger stores no message
   content at all).

## Trade-off

Inline guardrails add a small amount of latency before
time-to-first-token — regex work over the prompt, on the order of
~10-30ms for typical prompts (design estimate; the README benchmark
table reports *measured* total proxy overhead in-process, which is a
different number and is labelled as such). What that latency buys is
a hard guarantee: PII is removed before it can leave the boundary,
not merely recorded after the fact.

The alternative — forwarding everything and auditing asynchronously —
is faster and simpler to operate, but it only tells you what leaked.
For regulated or customer-data workloads, detection after exfiltration
is not a control.

## Consequences

- Guardrails are regex-only (ponytail): known shapes are caught,
  novel shapes are not. There is no ML classifier and no model call
  in the path.
- False positives exist (a support email quoted in a prompt becomes
  `[REDACTED:EMAIL]`). Operators who need the raw text back should
  not route it through an LLM gateway.
- `GUARDRAILS_ENABLED=false` disables both checks; that is an
  explicit operator decision, not a default.

## Revisit when

Prompt volume makes the inline regex pass measurable in p95 latency
on real traffic, or a compliance review requires stronger detection
than patterns (then: a classifier service, accepting its latency).
