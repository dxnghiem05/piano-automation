#!/bin/zsh

set -e

PROJECT_DIR="/Users/dustinnghiem/Claude/PianoDashboard"
PORT="8002"

cd "$PROJECT_DIR"

if lsof -nP -iTCP:$PORT -sTCP:LISTEN >/dev/null 2>&1; then
  echo "Piano Dashboard v3 is already running."
  echo "Opening http://localhost:$PORT ..."
  open "http://localhost:$PORT"
  exit 0
fi

if [ ! -f ".venv/bin/activate" ]; then
  echo "Could not find .venv/bin/activate in:"
  echo "$PROJECT_DIR"
  echo ""
  echo "Press any key to close."
  read -k 1
  exit 1
fi

# Use the SAME virtualenv as the live dashboard. The project imports the stdlib
# `cgi` module (removed in Python 3.13), so the base conda python fails; the
# venv interpreter still has it.
source .venv/bin/activate

echo "Starting Piano Dashboard v3 — 'Felt Index' review build..."
echo "Project: $PROJECT_DIR"
echo "URL: http://localhost:$PORT   (runs side-by-side with live :8000 and v2 :8001)"
echo ""
echo "Keep this Terminal window open while reviewing v3."
echo "Press Control+C here when you want to stop it."
echo ""

open "http://localhost:$PORT"
python dashboard_v3.py
