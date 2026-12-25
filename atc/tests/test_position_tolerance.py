"""How exact a reported position has to be (feedback from pilots: less)."""

import pytest

from airspace import bearing_distance
from test_main_flow import C, FLIGHT, S, _from_field, fly_to

JOIN = next(s.say for s in FLIGHT if "to join via" in getattr(s, "say", ""))
RTB = next(s.say for s in FLIGHT if "RTB" in getattr(s, "say", ""))


def _report(sc, degrees, miles):
    bearing, distance = bearing_distance(*sc.brain.bullseye, sc.lat, sc.lon)
    bearing = (sc.brain._cockpit_bearing(bearing) + degrees) % 360
    return f"Colt 1, marking bulls {bearing:03.0f} for {distance + miles:.0f}"


@pytest.mark.parametrize("degrees,miles,fits", [
    (0, 0, True), (13, 0, True), (-13, 4, True), (0, -4, True),
    (18, 0, False), (0, 9, False), (150, 0, False), (180, 20, False)])
def test_the_sop_report_to_stingray(airfield, degrees, miles, fits):
    sc = fly_to(airfield, RTB)
    reply = sc.say(_report(sc, degrees, miles), S)
    assert ("negative" not in reply) == fits, reply


@pytest.mark.parametrize("degrees,miles,fits", [
    (18, 0, True), (0, 4, True), (30, 0, False), (0, 15, False)])
def test_a_report_to_control_may_be_rougher(airfield, degrees, miles, fits):
    sc = fly_to(airfield, JOIN)
    sc.say(JOIN, C)
    _from_field(90, 30, 5000.0, 270.0)(sc)
    reply = sc.say(_report(sc, degrees, miles), C) or ""
    assert ("negative" not in reply) == fits, reply


@pytest.mark.parametrize("agency,call", [(S, RTB), (C, JOIN)])
def test_a_bearing_the_wrong_way_round_is_taught(airfield, agency, call):
    """Read to Bulls instead of from it: ATC knows where they are."""
    sc = fly_to(airfield, call)
    if agency == C:
        sc.say(JOIN, C)
    phase = sc.phase()
    true = _report(sc, 0, 0).split("bulls ")[1]
    reply = sc.say(_report(sc, 180, 0), agency)
    assert reply.endswith(f"radar contact. I show you Bulls {true}. Give the "
                          "bearing from Bulls, not to it.")
    assert sc.phase() == phase
    assert reply.count("negative") == 0
    assert "negative" not in sc.say(_report(sc, 0, 0), agency)
