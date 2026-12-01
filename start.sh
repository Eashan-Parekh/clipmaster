#!/bin/bash
# Set up (first run), build if needed, and serve ClipMaster at http://localhost:8100
set -euo pipefail
cd "$(dirname "$0")"
PORT="${PORT:-8100}"

if [ ! -x backend/.venv/bin/python ]; then
  PYTHON=""
  for candidate in python3.13 python3.12 python3; do
    command -v "$candidate" >/dev/null 2>&1 && { PYTHON="$candidate"; break; }
  done
  [ -n "$PYTHON" ] || { echo "Python 3.12 or 3.13 is required."; exit 1; }
  echo "Creating Python environment with $PYTHON..."
  "$PYTHON" -m venv backend/.venv
fi
if [ ! -f backend/.venv/.installed ] || [ backend/requirements.txt -nt backend/.venv/.installed ]; then
  echo "Installing Python packages..."
  backend/.venv/bin/python -m pip install -q -r backend/requirements.txt
  touch backend/.venv/.installed
fi

if [ ! -f frontend/dist/index.html ] || [ -n "$(find frontend/src frontend/index.html frontend/package.json -newer frontend/dist/index.html -print -quit)" ]; then
  command -v npm >/dev/null 2>&1 || { echo "Node.js (npm) is required to build the frontend."; exit 1; }
  echo "Building the frontend..."
  (cd frontend && npm install --no-fund --no-audit --silent && npm run build --silent)
fi

cd backend
echo
echo "ClipMaster is running at http://localhost:$PORT   (Ctrl+C to stop)"
exec .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port "$PORT" --no-access-log
