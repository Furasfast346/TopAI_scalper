#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

if [[ -n "${VIRTUAL_ENV:-}" ]]; then
  PYTHON_BIN="$(command -v python)"
else
  if [[ ! -d .venv ]]; then python3 -m venv .venv; fi
  source .venv/bin/activate
  PYTHON_BIN="$(command -v python)"
fi

"$PYTHON_BIN" -m pip install -r requirements.txt
export PYTHONPATH="$PWD/src${PYTHONPATH:+:$PYTHONPATH}"
"$PYTHON_BIN" -m compileall -q src tests
"$PYTHON_BIN" -m unittest discover -s tests -v
