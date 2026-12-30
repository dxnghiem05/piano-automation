#!/bin/zsh

set -e

PROJECT_DIR="/Users/dustinnghiem/Claude/PianoDashboard"
cd "$PROJECT_DIR"

if [ ! -f ".venv/bin/activate" ]; then
  echo "Could not find .venv/bin/activate in $PROJECT_DIR"
  echo "Press any key to close."
  read -k 1
  exit 1
fi

source .venv/bin/activate

echo "================================================================"
echo " Reschedule the 12 new clips (2076-2087)"
echo "================================================================"
echo ""
echo "They were uploaded scheduled for Sep 1-4 by mistake."
echo "This moves them to Aug 25-28, three a day, evenings."
echo ""
echo "--- WHAT WOULD CHANGE (nothing is written yet) ---"
echo ""

python3 reschedule_new_clips.py

echo ""
echo "================================================================"
printf "Apply this to YouTube? [y/N] "
read -r REPLY
echo ""

if [[ "$REPLY" == "y" || "$REPLY" == "Y" ]]; then
  python3 reschedule_new_clips.py --apply
  echo ""
  echo "Done. Check the dashboard queue to confirm the new times."
else
  echo "Cancelled. Nothing was changed."
fi

echo ""
echo "Press any key to close."
read -k 1
