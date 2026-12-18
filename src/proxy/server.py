"""Uvicorn entry point: ``uvicorn proxy.server:app``."""

from __future__ import annotations

import uvicorn

from proxy.app import create_app

app = create_app()

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)
