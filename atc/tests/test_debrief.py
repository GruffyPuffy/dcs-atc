"""The debrief must hold enough to explain and replay a flight afterwards."""

import json
from types import SimpleNamespace

import pytest

import cases
from map_server import MapService
from sky import Sky
from speech import speech_confidence
from test_main_flow import C
from test_monitor import from_north, silent_flight, whole_flight


def _fly(airfield, monkeypatch, tmp_path, flight, runway="25",
         names=("Colt 1",)):
    """Fly with the debrief on; returns the sky and the saved files."""
    sky = Sky(airfield, monkeypatch, runway, names)
    service = MapService(sky.airfield, sky.brain, sky.state, log=print,
                         debrief_dir=tmp_path)
    sky.monitor.map_service = service
    sky.run(*(flight(pilot) for pilot in sky.pilots))
    service.save_tracks()
    return sky, sorted(tmp_path.glob("tracks_*.json"))


@pytest.mark.parametrize("runway", ["25", "07"])
@pytest.mark.parametrize("flight", [
    whole_flight, silent_flight, lambda p: from_north(p, True),
    lambda p: from_north(p, False)],
    ids=["talking", "silent", "mountains", "mountains-silent"])
def test_every_automatic_call_replays_from_the_file(
        airfield, monkeypatch, tmp_path, capsys, flight, runway):
    sky, (path,) = _fly(airfield, monkeypatch, tmp_path, flight, runway)
    saved = json.loads(path.read_text())["automatic"]
    # Reminders come from a clock and not from radar; all else is there.
    spoken = [h.text for h in sky.heard if h.tick is not None
              and "read back the clearance" not in h.text
              and "no further readback" not in h.text]
    assert [entry["reply"] for entry in saved] == spoken
    assert spoken
    for entry in saved:
        assert entry["reply"] in cases.replay_automatic(entry), entry["reply"]
    assert cases.main(["auto", str(path)]) == 0
    assert "\n0 different now" in capsys.readouterr().out


def test_a_changed_automatic_call_is_shown(airfield, monkeypatch, tmp_path,
                                           capsys):
    _sky, (path,) = _fly(airfield, monkeypatch, tmp_path, silent_flight)
    data = json.loads(path.read_text())
    data["automatic"][0]["reply"] = "Colt 1-1, Tower, something else."
    path.write_text(json.dumps(data))
    cases.main(["auto", str(path)])
    out = capsys.readouterr().out
    assert "[different now]" in out and "\n1 different now" in out


def test_each_pilot_gets_only_their_own_calls(airfield, monkeypatch,
                                              tmp_path):
    _sky, paths = _fly(airfield, monkeypatch, tmp_path,
                       lambda p: from_north(p, True)
                       if p.callsign == "Colt 1-1" else p.wait(3),
                       names=("Colt 1", "Ford 2"))
    by_player = {data["player"]: data["automatic"] for data in
                 (json.loads(path.read_text()) for path in paths)}
    assert by_player["Pilot"] and not by_player.get("Ford 2")


def test_the_debrief_says_which_bot_flew(airfield, monkeypatch, tmp_path):
    monkeypatch.setenv("ATC_VERSION", "v9.9")
    monkeypatch.setenv("ATC_GIT_SHA", "abc123")
    _sky, (path,) = _fly(airfield, monkeypatch, tmp_path,
                         lambda p: p.wait(3))
    bot = json.loads(path.read_text())["bot"]
    assert (bot["version"], bot["commit"]) == ("v9.9", "abc123")
    assert bot["terrain"] == "terrain_caucasus.json"
    assert bot["terrain_from_dcs"] == "not read"


def test_scan_shows_how_well_a_call_was_heard(airfield, monkeypatch, tmp_path,
                                              capsys):
    heard = {"seconds": 2.1, "stt_ms": 300, "peak_dbfs": -12,
             "confidence": 41}

    def flight(p):
        yield from p.wait(3)
        text = "blah blah"
        p.sky.monitor.map_service.log_chatter("rx", 257.0, "Pilot", text,
                                              "control", speech=heard)
        p.say(text, C)
    _sky, (path,) = _fly(airfield, monkeypatch, tmp_path, flight)
    cases.main(["scan", "--all", str(path)])
    assert "heard:  2.1 s, peak -12 dBFS, confidence 41%" in \
        capsys.readouterr().out


def test_a_failing_note_never_stops_the_radar(airfield, monkeypatch):
    sky = Sky(airfield, monkeypatch)
    sky.monitor.map_service = SimpleNamespace(
        begin_spawn=lambda *a, **k: None, end_spawn=lambda *a: None,
        record=lambda players: None)
    monkeypatch.setattr("monitor.capture_situation",
                        lambda *a: 1 / 0)
    sky.run(silent_flight(sky.pilots[0]))
    assert any("contact Tower" in h.text for h in sky.heard)


def test_confidence():
    def segment(**values):
        return SimpleNamespace(**values)
    assert speech_confidence([segment(avg_logprob=0.0)]) == 100
    assert speech_confidence([segment(avg_logprob=-0.2),
                              segment(avg_logprob=-1.0)]) == 55
    assert speech_confidence([segment(text="from an API")]) is None
    assert speech_confidence([]) is None


def test_a_zone_warning_and_a_later_climb_level_replay(airfield, monkeypatch,
                                                       tmp_path):
    """Both depend on what happened before, not only on the pilot's state."""
    def stray(p):
        yield
        p.lat, p.lon = p.from_field(90, 14)
        yield from p.go(p.from_field(90, 3), 300, 1000)

    def departs(p):
        p.brain._next_departure_climb_angels = 16
        yield from silent_flight(p)
    for number, (flight, words) in enumerate([
            (stray, "without clearance"), (departs, "climb to Angels 16")]):
        folder = tmp_path / str(number)
        folder.mkdir()
        _sky, (path,) = _fly(airfield, monkeypatch, folder, flight)
        entry = next(a for a in json.loads(path.read_text())["automatic"]
                     if words in a["reply"])
        assert entry["reply"] in cases.replay_automatic(entry)
