dcs-atc
=======

A **trainer ATC** for DCS World: a bot that acts as Tower, Ground and Control on
real radio (SRS), listens to spoken pilot calls, and answers with correct
phraseology — so you can practise flying the radio like a pro without a human
controller online.

The goal is **training**, not replicating a busy real-world sector. The bot
follows the Master Arms (MA) community SOP and is deliberately a *coach*:

- every clearance is spoken with correct phraseology, so you learn by doing;
- **readbacks are checked** — a wrong or incomplete one gets the expected item
  stated directly ("Negative, altitude 1500 ft or below") with a retry, then
  "No further readback needed" when the retry limit is reached; you are **never blocked**;
- it is forgiving: `say again`, `reset` and `cancel` always work, and
  `Trainer, <callsign>, help` gives a state-aware hint;
- a **live map** shows the picture, and a saved **debrief** (your trail plus
  every radio call) lets you review a sortie afterwards.

It runs headless beside a DCS dedicated server with **no `.miz` edits and no
mission-scripting changes**: it reads live state through a Saved Games hook and
talks over SRS.

- **Getting it running:** [`INSTALL.md`](INSTALL.md) — Docker, DCS + SRS + ATC
  containers, hooks, mission.
- **Developing the bot:** [`CONTRIBUTING.md`](CONTRIBUTING.md) — run on the host,
  tests, host/container switching.
- **Behaviour reference:** [`ATC.md`](ATC.md) — callsigns, phraseology, the
  per-pilot state machine, controllers, CTR and runway logic.
- **First test scenario:** [`TESTING.md`](TESTING.md).

What's in the box
-----------------
A DCS dedicated server + SRS server in Docker, and a headless Python ATC bot
(SRS client → Whisper STT → rules-based `brain` → Piper TTS → SRS). The
brain is deterministic and testable (offline pytest suite). An optional language
model can help with calls the brain does not understand.

Phraseology cards
-----------------
Glanceable kneeboard cards generated from the **exact** Master Arms SOP dialogs,
so the trainee always has the right call to hand. Page 4 is a **shortened trainer
path**: the fewest calls that get a single-ship airborne and back, using the bot's
actual replies.

<p align="center">
  <a href="kneeboard/01-start-takeoff.jpg"><img src="kneeboard/01-start-takeoff.jpg" width="30%" alt="Start / Takeoff card"></a>
  <a href="kneeboard/02-rtb-landing.jpg"><img src="kneeboard/02-rtb-landing.jpg" width="30%" alt="RTB / Landing card"></a>
  <a href="kneeboard/04-light-path.jpg"><img src="kneeboard/04-light-path.jpg" width="30%" alt="Single-ship light path card"></a>
</p>

- `01-start-takeoff.jpg` — Ground + Tower: check-in, ATIS, clearance, taxi, line-up, takeoff
- `02-rtb-landing.jpg` — Control + Tower + Ground: inbound, join, descent, break, landing
- `03-airborne.jpg` — AWACS / package (check-in, push, attack, RTB handoff)
- `04-light-path.jpg` — **single-ship light path**: skip Ground and the overhead break

Stuck at any point? Say *"Trainer, <callsign>, help"* on any frequency. Regenerate with
`cd scripts && uv run --with pillow kneeboard.py --out ../kneeboard` — see
[`kneeboard/README.md`](kneeboard/README.md).

Layout
------
- `atc/` — the ATC bot:
  - `atc_bot.py` full bot, `listen.py` listen-only, `debug_stt.py` offline STT tuning
  - `brain.py` rules brain + per-pilot state machine, `callsigns.py` mission
    callsign recognition, `phonetics.py` STT-variant generation,
    `speech.py` aviation spoken-number normalisation for TTS
  - `atis.py` weather/ATIS, `srs_client.py` headless SRS client,
    `airspace.py` CTR geometry, `ctr.py` boundary tracker,
    `state_client.py` DCS state reader, `map_server.py` + `web/` live map view
  - `airspace.json` per-airfield config, `phraseology.json` reply wording
  - `tests/` offline pytest suite (`cd atc && uv run pytest`), including
    **system tests** (`test_system.py` + `scenario.py`) that fly full MA dialogs
    through the brain with faked radar/traffic (runway occupied, position
    cross-checks, single/2/4-ship)
- `deploy/dcs/` — docker-compose for the DCS dedicated server, SRS server and
  the ATC bot (`docker-compose.atc.yml`)
- `atc/Dockerfile` + `atc/docker/entrypoint.sh` — the bot container (thin image;
  clones/updates the repo into a volume on start)
- `scripts/dcs.sh` — manage the containers (install/start/stop/logs/srs-*/atc-*)
- `scripts/state_client.py` — CLI for the DCS state API (JSON socket bridge, port
  10309): `status`, `diag`, `eval`, `move`, `move-geo`, `hold`
- `scripts/kneeboard.py` — generate DCS kneeboard JPGs from the MA SOP dialogs
- `kneeboard/` — generated phraseology cards (see above)
- `bridge/` — Saved Games hooks: `dcs_state_hook.lua` (state API socket +
  mission-env injection), `dcs_state_body.lua` (mission-side state logic, read
  fresh per request), `srs_autoconnect.lua` (SRS announce; port-only by default
  so LAN *and* internet clients auto-connect)
- `ATC.md` — ATC behaviour reference · `TESTING.md` — first live test scenario
- `INSTALL.md` — operator setup · `CONTRIBUTING.md` — develop the bot

Install
-------
Three containers, one per service (DCS, SRS, ATC), in one Compose project.
Step-by-step setup is in **[`INSTALL.md`](INSTALL.md)**. Short version:

    sudo ./scripts/install-docker-ubuntu.sh   # once per host
    ./scripts/dcs.sh install                  # DCS + SRS containers
    ./scripts/dcs.sh bridge                   # state-API hook (port 10309)
    ./scripts/dcs.sh atc-up                   # ATC bot container

Day-2 operation is also in [`INSTALL.md`](INSTALL.md): `./scripts/dcs.sh
status|logs|stop|start`, `srs-logs`, `atc-logs`, and `python3
scripts/state_client.py status`.

Developing the bot (run it on the host, edit code, run tests) is in
**[`CONTRIBUTING.md`](CONTRIBUTING.md)**.

State API
---------
Read live DCS mission state (groups, airbases, positions) via the socket hook:

    python3 scripts/state_client.py status

The same `exchange()` helper is what the ATC logic will use to get the picture
(who is where, which runway/base is active) for real ATC decisions.

How it works (no mission edits required)
----------------------------------------
DCS runs several isolated Lua VMs. The Simulator Scripting Engine API
(`coalition`, `Group`, `coord`) only works in the **mission** state, and the
Saved Games hook runs in the **gui** state (whose `coalition` is a stub). The
hook therefore injects the mission-side logic into the mission state at runtime:

    hook (gui) --net.dostring_in('mission')--> a_do_script(body) --> SSE API

`bridge/dcs_state_body.lua` holds that mission-side logic and is read fresh on
every request, so it can be edited and redeployed (`./scripts/dcs.sh bridge`)
without restarting DCS. Only changes to `dcs_state_hook.lua` itself need a DCS
restart. This works on any mission (e.g. Through The Inferno) with no `.miz`
changes and no `MissionScripting.lua` de-sanitize.

Debugging helpers:

    python3 scripts/state_client.py diag          # probe which mechanisms work
    python3 scripts/state_client.py eval '<expr>' # evaluate Lua in the hook env

Airspace / CTR
--------------
Control zones are defined in `atc/airspace.json` (per airfield: tower, frequency,
active runway, CTR polygon or radius, ceiling, runway thresholds, entry/exit
gates). The Kutaisi CTR geometry is derived from the Master Arms community wiki
(https://wiki.masterarms.se/index.php/Airport_Procedures): CTR surface to 1500 ft
AGL, TMA 1500 ft MSL to 10000 ft, CTA above.

`atc/airspace.py` builds the geometry with shapely (lat/lon projected to a local
metric plane) and answers containment/distance/bearing queries. `atc/ctr.py`
tracks per-aircraft inside/outside state and emits `ENTERED_CTR` / `EXITED_CTR`
events. The bot uses these to make inbound replies distance-aware and to warn on
unannounced CTR entry:

- inbound call outside the CTR → "report entering the control zone"
- inbound call inside the CTR → "radar contact <position>, cleared control zone
  entry, join left downwind runway 25"
- unannounced entry → "you are entering controlled airspace without clearance..."

The bot reads live positions from the state bridge (`--state-host/--state-port`,
disable with `--no-state`). It also detects an occupied runway and calls a
go-around for aircraft on final. See `ATC.md` for the full behaviour reference
(callsigns, phraseology, per-pilot state machine, CTR and runway logic).

Configuration is data-driven: `atc/airspace.json` is the single source of truth
for each airfield's tower name, frequency, ATIS frequency, active runway, CTR and
runways. Start the bot with `--airfield <name>` and everything else follows; CLI
flags (`--freq`, `--name`, `--atis-freq`) override if needed. Reply wording lives
in `atc/phraseology.json` (templates with `{placeholders}`), and callsigns are
read from the loaded mission's player slots (`env.mission`), so the bot only
reacts to flights that actually exist.

The bot also broadcasts **ATIS** on its own frequency (Kutaisi 270.500 AM),
built from live DCS weather: active runway from wind, QNH, CAVOK/visibility, and
an hour-based information letter (Alpha, Bravo, …). See `ATC.md` §10.

Map view
--------

The bot can serve a **live map** (Leaflet + OpenStreetMap) showing the CTR,
gates, runways, taxi routes and parking, plus every player aircraft with its
callsign, flight phase and current controller. `start_bot.sh` enables it by
default on port 8090; to run the bot directly, pass `--map-port`:

    ./atc/start_bot.sh                      # map on http://<host>:8090/
    uv run atc_bot.py --airfield Kutaisi --map-port 8090

Then open `http://<host>:8090/`. It can also run standalone (no bot) with
`uv run map_server.py --airfield Kutaisi --port 8090`. No extra Python
dependencies — the server is stdlib `http.server`; Leaflet loads from a CDN.
If the port is already in use the bot logs a warning and keeps running without
the map. The page also has a collapsible **Chatter** drawer (recent radio
traffic, filterable by agency) for live debugging.

`http://<host>:8090/debug` is a live debug page for **OpenKneeboard**, turned with
its next/previous page buttons (see `ATC.md` §13).

### Debriefs / replay

The bot saves a **debrief per pilot spawn**
(`tracks_<airfield>_<player>_<callsign>_<time>.json`): that aircraft's trail
plus its radio calls. Changing flight means respawning in another DCS slot
(then checking in), or [setting its squawk](ATC.md#callsign-by-squawk) before
taxi — that opens a new file, stamped when the seat is taken.
The map page has a **debrief** dropdown — pick one to load it and review a
sortie after the fact (green trail, comm clusters, chatter), on any machine that
can reach the map. Playback is visual only: it never re-synthesises TTS.

Next to these, `session_<airfield>_<time>.jsonl` tells what happened to everyone
in one timeline, for finding problems with several pilots online. Read it with
`uv run cases.py session <file>` (see `ATC.md`).

### Restart / airfield switch from the map

The map can **restart the bot** or **switch airfield** without touching the
terminal. Because the map server runs *inside* the bot process it cannot restart
itself, so run the bot through the supervisor instead of `start_bot.sh`:

    ./atc/run_server.sh                     # supervisor (recommended)
    ./atc/run_server.sh --stt-server        # start Speaches and use API STT
    ./atc/run_server.sh --stt-server http://127.0.0.1:18000  # use an existing STT server
    ./atc/run_server.sh --debug             # + debrief recording
    ATC_AIRFIELD=Gudauta ./atc/run_server.sh

The map then shows an airfield dropdown plus **Restart** / **Stop** buttons.
Restart writes the chosen airfield to `atc/.control` and the bot exits with code
75; `run_server.sh` reads that file and relaunches the bot on the new airfield
(saving the debrief first). Only code 75 loops — Ctrl+C, a crash, or **Stop**
ends the supervisor, so a failure never becomes a restart loop. Airfields are
validated against `airspace.json`, so the endpoint can never launch an arbitrary
`--airfield`.

> Keep the map/control endpoints on your LAN or VPN only — never forward them to
> the internet.

### Public viewer (read-only, internet-safe)

To share the map with people who must **not** be able to restart or stop the
bot, run the separate viewer instead. It is a GET-only sidecar that reads the
bot's debrief files (the bot autosaves one per pilot spawn every ~10 s) and
opens on the newest **session**: everybody who flew at the same time. Pick an
older one in the dropdown, and tick the flights to see on the right. The time bar
at the bottom plays the session, up to x10 (see `ATC.md` §13, "Sessions in the
viewer").
The active runway and wind are recovered from the sortie's own radio chatter
(ATIS / "runway 07 in use"), so the zones are drawn for the runway that was
actually in use. There is no mutating endpoint (the only POST is the login
verification), so no request can restart, stop or change anything.

Credentials live in an external file (not in the repo) with one or more
accounts — a visitor must guess **both** the username and the password, and
the page shows a proper login dialog instead of the browser's basic-auth
prompt. In the Docker setup the file is `atc/.viewer-auth.json` inside the
`atc-data` volume; the entrypoint creates it on first run from
`ATC_VIEWER_USER` / `ATC_VIEWER_PASSWORD` (set them in `deploy/dcs/.env`;
if unset, a random password is generated and printed once to the container
log). Locally, just create the file yourself:

    # atc/.viewer-auth.json  (gitignored; edit freely, no restart needed)
    { "users": { "caveman": "tower3", "student": "radio7" } }

    cd atc
    uv run viewer.py --port 8443

(In Docker the viewer is started for you by `run_server.sh` inside the bot
container and published on port 18443 — see INSTALL.)

A successful login sets a session cookie (24 h). Basic auth still works for
API clients (`curl -u user:pass ...`). HTTPS is on by default (a self-signed
certificate, until you install a real one); `--no-tls` serves plain HTTP for
LAN testing.

**Live debug page for friends.** After login, *Live* has a button to watch everyone in the
browser (`/watch/debug`), also without being on SRS. It also lists everyone who is
on SRS now, each with a personal link to the [debug page](ATC.md#debug-page-for-openkneeboard):
`https://<host>:18443/k/<SRS name>/debug`. They put it in a Web Dashboard
tab of OpenKneeboard once; it needs no login, and shows data only while that name is on
SRS (and two minutes after). Anything but letters and figures becomes `_`: "[MA] Goose" is
`/k/MA_Goose/debug`. A link can be guessed, but only shows something while that person
is on SRS, and nobody can change anything with it. The page is the bot's
own: the viewer passes on that page and its data from `--bot-url` (default
`http://127.0.0.1:$ATC_MAP_PORT`), and nothing else (`atc/share.py`).

*Help* explains the page and how to set it up in OpenKneeboard. It is a static page
(`atc/web/help.html`, with pictures from the simulator).

**A real certificate**, without opening port 80 or 443:

    ./scripts/viewer-cert.sh thecave.example.com

It shows a TXT record to add to your DNS, waits for it, and installs the certificate in
the bot container; the viewer picks it up without a restart. Certificates last 90 days or
less: run it again (no name needed) in the last 30 days. OpenKneeboard has no way past a
certificate warning, so an expired one also stops the pages of your friends.

It binds `127.0.0.1` by default — expose it via a reverse proxy or tunnel, or
pass `--host 0.0.0.0` to face the internet directly (then TLS + strong
credentials are not optional). The bot's own map server (with its Restart/Stop
authority) must stay on the LAN regardless.

License
-------

MIT — see [LICENSE](LICENSE). Copyright (c) 2026 Stefan Grufman ("Caveman").

Terrain heights in `atc/terrain_caucasus.json` are derived from SRTM data
(courtesy of NASA/USGS).
