"""Regex PII / secret redaction.

Ponytail: three compiled patterns, no ML NER. Catches the shapes that
actually leak in prompts (emails, formatted phone numbers, key-shaped
strings). It will miss a phone number written as words, or a secret with
an unusual prefix — documented in the README limitations.
"""

from __future__ import annotations

import re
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


def _redact_content(content: Any) -> tuple[Any, dict[str, int]]:
    total: dict[str, int] = {"SECRET": 0, "EMAIL": 0, "PHONE": 0}

    def add(c: dict[str, int]) -> None:
        for k, v in c.items():
            total[k] += v

    if isinstance(content, str):
        redacted, counts = redact_text(content)
        add(counts)
        return redacted, total
    if isinstance(content, list):
        new_parts: list[Any] = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                text, counts = redact_text(part["text"])
                add(counts)
                new_parts.append({**part, "text": text})
            else:
                new_parts.append(part)
        return new_parts, total
    return content, total


def redact_messages(messages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Copy messages with content redacted. Input is not mutated."""
    counts: dict[str, int] = {"SECRET": 0, "EMAIL": 0, "PHONE": 0}
    out: list[dict[str, Any]] = []
    for msg in messages:
        new_content, c = _redact_content(msg.get("content"))
        for k, v in c.items():
            counts[k] += v
        out.append({**msg, "content": new_content})
    return out, counts
