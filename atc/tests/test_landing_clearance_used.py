"""A landing clearance is used once, and stray words on final keep it."""

import pytest

from brain import Phase
from test_main_flow import FLIGHT, T, _final, fly_to


@pytest.fixture
def cleared(airfield):
    call = next(s.say for s in FLIGHT
                if getattr(s, "say", "").lower().startswith("runway 25, cleared")
                or "cleared to land" in getattr(s, "say", "").lower())
    sc = fly_to(airfield, call)
    _final(sc)
    sc.say(call, T)
    return sc


def test_asked_after_the_landing(cleared):
    ask = "Colt 1, am I cleared to land"
    assert "affirm" in cleared.say(ask, T)
    cleared.brain.check_landing_handoff("Colt 1-1", True, rollout=True)
    assert "negative, you have landed" in cleared.say(ask, T)


@pytest.mark.parametrize("call", [
    "there others inbound, Colt 1", "Colt 1, inbound", "Colt 1, landing"])
def test_a_stray_inbound_keeps_the_clearance(cleared, call):
    assert "join" not in (cleared.say(call, T) or "")
    pilot = cleared.brain._pilot("Colt 1-1")
    assert pilot.phase == Phase.LANDING and pilot.cleared_landing
