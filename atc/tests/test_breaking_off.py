"""Leaving the plan: from every step a pilot must get an answer and a way home.

The flight is the scripted one of `test_main_flow.py`. Each test leaves it at
some step and then joins it again, word for word.
"""

import pytest

from test_main_flow import (FLIGHT, C, G, S, T, Auto, Phase, _final,
                            _new_flight, _ramp)


def _index(call: str) -> int:
    return next(n for n, step in enumerate(FLIGHT)
                if getattr(step, "say", "").startswith(call))


AIRBORNE = _index("Tower, Colt 1, airborne")
INBOUND = _index("Kutaisi Control, Colt 1, inbound")
ENTRY = _index("Tower, Colt 1, Entry East")
IN_SIGHT = _index("Tower, Colt 1, runway in sight")
FINAL = _index("Tower, Colt 1, on final")
VACATED = _index("Tower, Colt 1, runway vacated")


def _play(sc, steps):
    for step in steps:
        if step.at is not None:
            step.at(sc)
        if isinstance(step, Auto):
            said = step.check
            reply = getattr(sc.brain, step.check)("Colt 1-1", sc._track())
        else:
            said, reply = step.say, sc.say(step.say, step.to)
        assert (reply, sc.phase()) == (step.reply, step.phase), said


def _flown(airfield, count):
    """The flight after its first `count` steps."""
    sc = _new_flight(airfield)
    _play(sc, FLIGHT[:count])
    return sc


GOING_HOME = ["Colt 1, bingo fuel, returning to base",
              "Colt 1, we have a problem, returning to land", "Colt 1, RTB"]


@pytest.mark.parametrize("words", GOING_HOME)
@pytest.mark.parametrize("number", range(AIRBORNE + 1, INBOUND + 1))
def test_going_home_early_joins_the_normal_arrival(airfield, words, number):
    sc = _flown(airfield, number + 1)
    step = FLIGHT[number]
    agency = (T if step.reply.startswith("Colt 1-1, Tower") else
              S if step.phase == Phase.STINGRAY else C)
    reply = sc.say(words, agency)
    # Silence only when Stingray has already said "copy, RTB".
    assert reply or "RTB" in step.reply
    assert "say again" not in reply
    _play(sc, FLIGHT[INBOUND:])


@pytest.mark.parametrize("words", GOING_HOME)
def test_going_home_right_after_takeoff_stays_with_tower(airfield, words):
    sc = _flown(airfield, AIRBORNE + 1)
    assert sc.say(words, T) == "Colt 1-1, Tower, report runway in sight."
    _play(sc, FLIGHT[IN_SIGHT:])


@pytest.mark.parametrize("words", GOING_HOME)
@pytest.mark.parametrize("number", range(ENTRY, VACATED))
def test_an_arrival_saying_so_again_changes_nothing(airfield, words, number):
    sc = _flown(airfield, number + 1)
    assert sc.say(words, T) == "Colt 1-1, Tower, roger."
    _play(sc, FLIGHT[number + 1:])


@pytest.mark.parametrize("number", range(IN_SIGHT, VACATED))
def test_go_around_then_land(airfield, number):
    sc = _flown(airfield, number + 1)
    assert "rejoin left downwind" in sc.say("Colt 1, going around", T)
    assert sc.say("Colt 1, runway in sight", T) == \
        "Colt 1-1, Tower, continue circuit, report on final."
    _play(sc, FLIGHT[FINAL:])


@pytest.mark.parametrize("number", range(IN_SIGHT, VACATED))
def test_touch_and_go_then_land(airfield, number):
    sc = _flown(airfield, number + 1)
    assert "cleared touch and go" in sc.say("Colt 1, request touch and go", T)
    _final(sc)
    assert sc.say("Colt 1, on the go", T)
    _play(sc, FLIGHT[FINAL:])


def test_aborted_takeoff_can_taxi_back(airfield):
    sc = _flown(airfield, AIRBORNE)
    assert "cancelled" in sc.say("Tower, Colt 1, aborting takeoff", T)
    _ramp(sc)  # clear of the runway
    _play(sc, FLIGHT[VACATED:])


@pytest.mark.parametrize("number", range(_index("Ground, Colt 1, requesting "
                                               "taxi"), AIRBORNE - 3))
def test_back_to_parking_before_departure(airfield, number):
    sc = _flown(airfield, number + 1)
    for _ in range(2):  # asking twice must not become taxi to the runway
        assert sc.say("Ground, Colt 1, request taxi back to parking", G) == \
            "Colt 1-1, Ground, cleared taxi to Ramp South via Whiskey."


@pytest.mark.parametrize("number", range(len(FLIGHT) - 1))
def test_reset_starts_a_new_flight_from_anywhere(airfield, number):
    sc = _flown(airfield, number + 1)
    sc.say("Colt 1, reset", G)
    sc.brain._next_departure_climb_angels = 12
    _play(sc, FLIGHT)
