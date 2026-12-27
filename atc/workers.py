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
import json
import threading
import copy
import time
from dataclasses import dataclass
from typing import Callable

from brain import AtcBrain, Controller
from ctr import AircraftTrack
from llm.core import (
    Interpretation,
    InterpretationRequest,
    build_question,
    readback_items,
)
from llm.fallback import REPORT, command_fallback_candidates
from situation import capture as capture_situation


COMMAND_ASSIST_MIN_CONFIDENCE = 0.50
UNHEARD = "<unclear>"  # what `transcribe` returns for a call without words
UNHEARD_MIN_S = 1.5  # shorter ones are a touch on the switch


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


def _llm_request_record(request: InterpretationRequest) -> dict:
    """Record exactly what the model is asked, for the debrief."""
    question = build_question(request)
    return {
        "transcript": request.transcript,
        "agency": request.agency,
        "state": request.state,
        "candidates": list(request.candidates),
        "expected_clearance": request.expected_clearance,
        "system": question.system,
        "prompt": question.prompt,
        "output_schema": question.schema,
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
    # (pcm, who, duration, controller, recording), see `submit`
    transcribe: Callable[[bytes, str, float, Controller, dict | None], str]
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
    # How the brain understood a call: (controller, who, as heard, understood).
    understood: Callable[[Controller, str, str, str], None] = (
        lambda _controller, _who, _text, _understood: None)
    # Optional last-resort readback judge. Its result is applied only by a
    # state-checked brain method; it cannot issue clearances or change phase.
    llm_assist: Callable[[InterpretationRequest], Interpretation | None] | None = None
    llm_notice: Callable[[str, str], None] = lambda _who, _note: None
    llm_trace: Callable[[str, str, str, str], None] = (
        lambda _who, _agency, _stage, _trace: None)
    # Store the situation each pilot call was judged in (see situation.py), so
    # it can be replayed from the debrief. None = not recording.
    record_situation: Callable[[str, dict], None] | None = None
    # Report an error that lost a call. None = only log it.
    problem: Callable[[str], None] | None = None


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
               start_track=None, recording: dict | None = None) -> None:
        """Enqueue a finished transmission (called from the SRS rx thread).

        `start_track` is the aircraft's position at key-up (captured by the
        SRS client on transmission start); parse-time snapshots lag the spoken
        position by the whole Whisper pass, so the brain prefers this one.
        `recording` is its file and when it began (voice_recorder.py), if any.
        """
        self.queue.put((who, pcm, duration, start_track, recording))

    def _run(self) -> None:
        while True:
            item = self.queue.get()
            try:
                self._handle(*item)
            except Exception as error:  # keep the worker alive
                (self.shared.problem or self.shared.log)(
                    f"{self.controller.value} worker error: {error}")
            finally:
                with self.shared.lock:
                    self.shared.brain.mic_closed(item[0])
                self.queue.task_done()

    def _record_situation(self, who: str, text: str, track, traffic) -> None:
        """Save the pre-call state for the debrief; never disturb the radio."""
        if self.shared.record_situation is None:
            return
        try:
            self.shared.record_situation(who, capture_situation(
                self.shared.brain, who, text, self.controller, track, traffic))
        except Exception as error:  # noqa: BLE001 - a debrief aid only
            self.shared.log(f"situation snapshot failed for {who!r}: {error}")

    def _unheard(self, who: str, duration: float) -> None:
        """Ask for a readback that came through without any words."""
        if duration < UNHEARD_MIN_S:
            return
        with self.shared.lock:
            reply = self.shared.brain.unheard(who, self.controller)
            radio_policy, radio_wait = self.shared.brain.take_radio_policy()
            callsign = self.shared.brain.callsign_for_speaker(who)
        if reply:
            self.shared.speak(reply, self.freq_hz, self.voice, self.controller,
                              callsign=callsign, radio_policy=radio_policy,
                              radio_wait=radio_wait)

    def _handle(self, who: str, pcm: bytes, duration: float,
                start_track: object = None,
                recording: dict | None = None) -> None:
        tag = f"{self.controller.value}@{self.freq_hz / 1e6:.3f}"
        text = self.shared.transcribe(
            pcm, who, duration, self.controller, recording)
        if text == UNHEARD:
            self._unheard(who, duration)
            return
        if not text:
            return
        track = start_track if start_track is not None \
            else self.shared.track_for(who)
        traffic = self.shared.traffic()
        assist_call = None
        command_assist = None
        with self.shared.lock:
            before = _state_snapshot(self.shared.brain)
            self._record_situation(who, text, track, traffic)
            speaker_callsign = self.shared.brain.callsign_for_speaker(who)
            old_pilot = self.shared.brain.pilots.get(speaker_callsign)
            prior_readback_fails = old_pilot.readback_fails if old_pilot else 0
            reply = self.shared.brain.handle(
                text, track, controller=self.controller, traffic=traffic,
                speaker=who)
            understood = self.shared.brain.understood
            unparsed_say_again = self.shared.brain.take_unparsed_say_again()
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
            # Assist identity comes only from the SRS speaker binding. Do not
            # let a callsign heard in transcript content choose the flight
            # state or debrief trail for the provider request.
            assist_callsign = speaker_callsign
            pilot = self.shared.brain.pilots.get(assist_callsign)
            if (self.shared.llm_assist is not None and assist_callsign and pilot is not None
                    and pilot.last_readback and pilot.readback_pending
                    and pilot.readback_fails == prior_readback_fails + 1):
                clearance = pilot.last_clearance or pilot.last_reply
                # If deterministic parsing found an explicit, different gate
                # (e.g. "Exit West" for "Exit North"), give direct correction
                # from code. Reserve LLM for transcripts whose intended
                # readback is unclear, not a clearly understood wrong value.
                explicit_gate_conflict = (
                    self.shared.brain.readback_has_explicit_gate_conflict(
                        text, clearance))
                context = {
                    "callsign": assist_callsign,
                    "phase": pilot.phase.value,
                    "agency": self.controller.value,
                    "expected_clearance": clearance,
                    "readback_pending": True,
                    "prior_readback_failures": prior_readback_fails,
                    "radar": ({"lat": track.lat, "lon": track.lon,
                               "altitude_ft": track.alt_ft,
                               "speed_kt": track.speed_kt}
                              if track is not None else None),
                }
                vocabulary = self.shared.brain.readback_vocabulary()
                if (not explicit_gate_conflict
                        and readback_items(clearance, vocabulary)):
                    assist_call = (
                        assist_callsign,
                        prior_readback_fails,
                        clearance,
                        InterpretationRequest(
                            text, self.controller.value, context,
                            expected_clearance=clearance,
                            vocabulary=vocabulary),
                    )
            elif (self.shared.llm_assist is not None and unparsed_say_again
                  and assist_callsign and pilot is not None
                  and (not callsign or callsign == assist_callsign)):
                candidates = command_fallback_candidates(
                    self.controller.value, pilot.phase.value,
                    assist_callsign, pilot, self.shared.brain.runway)
                if candidates:
                    agency_state = {}
                    if self.controller == Controller.GROUND:
                        agency_state = {
                            "ground_checkin_seen": pilot.ground_checkin_seen,
                            "ground_information_complete":
                                pilot.ground_information_complete,
                            "ground_info_readback_required":
                                pilot.ground_info_readback_required,
                            "info_issued": pilot.info_issued,
                            "pending_ground_clearance":
                                pilot.pending_ground_clearance,
                        }
                    context = {
                        "fallback_kind": "unparsed_radio_call",
                        "speaker_callsign": assist_callsign,
                        "phase": pilot.phase.value,
                        "agency": self.controller.value,
                        "agency_state": agency_state,
                        "expected_clearance": pilot.last_clearance or None,
                        "readback_pending": pilot.readback_pending,
                        "next_step_candidates": [
                            {"id": c["id"],
                             "canonical_phrase": c["canonical_phrase"]}
                            for c in candidates],
                        "radar": ({"lat": track.lat, "lon": track.lon,
                                   "altitude_ft": track.alt_ft,
                                   "speed_kt": track.speed_kt}
                                  if track is not None else None),
                    }
                    command_assist = (
                        assist_callsign,
                        copy.deepcopy(after.get(assist_callsign)),
                        InterpretationRequest(text, self.controller.value,
                                              context, candidates),
                    )
        # Before any answer, so the pilot's own call is echoed first.
        self.shared.understood(self.controller, who, text, understood)
        if command_assist:
            assist_callsign, state_at_request, request = command_assist
            self.shared.llm_notice(
                assist_callsign,
                "Unparsed call: consulting LLM before say again.")
            self.shared.speak(
                f"{assist_callsign}, stand by", self.freq_hz, self.voice,
                self.controller)
            try:
                self.shared.llm_trace(
                    assist_callsign, self.controller.value, "request",
                    json.dumps(_llm_request_record(request), ensure_ascii=False,
                               separators=(",", ":")))
                llm_started = time.monotonic()
                result = self.shared.llm_assist(request)
                execution = "not selected"
                if (result is not None and not result.clarification_needed
                        and result.confidence >= COMMAND_ASSIST_MIN_CONFIDENCE):
                    selected = next((candidate for candidate in request.candidates
                                     if candidate["id"] == result.candidate_id), None)
                    if selected is not None:
                        with self.shared.lock:
                            current = _state_snapshot(
                                self.shared.brain).get(assist_callsign)
                            speaker_binding = self.shared.brain.callsign_for_speaker(who)
                            if current == state_at_request \
                                    and speaker_binding == assist_callsign:
                                if selected["id"] == REPORT:
                                    assisted_reply = (
                                        self.shared.brain.acknowledge(
                                            assist_callsign, self.controller))
                                else:
                                    assisted_reply = self.shared.brain.handle(
                                        str(selected["canonical_phrase"]),
                                        track, controller=self.controller,
                                        traffic=traffic, speaker=who)
                                self.shared.brain.take_unparsed_say_again()
                                if assisted_reply and assisted_reply != reply:
                                    reply = assisted_reply
                                    callsign = assist_callsign
                                    radio_policy, radio_wait = (
                                        self.shared.brain.take_radio_policy())
                                    changes = _state_changes(
                                        before, _state_snapshot(self.shared.brain))
                                    coach_note = self.shared.brain.take_coach(
                                        assist_callsign) or coach_note
                                    extra_info = self.shared.brain.take_trainer_info(
                                        assist_callsign)
                                    changed_info = (
                                        self.shared.brain.take_changed_trainer_info(
                                            assist_callsign))
                                    trainer_info = "\n".join(
                                        part for part in
                                        (trainer_info, extra_info, changed_info)
                                        if part)
                                    execution = (
                                        f"selected {selected['id']}; deterministic "
                                        f"reply={assisted_reply!r}")
                                else:
                                    execution = (
                                        f"selected {selected['id']}; deterministic "
                                        "state machine did not accept candidate")
                            else:
                                execution = "discarded: pilot state changed while waiting"
                self.shared.llm_trace(
                    assist_callsign, self.controller.value, "response",
                    json.dumps({"answer": result.__dict__ if result else None,
                                "execution": execution,
                                "elapsed_ms": round(
                                    (time.monotonic() - llm_started) * 1000, 1)},
                               ensure_ascii=False,
                               separators=(",", ":")))
            except Exception as error:
                self.shared.llm_trace(
                    assist_callsign, self.controller.value, "response",
                    json.dumps({"error": f"{type(error).__name__}: {error}",
                                "execution": "using original say-again response",
                                "elapsed_ms": round(
                                    (time.monotonic() - llm_started) * 1000, 1)},
                               ensure_ascii=False, separators=(",", ":")))
                self.shared.log(
                    f"[{tag}] LLM command assist failed ({type(error).__name__}); "
                    "using original say-again response")
        if assist_call:
            assist_callsign, prior_fails, clearance, request = assist_call
            self.shared.llm_notice(
                assist_callsign, "Unclear readback: consulting LLM; please wait.")
            self.shared.speak(
                f"{assist_callsign}, stand by", self.freq_hz, self.voice,
                self.controller)
            try:
                self.shared.llm_trace(
                    assist_callsign, self.controller.value, "request",
                    json.dumps(_llm_request_record(request), ensure_ascii=False,
                               separators=(",", ":")))
                llm_started = time.monotonic()
                result = self.shared.llm_assist(request)
                self.shared.llm_trace(
                    assist_callsign, self.controller.value, "response",
                    json.dumps({"answer": result.__dict__ if result else None,
                                "elapsed_ms": round(
                                    (time.monotonic() - llm_started) * 1000, 1)},
                               ensure_ascii=False, separators=(",", ":")))
                with self.shared.lock:
                    still_current = self.shared.brain.readback_assist_is_current(
                        assist_callsign, clearance, prior_fails)
                    if (still_current and result is not None
                            and result.candidate_id == "readback_matches"
                            and not result.clarification_needed
                            and result.confidence >= 0.9):
                        assisted_reply = self.shared.brain.accept_assisted_readback(
                            assist_callsign, clearance, prior_fails,
                            self.controller)
                    else:
                        assisted_reply = None
                    if assisted_reply is not None:
                        reply = assisted_reply
                        with self.shared.lock:
                            changes = _state_changes(
                                before, _state_snapshot(self.shared.brain))
                            changed_info = self.shared.brain.take_changed_trainer_info(
                                assist_callsign)
                        if changed_info:
                            trainer_info = (trainer_info + "\n" + changed_info
                                            if trainer_info else changed_info)
                    elif not still_current:
                        # A reminder or another call already moved this
                        # readback on while the provider was working. Never
                        # transmit a stale negative after that newer event.
                        reply = ""
            except Exception as error:
                self.shared.llm_trace(
                    assist_callsign, self.controller.value, "response",
                    json.dumps({"error": f"{type(error).__name__}: {error}",
                                "elapsed_ms": round(
                                    (time.monotonic() - llm_started) * 1000, 1)},
                               ensure_ascii=False, separators=(",", ":")))
                self.shared.log(
                    f"[{tag}] LLM assist failed ({type(error).__name__}); "
                    "using deterministic readback response")
                with self.shared.lock:
                    if not self.shared.brain.readback_assist_is_current(
                            assist_callsign, clearance, prior_fails):
                        reply = ""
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
