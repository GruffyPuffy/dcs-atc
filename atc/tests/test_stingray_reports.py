"""What a pilot reports to Stingray besides the SOP calls.

The situation is the SOP flight just after the bullseye call, on Stingray and
in the air. None of these may move the flight, unless the pilot goes home.
"""

import pytest

from brain import Phase
from test_main_flow import S, fly_to
from test_real_wordings import BULLSEYE


@pytest.fixture
def flight(airfield):
    """In the air on Stingray, after the check-in and the bullseye call."""
    sc = fly_to(airfield, BULLSEYE)
    sc.say(BULLSEYE, S)
    return sc


def say(flight, call):
    reply = flight.say(f"Stingray, Colt 1, {call}", S)
    return flight.brain._pilot("Colt 1-1"), reply or ""


@pytest.mark.parametrize("call", [
    "ingressing", "at the IP", "IP inbound", "on target", "over the target",
    "commencing bombing run", "bombs on target", "bombing complete",
    "one more pass", "mission complete", "training complete",
    "entering the range", "exiting the range", "range is hot",
    "joining the tanker", "on the boom", "in the basket",
    "refueling complete", "off the tanker",
    "ops normal", "two bombs remaining", "4000 pounds remaining",
    "holding at Romeo 82", "at waypoint two", "Angels 20", "turning north",
    "convoy spotted", "SAM site spotted near Romeo 82", "taking ground fire",
    "ground targets at Bulls 090 for 30", "convoy at Bulls 090 for 30",
    "battle damage, two tanks destroyed", "BDA two tanks destroyed",
    "aborting", "abort", "we're aborting the attack", "aborting mission",
    "going off frequency", "back on frequency",
])
def test_a_report_is_heard_and_the_flight_goes_on(flight, call):
    pilot, reply = say(flight, call)
    assert reply == "Colt 1-1, Stingray, roger."
    assert pilot.phase == Phase.STINGRAY
    assert not pilot.pending_handoff_to and not pilot.rtb_requested


@pytest.mark.parametrize("call", [
    "coming home", "back to base", "heading back", "we're done, heading back",
    "mission complete, RTB", "mission complete, coming home",
    "aborting, RTB", "bombing complete, returning to base",
])
def test_going_home_always_wins(flight, call):
    pilot, reply = say(flight, call)
    assert reply == "Colt 1-1, Stingray, copy, RTB."
    assert pilot.rtb_requested


@pytest.mark.parametrize("call", [
    "heading back to the range", "not coming home yet",
])
def test_not_going_home(flight, call):
    assert not say(flight, call)[0].rtb_requested


@pytest.mark.parametrize("call", [
    "we are lost", "I'm lost", "hydraulic failure", "radar is out",
    "we have a problem", "request divert",
])
def test_trouble_gets_the_way_home(flight, call):
    pilot, reply = say(flight, call)
    assert "Kutaisi, heading" in reply
    assert pilot.phase == Phase.STINGRAY and not pilot.rtb_requested


@pytest.mark.parametrize("call", [
    "request Angels 20", "request higher", "request another pass",
])
def test_stingray_approves_a_wish(flight, call):
    assert say(flight, call)[1] == "Colt 1-1, Stingray, approved."


@pytest.mark.parametrize("call", ["where is bullseye", "request bullseye"])
def test_the_way_to_bullseye(flight, call):
    assert "Bulls, heading" in say(flight, call)[1]


@pytest.mark.parametrize("call", ["we are hit", "we have damage",
                                  "battle damage"])
def test_a_pilot_who_is_hit_is_still_helped(flight, call):
    assert "copy hit" in say(flight, call)[1]


def test_aborting_drops_a_training_task_but_not_the_flight(flight):
    pilot, _reply = say(flight, "request training tasking")
    assert pilot.stingray_training_tasks
    pilot, reply = say(flight, "aborting")
    assert "training task cancelled" in reply
    assert pilot.phase == Phase.STINGRAY


def test_no_roger_in_the_middle_of_a_fight(flight):
    say(flight, "fox three")
    assert say(flight, "turning north")[1] == ""
