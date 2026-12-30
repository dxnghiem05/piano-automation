#!/bin/zsh
# Installs (or reinstalls) the standalone stats collector as a launchd job.
#
# What it does: every 30 minutes it appends one YouTube stats snapshot to
# logs/youtube_stats_history.csv - whether or not the dashboard is open. That is
# what stops the holes in the history (Aug 13-21, Sep 6-28, Oct 11 onward).
# It is read-only against YouTube and append-only on disk; it never uploads or
# publishes anything, and it skips its run if the dashboard just took a snapshot.
#
# To remove it later, double-click "Uninstall Stats Collector.command".

PROJECT_DIR="/Users/dustinnghiem/Claude/PianoDashboard"
LABEL="com.pianodashboard.statscollector"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

cd "$PROJECT_DIR" || exit 1

if [ ! -f ".venv/bin/python" ]; then
  echo "Could not find .venv/bin/python in $PROJECT_DIR"
  echo "Press any key to close."; read -k 1; exit 1
fi

echo "Installing the stats collector…"
mkdir -p "$HOME/Library/LaunchAgents"
cp "$PROJECT_DIR/ops/$LABEL.plist" "$PLIST" || exit 1

launchctl unload "$PLIST" 2>/dev/null
launchctl load "$PLIST" || { echo "launchctl load failed."; read -k 1; exit 1; }

echo ""
echo "Installed. It will run every 30 minutes, and once right now."
echo ""
echo "Current state:"
source .venv/bin/activate
python stats_collector.py --status
echo ""
echo "Its log:            logs/stats_collector.log"
echo "Check it is loaded: launchctl list | grep statscollector"
echo ""
echo "Press any key to close."
read -k 1
