# Standing instructions from Stefan

- **NEVER run git commands unless Stefan explicitly asks for them.**
  No autonomous commits, pushes, pulls, branch operations or cleanups — not
  even with tests passing, not "to keep main current", never as proactive
  cleanup. All git actions wait for a direct instruction in that session.

- While working, run only the tests that are relevant to the change (the test
  files for that part, `cases.py run`, the affected flights with `suite.py`).
  Do not run everything after every update; it is slow.
- Run ALL tests before every commit and push: `cd atc && uv run pytest tests`,
  `uv run cases.py run` and `uv run suite.py --random 1200`.
