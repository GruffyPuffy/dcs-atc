"""Controller workers: routing, concurrency, shared pilot state."""

import threading
import time

from brain import Controller, Phase
from llm.core import Interpretation
from workers import ControllerWorker, SharedState, _state_changes, _state_snapshot


def _shared(brain, spoken, log):
    return SharedState(
        brain=brain, lock=threading.RLock(),
        track_for=lambda who: None,
        transcribe=lambda pcm, who, dur, ctrl: pcm.decode(),
        speak=lambda text, freq, voice=None, controller=None, **_kw:
            spoken.append((controller, freq, text)),
        log=log.append,
        debug=lambda line: None)


def test_worker_routes_to_controller(brain):
    spoken, log = [], []
    shared = _shared(brain, spoken, log)
    ground = ControllerWorker(Controller.GROUND, 250_000_000, shared)
    ground.start()
    ground.submit("PilotA", b"Ground, Colt 1, requesting taxi", 2.0)
    ground.queue.join()
    assert spoken
    controller, freq, text = spoken[0]
    assert controller == Controller.GROUND
    assert freq == 250_000_000
    assert "cleared taxi" in text


def test_worker_passes_reply_wait_policy_to_radio_output(brain):
    spoken, log, policies = [], [], []
    shared = _shared(brain, spoken, log)
    shared.speak = lambda *args, **kwargs: policies.append(
        (kwargs["radio_policy"], kwargs["radio_wait"]))
    ground = ControllerWorker(Controller.GROUND, 250_000_000, shared)
    ground.start()

    ground.submit("PilotA", b"Ground, Colt 1, requesting taxi", 2.0)
    ground.queue.join()
    assert policies[-1] == ("answer", 5.0)

    ground.submit("PilotA", b"Ground, Colt 1, declaring emergency", 2.0)
    ground.queue.join()
    assert policies[-1] == ("emergency", 2.0)


def test_worker_delivers_trainer_info_to_private_log_callback(brain):
    spoken, log, reports = [], [], []
    shared = _shared(brain, spoken, log)
    shared.trainer_info = lambda who, report: reports.append((who, report))
    tower = ControllerWorker(Controller.TOWER, 263_000_000, shared)
    tower.start()

    tower.submit("PilotA", b"Trainer, Colt 1, info", 1.0)
    tower.queue.join()

    assert len(reports) == 1
    who, report = reports[0]
    assert who == "Colt 1"
    assert "Tower [Idle, Idle]*" in report
    assert "Ground [" not in report
    assert "Control [" not in report
    assert "Stingray [" not in report
    assert spoken == []


def test_worker_uses_llm_only_as_last_resort_for_failed_readback(brain):
    spoken, log, notices, traces, requests = [], [], [], [], []
    shared = _shared(brain, spoken, log)
    shared.llm_notice = lambda who, note: notices.append((who, note))
    shared.llm_trace = lambda who, agency, stage, trace: traces.append(
        (who, agency, stage, trace))

    def assist(request):
        requests.append(request)
        return Interpretation(
            candidate_id="readback_matches", confidence=0.98,
            clarification_needed=False, evidence=("runway 25",),
            rationale="The complete runway readback is present.",
            provider="test", model="fake")

    shared.llm_assist = assist
    ground = ControllerWorker(Controller.GROUND, 250_000_000, shared)
    ground.start()
    ground.submit("PilotA", b"Ground, Colt 1, requesting taxi", 1.0)
    ground.queue.join()
    assert "cleared taxi" in spoken[-1][2]

    ground.submit("PilotA", b"Colt 1, cleared taxi Sierra Echo and hold short runway 07", 1.0)
    ground.queue.join()

    assert len(requests) == 1
    assert requests[0].transcript.endswith("runway 07")
    assert requests[0].expected_clearance.endswith("hold short runway 25.")
    assert "Sierra Echo" in requests[0].vocabulary["taxiway"]
    assert notices and "consulting LLM" in notices[0][1]
    assert [entry[2] for entry in traces] == ["request", "response"]
    assert '"answer"' in traces[1][3]
    assert brain.pilots["Colt 1"].readback_pending is False
    # Since ATC said "stand by", the LLM-assisted success gets an explicit
    # completion even though a deterministic first-try success is normally
    # silent.
    assert [entry[2] for entry in spoken[-2:]] == [
        "Colt 1, stand by",
        "Colt 1-1, Ground, readback correct.",
    ]


def test_worker_follows_llm_standby_with_deterministic_readback_correction(brain):
    spoken, log = [], []
    shared = _shared(brain, spoken, log)
    shared.llm_assist = lambda _request: Interpretation(
        candidate_id="readback_incomplete", confidence=0.98,
        clarification_needed=False, evidence=("runway 07",),
        rationale="The runway does not match the clearance.",
        provider="test", model="fake")
    ground = ControllerWorker(Controller.GROUND, 250_000_000, shared)
    ground.start()
    ground.submit("PilotA", b"Ground, Colt 1, requesting taxi", 1.0)
    ground.queue.join()

    ground.submit("PilotA", b"Colt 1, cleared taxi Sierra Echo and hold short runway 07", 1.0)
    ground.queue.join()

    assert [entry[2] for entry in spoken[-2:]] == [
        "Colt 1, stand by",
        "Colt 1-1, Ground, negative, hold short runway 25.",
    ]
    assert brain.pilots["Colt 1"].readback_pending is True


def test_worker_does_not_consult_llm_for_successful_deterministic_readback(brain):
    spoken, log, requests = [], [], []
    shared = _shared(brain, spoken, log)
    shared.llm_assist = lambda request: requests.append(request)
    ground = ControllerWorker(Controller.GROUND, 250_000_000, shared)
    ground.start()
    ground.submit("PilotA", b"Ground, Colt 1, requesting taxi", 1.0)
    ground.queue.join()
    ground.submit("PilotA", b"Colt 1, cleared taxi Sierra Echo and hold short runway 25", 1.0)
    ground.queue.join()
    assert requests == []


def test_worker_uses_llm_for_unparsed_call_before_generic_say_again(brain):
    spoken, log, traces, requests = [], [], [], []
    shared = _shared(brain, spoken, log)
    shared.llm_trace = lambda who, agency, stage, trace: traces.append(
        (who, agency, stage, trace))

    def assist(request):
        requests.append(request)
        assert request.state["fallback_kind"] == "unparsed_radio_call"
        assert request.state["phase"] == "Idle"
        return Interpretation(
            # The real Luna replay scored this interpretation at 0.84.
            "request_clearance", 0.84, False, ("clearance stuff",),
            "The pilot is asking to proceed with departure clearance.",
            provider="test", model="fake")

    shared.llm_assist = assist
    brain.remember_speaker("PilotA", "Colt 1")
    pilot = brain._pilot("Colt 1")
    pilot.ground_information_complete = True
    pilot.ground_checkin_seen = True
    ground = ControllerWorker(Controller.GROUND, 250_000_000, shared)
    ground.start()

    ground.submit("PilotA", b"I think I'm ready to do that thing with the clearance stuff", 1.0)
    ground.queue.join()

    assert len(requests) == 1
    assert "request_clearance" in [c["id"] for c in requests[0].candidates]
    assert "after departure" in spoken[-1][2].lower()
    assert pilot.phase == Phase.CLEARANCE
    assert traces and traces[0][2] == "request"
    assert '"execution":"selected request_clearance' in traces[1][3]


def test_worker_acknowledges_a_report_the_code_did_not_know(brain):
    spoken, log = [], []
    shared = _shared(brain, spoken, log)
    shared.llm_assist = lambda request: Interpretation(
        "report", 1.0, False, (), "makes a remark",
        provider="test", model="fake")
    brain.remember_speaker("PilotA", "Colt 1")
    pilot = brain._pilot("Colt 1")
    pilot.last_controller = pilot.checked_in_at = Controller.GROUND.value
    pilot.last_clearance = "Colt 1-1, Ground, cleared taxi Sierra Echo."
    # The readback that is still owed survives, and does not stop the assist.
    pilot.readback_pending = True
    ground = ControllerWorker(Controller.GROUND, 250_000_000, shared)
    ground.start()

    ground.submit("PilotA", b"Colt 1, the canopy is dirty", 1.0)
    ground.queue.join()

    assert spoken[-1][2] == "Colt 1-1, Ground, roger."
    assert pilot.readback_pending


def test_worker_keeps_say_again_when_generic_call_remains_unclear(brain):
    spoken, log, requests = [], [], []
    shared = _shared(brain, spoken, log)
    shared.llm_assist = lambda request: (
        requests.append(request) or Interpretation(
            "__unclear__", 0.4, True, (), "No safe candidate.",
            provider="test", model="fake"))
    brain.remember_speaker("PilotA", "Colt 1")
    brain._pilot("Colt 1").ground_information_complete = True
    ground = ControllerWorker(Controller.GROUND, 250_000_000, shared)
    ground.start()

    ground.submit("PilotA", b"Colt 1, purple bicycle", 1.0)
    ground.queue.join()

    assert len(requests) == 1
    assert "say again" in spoken[-1][2].lower()


def test_worker_rejects_low_confidence_generic_call_candidate(brain):
    spoken, log, requests = [], [], []
    shared = _shared(brain, spoken, log)
    shared.llm_assist = lambda request: (
        requests.append(request) or Interpretation(
            "request_clearance", 0.49, False, ("clearance",),
            "Possibly asking for clearance.", provider="test", model="fake"))
    brain.remember_speaker("PilotA", "Colt 1")
    brain._pilot("Colt 1").ground_information_complete = True
    ground = ControllerWorker(Controller.GROUND, 250_000_000, shared)
    ground.start()

    ground.submit("PilotA", b"Colt 1, maybe clearance", 1.0)
    ground.queue.join()

    assert len(requests) == 1
    assert "say again" in spoken[-1][2].lower()


def test_worker_does_not_use_llm_on_a_deterministically_understood_command(brain):
    spoken, log, requests = [], [], []
    shared = _shared(brain, spoken, log)
    shared.llm_assist = lambda request: requests.append(request)
    brain.remember_speaker("PilotA", "Colt 1")
    pilot = brain._pilot("Colt 1")
    pilot.ground_information_complete = True
    pilot.ground_checkin_seen = True
    ground = ControllerWorker(Controller.GROUND, 250_000_000, shared)
    ground.start()

    ground.submit("PilotA", b"Colt 1, request clearance", 1.0)
    ground.queue.join()

    assert requests == []
    assert spoken and "after departure" in spoken[-1][2].lower()


def test_worker_discards_assist_result_if_readback_advanced_while_waiting(brain):
    spoken, log = [], []
    shared = _shared(brain, spoken, log)
    ground = ControllerWorker(Controller.GROUND, 250_000_000, shared)
    ground.start()
    ground.submit("PilotA", b"Ground, Colt 1, requesting taxi", 1.0)
    ground.queue.join()

    def late_assist(_request):
        pilot = brain.pilots["Colt 1"]
        pilot.readback_pending = False  # e.g. timeout/reminder advanced it
        pilot.readback_fails = 0
        return Interpretation(
            "readback_matches", 0.99, False, (), "late result",
            provider="test", model="fake")

    shared.llm_assist = late_assist
    ground.submit("PilotA", b"Colt 1, cleared taxi Sierra Echo and hold short runway 07", 1.0)
    ground.queue.join()

    # The LLM result is discarded, but the pilot was told to stand by while it
    # was being evaluated.
    assert len(spoken) == 2
    assert spoken[-1][2] == "Colt 1, stand by"


def test_workers_share_pilot_state(brain):
    """Ground and Control workers must see the same pilot state."""
    spoken, log = [], []
    shared = _shared(brain, spoken, log)
    ground = ControllerWorker(Controller.GROUND, 250_000_000, shared)
    control = ControllerWorker(Controller.CONTROL, 257_000_000, shared)
    ground.start()
    control.start()
    ground.submit("PilotA", b"Ground, Colt 1, requesting taxi", 2.0)
    control.submit("PilotA", b"Control, Colt 1, inbound 35 miles north", 2.0)
    ground.queue.join()
    control.queue.join()
    # both calls updated the SAME pilot record
    pilot = brain.pilots["Colt 1"]
    assert pilot.entry_gate  # set by Control
    assert len(spoken) == 2


def test_state_changes_reports_phase_transition(brain):
    """The debug trail names the pilot and the field that changed."""
    before = _state_snapshot(brain)
    brain.handle("Ground, Colt 1, requesting taxi",
                 controller=Controller.GROUND, speaker="PilotA")
    after = _state_snapshot(brain)
    changes = _state_changes(before, after)
    assert any("Colt 1" in line and "phase" in line for line in changes)


def test_state_changes_empty_when_nothing_moves(brain):
    brain.handle("Ground, Colt 1, requesting taxi",
                 controller=Controller.GROUND, speaker="PilotA")
    snap = _state_snapshot(brain)
    assert _state_changes(snap, _state_snapshot(brain)) == []


def test_worker_survives_bad_transcription(brain):
    spoken, log = [], []
    shared = _shared(brain, spoken, log)

    def boom(pcm, who, dur, ctrl):
        raise RuntimeError("stt exploded")

    shared.transcribe = boom
    worker = ControllerWorker(Controller.TOWER, 263_000_000, shared)
    worker.start()
    worker.submit("PilotA", b"anything", 2.0)
    worker.queue.join()
    assert any("error" in line for line in log)
    # worker is still alive and can process the next item
    shared.transcribe = lambda pcm, who, dur, ctrl: pcm.decode()
    worker.submit("PilotA", b"Tower, Colt 1, ready for departure", 2.0)
    worker.queue.join()
    assert spoken


def test_worker_uses_the_keyup_position(brain):
    """The brain verifies against the position at transmission START, not at
    parse time: the pilot reads their instruments while speaking, and the
    aircraft has moved on by the time Whisper finishes (see AGENTS-era saga:
    'bullseye 056' was judged against a position reached seconds later)."""
    spoken, log = [], []
    shared = _shared(brain, spoken, log)
    from ctr import AircraftTrack
    # The parse-time track would fail the bullseye check; the key-up track is
    # correct, so the check must use it.
    start = AircraftTrack(callsign="Colt 1", inside=True, lat=42.4, lon=42.4,
                          alt_ft=15000.0, distance_nm=40.0, relative="north",
                          heading=90.0)
    stingray = ControllerWorker(Controller.STINGRAY, 265_000_000, shared)
    stingray.start()
    stingray.submit("PilotA", b"Stingray, Colt 1, bullseye 056 for 36", 2.0,
                    start_track=start)
    stingray.queue.join()
    # With the parse-time track (None -> shared.track_for) the call could not
    # be verified; with the key-up snapshot it is acknowledged.
    pilot = brain.pilots["Colt 1"]
    assert pilot.phase == Phase.STINGRAY or "radar contact" in spoken[0][2]
    # A transmission WITHOUT a snapshot still works (falls back to live track).
    stingray.submit("PilotA", b"Stingray, Colt 1, help", 2.0)
    stingray.queue.join()
    assert len(spoken) == 2
