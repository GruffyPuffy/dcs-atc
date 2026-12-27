"""Situations from real flights: saved cases, and the tool that makes them."""

import json
import threading

import pytest

import cases
import situation
from airspace import Airspace
from brain import Controller, Phase
from ctr import CtrTracker
from map_server import MapService
from scenario import Unit
from workers import ControllerWorker, SharedState


@pytest.mark.parametrize("path", cases.case_files(), ids=lambda p: p.stem)
def test_saved_case(path):
    case = cases.load_case(path)
    failures = cases.run_case(case)
    if case.get("known_issue"):
        assert failures, "this case passes now: remove its `known_issue`"
        pytest.xfail(case["known_issue"])
    assert not failures, "\n".join(failures)


def _replay(name, say):
    """Send another phrase in the situation of a saved case."""
    case = cases.load_case(cases.CASES_DIR / f"{name}.json")
    return cases.play(case["situation"], [{"say": say}])[0]


@pytest.mark.parametrize("name,say,contains", [
    # The wider wording must not accept a wrong value.
    ("control-terse-join-readback", "zero, eight, three, entry east, "
     "Savage one one", "negative, heading 073"),
    ("control-terse-join-readback", "073, entry west, Savage one one",
     "negative"),
    ("stingray-spoken-marking-bearing", "Savage one one, marking Kutaisi, "
     "one, eight, six, four, forty five", "confirm your position"),
    ("control-marking-at-bearing", "Savage one one, marking Kutaisi at 155 "
     "for 27 miles", "negative"),
    ("control-approaching-entry", "Savage one one, at entry east",
     "confirm your position"),
    ("control-approaching-entry", "Savage one one, approaching entry west",
     "confirm your position"),
    # East is not a departure exit for runway 25, so Ground assigns one.
    ("ground-requested-exit", "Savage one one, ready to copy clearance, "
     "exit east", "exit west"),
    # Coming home is still coming home.
    ("control-outbound-to-range", "Savage one one, inbound for landing",
     "to join via"),
    ("control-outbound-to-range", "Savage one one, departed the range, "
     "inbound Kutaisi", "to join via"),
    ("stingray-ready-for-tasking", "Savage one one, returning to base",
     "copy, rtb"),
])
def test_wider_wording_still_catches_a_wrong_call(name, say, contains):
    assert contains in (_replay(name, say).reply or "").lower()


def _case(**expect):
    return {
        "name": "x", "why": "x",
        "situation": {"airfield": "Kutaisi", "callsign": "Colt 1-1",
                      "agency": "tower",
                      "pilots": {"Colt 1-1": {"phase": "Takeoff"}}},
        "steps": [{"say": "Colt 1-1, cancel", "expect": expect}],
    }


@pytest.mark.parametrize("expect", [
    {"reply": "nope"}, {"contains": ["nope"]}, {"not_contains": ["cancelled"]},
    {"silent": True}, {"understood": False}, {"state": {"phase": "Takeoff"}},
    {"unchanged": True}, {"unchanged": ["phase"]},
])
def test_every_kind_of_expectation_can_fail(expect):
    assert cases.run_case(_case(**expect))


def test_alternative_phrases_are_checked_too():
    case = _case(state={"phase": "Holding"})
    assert cases.run_case(case) == []
    case["steps"][0]["also"] = ["Colt 1-1, disregard"]
    failures = cases.run_case(case)
    assert failures and all("disregard" in line for line in failures)


@pytest.mark.parametrize("breakage", [
    lambda c: c["steps"][0].update(expect={}),
    lambda c: c["steps"][0]["expect"].update(contians=["typo"]),
    lambda c: c["steps"][0]["expect"].update(contains="not a list"),
    lambda c: c["steps"][0]["expect"].update(state={"no_such_field": 1}),
    lambda c: c["situation"]["pilots"]["Colt 1-1"].update(no_such_field=1),
    lambda c: c.update(known_isue="typo"),
])
def test_unfinished_or_misspelled_case_is_an_error_not_a_pass(breakage):
    case = _case(contains=["cancelled"])
    breakage(case)
    with pytest.raises(ValueError):
        cases.run_case(case)


def _fly_one_call(brain, airfield, tmp_path, monkeypatch):
    """One radio call through the real worker, saved by the real map service."""
    import map_server
    monkeypatch.setattr(map_server, "DEBRIEF_DIR", tmp_path)

    class NoState:
        def aircraft(self):
            return []

        def all_units(self):
            return []

    brain.sync_speakers([("Secret Name", "Colt11"), ("Other Name", "Ford21")])
    service = MapService(airfield, brain, NoState(), debrief_dir=tmp_path)
    service.begin_spawn("Secret Name", "Colt 1-1")
    brain.set_bullseye(42.05, 42.40)
    brain.wind, brain.qnh = "210, 8 knots", "2996"
    pilot = brain._pilot("Colt 1-1")
    pilot.phase = Phase.LANDING
    pilot.break_cleared = pilot.readback_pending = True
    pilot.last_controller = pilot.checked_in_at = "tower"
    service.tracks.update("Colt 1-1", 42.18, 42.50, 1.0, 1200)

    track = CtrTracker(airfield).track("Colt11", 42.18, 42.50, 1200.0, 250.0)
    length = airfield.runway_length_nm(airfield.active_runway)
    from scenario import _runway_point
    lat, lon = _runway_point(airfield, airfield.active_runway, length / 2)
    blocker = Unit("Ford21", lat, lon, airfield.elevation_ft + 10,
                   player="Other Name")
    log, spoken = [], []
    shared = SharedState(
        brain=brain, lock=threading.RLock(), track_for=lambda who: track,
        transcribe=lambda pcm, who, dur, ctrl: pcm.decode(),
        speak=lambda text, *a, **k: spoken.append(text), log=log.append,
        traffic=lambda: [blocker],
        record_situation=service.record_situation)
    text = "Colt 1, touch and go, request clearance"
    service.log_chatter("rx", 270.0, "Secret Name", text, "tower")
    ControllerWorker(Controller.TOWER, 270_000_000, shared)._handle(
        "Secret Name", text.encode(), 2.0)
    service.log_chatter("tx", 270.0, "tower", spoken[-1], "tower")
    service.save_tracks()
    assert not [line for line in log if "failed" in line]
    return next(tmp_path.glob("tracks_*.json")), spoken[-1], service


def test_recorded_situation_replays_to_the_same_reply(
        brain, airfield, tmp_path, monkeypatch):
    path, spoken, service = _fly_one_call(brain, airfield, tmp_path,
                                          monkeypatch)
    # The runway is blocked, so the reply depends on state, wind and traffic.
    assert "continue approach" in spoken
    call, = cases.load_calls(path)
    assert call.exact
    state = call.situation["pilots"]["Colt 1-1"]
    assert state["phase"] == "Landing"  # as it was BEFORE the call
    assert state["break_cleared"] and state["readback_pending"]
    assert "go_around_issued" not in state

    outcome, = cases.play(call.situation, [{"say": call.text}])
    assert outcome.reply == spoken
    # The live map polls its own payload: snapshots must not end up in it.
    assert "situations" not in service.snapshot()


def test_extracted_case_names_no_player(brain, airfield, tmp_path,
                                        monkeypatch):
    path, spoken, _service = _fly_one_call(brain, airfield, tmp_path,
                                           monkeypatch)
    monkeypatch.setattr(cases, "CASES_DIR", tmp_path / "cases")
    call, = cases.load_calls(path)
    assert cases.main(["extract", str(path), f"#{call.index}",
                       "--name", "blocked"]) == 0
    saved = (tmp_path / "cases" / "blocked.json").read_text()
    assert "Secret" not in saved and "Other Name" not in saved
    assert "secret" not in saved

    case = json.loads(saved)
    with pytest.raises(ValueError, match="expect"):
        cases.run_case(case)  # a draft must not pass
    case["steps"][0]["expect"] = {"reply": spoken}
    assert cases.run_case(case) == []


def test_failing_snapshot_never_stops_the_reply(brain):
    log, spoken = [], []

    def broken(_who, _situation):
        raise RuntimeError("disk on fire")

    shared = SharedState(
        brain=brain, lock=threading.RLock(), track_for=lambda who: None,
        transcribe=lambda pcm, who, dur, ctrl: pcm.decode(),
        speak=lambda text, *a, **k: spoken.append(text), log=log.append,
        record_situation=broken)
    ControllerWorker(Controller.TOWER, 270_000_000, shared)._handle(
        "Caveman", b"Tower, Colt 1, radio check", 2.0)
    assert spoken
    assert any("snapshot failed" in line for line in log)


def test_older_debrief_gets_an_inferred_state(tmp_path):
    def event(ts, kind, text, agency="tower"):
        return {"kind": kind, "text": text, "controller": agency,
                "t": f"10:00:{ts:02d}", "ts": 1000.0 + ts,
                "lat": 42.2, "lon": 42.6}

    path = tmp_path / "tracks_kutaisi_someone_colt-1-1_20260101-100000.json"
    path.write_text(json.dumps({
        "callsign": "Colt 1-1", "player": "Someone",
        "bullseye": [42.05, 42.40],
        "tracks": {"Colt 1-1": [
            [42.20, 42.60, 2000, "tower", 1009.0, 300.0, 250.0],
            [42.30, 42.70, 9000, "tower", 1011.0, 300.0, 250.0]]},
        "comms": {"Colt 1-1": [
            event(1, "state", "Landing"),
            event(2, "rx", "Colt 1-1, runway in sight"),
            event(3, "tx", "Colt 1-1, Tower, cleared for left overhead break "
                           "runway 25."),
            event(5, "rx", "<unclear>"),
            event(10, "rx", "Colt 1-1, runway in sight"),
        ]},
    }))
    calls = cases.load_calls(path)
    assert [c.t for c in calls] == ["10:00:02", "10:00:10"]
    last = calls[-1]
    state = last.situation["pilots"]["Colt 1-1"]
    assert not last.exact
    assert state["break_cleared"] and state["readback_pending"]
    assert last.situation["track"]["alt_ft"] == 2000  # not the later sample
    assert last.situation["runway"] == "25"


def test_restored_situations_do_not_share_an_airfield():
    base = {"airfield": "Kutaisi", "callsign": "Colt 1-1", "pilots": {}}
    first = situation.restore({**base, "runway": "07"})
    second = situation.restore({**base, "runway": "25"})
    assert first.airfield.active_runway == "07"
    assert second.airfield.active_runway == "25"
    assert Airspace.load().get("Kutaisi").active_runway in {"07", "25"}


def test_live_track_carries_speed_to_the_brain(airfield):
    """Speed was dropped here, so "lined up" ignored a rolling aircraft."""
    from types import SimpleNamespace

    from atc_bot import live_track

    ac = SimpleNamespace(callsign="Colt11", lat=42.17, lon=42.48, alt_ft=200.0,
                         heading=250.0, speed_kt=35.0)
    track = live_track(CtrTracker(airfield), ac)
    assert track.speed_kt == 35.0
    assert track.heading == 250.0


def test_debriefs_without_timestamps_can_be_read(tmp_path):
    """Before 29 November events had only a clock time and tracks no time."""
    def event(t, kind, text, lat):
        return {"t": t, "kind": kind, "text": text, "controller": "tower",
                "lat": lat, "lon": 42.5}

    path = tmp_path / "tracks_kutaisi_x_colt-1-1_20261107-235900.json"
    path.write_text(json.dumps({
        "callsign": "Colt 1-1", "player": "x",
        "tracks": {"Colt 1-1": [[42.0 + n / 1000, 42.5, 1500.0, "tower"]
                                for n in range(61)]},
        "comms": {"Colt 1-1": [
            event("23:59:40", "rx", "Tower, Colt 1", 42.0),
            event("23:59:41", "tx", "Colt 1-1, Tower.", 42.001),
            event("00:00:40", "rx", "Colt 1, runway in sight", 42.06)]},
    }))
    first, last = cases.load_calls(path)
    assert first.logged == ["Colt 1-1, Tower."]
    assert last.ts - first.ts == 60  # across midnight
    track = last.situation["track"]
    assert track["lat"] == pytest.approx(42.06)
    assert track["heading"] == pytest.approx(0, abs=1)
    assert 180 < track["speed_kt"] < 260  # 3.6 NM in a minute
