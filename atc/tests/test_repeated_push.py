"""A pilot who was sent to another channel and still talks here.

Whoever we hear is on this channel, so every agency gives its push again
(debrief 2026-12-25: only some of them did, others said "say again").
"""

import copy

import pytest

from brain import Phase
from test_main_flow import C, FLIGHT, G, T, Auto, _new_flight

PUSHES = [
    (G, "Tower on channel 7"), (T, "Control on channel 8"),
    (C, "Stingray on channel 3"), (T, "Ground on channel 6")]


def _pushed(airfield, agency, push):
    """The scripted flight, right after `agency` gave `push`."""
    sc = _new_flight(airfield)
    for step in FLIGHT:
        if step.at is not None:
            step.at(sc)
        if isinstance(step, Auto):
            reply = getattr(sc.brain, step.check)("Colt 1-1", sc._track())
        else:
            reply = sc.say(step.say, step.to)
        if push in (reply or ""):
            return sc
    raise AssertionError(push)


@pytest.fixture(params=PUSHES, ids=lambda p: p[1])
def pushed(request, airfield):
    agency, push = request.param
    return _pushed(airfield, agency, push), agency, push


@pytest.mark.parametrize("call", [
    "{agency}, Colt 1", "Colt 1, ready", "Colt 1, flibber the gromit",
    "Colt 1, 1400 feet", "Colt 1, copy"])
def test_the_push_comes_again(pushed, call):
    sc, agency, push = pushed
    phase = sc.phase()
    reply = sc.say(call.format(agency=agency.value.title()), agency)
    assert reply == f"Colt 1-1, {agency.value.title()}, contact {push}."
    assert sc.phase() == phase
    assert not sc.brain.take_unparsed_say_again()  # nothing for the LLM


def test_a_question_is_answered_first(pushed):
    sc, agency, push = pushed
    reply = sc.say("Colt 1, wind check", agency)
    assert "wind calm. Contact " + push in reply
    assert sc.say("Colt 1, say again", agency) == reply


def test_the_readback_stays_silent(pushed):
    sc, agency, push = pushed
    name, number = push.split()[0], push.split()[-1]
    said = [f"{name} on {number}, Colt 1", f"Channel {number}, Colt 1"]
    if agency != G:  # Ground answers any call from the holding point
        said.append(f"{name} on channel, Colt 1")
    for words in said:
        assert not copy.deepcopy(sc).say(words, agency), words


def test_landed_and_still_on_tower(airfield):
    sc = _pushed(airfield, T, "Ground on channel 6")
    for call in ("Colt 1, vacated runway 25, request taxi", "Colt 1, ready"):
        assert sc.say(call, T) == "Colt 1-1, Tower, contact Ground on channel 6."
        assert sc.phase() == Phase.TAXI


def test_going_home_instead_forgets_the_push(airfield):
    sc = _pushed(airfield, C, "Stingray on channel 3")
    assert "to join via" in sc.say("Colt 1, inbound for landing", C)
    assert sc.brain._pilot("Colt 1-1").pending_handoff_to == ""
