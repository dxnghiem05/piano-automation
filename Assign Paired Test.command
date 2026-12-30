#!/bin/zsh

set -e
cd "/Users/dustinnghiem/Claude/PianoDashboard"

if [ ! -f ".venv/bin/activate" ]; then
  echo "Could not find .venv/bin/activate"; echo "Press any key to close."; read -k 1; exit 1
fi
source .venv/bin/activate

echo "================================================================"
echo " Paired test: 12 originals vs 12 reposts, Aug 25-30"
echo "================================================================"
echo ""
echo "--- THE GRID (nothing is written yet) ---"
echo ""

python3 assign_paired_test.py

echo ""
echo "================================================================"
printf "Apply this schedule to YouTube? [y/N] "
read -r REPLY
echo ""

if [[ "$REPLY" == "y" || "$REPLY" == "Y" ]]; then
  python3 assign_paired_test.py --apply
else
  echo "Cancelled. Nothing was changed."
fi

echo ""
echo "Press any key to close."
read -k 1
