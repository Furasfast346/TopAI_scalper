#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

# Reuse the caller's activated venv (for example ~/venvs/topai). If none is
# active, create and use a project-local .venv.
if [[ -n "${VIRTUAL_ENV:-}" ]]; then
  PYTHON_BIN="$(command -v python)"
else
  if [[ ! -d .venv ]]; then python3 -m venv .venv; fi
  source .venv/bin/activate
  PYTHON_BIN="$(command -v python)"
fi

"$PYTHON_BIN" -m pip install -e .
if [[ ! -f .env ]]; then cp .env.example .env; fi
exec "$PYTHON_BIN" -m topai_scalper.main
