#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
PYTHON_BIN="${PYTHON_BIN:-python}"
"$PYTHON_BIN" -m venv .venv
if [[ -x .venv/bin/python ]]; then PY=".venv/bin/python"; else PY=".venv/Scripts/python.exe"; fi
"$PY" -m pip install --upgrade pip
"$PY" -m pip install -r requirements.txt
"$PY" check_readiness.py
"$PY" -m alembic upgrade head
printf '%s\n' 'Backend setup complete. Start with: .venv/bin/python -m uvicorn app.main:app --reload'
