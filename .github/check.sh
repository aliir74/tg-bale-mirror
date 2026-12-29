#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
uv sync --locked --extra dev
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync ruff check --select ANN001,ANN002,ANN003,ANN201,ANN202,ANN204,ANN205,ANN206 src scripts
uv run --no-sync ty check src scripts
uv run --no-sync pytest --cov=src --cov=scripts --cov-branch --cov-report=term-missing --cov-fail-under=100
uv run --no-sync python -m compileall -q src scripts
archive=$(mktemp -d)/source.zip
git archive --format=zip --output="$archive" HEAD -- src scripts
uv run --no-sync python -m zipfile -t "$archive"
