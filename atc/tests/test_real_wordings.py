"""What real pilots said, put into the scripted flight at the matching point.

Older debriefs do not hold the pilot's full state, so a replay of the log can
look wrong when the bot is right. Here only the words come from the log. The
situation is the SOP flight of `test_main_flow.py`, stopped just before a call,
which makes the state exact.

Wording that means the same as an SOP call belongs in `also` in
`test_main_flow.py`. This file is for everything else a pilot may say there.
"""

import pytest


from test_main_flow import FLIGHT, C, G, S, T, _from_field, fly_to

CHECK_IN = FLIGHT[0].say
COPY_INFO = "Runway 25 in use, QNH 2992, Colt 1"
TAXI_READBACK = "Cleared taxi Sierra Echo and hold short runway 25, Colt 1"
DEPARTURE = "Tower, Colt 1, at runway 25, ready for departure"
AIRBORNE_CALL = "Control, Colt 1, at 1500 ft"
CLIMB_READBACK = "Climbing to Angels 12, Colt 1"
BULLSEYE = "Stingray, Colt 1, bullseye 065 for 40, Angels 12, as fragged"
JOIN_READBACK = "Left heading 260 to join via Entry East, Colt 1"
DESCENT_READBACK = "Descend to 5000 feet, Colt 1"
ENTRY = "Tower, Colt 1, Entry East"
IN_SIGHT = "Tower, Colt 1, runway in sight"
TO_PARKING = "Ground, Colt 1, requesting taxi to parking"


@pytest.mark.parametrize("before,agency,said,reply", [
    # The wrong frequency: say who is listening and where to find the other.
    (CHECK_IN, G, "Kutaisi Tower, Colt one one",
     "this is Ground. Tower is on channel 7."),
    (AIRBORNE_CALL, C, "Stingray, Colt one one",
     "this is Control. Stingray is on channel 3."),
    # Handed to Control, but still on Tower.
    (AIRBORNE_CALL, T, "Kutaisi Tower, Colt one one, at exit west",
     "contact Control on channel 8."),
    (COPY_INFO, G, "Colt one one, two, Niner, Niner two, copy, request clear.",
     "after departure"),
    (CLIMB_READBACK, C, "what's my assigned altitude", "climb to Angels 12."),
    (JOIN_READBACK, C, "what's my assigned altitude", "no altitude assigned."),
    (TO_PARKING, G, "Ground, Colt one one, can I get a number?",
     "no radar picture."),
    (TO_PARKING, G, "Yeah, this is Colt one one requesting a number",
     "no radar picture."),
    (DESCENT_READBACK, C, "what altitude was that", "maintain 5000 feet."),
    (BULLSEYE, S, "Colt 1, requesting training", "training task: proceed"),
    (BULLSEYE, S, "Stingray, Colt one, request, task", "training task: proceed"),
    (BULLSEYE, S, "Staying right, Colt one.", "Colt 1-1, Stingray."),
    # "Marking bulls" heard as "marking goes", and a jet that wants to climb.
    (AIRBORNE_CALL, C, "Colt one one, marking goes 266, 4, 41, request "
     "elevator.", "negative. I show you bullseye"),
    (AIRBORNE_CALL, C, "Control, Colt one one, request elevation",
     "climb to Angels 12."),
    # No reference, but it only fits when measured from the field.
    (BULLSEYE, S, "Colt one, marking 076 for 36, angels twelve",
     "radar contact."),
    (BULLSEYE, S, "Colt 1, I want to report a bandit", "roger."),
    # On the way to the target, however it is said.
    (BULLSEYE, S, "Colt 1, outbound to Romeo 82", "roger."),
    (BULLSEYE, S, "Colt 1, outbound to the range", "roger."),
    (BULLSEYE, S, "Colt 1, outbound for bombing run", "roger."),
    (BULLSEYE, S, "Colt 1, outbound", "roger."),
    (BULLSEYE, S, "Colt 1, continuing outbound", "roger."),
    (BULLSEYE, S, "Colt 1, going to Romeo 82", "roger."),
    (BULLSEYE, S, "Colt 1, heading out to the range", "roger."),
    (BULLSEYE, S, "Colt 1, continuing to target", "roger."),
    # Going home still wins.
    (BULLSEYE, S, "Colt 1, off the range, RTB", "copy, RTB."),
    (BULLSEYE, S, "Colt 1, inbound", "contact Kutaisi Control on channel 8."),
    (JOIN_READBACK, C, "zero six five, for entry east, Colt one one.",
     "negative, heading 260."),
    (JOIN_READBACK, C, "260, entry west, Colt one", "negative, Entry East."),
    (DEPARTURE, T, "Tower, Colt one, say runway in use", "runway 25 in use."),
    (IN_SIGHT, T, "Colt one, what's the active runway", "runway 25 in use."),
    (TO_PARKING, G, "Colt one wants to report a snitch.", "roger."),
])
def test_understood(airfield, before, agency, said, reply):
    assert reply in fly_to(airfield, before).say(said, agency)


@pytest.mark.parametrize("before,agency,said", [
    (IN_SIGHT, T, "yeah"),
    (BULLSEYE, S, "Yes, okay."),
    (TO_PARKING, G, "that's right"),
    ("Tower, Colt 1, runway vacated", T, "Colt one, vacating, vacating right"),
])
def test_a_short_answer_gets_no_say_again(airfield, before, agency, said):
    sc = fly_to(airfield, before)
    phase = sc.phase()
    assert sc.say(said, agency) == ""
    assert sc.phase() == phase


def test_holding_short_is_enough_without_the_route_readback(airfield):
    sc = fly_to(airfield, TAXI_READBACK)
    sc.at_threshold()
    assert sc.say("Colt one one, holding short, runway two five", G) == \
        "Colt 1-1, Ground, contact Tower on channel 7."


@pytest.mark.parametrize("said", ["position is correct",
                                  "that position is correct, Colt one"])
def test_confirming_a_challenged_position(airfield, said):
    sc = fly_to(airfield, BULLSEYE)
    assert "Confirm your position" in sc.say("Colt one, bulls 270 for 90", S)
    assert sc.say(said, S) == "Colt 1-1, Stingray, roger."


def test_almost_at_the_entry_is_checked_against_radar(airfield):
    sc = fly_to(airfield, ENTRY)
    _from_field(83, 12, 1500.0, 250.0)(sc)
    assert sc.say("Control, Colt one, almost at entry, east", C) == \
        "Colt 1-1, Control, roger."
    _from_field(83, 30, 5000.0, 250.0)(sc)
    assert "Confirm your position" in sc.say(
        "Control, Colt one, almost at entry, east", C)


@pytest.mark.parametrize("words", ["say again", "say it again",
                                   "say that again", "come again"])
@pytest.mark.parametrize("before,agency,reply", [
    (CLIMB_READBACK, C, "climb to Angels 12."),
    (JOIN_READBACK, C, "turn left heading 260 to join via Entry East."),
    (DESCENT_READBACK, C, "descend and maintain 5000 feet."),
    (BULLSEYE, S, "Colt 1-1, Stingray."),
    (IN_SIGHT, T, "report runway in sight."),
])
def test_say_again_repeats_the_latest_from_this_agency(
        airfield, words, before, agency, reply):
    assert fly_to(airfield, before).say(
        f"Colt one, {words}", agency).endswith(reply)


def test_an_old_takeoff_clearance_is_never_repeated(airfield):
    """It was: to a pilot climbing with Control, and to an arrival on Tower."""
    airborne = False
    for step in FLIGHT:
        if step.reply.startswith("Colt 1-1, Tower, contact Control"):
            airborne = True
        if not airborne or not hasattr(step, "say"):
            continue
        for agency in (G, T, C, S):
            reply = fly_to(airfield, step.say).say("Colt 1, say again", agency)
            assert "takeoff" not in reply, (step.say, agency)
    assert airborne


def test_say_again_never_repeats_another_agency(airfield):
    """Ground must not answer with Tower's landing clearance."""
    names = {G: "Ground", T: "Tower", C: "Control", S: "Stingray"}
    for step in FLIGHT:
        if not hasattr(step, "say"):
            continue
        for agency, name in names.items():
            reply = fly_to(airfield, step.say).say("Colt 1, say again", agency)
            assert reply.startswith(f"Colt 1-1, {name}"), (step.say, reply)


def test_taxi_out_again_right_after_landing_must_name_the_runway(airfield):
    sc = fly_to(airfield, TO_PARKING)
    assert "hold short runway 25" in sc.say(
        "Ground, Colt 1, request taxi to runway 25 for departure", G)
