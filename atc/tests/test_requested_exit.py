"""The exit a pilot asks for is the exit they get, if the runway allows it."""

import pytest

from test_main_flow import FLIGHT, G, T, fly_to

NORTH = ("after departure turn right Exit North, 1500 ft or below. High "
         "terrain beyond the exit, expect immediate climb.")
READY = FLIGHT[2].say


@pytest.mark.parametrize("wish", [
    "single ship, Phantom, intention is to depart, exit north",
    "northern departure", "requesting departure to the north",
    "planning a north exit", "heading out to the north",
    "exit north if possible"])
def test_asked_for_at_check_in(airfield, wish):
    sc = fly_to(airfield, FLIGHT[0].say)
    sc.say(f"Ground, Colt 1, information Oscar, {wish}", G)
    sc.say(FLIGHT[1].say, G)
    assert sc.say(READY, G) == f"Colt 1-1, Ground, {NORTH}"


def test_the_ramp_is_not_an_exit(airfield):
    sc = fly_to(airfield, FLIGHT[0].say)
    sc.say("Ground, Colt 1, Ramp North departure, information Oscar", G)
    sc.say(FLIGHT[1].say, G)
    assert "Exit West" in sc.say(READY, G)


@pytest.mark.parametrize("wish", [
    "request exit north", "can we get exit north instead",
    "unable exit west, request exit north", "negative, we wanted exit north"])
@pytest.mark.parametrize("read_back", [False, True])
def test_changed_after_the_clearance(airfield, wish, read_back):
    sc = fly_to(airfield, FLIGHT[4 if read_back else 3].say)
    assert sc.say(f"Colt 1, {wish}", G) == f"Colt 1-1, Ground, {NORTH}"
    assert sc.say("After departure right turn Exit North, 1500 ft or below, "
                  "Colt 1", G).endswith("advise when ready for taxi.")
    assert "cleared taxi" in sc.say(FLIGHT[4].say, G)


def test_changed_while_taxiing_and_on_tower(airfield):
    sc = fly_to(airfield, FLIGHT[6].say)
    phase = sc.phase()
    assert NORTH in sc.say("Colt 1, request exit north", G)
    assert sc.phase() == phase
    sc = fly_to(airfield, FLIGHT[8].say)
    assert sc.say("Tower, Colt 1, request exit north", T) \
        == "Colt 1-1, Tower, Exit North approved."
    assert sc.say("Exit north, Colt 1", T) == ""
    assert "line up and wait" in sc.say(FLIGHT[8].say, T)
    assert sc.brain._pilot("Colt 1-1").exit_gate == "North"


def test_an_exit_the_runway_does_not_allow(airfield):
    sc = fly_to(airfield, READY)
    assert sc.say("Colt 1, ready to copy clearance, request exit east", G) == (
        "Colt 1-1, Ground, unable Exit East, after departure Exit West, "
        "1500 ft or below.")
    assert "readback correct" in sc.say(FLIGHT[3].say, G)
    assert sc.say("Colt 1, request exit east", G) == (
        "Colt 1-1, Ground, unable Exit East, runway 25 in use, Exit West as "
        "cleared.")


def test_a_wrong_readback_is_no_request(airfield):
    sc = fly_to(airfield, FLIGHT[3].say)
    assert "negative, Exit West" in sc.say(
        "After departure exit north, 1500 feet or below, Colt 1", G)
