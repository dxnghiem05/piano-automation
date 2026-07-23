#!/bin/zsh

set -e

PROJECT_DIR="/Users/dustinnghiem/Claude/PianoDashboard"
PORT="8003"

cd "$PROJECT_DIR"

if lsof -nP -iTCP:$PORT -sTCP:LISTEN >/dev/null 2>&1; then
  echo "A dashboard is already running on port $PORT."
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
# `cgi` module, which was removed in Python 3.13 — running with the base conda
# `python` (3.13+) fails; the venv's interpreter still has it.
source .venv/bin/activate

echo "Starting the Lofi Piano Desk dashboard (v4 review build)..."
echo "Project: $PROJECT_DIR"
echo "URL: http://localhost:$PORT   (runs side-by-side with the live dashboard on :8000)"
echo ""
echo "Keep this Terminal window open while reviewing."
echo "Press Control+C here when you want to stop it."
echo ""

open "http://localhost:$PORT"
python dashboard_v4.py
