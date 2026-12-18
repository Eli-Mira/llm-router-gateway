"""OpenAI-compatible request schema (subset, extra fields pass through)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

_ALLOWED_ROLES = {"system", "user", "assistant", "tool", "developer", "function"}


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="allow")

    role: str
    content: Any = None
    name: str | None = None
    tool_call_id: str | None = None

    @field_validator("role")
    @classmethod
    def _role_ok(cls, v: str) -> str:
        if v not in _ALLOWED_ROLES:
            raise ValueError(f"unsupported role: {v!r}")
        return v


class ChatCompletionRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    model: str = Field(min_length=1)
    messages: list[ChatMessage] = Field(min_length=1)
    temperature: float | None = None
    top_p: float | None = None
    max_tokens: int | None = None
    max_completion_tokens: int | None = None
    stream: bool = False
    stream_options: dict[str, Any] | None = None
    stop: str | list[str] | None = None
    presence_penalty: float | None = None
    frequency_penalty: float | None = None
    seed: int | None = None

    def to_payload(self) -> dict[str, Any]:
        """Dump without Nones so upstream sees a clean OpenAI body."""
        return self.model_dump(exclude_none=True)

    def messages_as_dicts(self) -> list[dict[str, Any]]:
        return [m.model_dump(exclude_none=True) for m in self.messages]
