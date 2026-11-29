#!/bin/sh
# Install the tracker as a per-user launch agent.
#
# The template carries no absolute paths, so the repository stays free of
# one machine's home directory. This fills them in and loads the agent.
set -eu

project_dir=$(cd "$(dirname "$0")/.." && pwd)
uv=$(command -v uv || true)
host=${HOST:-127.0.0.1}
[ -n "$uv" ] || { echo "uv is not on PATH; install it first" >&2; exit 1; }

agents="$HOME/Library/LaunchAgents"
plist="$agents/local.bhin-tracker.plist"
mkdir -p "$agents" "$project_dir/deploy/logs"

sed -e "s|__PROJECT_DIR__|$project_dir|g" -e "s|__UV__|$uv|g" \
    -e "s|__HOST__|$host|g" \
    "$project_dir/deploy/bhin-tracker.plist.template" > "$plist"

launchctl unload "$plist" 2>/dev/null || true
launchctl load "$plist"

echo "Loaded $plist (HOST=$host)"
echo "Logs: $project_dir/deploy/logs/tracker.log"
echo "Stop with:  launchctl unload $plist"
