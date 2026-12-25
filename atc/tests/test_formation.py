"""Two and more ships: one flight on the runway, in the break and on final."""

import itertools
import re

import pytest

import flights
import simulator
import suite
from airspace import bearing_distance
from brain import Controller, Phase

ALL_TOGETHER, ONE_BY_ONE = (0, 0), (5, 3)


@pytest.fixture
def fly(airfield, tmp_path):
    """Flies a scenario made of `simulator._formation`; gives (sim, broken)."""
    def run(scenario, watch=lambda sim: None, runway="25"):
        sim = simulator.repeatable(airfield, runway, tmp_path)
        rules = suite.Rules(sim)
        checks = sim.on_tick
        sim.on_tick = lambda: (checks(), watch(sim))
        scenario.__doc__ = "test"
        simulator.SCENARIOS["test"] = scenario
        try:
            sim.fly_scenario("test")
        finally:
            del simulator.SCENARIOS["test"]
        return sim, rules.end()
    return run


def to_wings(sim, unasked=True):
    return [h.text for h in sim.heard if re.search(r"-[2-4]$", h.callsign)
            and (h.tick is not None or not unasked)]


def to(sim, callsign, words):
    return [h.text for h in sim.heard
            if h.callsign == callsign and words in h.text]


@pytest.mark.parametrize("runway", ["25", "07"])
@pytest.mark.parametrize("ships", [2, 3, 4])
@pytest.mark.parametrize("rolls, gap", [
    ALL_TOGETHER, ONE_BY_ONE, (3, 2), (15, 5), (0, 8)])
def test_only_the_lead_is_called(fly, ships, rolls, gap, runway):
    """From the ramp and back: no clearance, warning, vacate, readback or
    handoff for a wingman who does what the lead was cleared for."""
    sim, broken = fly(lambda sim: simulator._formation(
        sim, "Colt 1", ships, rolls, gap), runway=runway)
    assert broken == []
    assert to_wings(sim) == []
    assert len(to(sim, "Colt 1-1", "cleared to land")) == 1
    assert not to(sim, "Colt 1-1", "go around")


@pytest.mark.parametrize("gap", [2, 5, 8])
def test_landing_after_continue_approach(fly, gap):
    """The runway was taken when the lead turned final. The clearance that
    radar gives after that is for the whole flight too."""
    def scenario(sim):
        colts = simulator._formation(
            sim, "Colt 1", 3, 0, gap, flight=flights.arrival,
            start=lambda name: simulator._inbound(sim, name, 90, 32))
        lead = colts[0][0]
        lead.reports_turns = True
        ford = simulator._parked(sim, "Ford 2-1")
        return [*colts, (ford, flights.departure_when(
            ford, lambda: lead.breaks))]
    sim, broken = fly(scenario)
    assert broken == []
    assert to(sim, "Colt 1-1", "continue approach")
    assert to(sim, "Colt 1-1", "cleared to land")
    assert to_wings(sim) == []


def test_a_wingman_who_talks_is_answered(fly):
    """Reports get no second clearance; a question gets its answer."""
    answers = []

    def scenario(sim):
        colts = simulator._formation(
            sim, "Colt 1", 2, 0, 4, talks=True, flight=flights.arrival,
            start=lambda name: simulator._inbound(sim, name, 90, 32))
        colts[0][0].reports_turns = True
        return colts

    def watch(sim):
        wing = sim.pilots[1]
        if not answers and wing.breaks:
            answers.append(wing.say("Tower, Colt 1-2, say wind",
                                    Controller.TOWER))
    sim, broken = fly(scenario, watch)
    assert broken == []
    assert "wind" in answers[0]
    assert to_wings(sim) == []


@pytest.mark.parametrize("gap", [0, 4])
def test_a_stranger_on_the_runway_still_sends_them_around(fly, gap):
    """Only the own flight is no reason for a go-around."""
    def scenario(sim):
        colts = simulator._formation(
            sim, "Colt 1", 2, 0, gap, flight=flights.arrival,
            start=lambda name: simulator._inbound(sim, name, 90, 32))
        ford = simulator._parked(sim, "Ford 2-1")
        # Talks to nobody, so nobody can tell them to leave the runway.
        return [*colts, (ford, blocks(ford, colts[0][0]))]

    def blocks(ford, lead):
        yield from ford.until(lambda: lead.breaks, 1000)
        ford.lat, ford.lon = ford.runway(0.3)
        yield from ford.wait(60)
        ford.lat, ford.lon = ford.airfield.parking_areas["Ramp South"]
        yield
    sim, _ = fly(scenario)
    calls = to(sim, "Colt 1-1", "go around")
    assert calls
    if gap == 0:
        # Side by side they go around together: one call, for both.
        assert calls[0].startswith("2-ship Colt 1-1")
        assert to_wings(sim) == []
    assert sim.pilots[1].alt < sim.airfield.elevation_ft + 50  # home at last


def test_wingman_without_a_known_callsign(fly):
    """A dynamic slot, and never a word: radar sees who they belong to."""
    seen = {}

    def scenario(sim):
        flight = simulator._formation(sim, "Colt 1", 2, 5, 3)
        wing = flight[1][0]
        wing.unit_name = "Kutaisi_F/A-18C Lot 20_2-"
        wing.say = lambda text, controller: ""
        return flight

    def watch(sim):
        brain = sim.brain
        name = brain.callsign_for_speaker(sim.pilots[1].speaker)
        seen["name"] = name
        if brain._formations.lead_of.get(name):
            seen["lead"] = brain._formations.lead_of[name]
    sim, broken = fly(scenario, watch)
    assert broken == []
    assert seen["name"] != "Colt 1-2"
    assert seen["lead"] == "Colt 1-1"
    assert not [h.text for h in sim.heard if h.callsign == seen["name"]]
    assert not to(sim, "Colt 1-1", "go around")
    assert len(to(sim, "Colt 1-1", "cleared to land")) == 1


def test_a_single_ship_gets_no_wingman(fly):
    """Someone unknown right behind a single ship is a stranger."""
    leads = set()

    def scenario(sim):
        flight = simulator._formation(sim, "Colt 1", 2, 5, 3)
        lead, wing = flight[0][0], flight[1][0]
        lead.wing, lead.wings = None, []  # "single Hornet"
        wing.unit_name = "Kutaisi_F/A-18C Lot 20_2-"
        return flight
    fly(scenario, lambda sim: leads.update(sim.brain._formations.lead_of))
    assert not leads


def test_a_wingman_on_the_ramp_is_not_cleared_with_the_lead(fly):
    """The takeoff clearance is for those at the runway."""
    covered = set()

    def scenario(sim):
        lead = simulator._parked(sim, "Colt 1-1")
        late = simulator._parked(sim, "Colt 1-2")
        return [(lead, flights.departure_when(lead, lambda: True)),
                (late, late.wait(200))]

    def watch(sim):
        late = sim.brain.pilots.get("Colt 1-2")
        if late and sim.brain.takeoff_covered(late):
            covered.add("Colt 1-2")
    fly(scenario, watch)
    assert not covered


def test_the_flight_is_at_rest_after_landing(fly):
    """Everybody is with Ground, and on their own again."""
    left = {}

    def watch(sim):
        for name, pilot in sim.brain.pilots.items():
            left[name] = pilot.phase, pilot.led
    fly(lambda sim: simulator._formation(sim, "Colt 1", 3, *ONE_BY_ONE), watch)
    for wing in ("Colt 1-2", "Colt 1-3"):
        assert left[wing] == (Phase.TAXI, False)


@pytest.mark.parametrize("known", [True, False])
def test_the_trail_of_a_silent_wingman_has_the_colours_of_the_lead(fly, known):
    """The map colours a trail by the agency; the lead talks to it for all."""
    trails = {}

    def scenario(sim):
        flight = simulator._formation(sim, "Colt 1", 2, *ONE_BY_ONE)
        if not known:
            flight[1][0].unit_name = "Kutaisi_F/A-18C Lot 20_2-"
            flight[1][0].say = lambda text, controller: ""
        return flight

    def watch(sim):
        for place, p in enumerate(sim.pilots):
            name = sim.brain.callsign_for_speaker(p.speaker)
            trails[place] = [agency for agency, _ in itertools.groupby(
                point[3] for point in sim.service.tracks.path(name))
                if agency]
    fly(scenario, watch)
    agencies = ["ground", "tower", "control", "stingray", "control", "tower",
                "ground"]
    assert trails[0] == agencies
    # Someone unknown is a wingman from the runway on.
    assert trails[1] == (agencies if known else agencies[1:])


def rolls_and_calls(fly, scenario):
    """When each took off, and when the leads were cleared, in ticks."""
    rolled, cleared = {}, {}

    def watch(sim):
        for p in sim.pilots:
            if p.speed > 70 and p.lat and p.callsign not in rolled:
                rolled[p.callsign] = sim.ticks
        for h in sim.heard:
            if "line up and wait" in h.text or "cleared to land" in h.text:
                cleared.setdefault(h.callsign, sim.ticks)
    sim, broken = fly(scenario, watch)
    return sim, broken, rolled, cleared


@pytest.mark.parametrize("colts, fords", [
    (4, 2), (4, 1), (3, 2), (2, 2), (2, 1), (1, 4), (4, 4)])
@pytest.mark.parametrize("first", ["Colt 1", "Ford 2"])
def test_two_flights_at_the_runway_go_one_after_the_other(
        fly, colts, fords, first):
    """The runway belongs to the first flight until its last one has rolled,
    also when #3 and #4 are still on the taxiway."""
    def scenario(sim):
        both = [simulator._ripple(sim, "Colt 1", colts, "Ramp North"),
                simulator._ripple(sim, "Ford 2", fords, "Ramp South")]
        return sum(both if first == "Colt 1" else both[::-1], [])
    sim, broken, rolled, cleared = rolls_and_calls(fly, scenario)
    assert broken == []
    assert to_wings(sim) == []
    one, two = sorted(("Colt 1", "Ford 2"), key=lambda f: cleared[f"{f}-1"])
    assert max(at for name, at in rolled.items() if name.startswith(one)) < \
        cleared[f"{two}-1"]
    assert len(rolled) == colts + fords
    assert to(sim, f"{two}-1", "hold short")


def test_a_wingman_asleep_on_the_taxiway_does_not_block_the_field(fly):
    """After two minutes the next flight gets the runway."""
    sim, _, rolled, cleared = rolls_and_calls(fly, lambda sim: (
        simulator._ripple(sim, "Colt 1", 4, "Ramp North", sleeps=4)
        + simulator._ripple(sim, "Ford 2", 1, "Ramp South")))
    assert "Colt 1-4" not in rolled
    assert 55 < cleared["Ford 2-1"] - rolled["Colt 1-1"] < 90


def test_nobody_is_cleared_to_land_between_the_wingmen(fly):
    def scenario(sim):
        colts = simulator._ripple(sim, "Colt 1", 4, "Ramp North")
        ford = simulator._inbound(sim, "Ford 2-1", 90, 38)
        ford.reports_turns = True
        return [*colts, (ford, flights.arrival(ford))]
    sim, broken, rolled, cleared = rolls_and_calls(fly, scenario)
    assert broken == []
    lands = cleared["Ford 2-1"]
    assert (lands > max(rolled[f"Colt 1-{i}"] for i in (1, 2, 3, 4))
            or lands < min(rolled[f"Colt 1-{i}"] for i in (1, 2, 3, 4)))


@pytest.mark.parametrize("name", ["formation", "three_ship",
                                  "three_ship_talks", "both_sides"])
def test_simulated_wingmen_fly_and_do_not_jump(airfield, tmp_path, name):
    """What the map shows is a flight that an aircraft can fly."""
    sim, last, fastest = simulator.repeatable(airfield, "25", tmp_path), {}, {}

    def watch():
        for p in sim.pilots:
            if p.callsign in last:
                miles = bearing_distance(*last[p.callsign], p.lat, p.lon)[1]
                fastest[p.callsign] = max(miles, fastest.get(p.callsign, 0))
            last[p.callsign] = p.lat, p.lon
    sim.on_tick = watch
    sim.fly_scenario(name)
    assert max(fastest.values()) < 0.7, fastest  # 2 ticks of 480 kt, joining up
    for p in sim.pilots:  # and every piece of the trail has a colour
        agencies = [point[3] for point in sim.service.tracks.path(p.callsign)]
        assert "" not in agencies[2:], p.callsign
