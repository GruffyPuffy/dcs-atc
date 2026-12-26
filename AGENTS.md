# Standing instructions from Stefan

- **NEVER run git commands unless Stefan explicitly asks for them.**
  No autonomous commits, pushes, pulls, branch operations or cleanups — not
  even with tests passing, not "to keep main current", never as proactive
  cleanup. All git actions wait for a direct instruction in that session.

- While working, run only the tests that are relevant to the change (the test
  files for that part, `cases.py run`, the affected flights with `suite.py`).
  Do not run everything after every update; it is slow.
- Before every commit and push, assess the risk of what changed since the last
  version that passed all tests, and run what can find a fault in it:
  - Always: `cd atc && uv run pytest tests` and `uv run cases.py run`.
  - Also `uv run suite.py --random 1200` (slow) when anything changed that the
    bot or the simulator loads: ATC logic, callsigns, speech, radio, flights,
    airspace data.
  - Skip that one when only the viewer, the debug page (also `debug_page.py`),
    web pages, scripts or docs changed: the flights do not check those.
    Check with the diff and the imports, do not guess.
  - Tell Stefan in a line or two what was skipped and why. Not sure? Ask.
