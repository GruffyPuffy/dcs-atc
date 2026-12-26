# Developing dcs-atc

This is the **developer** guide: run the bot on the host, edit code, run tests.
For getting the whole stack running as an operator, see
[`INSTALL.md`](INSTALL.md).

## The setup

DCS and SRS run in Docker (always on); the **bot runs on the host** for fast
iteration. The bot reaches them over localhost:

| From | To | Address |
| --- | --- | --- |
| host bot | DCS state API | `127.0.0.1:10309` |
| host bot | SRS | `127.0.0.1:5002` |

So first bring up the server side (once):

    ./scripts/dcs.sh install           # DCS + SRS containers
    ./scripts/dcs.sh bridge            # state-API hook
    ./scripts/dcs.sh srs-autoconnect   # SRS announce hook

Then run the bot on the host:

    cd atc
    uv sync                            # once; creates .venv from uv.lock
    ./start_bot.sh                     # joins SRS on 263.000 AM

First run downloads the Whisper model (`small.en`); Piper voices are fetched into
`atc/voices/` (gitignored). Useful flags:

    ./start_bot.sh --debug                 # richer logs + in-game comms mirror
    ./start_bot.sh --no-debrief            # skip the debrief file (saved by default)
    ./start_bot.sh --tx-volume 0.6         # ATC voice volume (default 0.6)
    ./start_bot.sh --airfield Gudauta      # a different airfield
    ATC_STT_MODEL=small.en ./start_bot.sh  # faster STT (default: medium.en)
    ./start_bot.sh --help                  # all options

A debrief (trail + comms) is saved for **every** session to
`atc/debrief/tracks_<field>_<time>.json` (the newest 20 are kept). A pilot can
also turn on an in-game comms mirror for themselves mid-flight by saying
**"Trainer, <callsign>, echo on"** on any frequency. A pilot can also set the
ATC voice volume mid-flight with **"Trainer, <callsign>, volume 0.3"** (0–1).

To restart the bot or switch airfield from the map page, use the supervisor:

    ./run_server.sh                        # map gets Restart / Stop buttons
    ./run_server.sh --debug                # + verbose DBG log + comms mirror
    ATC_AIRFIELD=Gudauta ./run_server.sh   # start on a specific airfield

## Tests

The brain is deterministic and fully offline (no DCS/SRS needed):

    cd atc
    uv run pytest                          # ~390 tests, <1s

Run it after any change to `brain`/`callsigns`/`phonetics`/`airspace`/`atis`/
`phraseology`/`workers`/`map_server`. See [`TESTING.md`](TESTING.md) for the
live test scenario.

## Test flights without DCS

`simulator.py` flies simulated aircraft against the real brain, radar monitor
and map. Pilots talk in text and ATC answers in text; nothing is transmitted.
It uses its own port and its own folder, so it can run beside a live bot.

    cd atc
    uv run simulator.py --scenario three_inbound --speed 5   # watch on :8091
    uv run simulator.py --scenario all --exit                # just the radio log
    uv run simulator.py --speed 3                            # fly by hand

The map shows an orange SIMULATION bar with scenario, pause and speed. To play
the pilots yourself, send commands from another terminal (`help` lists them):

    uv run simulator.py send "add Ford 2-1 at field 60 36 15000 ft" run
    uv run simulator.py send "Ford 2-1 > control: Control, Ford 2, inbound" "wait 30"

`go` stops the clock when ATC calls you, `wait` keeps it running. Debriefs go to
`atc/debrief/simulated/`, marked "injected test flight" with the scenario name. `cases.py` reads them
like any other.

### The test suite

`suite.py` flies everything at full speed and checks every word ATC says. Run it
after every change to the bot:

    uv run suite.py                          # all scenarios, a few seconds
    uv run suite.py --random 300             # and 300 mixes of random traffic
    uv run suite.py --random 300 --seed 1000 # 300 others
    uv run suite.py --seed 17 --show         # one of those, with its radio log

Random traffic is three to six flights at once, some careless; every third mix
has bad radios, where words are lost or misheard. The same seed always gives the
same flight. A failure names the time and the broken rule:

- nobody is cleared onto a runway that somebody else is on or was given;
- nobody hears two agencies at the same moment, a call without their callsign,
  or the same call four times in three minutes;
- no altitude leads into the ground;
- with everybody taking turns on the radio (`airtime.py`), no warning is more
  than 8 seconds late and no older clearance follows it;
- a flight by the MA SOP hears no correction at all.

Speech recognition mishears correct calls. `misheard.py` lists how: words,
runways, headings and many forms of "bullseye 040 for 40". The tests in
`test_misheard.py` try every one of them, the `bad_radio` scenario has one in
every call of the SOP flight and must get the same answers, and the random bad
radios use them too. Found a new one in a debrief? Add it to `misheard.py`; if a
test then fails, teach it to `hearing.py`. The bot may only ever understand
more: never make it stricter to pass a test.

The rules judge by words and positions, never by what the bot believes. `pytest`
flies all scenarios and 40 random mixes too.

What is said in every scenario on runway 25 is also stored word for word in
`atc/test_flights/transcripts/`. Read the difference; if the new words are
better, accept them:

    uv run suite.py --accept too_high    # without a name: all

Lines starting with `# Known issue` at the top say what ATC still does wrong
there. They are kept; remove one when it is fixed.

Scenarios are functions in `simulator.py`, flown by the pilots in `flights.py`.
Real flights are scenarios too: they follow the recorded track and say the
recorded words, without player names. Make one from a debrief with

    uv run recorded.py debrief/tracks_X.json --name real_1205_north

Limits: speech recognition is skipped, talking takes no time while flying (only
`airtime.py` counts it), the LLM is off, and aircraft taxi in straight lines.

## Switching between host and container

The bot can also run in its own container (the operator path). Only **one** bot
may run at a time — it owns SRS as ATC and the map port (8090).

    ./scripts/dcs.sh atc-down          # stop the container bot
    ./start_bot.sh                     # ...then run on the host

    # ...or the other way:
    # (Ctrl+C the host bot first)
    ./scripts/dcs.sh atc-up            # container bot (pulls latest main)

The container clones `main` from GitHub, so it only sees **committed** code —
commit before testing in the container. For a quick container test of your
working tree without committing, bind-mount it and skip the git update:

    docker run --rm --network host \
      -v "$PWD:/data/atc/src" -v atc-dev:/data/atc \
      -e PUID=$(id -u) -e PGID=$(id -g) -e ATC_SKIP_UPDATE=1 \
      -e ATC_SRS_HOST=127.0.0.1 -e ATC_STATE_HOST=127.0.0.1 \
      dcs-atc-bot:latest

## Layout

- `atc/` — the bot: `atc_bot.py` (wiring), `brain.py` (rules/state machine),
  `monitor.py` (one radar tick: every call ATC makes unprompted),
  `coach.py` (wording-coach notes, coach mode only, delivered as direct
  in-game messages),
  `tactical.py` (Stingray services: picture, bogey dope, declare, vectors),
  `questions.py` (questions any agency answers without changing the flight),
  `smalltalk.py` (thanks, goodbyes, noise and unfinished calls),
  `terrain.py` + `terrain_caucasus.json` (ground heights for altitudes),
  `callsigns.py` + `phonetics.py` (STT tolerance), `hearing.py` (misheard words), `airspace.py` + `ctr.py`
  (geometry), `atis.py`, `phraseology.json`, `map_server.py` + `web/` (map),
  `debug_page.py` (kneeboard debug page),
  `simulator.py` (test flights without DCS) on `flying.py` (moving aircraft and
  a simulated clock), `flights.py` (what the pilots fly and say) and
  `scenario.py` (positions and calls of one pilot), `recorded.py` (real flights
  from debriefs, stored in `test_flights/`),
  `llm/` (optional help with calls the brain does not understand),
  `workers.py` (per-controller threads), `srs_client.py`, `speech.py`.
- `atc/tests/` — offline pytest suite (`sky.py` sets up the simulated sky of
  `flying.py` for one test; `test_simulator.py` runs the suite).
- `atc/tests/test_kneeboard.py` — says every line of the kneeboard cards
  (`scripts/kneeboard.py`) to the bot and expects the answers on the cards.
- `atc/suite.py` — the test suite of whole flights, see above.
- `atc/test_cases/` — situations from real flights, replayed by the suite.
  `atc/cases.py` finds and extracts them from a debrief (see its README).
- `atc/tests/test_main_flow.py` — the SOP flight, word for word, plus natural
  ways to say each call. New wordings go in `also`. Do not change the SOP calls
  or replies to make a new wording pass.
- `atc/tests/test_real_wordings.py` — other things real pilots said, put into
  that flight at the matching point (`fly_to`).
- `atc/tests/test_breaking_off.py`, `test_several_pilots.py`, `test_terrain.py` —
  leaving the plan at every step, several flights at once, safe altitudes.
- `bridge/` — Saved Games hooks (state API, SRS announce).
- `scripts/` — `dcs.sh` (containers/hooks), `state_client.py`, `airfield.py`,
  `kneeboard.py`, `georef_tool.py`.
- `deploy/dcs/` — Compose files (`docker-compose.yml`, `docker-compose.atc.yml`).
- `ATC.md` — behaviour reference (keep in sync with `brain.py`).

## Conventions

- **Phraseology is real.** Only add calls that exist in the Master Arms SOP
  (wiki.masterarms.se) — no invented phraseology.
- **Never block the pilot.** A fumbled call must always have a way forward
  (`say again`, `help`, `reset`, `cancel`).
- **Keep `ATC.md` in sync** with behaviour changes, and add a test.
- **Deploy hooks after editing `bridge/`**: `./scripts/dcs.sh bridge` (the repo
  file is not auto-deployed; a hook change needs a DCS restart, a body-only
  change does not).
