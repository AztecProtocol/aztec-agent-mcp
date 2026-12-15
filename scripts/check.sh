#!/usr/bin/env bash
# Needs only uv; reaches the network only when uv sync fills a cold cache.
set -euo pipefail
cd "$(dirname "$0")/.."
uv sync --locked --quiet
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync mypy
uv run --no-sync pytest
uv run --no-sync python -m dev.smoke
uv run --no-sync python -m dev.load
