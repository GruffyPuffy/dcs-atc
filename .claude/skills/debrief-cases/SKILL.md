---
name: debrief-cases
description: Find bad exchanges in a DCS ATC debrief log and turn them into regression cases in atc/test_cases. Use when asked to review a sortie or debrief, extract a situation or test case from a log, check whether a logged problem is fixed, or replay a pilot call with different phrases.
---

# Debrief to regression cases

The tool does the mechanical work; your job is judging what the bot *should*
have done. Read `atc/test_cases/README.md` for the case format. Run everything
from `atc/`. Follow `AGENTS.md`: no git commands unless Stefan asks.

## Steps

1. **Pick the log.** Use the file or pilot named; otherwise the newest
   `debrief/tracks_*.json`. Say which one you used.
2. **Scan it:** `uv run cases.py scan <file>`. Add `--all` to see the exchanges
   around a problem. The scan only flags candidates: a reply can be wrong
   without being flagged, so also read the full conversation for wrong but
   confident answers, wrong silences and phases moving backwards.
3. **Sort each candidate:**
   - *Noise or a fragment* ("uh", "Thank you for watching!"): "say again" is
     right. Skip it.
   - *Follow-on damage*: the state was already wrong because of an earlier
     mistake. Make a case for the earlier mistake. If the later call matters
     too, correct its state with `--set`.
   - *Real problem*: make a case.
   - *Already covered* by a file in `test_cases/`: add the wording to its
     `also` list if it is new, otherwise skip.
4. **Try it before saving:** `uv run cases.py try <file> <time>`, with `--set`
   and `--say` as needed. If the state is INFERRED, check the printed fields
   against the conversation: failure counters and radar latches are never
   inferred.
   **Old logs** (before 29 November 2026, and any INFERRED state that looks
   doubtful): do not trust a strange reply yet. Put the pilot's words into the
   scripted flight with `fly_to(airfield, "<SOP call>")` from
   `tests/test_main_flow.py`, where the state is exact. If the reply is right
   there, the log was incomplete and the bot is fine. If it is wrong, write the
   test there instead of extracting a case.
   **Calls ATC made by itself** (climb, descent, handoffs, takeoff clearance):
   `uv run cases.py auto <debrief>` replays each one through the real radar loop
   in its recorded situation and marks the ones that differ now. Debriefs from
   25 December 2026 have these. A call that never came is not in the list: look
   at the state in the nearest `situations` or `automatic` entry.
   `scan` also shows how well a call was heard. Low confidence or a very short
   or weak call points at speech recognition, not at the bot's rules. `bot` in
   the file says which version flew and whether terrain came from DCS.
   **Several pilots online**, or a call that is missing or came late: run
   `uv run cases.py session --short debrief/session_....jsonl`. The pilot's
   debrief names its file in `session`. It shows everyone in one timeline: who
   talked over whom, unused transmissions, ATC calls that waited, speakers who
   match no aircraft, and bot errors. Session files hold player names; never
   copy those into a case.
5. **Extract:** `uv run cases.py extract <file> <time> --name <what-should-hold>
   --why "<what went wrong>"`.
6. **Write `expect`** from `ATC.md` and real procedure, never by copying what
   the bot says now. Prefer `state`, `unchanged` and short `contains` texts;
   use exact `reply` only when the wording itself matters. Guard against the
   harmful outcome too, for example `not_contains: ["cleared to land"]`. Add two
   or three natural rewordings in `also`.
7. **Ask Stefan** when the right answer is a matter of procedure or taste and
   `ATC.md` does not settle it. Collect these into one question.
8. **Run:** `uv run cases.py run`, then `uv run pytest tests`.
   - Fails because the bot is wrong: keep the expectation and set `known_issue`
     to a short reason. Do not weaken `expect` to make it pass, and do not
     change the bot unless asked to fix it.
   - After a fix, remove `known_issue`.
9. **Protect the main flow.** If a fix accepts a new wording of a normal SOP
   call, also add it to that call's `also` list in `tests/test_main_flow.py`.
   For a correct call that speech recognition misheard, add the word or style to
   `misheard.py`; it is then tested everywhere.
   For wording that is not an SOP call, use `tests/test_real_wordings.py`.
   Never change the SOP calls or replies there as a side effect of a fix. Test
   that a wrong value in the new wording is still caught.

## Report

List the cases added (what each protects, passing or known issue), what you
skipped and why, and any open questions. Do not put player names in case files;
`extract` removes them, so keep them out of `why` as well.
