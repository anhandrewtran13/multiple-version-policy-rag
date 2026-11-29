#!/bin/sh
# Set the app's shared password and restart it.
#
# Prompts rather than taking an argument, so the password stays out of
# shell history, the process list and any transcript. Run it again to
# rotate: there is one password for everyone, so a colleague leaving
# means rotating it for all.
set -eu

project_dir=$(cd "$(dirname "$0")/.." && pwd)
env_file=${ENV_FILE:-$project_dir/.env}
plist="$HOME/Library/LaunchAgents/local.bhin-tracker.plist"
min_length=12

[ -t 0 ] || { echo "This needs a terminal to prompt on." >&2; exit 1; }

stty_state=$(stty -g)
# Restore echo even if the user interrupts at the prompt.
trap 'stty "$stty_state"; echo' EXIT INT TERM

stty -echo
printf 'New shared password: '
IFS= read -r first
stty "$stty_state"
echo

stty -echo
printf 'Again: '
IFS= read -r second
stty "$stty_state"
echo

trap - EXIT INT TERM

[ "$first" = "$second" ] || { echo "They do not match; nothing changed." >&2; exit 1; }
[ -n "$first" ] || { echo "Empty password; nothing changed." >&2; exit 1; }
# The app strips surrounding whitespace when reading .env, so a password
# that relies on it would never match what was typed here.
case "$first" in
    " "*|*" "|"	"*|*"	")
        echo "Leading or trailing whitespace is stripped when the app reads" >&2
        echo ".env, so it would not match. Pick one without it." >&2
        exit 1
        ;;
esac
if [ "${#first}" -lt "$min_length" ]; then
    echo "Shorter than $min_length characters. Anyone who reaches the port" >&2
    echo "spends the Anthropic key, so pick a longer one." >&2
    exit 1
fi

# Written by python rather than sed: a password may hold any of &, /, |
# or a backslash, all of which a sed replacement would mangle. It is
# passed through the environment, not argv, to keep it off the process
# list.
NEW_PASSWORD="$first" ENV_FILE="$env_file" python3 -I - <<'PY'
import os
from pathlib import Path

path = Path(os.environ["ENV_FILE"])
password = os.environ["NEW_PASSWORD"]
line = f"SITE_PASSWORD={password}"

if path.exists():
    lines = path.read_text().splitlines()
else:
    lines = ["# Shared password for the app. Anyone with it can spend the key."]

for i, existing in enumerate(lines):
    if existing.startswith("SITE_PASSWORD="):
        lines[i] = line  # keep it where it is, under its own comment
        break
else:
    lines.append(line)

path.write_text("\n".join(lines) + "\n")
path.chmod(0o600)
PY

echo "Set in $env_file"

if [ "$env_file" != "$project_dir/.env" ]; then
    echo "Not the app's own .env, so not restarting anything."
elif [ -f "$plist" ] && launchctl list local.bhin-tracker >/dev/null 2>&1; then
    launchctl kickstart -k "gui/$(id -u)/local.bhin-tracker"
    echo "Restarted the app; it reads .env at startup."
    echo "Give it a few seconds to load the corpus."
else
    echo "The launch agent is not loaded, so nothing to restart."
fi
