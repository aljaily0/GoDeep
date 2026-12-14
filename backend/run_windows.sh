#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
if [[ -x .venv/bin/python ]]; then PY=".venv/bin/python"; elif [[ -x .venv/Scripts/python.exe ]]; then PY=".venv/Scripts/python.exe"; else PY="${PYTHON_BIN:-python}"; fi
"$PY" check_readiness.py
"$PY" -m alembic upgrade head
exec "$PY" -m uvicorn app.main:app --host "${HOST:-127.0.0.1}" --port "${PORT:-8000}"
