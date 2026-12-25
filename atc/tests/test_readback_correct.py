"""When ATC says "readback correct": two deliberate deviations from the MA SOP.

Debrief 2026-12-25, 18:13: a right readback of the departure clearance got no
answer, so the crew read it all back once more, and again got none.
"""

import pytest

import brain as brain_module
from test_main_flow import C, FLIGHT, G, T, fly_to


def _say(words):
    return next(s.say for s in FLIGHT if words in getattr(s, "say", ""))


DEPARTURE, TAXI = _say("After departure"), _say("Cleared taxi")


def test_the_departure_clearance_is_confirmed(airfield):
    sc = fly_to(airfield, DEPARTURE)
    sc.brain._pilot("Colt 1-1").last_clearance = (
        "Colt 1-1, Ground, after departure turn right Exit North, 1500 ft or "
        "below. High terrain beyond the exit, expect immediate climb.")
    assert sc.say("After departure, right turn to exit north, 1500 feet or "
                  "below, and caution to rain", G) == (
        "Colt 1-1, Ground, readback correct, advise when ready for taxi.")


@pytest.mark.parametrize("call,agency", [
    (TAXI, G), (_say("Climbing to"), C), (_say("Descend to 5000"), C),
    (_say("Cleared left overhead"), T), (_say("Cleared to land"), T)])
def test_the_same_readback_twice_is_confirmed(airfield, call, agency):
    sc = fly_to(airfield, call)
    assert sc.say(call, agency) == ""
    phase = sc.phase()
    name = agency.value.title()
    for _ in range(2):
        assert sc.say(call, agency) == f"Colt 1-1, {name}, readback correct."
        assert sc.phase() == phase


def test_a_wrong_second_readback_is_not_confirmed(airfield):
    sc = fly_to(airfield, TAXI)
    sc.say(TAXI, G)
    assert "readback correct" not in (
        sc.say("Cleared taxi Sierra Echo, hold short runway 07, Colt 1", G)
        or "")


def test_other_calls_and_a_late_repeat_are_not_a_second_readback(
        airfield, monkeypatch):
    call = _say("Cleared left overhead")
    sc = fly_to(airfield, call)
    sc.say(call, T)
    assert not sc.say("Colt 1, in the break", T)
    now = brain_module.time.monotonic()
    monkeypatch.setattr(brain_module.time, "monotonic", lambda: now + 90)
    assert not sc.say(call, T)
