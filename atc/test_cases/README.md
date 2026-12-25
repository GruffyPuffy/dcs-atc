# Situation cases

Each JSON file is one situation from a real flight, with the calls to send and
what the bot should do. All of them run with the normal test suite.

```sh
cd atc
uv run cases.py scan debrief/tracks_....json            # find suspicious calls
uv run cases.py try  debrief/tracks_....json 16:20:32   # replay one, save nothing
uv run cases.py extract debrief/tracks_....json 16:20:32 --name exit-report
uv run cases.py run                                     # run every case
```

`try` and `extract` take `--set phase=Takeoff ...` to correct a state that was
only wrong because of an earlier mistake. `try` also takes `--say "..."`.

## Format

| Key | Meaning |
|---|---|
| `why` | What went wrong in the flight |
| `known_issue` | Set while the bot still gets this wrong. The case is then expected to fail, and tells you when it starts passing |
| `source` | Sortie, time, and whether the state was `recorded` or `inferred`; `corrected` lists `--set` values |
| `situation` | Airfield, runway, wind, pilot state, radar track and traffic. Pilot fields left out have their default value |
| `steps` | Calls sent in order to the same bot |

Each step has `say`, and optionally `agency`, `track`, `also` (other phrases
that must give the same result) and `expect`:

| `expect` key | Passes when |
|---|---|
| `reply` | The reply is exactly this |
| `contains` / `not_contains` | The reply has all / none of these texts (lists) |
| `silent` | `true`: the bot deliberately says nothing |
| `understood` | `true`: the bot did not fall back to "say again" |
| `state` | These pilot fields have these values afterwards |
| `unchanged` | `true`: no pilot state changed; or a list of fields |

`logged_reply` is what the bot said in the flight. It is there for reference
and is never checked.

## Limits

Cases start from text, so they do not test speech recognition. They send pilot
calls only: automatic calls from the radar monitor, and the LLM fallback, are
not run.
