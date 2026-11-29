#!/bin/sh
# Publish the tracker through a Cloudflare quick tunnel, as a launch agent.
#
# A quick tunnel needs no Cloudflare account and no domain, and gives a
# random https://<words>.trycloudflare.com hostname. Cloudflare Access
# cannot protect such a hostname, so the app's own shared password is the
# only gate: this refuses to install without one.
#
# The hostname changes every time the tunnel restarts -- on reboot, on a
# crash, on a network drop. Read the current one with ./deploy/tunnel-url.sh.
set -eu

project_dir=$(cd "$(dirname "$0")/.." && pwd)
env_file=${ENV_FILE:-$project_dir/.env}
port=${PORT:-8765}
cloudflared=$(command -v cloudflared || true)

[ -n "$cloudflared" ] || { echo "cloudflared is not on PATH: brew install cloudflared" >&2; exit 1; }

grep -q '^SITE_PASSWORD=.' "$env_file" 2>/dev/null || {
    echo "No SITE_PASSWORD in $env_file. A quick tunnel puts the app on the" >&2
    echo "public internet, where anyone who has the URL can spend the" >&2
    echo "Anthropic key. Run ./deploy/set-password.sh first." >&2
    exit 1
}

# The tunnel reaches the app over loopback. If the app is bound wider it
# is also answering on the LAN, which this route does not need.
if [ -f "$HOME/Library/LaunchAgents/local.bhin-tracker.plist" ] &&
   ! grep -q '<string>127.0.0.1</string>' "$HOME/Library/LaunchAgents/local.bhin-tracker.plist"; then
    echo "Note: the app is not bound to 127.0.0.1. Re-run" >&2
    echo "./deploy/install-launch-agent.sh to put it back on loopback only." >&2
fi

agents="$HOME/Library/LaunchAgents"
plist="$agents/local.bhin-tunnel.plist"
log="$project_dir/deploy/logs/tunnel.log"
mkdir -p "$agents" "$project_dir/deploy/logs"

sed -e "s|__PROJECT_DIR__|$project_dir|g" -e "s|__CLOUDFLARED__|$cloudflared|g" \
    -e "s|__PORT__|$port|g" \
    "$project_dir/deploy/cloudflared-quick.plist.template" > "$plist"

launchctl unload "$plist" 2>/dev/null || true
# Removed rather than truncated: launchd opens this file itself, and a
# file created by some other process can carry attributes that stop it
# (the job then dies with EX_CONFIG before writing a line). Starting
# fresh also means the URL read back below is this run's.
rm -f "$log"
launchctl load "$plist"

echo "Loaded $plist"
printf 'Waiting for the hostname'
i=0
while [ "$i" -lt 30 ]; do
    url=$(grep -Eo 'https://[a-z0-9-]+\.trycloudflare\.com' "$log" 2>/dev/null | tail -1 || true)
    [ -n "${url:-}" ] && break
    printf '.'
    sleep 2
    i=$((i + 1))
done
echo

if [ -n "${url:-}" ]; then
    echo "Live at: $url"
    echo "Share that with the password. Both are needed."
else
    echo "No hostname yet. Check $log" >&2
    exit 1
fi

echo "Current URL later:  ./deploy/tunnel-url.sh"
echo "Stop publishing:    launchctl unload $plist"
