#!/bin/zsh
# Runs the performance-optimised dashboard on :8002, READ-ONLY, beside the live one on :8000.
# - POST actions (Run Now, uploads, TikTok posts) are refused with 403 in this mode.
# - Background stats polling is disabled in this mode (the live :8000 instance keeps doing it).
# - Safe to run at the same time as the normal dashboard. Ctrl+C here stops it.

PROJECT_DIR="/Users/dustinnghiem/Claude/PianoDashboard"
PORT="8002"

cd "$PROJECT_DIR" || exit 1

if lsof -nP -iTCP:$PORT -sTCP:LISTEN >/dev/null 2>&1; then
  echo "Fast test instance is already running. Opening http://localhost:$PORT ..."
  open "http://localhost:$PORT"
  exit 0
fi

if [ ! -f ".venv/bin/activate" ]; then
  echo "Could not find .venv/bin/activate in: $PROJECT_DIR"
  echo "Press any key to close."
  read -k 1
  exit 1
fi

source .venv/bin/activate

export DASHBOARD_PORT="$PORT"
export DASHBOARD_TEST_INSTANCE="1"

echo "Starting FAST TEST dashboard (read-only) on http://localhost:$PORT"
echo "First start builds the stats index (about 10 seconds, one time)."
echo "Keep this window open. Press Control+C to stop."
echo ""

# Open the browser only once the server is actually listening.
( for i in {1..120}; do
    if lsof -nP -iTCP:$PORT -sTCP:LISTEN >/dev/null 2>&1; then open "http://localhost:$PORT"; exit 0; fi
    sleep 1
  done ) &

python dashboard.py
