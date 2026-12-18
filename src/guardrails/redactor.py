"""Regex PII / secret redaction.

Ponytail: three compiled patterns, no ML NER. Catches the shapes that
actually leak in prompts (emails, formatted phone numbers, key-shaped
strings). It will miss a phone number written as words, or a secret with
an unusual prefix — documented in the README limitations.

Surface: every string the gateway forwards upstream — message content
(string or ``text`` parts), ``name``, tool-call arguments and any extra
passthrough field — except structural protocol tokens and opaque binary
references (``_OPAQUE_KEYS``).
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
# Key-shaped strings first: sk-..., AKIA..., Bearer ..., key=value pairs.
_SECRET = re.compile(
    r"(?:sk-[A-Za-z0-9_\-]{8,}|AKIA[0-9A-Z]{16}|"
    r"(?:api[_-]?key|access[_-]?token|password|passwd|secret)\s*[:=]\s*\S+|"
    r"Bearer\s+[A-Za-z0-9._\-]+)",
    re.IGNORECASE,
)
# >=9 digits with common separators, or +CC prefix. Avoids eating plain
# years / prices (needs separators or a + prefix and many digits).
_PHONE = re.compile(r"(?:\+\d{1,3}[\s().\-]?)?(?:\d[\s().\-]?){8,}\d")

_REPLACEMENTS = (
    (_SECRET, "[REDACTED:SECRET]"),
    (_EMAIL, "[REDACTED:EMAIL]"),
    (_PHONE, "[REDACTED:PHONE]"),
)

# Keys whose string values are protocol tokens or opaque references, not
# user text: redacting them would corrupt routing or binary payloads.
_OPAQUE_KEYS = frozenset(
    {"role", "type", "id", "tool_call_id", "index", "object", "url", "image_url"}
)


def redact_text(text: str) -> tuple[str, dict[str, int]]:
    """Return (redacted_text, counts_per_kind). Never returns raw matches."""
    counts: dict[str, int] = {"SECRET": 0, "EMAIL": 0, "PHONE": 0}
    out = text
    for pattern, replacement in _REPLACEMENTS:
        kind = replacement.split(":")[1].rstrip("]")

        def _sub(m: re.Match[str], _r: str = replacement, _k: str = kind) -> str:
            counts[_k] += 1
            return _r

        out = pattern.sub(_sub, out)
    return out, counts


def iter_text_fields(value: Any) -> Iterator[str]:
    """Yield every forwarded string that can carry user text."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from iter_text_fields(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            if key not in _OPAQUE_KEYS:
                yield from iter_text_fields(item)


def _redact_value(value: Any, counts: dict[str, int]) -> Any:
    if isinstance(value, str):
        redacted, found = redact_text(value)
        for kind, n in found.items():
            counts[kind] += n
        return redacted
    if isinstance(value, list):
        return [_redact_value(item, counts) for item in value]
    if isinstance(value, dict):
        return {
            key: item if key in _OPAQUE_KEYS else _redact_value(item, counts)
            for key, item in value.items()
        }
    return value


def redact_messages(
    messages: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Copy messages with every text field redacted. Input is not mutated."""
    counts: dict[str, int] = {"SECRET": 0, "EMAIL": 0, "PHONE": 0}
    redacted: list[dict[str, Any]] = [_redact_value(msg, counts) for msg in messages]
    return redacted, counts
