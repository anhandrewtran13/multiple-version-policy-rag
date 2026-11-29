#!/bin/sh
# Print the quick tunnel's current hostname.
#
# A quick tunnel gets a new random hostname whenever it restarts, so the
# link handed out yesterday may be dead today. This reads the live one
# out of the tunnel log.
set -eu

project_dir=$(cd "$(dirname "$0")/.." && pwd)
log="$project_dir/deploy/logs/tunnel.log"

launchctl list local.bhin-tunnel >/dev/null 2>&1 || {
    echo "The tunnel agent is not loaded; nothing is published." >&2
    echo "Start it with ./deploy/install-quick-tunnel.sh" >&2
    exit 1
}

url=$(grep -Eo 'https://[a-z0-9-]+\.trycloudflare\.com' "$log" 2>/dev/null | tail -1 || true)
[ -n "$url" ] || { echo "No hostname in $log yet." >&2; exit 1; }
echo "$url"
