"""Per-controller worker threads.

Each controller (Ground / Tower / Control) gets its own worker thread with its
own queue, so a slow STT or TTS on one frequency never blocks another. All
workers **share** one `AtcBrain` (per-pilot state) and one `CtrTracker`, guarded
by a single lock, so a pilot's state is consistent no matter which controller
they are talking to.

The SRS client's `on_transmission_end` callback only enqueues (fast, never
blocks the receive thread); the worker does the slow work (Whisper STT, brain,
Piper TTS, transmit).
"""

from __future__ import annotations

import queue
import threading
from dataclasses import dataclass
from typing import Callable

from brain import AtcBrain, Controller
from ctr import AircraftTrack


# PilotState fields worth watching for a debug state-change trail, and a short
# display label for each.
_STATE_FIELDS = {
    "phase": "phase",
    "entry_gate": "entry",
    "exit_gate": "exit",
    "cleared_inbound": "inbound",
    "cleared_landing": "landing",
    "descend_issued": "descend",
    "descend_intermediate": "descstep",
    "climb_issued": "climb",
    "formation": "formation",
    "go_around_issued": "goaround",
    "altitude_warned": "altwarn",
    "incursion_warned": "incursion",
    "awaiting_takeoff": "awaitto",
    "awaiting_landing": "awaitland",
    "landing_handoff_announced": "landhandoff",
}


def _state_snapshot(brain: AtcBrain) -> dict[str, dict[str, object]]:
    """A comparable snapshot of every pilot's state fields."""
    snap: dict[str, dict[str, object]] = {}
    for callsign, pilot in brain.pilots.items():
        snap[callsign] = {
            field: (pilot.phase.value if field == "phase" else getattr(pilot, field))
            for field in _STATE_FIELDS
        }
    return snap


def _state_changes(before: dict[str, dict[str, object]],
                   after: dict[str, dict[str, object]]) -> list[str]:
    """Human-readable 'callsign: field old->new' lines for a debug trail."""
    out: list[str] = []
    for callsign, now in after.items():
        was = before.get(callsign)
        if was is None:
            out.append(f"{callsign} [new] phase={now['phase']}")
            continue
        diffs = [f"{_STATE_FIELDS[f]} {was[f]}->{now[f]}"
                 for f in now if was.get(f) != now[f]]
        if diffs:
            out.append(f"{callsign}: " + ", ".join(diffs))
    return out


@dataclass
class SharedState:
    """State shared by every controller worker.

    `lock` guards `brain` and any tracker mutation, so two workers can never
    interleave a read-modify-write on the same pilot's state.
    """

    brain: AtcBrain
    lock: threading.RLock
    track_for: Callable[[str], AircraftTrack | None]
    transcribe: Callable[[bytes, str, float, Controller], str]
    speak: Callable[..., None]
    log: Callable[[str], None]
    debug: Callable[[str], None] = lambda _line: None
    traffic: Callable[[], list] = lambda: []
    # Deliver a wording-coach note as a direct in-game message to one pilot.
    # Set by atc_bot (mirror); default is a no-op so offline tests can construct
    # a SharedState without wiring the message bridge.
    coach: Callable[[str, str], None] = lambda _who, _note: None
    # Deliver a private trainer state report to that pilot's mission log.
    trainer_info: Callable[[str, str], None] = lambda _who, _report: None


class ControllerWorker:
    """One thread per controller frequency: STT -> brain -> TTS -> transmit."""

    def __init__(self, controller: Controller, freq_hz: int,
                 shared: SharedState, voice=None):
        self.controller = controller
        self.freq_hz = freq_hz
        self.shared = shared
        self.voice = voice  # Piper voice for this controller (immersion)
        self.queue: queue.Queue = queue.Queue()
        self._thread = threading.Thread(
            target=self._run, daemon=True, name=f"atc-{controller.value}")

    def start(self) -> None:
        self._thread.start()

    def submit(self, who: str, pcm: bytes, duration: float,
               start_track=None) -> None:
        """Enqueue a finished transmission (called from the SRS rx thread).

        `start_track` is the aircraft's position at key-up (captured by the
        SRS client on transmission start); parse-time snapshots lag the spoken
        position by the whole Whisper pass, so the brain prefers this one.
        """
        self.queue.put((who, pcm, duration, start_track))

    def _run(self) -> None:
        while True:
            item = self.queue.get()
            try:
                self._handle(*item)
            except Exception as error:  # keep the worker alive
                self.shared.log(f"{self.controller.value} worker error: {error}")
            finally:
                self.queue.task_done()

    def _handle(self, who: str, pcm: bytes, duration: float,
                start_track: object = None) -> None:
        tag = f"{self.controller.value}@{self.freq_hz / 1e6:.3f}"
        text = self.shared.transcribe(pcm, who, duration, self.controller)
        if not text:
            return
        track = start_track if start_track is not None \
            else self.shared.track_for(who)
        traffic = self.shared.traffic()
        with self.shared.lock:
            before = _state_snapshot(self.shared.brain)
            reply = self.shared.brain.handle(
                text, track, controller=self.controller, traffic=traffic,
                speaker=who)
            radio_policy, radio_wait = self.shared.brain.take_radio_policy()
            callsign = self.shared.brain.extract_callsign(text, who)
            if callsign:
                self.shared.brain.remember_speaker(who, callsign)
            after = _state_snapshot(self.shared.brain)
            changes = _state_changes(before, after)
            # The wording-coach note (coach mode) rides the SAME lock as the
            # brain call that produced it, so a note can never be taken by the
            # wrong worker or left for the next transmission.
            coach_note = self.shared.brain.take_coach(callsign or who)
            trainer_info = self.shared.brain.take_trainer_info(callsign or who)
            changed_info = self.shared.brain.take_changed_trainer_info(
                callsign or who)
            if changed_info:
                trainer_info = (trainer_info + "\n" + changed_info
                                if trainer_info else changed_info)
        if changes:
            self.shared.debug(f"[{tag}] state: " + " | ".join(changes))
        if coach_note:
            # Log-only coaching: a direct in-game message to THAT pilot, never
            # spoken on the radio (immersion for everyone else on frequency).
            self.shared.coach(callsign or who, coach_note)
        if trainer_info:
            self.shared.trainer_info(callsign or who, trainer_info)
        state = self.shared.brain.pilots.get(callsign or "")
        if reply:
            self.shared.debug(
                f"[{tag}] {who} -> {reply!r}"
                + (f"  [phase={state.phase.value} entry={state.entry_gate!r} "
                   f"exit={state.exit_gate!r}]" if state else ""))
            self.shared.speak(reply, self.freq_hz, self.voice, self.controller,
                              callsign=callsign or "",
                              radio_policy=radio_policy,
                              radio_wait=radio_wait)
        elif reply == "":
            # A deliberate silent acknowledgement: a handoff ack ("channel 8,
            # push") or a flight check-in ("Colt 1" / "2"). The pilot is doing
            # the right thing, so we do not transmit.
            self.shared.log(f"[{tag}] {who}: <silent ack>")
        else:
            self.shared.log(f"[{tag}] {who}: <no matching intent>")
