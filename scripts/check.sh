#!/usr/bin/env bash
# One verdict for a change: lint, format, unit and integration tests, then the smoke over HTTP.
# Needs only uv. The network is reached only when uv sync fills a cold cache.
set -euo pipefail
cd "$(dirname "$0")/.."
uv sync --locked --quiet
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync pytest
uv run --no-sync python -m dev.smoke
