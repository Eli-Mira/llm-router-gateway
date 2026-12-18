"""FastAPI app: OpenAI-compatible /v1/chat/completions."""

from proxy.app import create_app

__all__ = ["create_app"]
