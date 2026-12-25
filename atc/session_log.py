"""One file per session with what happened to the bot and to everyone.

A pilot's debrief shows that pilot's flight. This file shows the rest: the
whole frequency in order, calls that were thrown away, speakers who could not
be matched to an aircraft, who came and went, and every change of the bot's
general state (runway, wind, who has which callsign, each pilot's phase).

It is one JSON object per line and only ever added to, so a crash or a very
long evening loses nothing. The map and the viewer do not read it; use
`cases.py session <file>`.
"""

from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path
from typing import Callable

# After this long without a word a new file is started, so a bot that runs for
# weeks gives one file per evening.
NEW_FILE_AFTER_S = 3600.0
SESSION_KEEP = 40


class SessionLog:
    """Writes events. A failure is logged once and never reaches the caller."""

    def __init__(self, directory: Path, airfield: str,
                 log: Callable[[str], None],
                 about: Callable[[], dict] = dict):
        self.directory = Path(directory)
        self.airfield = airfield
        self.log = log
        self.about = about  # which bot this is, for the first line
        self.path: Path | None = None
        self._last = 0.0
        self._state: dict = {}
        self._failed = False
        self._lock = threading.Lock()

    @property
    def name(self) -> str:
        return self.path.name if self.path else ""

    def note(self, event: str, ts: float | None = None,
             by_bot: bool = False, **data) -> None:
        """Add one event; `ts` is when it began, if not now.

        What the bot does `by_bot`, such as ATIS, does not start a file or
        keep one going: a session needs people.
        """
        try:
            with self._lock:
                if by_bot:
                    if self._is_open():
                        self._write(event, ts, data)
                    return
                self._open()
                self._write(event, ts, data)
                self._last = time.time()
        except Exception as error:  # noqa: BLE001 - a debrief aid only
            self._report(error)

    def state(self, **values) -> None:
        """Add the values that changed since the last time, if any."""
        try:
            with self._lock:
                self._open()
                changed = {key: value for key, value in values.items()
                           if key not in self._state
                           or self._state[key] != value}
                if changed:
                    self._write("state", None, changed)
                    self._state.update(changed)
                self._last = time.time()
        except Exception as error:  # noqa: BLE001 - a debrief aid only
            self._report(error)

    def _report(self, error: Exception) -> None:
        if not self._failed:
            self._failed = True
            self.log(f"[!] session log failed: {error}")

    def _is_open(self) -> bool:
        return (self.path is not None
                and time.time() - self._last < NEW_FILE_AFTER_S)

    def _open(self) -> None:
        if self._is_open():
            return
        now = time.time()
        slug = re.sub(r"[^a-z0-9]+", "-", self.airfield.lower()).strip("-")
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
        self.directory.mkdir(parents=True, exist_ok=True)
        path, number = self.directory / f"session_{slug}_{stamp}.jsonl", 2
        while path.exists():
            path = self.directory / f"session_{slug}_{stamp}-{number}.jsonl"
            number += 1
        self.path = path
        # A new file must tell the whole state again.
        state, self._state = self._state, {}
        self._write("start", None, {"airfield": self.airfield, **self.about()})
        if state:
            self._write("state", None, state)
            self._state = state
        self._prune()

    def _write(self, event: str, ts: float | None, data: dict) -> None:
        when = time.time() if ts is None else ts
        line = json.dumps({"ts": round(when, 2),
                           "t": time.strftime("%H:%M:%S", time.localtime(when)),
                           "event": event, **data},
                          ensure_ascii=False, default=str)
        with self.path.open("a", encoding="utf-8") as file:
            file.write(line + "\n")

    def _prune(self) -> None:
        files = sorted(self.directory.glob("session_*.jsonl"),
                       key=lambda path: path.stat().st_mtime, reverse=True)
        for path in files[SESSION_KEEP:]:
            path.unlink(missing_ok=True)


def read(path: Path) -> list[dict]:
    """The events in the order they began. A half-written line is skipped."""
    events = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        try:
            events.append(json.loads(line))
        except ValueError:
            continue  # the bot was stopped in the middle of a write
    return sorted(events, key=lambda event: event["ts"])
