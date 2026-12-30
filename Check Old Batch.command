#!/bin/zsh
set -e
cd "/Users/dustinnghiem/Claude/PianoDashboard"
[ -f ".venv/bin/activate" ] || { echo "no .venv"; read -k 1; exit 1; }
source .venv/bin/activate
echo "================================================================"
echo " Are the 102 old duplicates really unscheduled?"
echo "================================================================"
echo ""
python3 unschedule_old_batch.py
echo ""
echo "================================================================"
printf "Clear any schedules found? [y/N] "
read -r REPLY
echo ""
if [[ "$REPLY" == "y" || "$REPLY" == "Y" ]]; then
  python3 unschedule_old_batch.py --apply
else
  echo "Cancelled. Nothing changed."
fi
echo ""
echo "Press any key to close."
read -k 1
