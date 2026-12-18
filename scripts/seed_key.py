#!/usr/bin/env python3
"""Create an API key in the ledger. Prints the plaintext key ONCE.

Usage: .venv/bin/python scripts/seed_key.py [--limit 100000] [--models m1,m2]
The database path comes from DATABASE_PATH (default: gateway.db).
Only the SHA-256 hash is stored.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from accounting.auth import generate_api_key, hash_key  # noqa: E402
from accounting.store import Ledger  # noqa: E402


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=100_000)
    parser.add_argument("--models", default="", help="comma-separated allow-list; empty = any")
    args = parser.parse_args()

    ledger = Ledger(os.environ.get("DATABASE_PATH", "gateway.db"))
    try:
        plain = generate_api_key()
        models = tuple(m.strip() for m in args.models.split(",") if m.strip())
        key_id = await ledger.create_key(hash_key(plain), args.limit, models)
        print(f"key_id:  {key_id}")
        print(f"api_key: {plain}   # store this now; it is not recoverable")
    finally:
        ledger.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
