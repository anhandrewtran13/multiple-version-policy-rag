# Running the tracker for internal users

The app serves the Change Tracker, Ask, and the notice PDFs from one
FastAPI process on `127.0.0.1:8765`. Cloudflare Tunnel publishes that
local port at a hostname, and Cloudflare Access decides who may open it.
Nothing listens on the network directly and no port is forwarded.

Embeddings stay on this machine through Ollama, so the Chroma index keeps
working unchanged. Answers call the Anthropic API with the key in `.env`.

## 1. Stop the machine sleeping

A sleeping Mac drops the tunnel and the app with it. Check the current
setting, which is what the service actually depends on:

    pmset -g | grep '^ *sleep'

If it is anything but `0`, set the machine never to sleep on power
(System Settings → Lock Screen, or `sudo pmset -c sleep 0`). Display
sleep is fine and does not matter.

## 2. Make sure Ollama starts on its own

Ollama runs here as `Ollama.app`, which means it starts when someone logs
in and the app is set to open at login. Without it, Ask falls back to
keyword search on the open chain and cannot search the PDF index at all.
Enable "Start on login" in Ollama's settings, and confirm the model is
present:

    ollama list | grep embeddinggemma

## 3. Install the launch agent

    ./deploy/install-launch-agent.sh

It renders `bhin-tracker.plist.template` into `~/Library/LaunchAgents`
with this checkout's paths, then loads it. `KeepAlive` restarts the app
if it exits; `RunAtLoad` starts it at login. Logs go to
`deploy/logs/tracker.log`.

Note that a launch *agent* runs at login, not at boot. After a restart
the app comes back once this user logs in; enable automatic login if the
machine should recover unattended.

Check it:

    curl -s localhost:8765/health

## 4. Publish it with Cloudflare

    brew install cloudflared

Then, in the Cloudflare Zero Trust dashboard, create a tunnel, run the
`cloudflared service install <token>` command it gives you, and point a
public hostname at `http://127.0.0.1:8765`. Add an Access application for
that hostname restricted to your team's email domain. Follow Cloudflare's
current documentation for the exact dashboard steps.

Leave `HOST` at `127.0.0.1`. The tunnel connects to the app locally, so
binding `0.0.0.0` would expose it on the LAN outside of Access without
gaining anything.

## What this does not cover

Rate limiting. Access controls *who* can reach the app, not how often;
every ask spends Anthropic tokens on the key in `.env`. For a handful of
colleagues that is usually fine, but it is the thing to watch if usage
grows or the audience widens.
