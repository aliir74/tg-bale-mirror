#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
export UV_PYTHON=3.12
uv sync --locked --extra dev
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync ruff check --select ANN001,ANN002,ANN003,ANN201,ANN202,ANN204,ANN205,ANN206 src scripts
uv run --no-sync ty check --error-on-warning src scripts
uv run --no-sync pytest --cov=src --cov=scripts --cov-branch --cov-report=term-missing --cov-fail-under=100

# Assemble the tracked files the way production does: locked runtime
# dependencies only. Then start offline with plain `uv run`, as scripts/run.sh
# and the systemd unit do, so a dev tool leaking into the default install fails.
package=$(mktemp -d)
trap 'rm -rf "$package"' EXIT
git ls-files -z -- pyproject.toml uv.lock README.md src scripts | tar --null -cf - -T - | tar -xf - -C "$package"
cd "$package"
bash -n scripts/run.sh
uv sync --locked --no-dev
installed=$(uv pip freeze --python .venv)
uv run --offline python -m compileall -q src scripts
uv run --offline python -c 'import src.main, scripts.generate_session'
if [[ "$(uv pip freeze --python .venv)" != "$installed" ]]; then
    echo "error: plain 'uv run' changed the production environment" >&2
    exit 1
fi
