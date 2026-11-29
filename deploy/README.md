# Running the tracker for internal users

The app serves the Change Tracker, Ask, and the notice PDFs from one
FastAPI process on port 8765. Two ways to reach it from another machine:
bind it to the local network behind a shared password (section 4), or
keep it on localhost and publish it through a Cloudflare tunnel with
Access in front (section 4b). This machine uses the first. Neither
forwards a port on the router.

Embeddings stay on this machine through Ollama, so the Chroma index keeps
working unchanged. Answers call the Anthropic API with the key in `.env`.

Setting the app up on a second machine from scratch, for a colleague
who will run their own copy: [SETUP-NEW-MACHINE.md](SETUP-NEW-MACHINE.md).
This file is the reference for the machine already running it.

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

## 4. Serve it on the local network

This is the route taken here: no domain, no tunnel, no Cloudflare
account. Install the agent with `HOST` set, which binds the app to
every interface instead of localhost:

    HOST=0.0.0.0 ./deploy/install-launch-agent.sh

Users reach it at `http://<this-mac>:8765`. Find the address with:

    ipconfig getifaddr en0

DHCP can hand this Mac a different address after a reboot or a lease
expiry. Reserve it in the router, or give the machine a static address,
or users will find the link dead one morning.

### The password

`SITE_PASSWORD` in `.env` guards everything, `/health` and the PDFs
included. It is checked as HTTP Basic auth, so browsers prompt for it
and `curl -u` works; the username is ignored, so there is one secret to
hand round rather than two.

    curl -u any:"$SITE_PASSWORD" http://<this-mac>:8765/health

Set or rotate it with:

    ./deploy/set-password.sh

It prompts without echoing, so the password stays out of shell history
and the process list, then restarts the app, which reads `.env` at
startup. There is one password for everyone, so a colleague leaving
means rotating it for all.

The app **refuses to start** when `HOST` is anything but `127.0.0.1`
and no password is set, rather than quietly serving the network: anyone
who reaches the port spends the Anthropic key. A password is required, not
merely recommended, for that reason.

What this does not defend against: the LAN carries plain HTTP, so the
password crosses it base64-encoded, which is encoding and not
encryption. Anyone positioned to watch the traffic can read both it and
the questions asked. That is the accepted cost of skipping TLS on a
network you trust; it is the reason not to reuse a password here that
guards anything else.

Binding `0.0.0.0` also exposes the port on any VPN interface that
happens to be up, which can carry it well beyond the room. To bind just
the one interface, pass that address instead -- `HOST=192.168.x.y`, from
`ipconfig` -- which needs the address to be static.

## 4b. Or publish it with Cloudflare

Only needed if people must reach the app from outside the network: from
home, or on a phone over cellular. Unlike the LAN route this one
authenticates, through Cloudflare Access.

It needs a domain already on Cloudflare; the tunnel publishes a
hostname under it. A quick tunnel (`cloudflared tunnel --url`) gives a
random `trycloudflare.com` address that Access cannot protect, so it is
not a substitute here. With no domain in the account, register one
under Domain Registration in the Cloudflare dashboard -- Cloudflare
Registrar sells at cost and sets the nameservers itself -- or add a
domain registered elsewhere as a site and repoint its nameservers.

Leave `HOST` at its `127.0.0.1` default for this route. The tunnel
connects to the app locally, so binding `0.0.0.0` would expose it on
the LAN outside of Access without gaining anything. `SITE_PASSWORD` is
then optional, since Access authenticates ahead of the app; keeping it
set does no harm beyond one more prompt.

    brew install cloudflared
    cloudflared tunnel login
    cloudflared tunnel create bhin-tracker
    cloudflared tunnel route dns bhin-tracker bhin.your-domain.com

`create` prints a tunnel UUID and writes its credentials to
`~/.cloudflared/<uuid>.json`. Render `cloudflared-config.yml.template`
into `~/.cloudflared/config.yml` with that UUID and your hostname, then:

    cloudflared tunnel run bhin-tracker

Once that works, install it as a service so it starts on its own:

    sudo cloudflared service install

Last, in the Zero Trust dashboard, add an Access application for the
hostname and a policy allowing your team's email domain. Until that
policy exists the hostname is public, so add it before sharing the link.
Follow Cloudflare's current documentation for the dashboard steps.

## What this does not cover

Per-user identity and rate limiting. The shared password says someone is
allowed in, not who they are, so there is no audit trail and no way to
revoke one person. Nothing caps how often anyone asks either, and every
ask spends Anthropic tokens on the key in `.env`. Cloudflare Access
fixes the first (real accounts, per-user revocation) but not the second.
For a handful of colleagues both are usually fine; they are what to fix
if usage grows or the audience widens.
