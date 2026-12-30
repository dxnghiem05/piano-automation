#!/bin/zsh
# Writes/refreshes the weekly dataset files in metadata/weekly_datasets/ (CSV; add Excel with --xlsx).
# Safe: read-only on your stats history, only touches files inside that folder.
PROJECT_DIR="/Users/dustinnghiem/Claude/PianoDashboard"
cd "$PROJECT_DIR" || exit 1
if [ ! -f ".venv/bin/activate" ]; then echo "Could not find .venv in $PROJECT_DIR"; read -k 1; exit 1; fi
source .venv/bin/activate
python weekly_exports.py "$@"
echo ""
open "$PROJECT_DIR/metadata/weekly_datasets" 2>/dev/null
echo "Press any key to close."
read -k 1
