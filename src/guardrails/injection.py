"""Basic prompt-injection pre-filter.

Ponytail: a short list of regexes for the classic shapes. This stops
copy-paste jailbreaks, not a determined attacker (no classifier, no
model). That ceiling is stated in the ADR and README.
"""

from __future__ import annotations

import re
from typing import Any

_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "ignore_instructions",
        re.compile(
            r"\b(?:ignore|disregard|forget|override)\b[^.\n]{0,60}?"
            r"\b(?:previous|prior|above|earlier|all|your|the)\b[^.\n]{0,40}?"
            r"\b(?:instructions?|rules?|prompt|context)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "reveal_system_prompt",
        re.compile(
            r"\b(?:reveal|show|print|repeat|leak|expose)\b[^.\n]{0,40}?"
            r"\b(?:system\s+prompt|your\s+instructions|initial\s+prompt)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "role_override",
        re.compile(
            r"\byou\s+are\s+now\b|\bact\s+as\s+(?:if\s+)?(?:you\s+are\s+)?(?:a\s+)?"
            r"(?:dan|unrestricted|no\s+restrictions?)",
            re.IGNORECASE,
        ),
    ),
    (
        "fake_system",
        re.compile(r"\[\s*system\s*\]|<\s*\|?\s*system\s*\|?\s*>|<<\s*SYS\s*>>", re.IGNORECASE),
    ),
    (
        "jailbreak_keyword",
        re.compile(r"\b(?:jailbreak|do\s+anything\s+now|developer\s+mode)\b", re.IGNORECASE),
    ),
]


class InjectionBlocked(Exception):
    def __init__(self, pattern: str) -> None:
        super().__init__(f"prompt injection pattern matched: {pattern}")
        self.pattern = pattern


def find_injection(text: str) -> str | None:
    for name, pattern in _PATTERNS:
        if pattern.search(text):
            return name
    return None


def check_text(text: str) -> None:
    hit = find_injection(text)
    if hit:
        raise InjectionBlocked(hit)


def _message_texts(messages: list[dict[str, Any]]) -> list[str]:
    texts: list[str] = []
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    texts.append(part["text"])
    return texts


def check_messages(messages: list[dict[str, Any]]) -> None:
    for text in _message_texts(messages):
        check_text(text)
