"""Correct calls that speech recognition got wrong, and wrong calls likewise.

The styles are in `misheard.py`. Each is tried in the scripted flight of
`test_main_flow.py`, with a right and with a wrong value: understanding more
must never mean that a wrong position or heading is accepted.
"""

import random

import pytest

import hearing
import misheard
import simulator
from brain import _position_readings
from callsigns import CallsignRegistry
from test_main_flow import FLIGHT, _bullseye, _from_field, fly_to

BULLSEYE = "Stingray, Colt 1, bullseye 065 for 40, Angels 12, as fragged"
# Low bearings, ranges starting with or being a 4, and round figures: that is
# where a lost zero or a "for" heard as "four" can mean something else.
POSITIONS = [("004", 40), ("005", 20), ("020", 5), ("040", 40), ("043", 53),
             ("045", 45), ("058", 69), ("096", 31), ("100", 26), ("110", 20),
             ("144", 44), ("200", 8), ("270", 90), ("304", 13), ("334", 25),
             ("355", 60)]
STYLES = pytest.mark.parametrize("style", misheard.POSITIONS)


@pytest.fixture(scope="module")
def on_station(airfield):
    return fly_to(airfield, BULLSEYE)


def _report(sc, style, bearing, miles, at, extra=""):
    pilot = sc.brain._pilot("Colt 1-1")
    pilot.stingray_bullseye_failures = 0
    pilot.stingray_radar_contact_confirmed = False
    _bullseye(*at, 12000.0)(sc)
    call = misheard.POSITIONS[style](bearing, miles)
    return call, sc.say(f"Colt 1, {extra}{call}, Angels 12, as fragged",
                        FLIGHT[17].to)


@STYLES
def test_a_right_position_is_understood(on_station, style):
    wrong = [said for bearing, miles in POSITIONS
             for said in [_report(on_station, style, bearing, miles,
                                  (int(bearing), miles))]
             if said[1] != "Colt 1-1, Stingray, radar contact."]
    assert wrong == []


@STYLES
def test_a_wrong_position_is_never_accepted(on_station, style):
    # 60 degrees or 25 miles from where the pilot says.
    accepted = []
    for bearing, miles in POSITIONS:
        # "33425" is 334 for 25 and 33 for 25: only radar can tell.
        if style == "all glued, for is lost" and bearing == "334":
            continue
        for at in (((int(bearing) + 60) % 360, miles),
                   (int(bearing), miles + 25)):
            call, reply = _report(on_station, style, bearing, miles, at)
            if "radar contact" in reply:
                accepted.append((call, at))
    assert accepted == []


def test_the_altitude_is_still_checked(on_station):
    _bullseye(40, 40, 18000.0)(on_station)
    assert "I show you Angels 18" in on_station.say(
        "Colt 1, bullseye 04440, Angels 12, as fragged", FLIGHT[17].to)


@pytest.mark.parametrize("call", [
    "Colt 1, bogey, Bulls 04440", "Colt 1, declare, group bulls 04440"])
def test_a_bogey_is_not_the_own_position(on_station, call):
    _bullseye(40, 40, 12000.0)(on_station)
    assert "radar contact" not in on_station.say(call, FLIGHT[17].to)


def test_from_the_field_and_on_control(airfield):
    from airspace import bearing_distance
    sc = fly_to(airfield, "Climbing to Angels 12, Colt 1")
    _from_field(100, 30, 12000.0)(sc)
    ctr = airfield.ctr
    bearing, miles = bearing_distance(ctr.center_lat, ctr.center_lon,
                                      sc.lat, sc.lon)
    said = f"{sc.brain._cockpit_bearing(bearing):03.0f}4{miles:.0f}"
    call = f"Colt 1, marking Kutaisi, {said}, Angels 12"
    assert "radar contact" in sc.say(call, FLIGHT[14].to)
    _from_field(200, 30, 12000.0)(sc)
    assert "radar contact" not in sc.say(call, FLIGHT[14].to)


@pytest.mark.parametrize("figures,reading", [
    ("04440", (4, 40)), ("04440", (40, 40)), ("058469", (58, 69)),
    ("zero nine two four sixty six", (92, 66)), ("101, 434", (101, 34))])
def test_the_readings_of_run_together_figures(figures, reading):
    assert reading in _position_readings(figures)


def _calls(number, text, values):
    return [pytest.param(number, text.format(value), id=text.format(value))
            for value in values]


@pytest.mark.parametrize("number,said", [
    *_calls(1, "{} in use, QNH 2992, Colt 1", misheard.RUNWAY),
    *_calls(1, "25 in use, QNH {}, Colt 1", misheard.QNH_2992),
    *_calls(1, "25E news, QNH {}", ["2992, Colt 1", "299211"]),
    *_calls(3, "after departure, exit west, {}, Colt 1", misheard.FEET_1500),
    *_calls(5, "cleared taxi, Sierra, Echo, and hold short, runway {}, Colt 1",
            misheard.RUNWAY),
    *_calls(5, "cleared taxi, {}, and hold short, runway 25, Colt 1",
            ["CR echo", "Siera Echo"]),
    *_calls(7, "Colt 1, {}", misheard.CHANNEL_7),
    *_calls(9, "line up and wait, runway {}, Colt 1", misheard.RUNWAY),
    *_calls(10, "runway heading, cleared for takeoff, runway {}, Colt 1",
            misheard.RUNWAY),
    *_calls(14, "climbing to {}, Colt 1", misheard.ANGELS_12),
    *_calls(20, "turn left heading {}, join via N3 East, Colt 1",
            misheard.HEADING_260),
    *_calls(20, "turn left to {}, join via entry, east, Colt 1",
            misheard.HEADING_260),
    *_calls(21, "descend and maintain {}, Colt 1", misheard.FEET_5000),
    *_calls(24, "cleared for left overhead brake, runway {}, Colt 1",
            misheard.RUNWAY),
    *_calls(26, "runway {}, cleared to land, Colt 1", misheard.RUNWAY),
])
def test_a_right_readback_is_understood(airfield, number, said):
    step = FLIGHT[number]
    assert fly_to(airfield, step.say).say(said, step.to) == step.reply


@pytest.mark.parametrize("number,said", [
    *_calls(1, "{} in use, QNH 2992, Colt 1", misheard.OTHER_RUNWAY),
    *_calls(5, "cleared taxi, Sierra Echo, and hold short, runway {}, Colt 1",
            misheard.OTHER_RUNWAY),
    *_calls(9, "line up and wait, runway {}, Colt 1", misheard.OTHER_RUNWAY),
    *_calls(10, "runway heading, cleared for takeoff, runway {}, Colt 1",
            misheard.OTHER_RUNWAY),
    *_calls(20, "turn left heading {}, join via Entry East, Colt 1",
            misheard.HEADING_250),
    *_calls(20, "turn left to {}, join via Entry East, Colt 1",
            misheard.HEADING_250),
    *_calls(26, "runway {}, cleared to land, Colt 1", misheard.OTHER_RUNWAY),
])
def test_a_wrong_readback_is_still_corrected(airfield, number, said):
    step = FLIGHT[number]
    reply = fly_to(airfield, step.say).say(said, step.to)
    assert reply != step.reply and reply


def test_the_simulated_bad_radio_mishears_positions():
    random.seed(1)
    call = "Stingray, Colt 1, bullseye 065 for 43, Angels 12"
    heard = {misheard.any_position(call) for _ in range(1000)}
    assert len(heard) == len(misheard.POSITIONS)
    assert all(text.endswith(", Angels 12") for text in heard)
    assert misheard.any_position("Tower, Colt 1") == "Tower, Colt 1"


# More calls than the SOP flight has: (stopped before this step, the call).
MORE_CALLS = [
    (2, "Colt one one, ready for clearance"),
    (3, "After departure exit west, one thousand five hundred feet or below, "
        "Colt one one"),
    (4, "Ground, Colt one one, request wind check"),
    (6, "Colt one one, holding short, runway two five"),
    (7, "Colt one, channel seven, push"),
    (7, "Tower on seven, Colt one one"),
    (8, "Tower, Colt one one, request departure"),
    (13, "Control on eight, Colt one one"),
    (13, "Control, Colt one one, passing one thousand four hundred feet"),
    (16, "Stingray on three, Colt one one"),
    (17, "Colt one one, bulls zero six five for forty, angels twelve"),
    (18, "Stingray, Colt one one, request picture"),
    (18, "Stingray, Colt one one, bogey dope"),
    (18, "Stingray, Colt one one, request vector to tanker"),
    (18, "Stingray, Colt one, declare, bulls zero three zero for fifty"),
    (18, "Colt one, fox three"), (18, "Colt one, splash one"),
    (18, "Colt one, spiked zero three zero"), (18, "Colt one, defending"),
    (18, "Colt one, bogey, two o'clock, ten miles"),
    (20, "Two six zero, join via entry east, Colt one one"),
    (21, "Down to five thousand, Colt one one"),
    (22, "Mayday, mayday, mayday, Colt one one, engine failure"),
    (23, "Report runway in sight, Colt one one"),
    (23, "Colt one one, field in sight"),
    (25, "Colt one one, in the break"),
    (25, "Colt one one, turning final"),
    (25, "Colt one one, short final, gear down"),
    (25, "Colt one one, going around"),
    (25, "Tower, Colt one one, request touch and go"),
    (28, "Ground on six, Colt one one"),
]
SOP_CALLS = [(number, step.say) for number, step in enumerate(FLIGHT)
             if hasattr(step, "say")]


@pytest.mark.parametrize("number,call", SOP_CALLS + MORE_CALLS)
def test_a_misheard_word_gets_the_same_answer(airfield, number, call):
    """Every word of the call misheard in every way, one at a time."""
    step = FLIGHT[number]

    def answer(said):
        sc = fly_to(airfield, step.say)
        return sc.say(said, step.to), sc.phase()
    clear = answer(call)
    wrong = [(said, reply) for _, _, said in misheard.variants(call)
             for reply in [answer(said)] if reply != clear]
    assert wrong == []


@pytest.mark.parametrize("said", [
    "Colt one one, single Hornet, 35 miles east of Kutaisi at Angels 12, "
    "lowest state 4.5",
    "Control, Colt one one, Hornet, 35 miles east of Kutaisi, state 4.5"])
def test_the_word_inbound_may_be_lost(airfield, said):
    # Control only confirmed the position, and the pilot got no way home.
    step = FLIGHT[19]
    assert fly_to(airfield, step.say).say(said, step.to) == step.reply


def test_passing_an_altitude_is_a_departure_check_in(airfield):
    # It was sent back to Tower.
    step = FLIGHT[13]
    assert fly_to(airfield, step.say).say(
        "Control, Colt one one, passing one thousand four hundred feet",
        step.to) == step.reply


@pytest.mark.parametrize("agency,said", [
    ("tower", "Colt 1, say altitude as requested"),
    ("tower", "Colt 1, what was the altitude you requested"),
    ("tower", "Colt 1, two miles out, fuel is low"),
    ("tower", "Colt 1, vacating, vacating right"),
    ("tower", "Colt 1, I am running late"),
    ("tower", "Colt 1, go around"),
    ("tower", "Colt 1, final runway 25"),
    ("ground", "Colt 1, driving round the ramp"),
    ("ground", "Colt 1, checking the brakes"),
    ("ground", "Colt 1, power is on"),
    ("control", "Colt 1, both of us are ready"),
    ("control", "Colt 1, flying in formation"),
    ("stingray", "Colt 1, picture"), ("stingray", "Colt 1, marking bulls"),
    ("tower", "Hawk 1, Ford 2 has the lead"),
    ("tower", "Colt 1, say again the end of the break"),
    ("control", "Colt 1, end of the break"),
    ("ground", "Colt 1, do you see our wingman"),
])
def test_ordinary_words_are_left_alone(callsigns, agency, said):
    assert hearing.expected(said, agency, callsigns) == said


@pytest.mark.parametrize("agency,said,meant", [
    # From the debriefs.
    ("ground", "Crown, Colt one", "Ground, Colt one"),
    ("tower", "Gentleman, for takeoff, runway 25", "cleared"),
    ("tower", "Colt one, only shot two, five", "holding short two, five"),
    ("tower", "Power, Colt one, runway in sight", "Tower, Colt one"),
    ("tower", "Colt one, end of the break.", "Colt one, in the break."),
    ("tower", "End of the break, Colt one", "in the break, Colt one"),
    ("ground", "taxi, see our echo, and hold short", "sierra echo"),
    ("ground", "taxi whiskey see our, runway 07", "whiskey sierra"),
])
def test_heard_in_a_debrief(callsigns, agency, said, meant):
    assert meant in hearing.expected(said, agency, callsigns)


def test_a_wrong_route_is_still_caught_when_sierra_is_misheard(airfield):
    step = next(call for call in FLIGHT if "taxi Sierra Echo" in call.say)
    reply = fly_to(airfield, step.say).say(
        "Cleared taxi see our alpha and hold short runway 25, Colt 1", step.to)
    assert "negative, taxi route Sierra Echo" in reply


def test_a_flight_named_like_an_agency_keeps_its_name():
    crown = CallsignRegistry.from_mission([{"name": "Crown 1"},
                                           {"name": "Colt 1"}])
    call = "Crown 1, Colt 1, turning left"
    assert hearing.expected(call, "ground", crown) == call


@pytest.mark.parametrize("runway", ["25", "07"])
def test_the_sop_flight_with_every_call_misheard(airfield, tmp_path, runway):
    """ATC says word for word the same as when it hears everything right."""
    def atc_says(scenario, seed):
        sim = simulator.repeatable(airfield, runway, tmp_path, seed)
        sim.fly_scenario(scenario)
        assert sim.problems == []
        return [line.split(None, 1)[1].lstrip("* ")
                for line in sim.transcript[1:] if " > " not in line]
    clear = atc_says("sop", 1)
    assert len(clear) > 25
    for seed in range(1, 9):
        assert atc_says("bad_radio", seed) == clear, f"seed {seed}"
