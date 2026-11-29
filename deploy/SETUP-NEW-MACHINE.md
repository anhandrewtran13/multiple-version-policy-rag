# Setting the tracker up on your own Mac

This gets the BHIN Change Tracker running on your machine and published
to your colleagues through your own Cloudflare account. Allow an hour
the first time, most of it waiting on downloads.

Written for macOS, because the startup tooling here is launchd. The app
itself is plain Python and runs anywhere; on Linux or Windows every step
holds except "Keep it running", where you would use systemd or a
Windows service instead.

Two things to settle before you start, because they are decisions rather
than steps:

**Whose Anthropic key.** Every question anyone asks spends tokens on the
key in *your* `.env`. Billing follows the key, not the asker, so use
your own and expect your own bill. Do not reuse a colleague's.

**How you will publish it.** Three routes, and the choice decides steps
8 and 9. A **named tunnel with Access** gives one permanent hostname
under your own domain and real per-person sign-in, and needs a domain
already in your Cloudflare account. A **quick tunnel** needs no account
and no domain, works from anywhere over HTTPS, but hands out a new
random hostname every time it restarts and leaves the shared password as
the only gate. Or skip Cloudflare and **serve it on your network**, if
everyone who needs it is on one. Steps 1-7 are the same either way.

## 1. Install the tools

    brew install uv ollama cloudflared
    brew services start ollama
    ollama pull embeddinggemma:300m

The app needs Python 3.13 or newer; `uv` fetches it, so you do not have
to install Python yourself.

Ollama must stay running, because the embeddings are computed locally on
every question. `brew services start` keeps it up across reboots. If you
installed Ollama as the desktop app instead, turn on "Start on login" in
its settings.

## 2. Get the code

    git clone https://github.com/anhandrewtran13/multiple-version-policy-rag.git
    cd multiple-version-policy-rag
    uv sync

## 3. Add your key

Create a file called `.env` in the project root. It is gitignored, so it
never reaches GitHub:

    ANTHROPIC_API_KEY=sk-ant-...

Copy `.env.example` if you want the comments.

## 4. Get the notices and the index

The repository holds code, not data: 609 PDFs and a 240 MB vector index
are too big to track, so a fresh clone has neither. Two ways to fill
them in.

### The fast way: copy them

Ask the colleague who already runs this to send you three directories:

    data/bhin/     187 MB   the notice PDFs
    index/         240 MB   the vector index
    site/data/      10 MB   the extracted chain text

Drop them in at those paths. Roughly 440 MB, so AirDrop or an external
disk beats email. This skips the download, the embedding and -- the
part that matters -- the one build step that costs money.

Check the index matches the embedding model you just pulled:

    uv run python -c "import json,glob; print(json.load(open(glob.glob('index/build-*/manifest.json')[0]))['embedding_model'])"

It must print `embeddinggemma:300m`. A mismatch fails at startup by
design, rather than returning quietly wrong answers.

### The slow way: build them

    uv run playwright install chromium
    uv run python file_download.py
    uv run python bhin_supersession.py
    uv run python build_bhin_site_data.py --clean
    uv run python build_bhin_judgments.py
    uv run document-rag ingest --data-dir data/bhin

What to expect, in order: Chromium for the scraper, 609 PDFs pulled from
the DHCS site, the supersession map, the extracted chain text, then the
index. The ingest took 258 seconds on an Apple Silicon Mac and runs
entirely locally.

`build_bhin_judgments.py` is the exception: it makes about 57 Claude
calls, one per adjacent pair of notices in the 32 multi-edition chains,
to draft the "what changed and does it matter" notes. It is the only
build step that spends your API key, and it is the reason to prefer
copying `site/data/` if someone can send it. `--default-pair-only` does
just the newest hop if you want it cheaper.

## 5. Set the password

    ./deploy/set-password.sh

This guards the whole app. It prompts without echoing, wants at least
twelve characters, and is one shared password for everyone -- so when
someone leaves, run it again.

With Cloudflare Access in front this is belt and braces, since Access
authenticates first. Set it anyway: it is what protects you on the day
the tunnel config is wrong.

## 6. See it work

    uv run document-rag-site

Open <http://127.0.0.1:8765>, which will ask for the password. Search
the picker for a notice, open a chain, ask a question. Then stop it with
Ctrl-C -- the next step takes over running it.

## 7. Keep it running

    ./deploy/install-launch-agent.sh

That installs a launch agent which starts the app at login and restarts
it if it crashes. Logs land in `deploy/logs/tracker.log`.

Leave `HOST` alone here. The default binds localhost only, which is what
you want: the tunnel reaches the app locally, and binding wider would
expose it beside Access rather than behind it.

Two Mac settings that otherwise bite:

    sudo pmset -c sleep 0

A sleeping Mac serves nothing, and this needs to be a machine that stays
awake on mains power. A launch *agent* also starts at login rather than
at boot, so after a restart the app returns only once you log in; turn
on automatic login if it should recover unattended.

## 8. Publish it

    cloudflared tunnel login
    cloudflared tunnel create bhin-tracker
    cloudflared tunnel route dns bhin-tracker bhin.your-domain.com

`login` opens a browser to pick the domain. `create` prints a tunnel
UUID and writes credentials to `~/.cloudflared/<uuid>.json`. Copy
`deploy/cloudflared-config.yml.template` to `~/.cloudflared/config.yml`
and fill in that UUID and your hostname, then test it in the
foreground:

    cloudflared tunnel run bhin-tracker

When the hostname serves the app, make it permanent:

    sudo cloudflared service install

### No domain: the quick tunnel instead

    ./deploy/install-quick-tunnel.sh

That installs `cloudflared` as a launch agent, waits for Cloudflare to
assign a random `trycloudflare.com` hostname, and prints it. Read it
again later with `./deploy/tunnel-url.sh`, because it changes every time
the tunnel restarts.

Know what you give up: such a hostname cannot be put behind Access, so
step 9 does not apply and the shared password from step 5 is the only
thing standing between the public internet and your API key. The script
refuses to install without one. Cloudflare also offers no uptime
guarantee on account-less tunnels. Fine for a demo or a few days of
review; the named tunnel above is what to use if it is staying up.

## 9. Lock it down before sharing the link

In the Cloudflare Zero Trust dashboard, add an Access application for
your hostname with a policy allowing your team's email domain. Follow
Cloudflare's current documentation for the clicks; the dashboard moves
around.

**Until that policy exists the hostname is public.** Add it before you
send anyone the link, not after.

Then check it from a device that is not signed in -- a phone on
cellular is easiest. You should get Cloudflare's sign-in page, not the
app and not the password prompt. If you reach either one directly, the
policy is not attached to the hostname you published.

## Serve it on your network instead

If everyone who needs it is on one network, skip Cloudflare entirely:

    HOST=0.0.0.0 ./deploy/install-launch-agent.sh

Colleagues then use `http://<your-mac>:8765`, from `ipconfig getifaddr
en0`. Reserve that address in your router first, or DHCP will change it
and the link will die. The password is mandatory on this route -- the
app refuses to start bound to a network without one.

Know what you are accepting: the password crosses a plain-HTTP LAN
base64-encoded, which is encoding and not encryption, and anyone who can
watch the traffic can read it and the questions. Fine on a network you
trust, which is the whole basis of this route.

## When something is wrong

    curl -u any:your-password http://127.0.0.1:8765/health

Healthy output names the generation and reports `chunks` and
`documents`; 609 documents and 8864 chunks is what the current corpus
looks like. `"status":"degraded"` with an error means the index did not
load -- step 4 is where to look.

`401` with the right password means the app is reading a different
`.env` than you edited, or was not restarted after you set it:

    launchctl kickstart -k gui/$(id -u)/local.bhin-tracker

Everything else: `tail -f deploy/logs/tracker.log`, and `launchctl list
local.bhin-tracker` to confirm the agent is loaded at all.

Treat answers as a reading aid. Every one cites the notices it used, and
those citations are the authority -- not the summary.
