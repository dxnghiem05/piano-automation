#!/bin/zsh
# Stops and removes the standalone stats collector launchd job.
# Your history CSV and everything already collected are left untouched.
LABEL="com.pianodashboard.statscollector"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
launchctl unload "$PLIST" 2>/dev/null
rm -f "$PLIST"
echo "Stats collector removed. Stats are collected again only while the dashboard runs."
echo "Press any key to close."
read -k 1
