"""Bearer auth: SHA-256 hash lookup, plaintext keys never stored."""

from __future__ import annotations

import hashlib
import secrets

from accounting.store import ApiKeyRecord, Ledger


class AuthError(Exception):
    def __init__(self, message: str, status_code: int = 401, code: str = "invalid_api_key") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code


def hash_key(plain: str) -> str:
    return hashlib.sha256(plain.encode()).hexdigest()


def generate_api_key() -> str:
    return "sk-gw-" + secrets.token_urlsafe(32)


def extract_bearer(authorization: str | None) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise AuthError("Missing or malformed Authorization header")
    token = authorization[7:].strip()
    if not token:
        raise AuthError("Missing or malformed Authorization header")
    return token


async def authenticate(authorization: str | None, ledger: Ledger) -> ApiKeyRecord:
    token = extract_bearer(authorization)
    record = await ledger.get_by_hash(hash_key(token))
    if record is None:
        raise AuthError("Invalid API key")
    return record


def check_model_allowed(record: ApiKeyRecord, model: str) -> None:
    if record.allowed_models and model not in record.allowed_models:
        raise AuthError(
            f"Model {model!r} is not allowed for this key",
            status_code=403,
            code="model_not_allowed",
        )
