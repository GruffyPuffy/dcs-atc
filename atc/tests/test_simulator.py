"""The simulator: whole scenarios, flying by hand, and nothing left behind."""

import json
import threading
import time
import urllib.request

import pytest

import brain as brain_module
import flying
import map_server
import monitor as monitor_module
import session_log
import simulator
import suite
from brain import Controller
from simulator import Simulation


@pytest.fixture
def simulate(airfield, monkeypatch, tmp_path):
    """Builds simulations; the bot's modules get their real time back after."""
    for module in (brain_module, monitor_module, map_server, session_log):
        monkeypatch.setattr(module, "time", module.time)

    def build(runway="25", **options):
        return Simulation(airfield, runway, debrief_dir=tmp_path, **options)
    return build


@pytest.fixture
def by_hand(simulate):
    """A simulation whose time runs as fast as it can when it is told to go."""
    sim = simulate(speed=1000)
    threading.Thread(target=sim.run_forever, daemon=True).start()
    yield sim
    sim.commands(["pause"])


def said(sim, words):
    return [line for line in sim.radio if words in line]


JOBS = suite.jobs_for(simulator.FIXED) + suite.random_jobs(range(1, 41))


@pytest.fixture(scope="module")
def flown():
    """The whole suite, flown once on all processor cores."""
    return {result[0]: result[1:3] for result in suite.run(JOBS)}


@pytest.mark.parametrize("job", JOBS, ids=lambda job: "-".join(
    str(part) for part in job if part is not None))
def test_suite(flown, job):
    """Read what differs. If the new words are better, accept them with
    `uv run suite.py --accept NAME`."""
    broken, said = flown[job]
    if any("accepted" in line for line in broken):
        assert said == simulator.accepted(job[0])[1]
    assert broken == []


@pytest.mark.parametrize("name", ["sop", "silent_arrival", "two_ship"])
def test_every_flight_leaves_a_debrief(simulate, tmp_path, name):
    sim = simulate()
    sim.fly_scenario(name)
    flights = len(sim.pilots)
    sim.remove(list(sim.pilots))
    saved = [json.loads(p.read_text()) for p in tmp_path.glob("tracks_*")]
    assert len(saved) == flights
    assert all(d["simulation"] == f"injected test flight: {name}"
               and d["tracks"] for d in saved)
    assert any(d["chatter"] and d["situations"] for d in saved) or (
        "silent" in name)


def broken_rules(airfield, tmp_path, monkeypatch, talk):
    """What the suite says when ATC transmits `talk` to a jet on final while
    another stands on the runway."""
    for module in (brain_module, monitor_module, map_server, session_log):
        monkeypatch.setattr(module, "time", module.time)
    sim = Simulation(airfield, "25", debrief_dir=tmp_path)
    rules = suite.Rules(sim)
    colt = sim.add("Colt 1-1", sim.airfield.parking_areas["Ramp South"])
    colt.lat, colt.lon = colt.runway(-3)
    colt.alt, colt.speed, colt.heading = 1200, 150, 256
    ford = sim.add("Ford 2-1", colt.runway(0.5))
    assert ford.alt < 200
    sim._note("test")
    sim._on_air(flying.Heard(1, "Colt 1-1", Controller.TOWER, talk))
    return rules.end()


@pytest.mark.parametrize("talk,rule", [
    ("Colt 1-1, Tower, runway 25, cleared to land.", "is on the runway"),
    ("Tower, continue approach.", "without their callsign"),
    ("Colt 1-1, Tower, continue approach.", "")])
def test_the_suite_notices(airfield, tmp_path, monkeypatch, talk, rule):
    broken = broken_rules(airfield, tmp_path, monkeypatch, talk)
    assert (rule in broken[0]) if rule else broken == []


def test_every_transcript_belongs_to_a_scenario():
    assert {path.stem for path in simulator.TRANSCRIPTS.glob("*.txt")} == \
        set(simulator.FIXED)


def test_everyone_lands_and_nobody_lands_on_an_occupied_runway(simulate):
    sim = simulate()
    sim.fly_scenario("three_inbound")
    assert len(said(sim, "contact Ground")) == 3
    sim = simulate()
    sim.fly_scenario("slow_to_vacate")
    assert said(sim, "Ford 2-1, Tower, go around")


def test_talking_by_hand_goes_through_the_real_atc(by_hand):
    out = by_hand.commands([
        "add Colt 1 at ramp South", "go 4",
        "Colt 1-1 > ground: Ground, Colt 1, ready to copy clearance"])
    assert "GROUND: Colt 1-1, Ground, after departure" in out[-1]
    out = by_hand.commands(["go 120"])  # stops when ATC calls
    assert "* GROUND: Colt 1-1, read back the clearance." in out[-1]
    assert by_hand.paused
    assert by_hand.clock.now < by_hand.service._saved_chatter[0]["ts"] + 60


def test_flying_by_hand(by_hand):
    by_hand.commands(["add Ford 2-1 at field 90 40 12000 ft 400 kt",
                      "Ford 2-1 fly field 90 36 8000 ft", "go 100 through"])
    ford, = by_hand.pilots
    assert ford.alt == 8000 and ford.speed == 400 and ford.flight is None
    by_hand.commands(["go 60 through"])  # circles, does not fly away
    miles = by_hand.airfield.ctr.distance_nm(ford.lat, ford.lon)
    assert 28 < miles < 44


@pytest.mark.parametrize("line", [
    "nonsense", "add Colt at ramp South", "add Colt 1 at nowhere",
    "Colt 1 > tower: hello", "speed 0", "scenario none", "go fast",
    "add Colt 1 at final"])
def test_a_wrong_command_is_refused_and_ends_the_list(by_hand, line):
    out = by_hand.commands([line, "add Ford 2 at ramp South"])
    assert out[-1].startswith("? ") and by_hand.pilots == []


def test_a_script_that_is_stuck_is_reported(simulate):
    sim = simulate()
    colt = sim.add("Colt 1-1", sim.airfield.parking_areas["Ramp South"])
    colt.flight = colt.until(lambda: False, 3)
    for _ in range(5):
        sim.step()
    assert "Colt 1-1 waited too long" in sim.problems[0]


def test_a_respawn_on_the_ramp_is_not_an_entry_into_the_zone(simulate):
    sim = simulate()
    colt = sim.add("Colt 1-1", (42.18, 43.0), 12000, 300)
    sim.step()
    sim.remove([colt])
    sim.add("Colt 1-1", sim.airfield.parking_areas["Ramp South"])
    sim.step()
    assert not said(sim, "entering controlled airspace")


def test_the_map_shows_that_it_is_a_simulation(simulate, monkeypatch):
    sim = simulate(port=0)
    url = f"http://127.0.0.1:{sim.server.server_port}"

    def post(path, body):
        request = urllib.request.Request(url + path, json.dumps(body).encode())
        with urllib.request.urlopen(request) as answer:
            return json.load(answer)
    try:
        out = post("/api/simulation", {"commands": ["speed 5", "status"]})
        assert "5 times real speed" in out["output"][0]
        with urllib.request.urlopen(url + "/api/atc") as answer:
            shown = json.load(answer)["simulation"]
        assert (shown["speed"], shown["paused"]) == (5, True)
    finally:
        sim.server.shutdown()
        sim.server.server_close()


def test_a_real_map_has_no_simulation(airfield, brain):
    service = map_server.MapService(airfield, brain, None)
    assert service.snapshot()["simulation"] is None


def test_nothing_is_shared_with_the_live_bot():
    assert simulator.DEBRIEFS != map_server.DEBRIEF_DIR
    assert simulator.PORT != 8090
    assert flying.Clock().localtime(0) == time.localtime(0)
