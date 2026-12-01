#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
if [ -f .env ]; then
  set -a
  . ./.env
  set +a
fi
if [ ! -x .venv/bin/python ]; then
  "${PYTHON_BIN:-python3}" -m venv .venv
fi
. .venv/bin/activate
python -m pip install --disable-pip-version-check -r requirements.txt
exec python app.py
