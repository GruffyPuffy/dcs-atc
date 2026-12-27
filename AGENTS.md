# Standing instructions from Stefan

- **NEVER run git commands that change anything unless Stefan explicitly asks
  for them.**
  No autonomous commits, pushes, pulls, branch operations or cleanups — not
  even with tests passing, not "to keep main current", never as proactive
  cleanup. All git actions wait for a direct instruction in that session.
  Exception: commands that only read (`git status`, `diff`, `log`, `show`,
  `blame`) are always allowed.

- While working, run only the tests that are relevant to the change (the test
  files for that part, `cases.py run`, the affected flights with `suite.py`).
  Do not run everything after every update; it is slow.
- Before every commit and push, assess the risk of what changed since the last
  version that passed all tests, and run what can find a fault in it:
  - Always: `cd atc && uv run pytest tests` and `uv run cases.py run`.
  - Random flights (`uv run suite.py --random N`, slow) find faults in timing
    and between aircraft. Choose by what changed:
    - None: viewer, debug page (also `debug_page.py`), web pages, scripts, docs.
    - None: words and understanding (`hearing.py`, `misheard.py`, new wordings,
      reply texts). Test the new words, and what must not match, in pytest.
    - The affected flights and `--random 100`: a small logic change in one place.
    - `--random 1200`: handoffs, phases, runway queue, radar loop, formations,
      callsign matching, radio, threads, airspace data, or a large refactor.
  - Judge everything since the last full run together: several small logic
    changes add up to a full run.
  - Check with the diff and the imports, do not guess.
  - Tell Stefan in a line or two what was skipped and why. Not sure? Ask.
