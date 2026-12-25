"""A position without a reference: find what the pilot meant.

Debrief 2026-12-25: Control said "I show you 11 miles southeast" to a pilot
talking about Entry East, and neither of them said southeast of what.
"""

import pytest

from airspace import bearing_distance
from brain import Phase
from test_main_flow import (C, FLIGHT, S, T, Auto, _from_field, _new_flight,
                            fly_to)

JOIN = next(s.say for s in FLIGHT if "to join via" in getattr(s, "say", ""))


@pytest.fixture
def inbound(airfield):
    """Eleven miles southeast of the field, turn read back."""
    sc = fly_to(airfield, JOIN)
    sc.say(JOIN, C)
    _from_field(115, 11, 2000.0, 80.0)(sc)
    return sc


def _numbers(sc, point):
    bearing, miles = bearing_distance(*point, sc.lat, sc.lon)
    return f"{sc.brain._cockpit_bearing(bearing) % 360:03.0f} for {miles:.0f}"


@pytest.mark.parametrize("call", [
    "Colt 1, 11 miles, southeast", "Colt 1, southeast, 11 miles",
    "Colt 1, 11 southeast", "Colt 1, position is 12 miles south east",
    "Colt 1, 11 miles southeast, 2000 feet", "11 miles to the southeast"])
def test_from_the_field(inbound, call):
    assert inbound.say(call, C) == "Colt 1-1, Control, roger."
    assert inbound.phase() == Phase.INBOUND


def test_from_the_entry_and_from_bulls(inbound):
    gate = inbound.airfield.gates["East"]
    _, miles = bearing_distance(*gate, inbound.lat, inbound.lon)
    assert "south of Entry East." in inbound.say(
        f"Colt 1, {miles:.0f} miles south", C)
    bulls = _numbers(inbound, inbound.brain.bullseye)
    assert bulls in inbound.say(f"Colt 1, {bulls}", C)


def test_nothing_fits(inbound):
    assert inbound.say("Colt 1, 30 miles north", C) == (
        "Colt 1-1, Control, I show you 11 miles southeast of Kutaisi.")


def test_the_challenge_names_its_reference(inbound):
    assert "11 miles southeast of Kutaisi. Confirm" in inbound.say(
        "Colt 1, north of Entry East", C)
    assert inbound.say("Colt 1, 11 miles southeast", C) == \
        "Colt 1-1, Control, roger."


def test_on_tower(inbound):
    inbound.say("Tower, Colt 1", T)
    _from_field(100, 9, 1500.0, 270.0)(inbound)
    assert "I show you 9 miles east of Kutaisi" in inbound.say(
        "Colt 1, 30 miles north", T)
    assert "say again" not in inbound.say("Colt 1, 9 miles southeast", T)
    assert "negative" not in inbound.say("Colt 1, 9 miles east", T)


def test_on_stingray_bulls_comes_first(airfield):
    sc = fly_to(airfield, next(s.say for s in FLIGHT
                               if "RTB" in getattr(s, "say", "")))
    bulls = _numbers(sc, sc.brain.bullseye)
    reply = sc.say(f"Colt 1, {bulls}", S)
    assert "roger" in reply or "radar contact" in reply


def _outbound(airfield, reply):
    """14 miles west, 6 beyond Exit West, after ATC said `reply`."""
    sc = _new_flight(airfield)
    for step in FLIGHT:
        if step.at is not None:
            step.at(sc)
        said = (getattr(sc.brain, step.check)("Colt 1-1", sc._track())
                if isinstance(step, Auto) else sc.say(step.say, step.to))
        if reply in (said or ""):
            _from_field(262, 14, 5000.0, 260.0)(sc)
            return sc
    raise AssertionError(reply)


@pytest.mark.parametrize("call", [
    "14 miles west", "6 miles west", "14 miles west, 5000 feet"])
def test_a_departure_checks_in_with_only_a_position(airfield, call):
    sc = _outbound(airfield, "contact Control on")
    assert sc.say(f"Control, Colt 1, {call}", C) == (
        "Colt 1-1, Control, radar contact, climb to Angels 12.")


@pytest.mark.parametrize("agency,reply,name", [
    (C, "climb to Angels", "Control"), (T, "cleared for takeoff", "Tower")])
def test_outbound_it_is_tried_against_the_exit(airfield, agency, reply, name):
    sc = _outbound(airfield, reply)
    phase = sc.phase()
    for call, answer in [
            ("14 miles west", "roger."),
            ("6 miles west", "roger, 6 miles west of Exit West."),
            ("30 miles north", "I show you 14 miles west of Kutaisi.")]:
        assert sc.say(f"Colt 1, {call}", agency) == f"Colt 1-1, {name}, {answer}"
        assert sc.phase() == phase


def test_outbound_after_the_push_the_push_comes_again(airfield):
    sc = _outbound(airfield, "contact Control on")
    assert "ontact Control on channel 8." in sc.say("Colt 1, 6 miles west", T)


def test_the_other_gate_is_tried_too(inbound):
    """Inbound via Entry East, but still counting from the exit they used."""
    _from_field(262, 14, 5000.0, 80.0)(inbound)
    assert inbound.say("Colt 1, 6 miles west", C) == (
        "Colt 1-1, Control, roger, 6 miles west of Exit West.")
