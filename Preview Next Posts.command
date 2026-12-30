#!/bin/zsh
# Shows exactly what the next posts will look like - publish time, title, description,
# clip length - without creating anything. Read-only: it does not use up title words,
# does not write metadata and never contacts YouTube.
PROJECT_DIR="/Users/dustinnghiem/Claude/PianoDashboard"
cd "$PROJECT_DIR" || exit 1
if [ ! -f ".venv/bin/activate" ]; then echo "Could not find .venv in $PROJECT_DIR"; read -k 1; exit 1; fi
source .venv/bin/activate
python preview_posts.py "$@"
echo "Press any key to close."
read -k 1
