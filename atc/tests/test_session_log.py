"""Several pilots: nothing that explains a problem may be missing."""

import json
import os
import threading
import time

import pytest

import cases
import map_server
import session_log
from map_server import MapService
from session_log import SessionLog, read
from sky import Sky
from srs_client import SrsClient
from test_monitor import from_north, silent_flight, whole_flight


@pytest.fixture
def service(airfield, monkeypatch, tmp_path):
    # A simulator in an earlier test leaves its own clock behind.
    for module in (map_server, session_log):
        monkeypatch.setattr(module, "time", time)
    sky = Sky(airfield, monkeypatch, "25", ("Colt 1", "Ford 2"))
    service = MapService(sky.airfield, sky.brain, sky.state, log=print,
                         debrief_dir=tmp_path)
    sky.monitor.map_service = service
    service.sky = sky
    return service


def session(tmp_path):
    (path,) = tmp_path.glob("session_*.jsonl")
    return read(path)


def pilot_file(tmp_path, player):
    return next(data for data in (json.loads(p.read_text())
                                  for p in tmp_path.glob("tracks_*.json"))
                if data["player"] == player)


def test_a_flight_with_two_pilots_is_told_in_one_file(service, tmp_path):
    colt, ford = service.sky.pilots
    service.sky.run(from_north(colt, True), silent_flight(ford))
    service.save_tracks()
    events = session(tmp_path)
    assert events[0]["event"] == "start" and events[0]["terrain"]
    joins = {e["player"]: e["debrief"] for e in events if e["event"] == "join"}
    assert set(joins) == {colt.speaker, ford.speaker}
    states = [e for e in events if e["event"] == "state"]
    assert states[0]["runway"] == "25" and states[0]["bridge"] == "up"
    for pilot in (colt, ford):
        phases = {s[f"pilot {pilot.callsign}"]["phase"] for s in states
                  if s.get(f"pilot {pilot.callsign}")}
        assert len(phases) > 1, pilot.callsign
    # Only changes are written, not one line for every tick.
    assert len(states) < 80
    name = next(tmp_path.glob("session_*.jsonl")).name
    assert pilot_file(tmp_path, ford.speaker)["session"] == name


def test_a_busy_radio_does_not_push_out_early_calls(service, tmp_path):
    colt, ford = service.sky.pilots
    service.sky.run(colt.wait(2), ford.wait(2))
    service.log_chatter("rx", 257.0, colt.speaker, "the first call", "tower")
    for number in range(1500):
        service.log_chatter("rx", 257.0, ford.speaker, f"call {number}",
                            "tower")
    service.save_tracks()
    texts = [e["text"] for e in pilot_file(tmp_path, colt.speaker)["chatter"]]
    assert texts == ["the first call"]
    assert len(pilot_file(tmp_path, ford.speaker)["chatter"]) == 1500
    assert len(service.chatter()) == map_server.CHATTER_LIMIT  # the live map


def test_a_pilot_with_another_name_on_srs_keeps_their_calls(service, tmp_path):
    colt, ford = service.sky.pilots
    service.sky.run(colt.wait(2), ford.wait(2))
    before = dict(service.brain.speaker_callsigns)
    service.speaker_matched("Bobby", ford.speaker)
    service.speaker_matched("Visitor", "")
    service.log_chatter("rx", 257.0, "Bobby", "Tower, hello", "tower")
    service.log_chatter("rx", 257.0, "Visitor", "who am I", "tower")
    service.record_situation("Bobby", {"speaker": "Bobby", "callsign": ""})
    service.save_tracks()
    data = pilot_file(tmp_path, ford.speaker)
    assert [e["text"] for e in data["chatter"]] == ["Tower, hello"]
    assert len(data["situations"]) == 1
    assert not pilot_file(tmp_path, colt.speaker)["chatter"]
    # The one without an aircraft is in no pilot's file, but not lost.
    events = session(tmp_path)
    assert "who am I" in [e.get("text") for e in events]
    assert any(e.get("speaker Visitor") == "no aircraft" for e in events)
    # Taking notes must never teach the bot a callsign.
    assert service.brain.speaker_callsigns == before


def test_a_new_flight_starts_with_an_empty_log(service, tmp_path):
    colt, ford = service.sky.pilots
    service.sky.run(colt.wait(2), ford.wait(2))
    service.log_chatter("rx", 257.0, ford.speaker, "old flight", "tower")
    time.sleep(0.01)
    service.end_spawn(ford.speaker)
    service.begin_spawn(ford.speaker, ford.callsign, "Ford21")
    service.log_chatter("rx", 257.0, ford.speaker, "new flight", "tower")
    service.record(service.state.aircraft())
    service.save_tracks()
    texts = sorted([e["text"] for e in data["chatter"]] for data in
                   (json.loads(p.read_text())
                    for p in tmp_path.glob("tracks_*.json"))
                   if data["player"] == ford.speaker)
    assert texts == [["new flight"], ["old flight"]]
    assert "leave" in [e["event"] for e in session(tmp_path)]


def test_the_listing_points_at_what_went_wrong(service, tmp_path, capsys):
    colt, ford = service.sky.pilots
    service.sky.run(colt.wait(2), ford.wait(2))
    now = time.time()

    def heard(who, begin, seconds, dropped=""):
        service.session_note("heard", ts=now + begin, who=who, freq=257.0,
                             seconds=seconds, dropped=dropped)
    heard("Al", 0, 3)
    heard("Bo", 2, 3)
    heard("Cy", 20, 3)
    heard("Di", 30, 0.2, "too short")
    for text in ("Colt 1-1, on time", "Colt 1-1, late", "Colt 1-1, lost"):
        service.log_chatter("tx", 257.0, "tower", text, "tower")
    for text, waited in (("Colt 1-1, on time", 0.1), ("Colt 1-1, late", 9.0)):
        service.session_note("sent", by_bot=True, agency="tower", freq=257.0,
                             text=text, waited=waited, seconds=2.0)
    service.session_note("problem", text="tower worker error: oops")
    (path,) = tmp_path.glob("session_*.jsonl")
    assert cases.main(["session", "--short", str(path)]) == 0
    out = capsys.readouterr().out
    for line in ("Al: 3 s   << talked over Bo", "Bo: 3 s   << talked over Al",
                 "Di: 0.2 s   << not used: too short",
                 "late   << waited 9.0 s", "lost   << never went on the air",
                 "oops   << bot error"):
        assert line in out, line
    assert "Cy" not in out and "on time" not in out


def test_a_lost_bridge_is_noted_once(service, tmp_path):
    sky = service.sky
    colt, _ford = sky.pilots
    sky.run(colt.wait(2))
    sky.state.down = True
    for _ in range(3):
        sky.monitor.tick()
    sky.state.down = False
    sky.monitor.tick()
    assert [e["bridge"] for e in session(tmp_path) if "bridge" in e] == \
        ["up", "down", "up"]


def test_a_failing_session_file_disturbs_nothing(service, monkeypatch):
    monkeypatch.setattr(SessionLog, "_write", lambda *a: 1 / 0)
    lines = []
    service.session.log = lines.append
    colt, _ford = service.sky.pilots
    service.sky.run(whole_flight(colt))
    assert any(h.tick is not None for h in service.sky.heard)
    assert len(lines) == 1


def test_one_file_for_each_evening(tmp_path, monkeypatch):
    clock = [1_700_000_000.0]
    monkeypatch.setattr(session_log.time, "time", lambda: clock[0])
    log = SessionLog(tmp_path, "Kutaisi", print)
    log.note("radio", by_bot=True, text="ATIS")
    assert not list(tmp_path.iterdir())  # nobody is there
    log.state(runway="25", wind="calm")
    log.state(runway="25", wind="calm")
    clock[0] += 3000
    log.note("radio", by_bot=True, text="ATIS")
    clock[0] += 3000
    log.state(runway="07")
    first, second = (read(p) for p in sorted(tmp_path.iterdir()))
    assert [e["event"] for e in first] == ["start", "state", "radio"]
    # The new file tells the whole state, also what has not changed.
    known = {}
    for event in second:
        known.update(event)
    assert (known["runway"], known["wind"]) == ("07", "calm")


def test_a_half_written_line_is_skipped(tmp_path):
    log = SessionLog(tmp_path, "Kutaisi", print)
    log.note("join", player="A")
    with log.path.open("a") as file:
        file.write('{"ts": 1, "ev')
    assert [e["event"] for e in read(log.path)] == ["start", "join"]


def test_old_files_go_but_never_those_of_today(tmp_path):
    for number in range(4):
        path = tmp_path / f"tracks_k_{number}.json"
        path.write_text("{}")
        if number < 2:
            os.utime(path, (1000 + number, 1000 + number))
    map_server.prune_debriefs(keep=1, directory=tmp_path)
    assert sorted(p.name for p in tmp_path.iterdir()) == \
        ["tracks_k_2.json", "tracks_k_3.json"]


def test_who_is_on_srs_and_where():
    client = SrsClient("127.0.0.1", 5002, "bot", [257e6])

    def update(guid, name, freqs=None):
        info = {} if freqs is None else {"RadioInfo": {"radios": [
            {"freq": f, "modulation": m} for f, m in freqs]}}
        client.clients[guid] = {"ClientGuid": guid, "Name": name, **info}
    update(client.guid, "bot", [(257e6, 0)])
    update("other-bot", "bot ground", [(257e6, 0)])
    client.ignore_guids = {"other-bot"}
    update("a", "Al", [(1.0, 3), (257e6, 0), (100e6, 2), (124.5e6, 0)])
    assert client.tuned() == {"Al": [124.5, 257.0]}
    update("a", "Al")  # an update without the radios
    assert client.tuned() == {"Al": [124.5, 257.0]}


def test_transponders_from_srs():
    client = SrsClient("127.0.0.1", 5002, "bot", [257e6])

    def update(name, unit=77, **info):
        client.clients[name] = {"ClientGuid": name, "Name": name, **(
            {"RadioInfo": {"unitId": unit, **info}} if info else {})}
    update("Al", iff={"mode3": 301, "status": 1})
    update("Bo", iff={"mode3": -1, "status": 0})  # nothing set, or not known
    update("Cy", radios=[])
    update("Di", iff={"mode3": 40, "status": 2})
    update("On the ground", unit=100000001, iff={"mode3": 300, "status": 1})
    expected = {"Al": {"code": "0301", "status": "on"},
                "Bo": {"code": "", "status": "off"},
                "Cy": {"code": "", "status": "off"},
                "Di": {"code": "0040", "status": "ident"}}
    assert client.transponders() == expected
    update("Al")  # an update without the radios
    assert client.transponders() == expected


def test_the_transponder_is_in_the_session_file_and_the_debrief(service):
    colt, _ = service.sky.pilots
    codes = {colt.speaker: {"code": "", "status": "off"}}
    service.srs_transponders = lambda: codes
    before = dict(service.brain.speaker_callsigns)
    service.sky.run(colt.wait(3))
    codes[colt.speaker] = {"code": "0204", "status": "on"}
    service.sky.run(colt.wait(3))
    assert service.brain.speaker_callsigns.items() >= before.items()
    told = [event[key] for event in read(service.session.path)
            for key in event if key == f"squawk {colt.speaker}"]
    assert told == ["no code", "0204 = Colt 2-1"]
    changes = service._transponder_of([colt.speaker.upper()], 0)
    assert [(c["code"], c["listed"]) for c in changes] == [
        ("", ""), ("0204", "Colt 2-1")]
    # What was set before this flight began still counts for it.
    assert [c["code"] for c in service._transponder_of(
        [colt.speaker], time.time() + 1e9)] == ["0204"]


def test_a_fault_in_the_transponder_data_does_not_stop_the_radar(service):
    colt, _ = service.sky.pilots
    service.srs_transponders = lambda: {colt.speaker: None}
    service.sky.run(colt.wait(3))
    assert any(event["event"] == "state" for event in read(service.session.path))


def test_the_viewers_open_the_new_files(service, tmp_path, monkeypatch,
                                        airfield):
    import viewer
    colt, ford = service.sky.pilots
    service.sky.run(whole_flight(colt), ford.wait(3))
    service.log_chatter("rx", 257.0, colt.speaker, "hello", "tower",
                        speech={"seconds": 1.0})
    service.save_tracks()
    monkeypatch.setattr(map_server, "DEBRIEF_DIR", tmp_path)
    names = [d["name"] for d in service.list_debriefs()]
    assert names and all(n.startswith("tracks_") for n in names)
    assert sorted(names) == sorted(
        d["name"] for d in viewer.list_debriefs(tmp_path))
    assert viewer.newest_debrief(tmp_path, {}).name in names
    for name in names:
        assert service.load_debrief(name)["ok"]
        assert service.snapshot()["aircraft"]


def test_saving_does_not_hold_up_the_radio(service, monkeypatch):
    colt, ford = service.sky.pilots
    service.sky.run(whole_flight(colt), ford.wait(3))
    free = []

    def save_json(_data, _path):
        def try_lock():
            free.append(service.lock.acquire(timeout=1))
        thread = threading.Thread(target=try_lock)
        thread.start()
        thread.join()
    monkeypatch.setattr(service.tracks, "save_json", save_json)
    service.save_tracks()
    assert free == [True, True]


@pytest.mark.parametrize("matched", [True, False],
                         ids=["aircraft-found", "aircraft-unknown"])
def test_both_crew_members_are_in_the_debrief(service, tmp_path, matched):
    """One flies, the other works the radio; both are on SRS."""
    colt, ford = service.sky.pilots
    service.sky.run(colt.wait(2), ford.wait(2))
    if matched:
        service.speaker_matched("Backseater", ford.speaker)
    # The first call is made before the bot knows who this is.
    service.log_chatter("rx", 250.0, "Backseater", "Ground, Ford 2-1", "ground")
    service.brain.remember_speaker("Backseater", ford.callsign)
    service.log_chatter("rx", 250.0, ford.speaker, "my turn", "ground")
    service.log_chatter("rx", 250.0, "Backseater", "ready for taxi", "ground")
    service.log_chatter("rx", 250.0, colt.speaker, "other plane", "ground")
    service.save_tracks()
    assert [(e["who"], e["text"]) for e in
            pilot_file(tmp_path, ford.speaker)["chatter"]] == [
        ("Backseater", "Ground, Ford 2-1"), (ford.speaker, "my turn"),
        ("Backseater", "ready for taxi")]
    assert [e["text"] for e in pilot_file(tmp_path, colt.speaker)["chatter"]] \
        == ["other plane"]
