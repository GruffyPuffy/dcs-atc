"""Combat talk: ATC must stay out of the way, and AWACS must help.

The words are the Master Arms brevity list. The situations are the scripted SOP
flight of `test_main_flow.py`, stopped where the pilot is on that frequency.
"""

import dataclasses
import re

import pytest

import combat
from brain import Phase
from flights import SHOUTS, TACTICAL_SHOUTS
from scenario import live_unit
from sky import Sky
from test_main_flow import FLIGHT, C, Call, G, S, T, fly_to

RTB = "Stingray, Colt 1, Miller Time, requesting RTB"
CHECK_IN = "Stingray, Colt 1"
CLIMB_READBACK = "Climbing to Angels 12, Colt 1"
JOIN_READBACK = "Left heading 260 to join via Entry East, Colt 1"
IN_SIGHT = "Tower, Colt 1, runway in sight"
TAXI = "Ground, Colt 1, requesting taxi"

# Who the pilot last talked to, and what was said, may change, and any speech
# stops the reminder of a readback. Nothing else.
BOOKKEEPING = {"last_reply", "stingray_service_reply", "last_controller",
               "checked_in_at", "readback_reminder_expected",
               "readback_reminder_deadline"}


def state(sc):
    return {key: value for key, value in dataclasses.asdict(
        sc.brain._pilot("Colt 1-1")).items() if key not in BOOKKEEPING}


def on_stingray(airfield, *units):
    """On the tactical leg; units are (name, bearing, miles, side, heading)."""
    sc = fly_to(airfield, RTB)
    sc.heading = 0.0  # as the live unit; the way out was drawn by lot
    sc._traffic[:] = [live_unit(sc, "Colt11", 0, 0, 12000.0, heading=0.0)] + [
        live_unit(sc, name, bearing, miles, 20000.0, side=side,
                  heading=heading, kind="MiG-29S" if side == 1 else "F-16C_50")
        for name, bearing, miles, side, heading in units]
    return sc


BANDIT = ("Bandit", 0, 40, 1, 180)
FORD = ("Ford21", 90, 10, 2, 0)


@pytest.mark.parametrize("said", SHOUTS + TACTICAL_SHOUTS)
def test_a_fight_never_moves_the_flight(airfield, said):
    sc = on_stingray(airfield, BANDIT, FORD)
    before = state(sc)
    reply = sc.say(f"Colt 1, {said}", S)
    assert state(sc) == before
    assert reply == "" or not re.search("say again|contact Control", reply)


@pytest.mark.parametrize("said", SHOUTS)
@pytest.mark.parametrize("at,agency", [
    (TAXI, G), (CLIMB_READBACK, C), (JOIN_READBACK, C), (IN_SIGHT, T)])
def test_on_any_other_frequency_it_is_ignored(airfield, at, agency, said):
    sc = fly_to(airfield, at)
    before = state(sc)
    assert sc.say(f"Colt 1, {said}", agency) == ""
    assert state(sc) == before


@pytest.mark.parametrize("said", [
    "Colt 1, fox 3", "Fox three", "Two, fox three", "Colt 1-2, fox 3",
    "Colt one, box three", "Colt 1, foxtrot two", "Colt 1, pit bull",
    "Colt 1, commit group bullseye 030 for 40", "Colt 1, defending SA-6",
    "Colt 1, tally two bandits, 2 o'clock low", "Colt 1, off target, going cold",
    "Colt 1, buddy spike, bullseye 065 for 40, angels 12", "Colt 1, hot",
    "Colt 1, laser on", "Colt 1, picture clean", "Colt 1, music on",
    "Colt 1, nails Flanker 020", "Colt 1, two rifles away", "Colt 1, pickle",
    "Tally", "Missile! Missile! Break right!"])
def test_talk_within_the_flight_gets_no_answer(airfield, said):
    assert on_stingray(airfield, BANDIT, FORD).say(said, S) == ""


@pytest.mark.parametrize("step", [s for s in FLIGHT if isinstance(s, Call)],
                         ids=lambda step: step.say[:40])
def test_no_sop_call_is_taken_for_combat(airfield, step):
    sc = fly_to(airfield, step.say)
    for wording in (step.say, *step.also):
        assert sc.brain._combat_call(wording, step.to, "Colt 1-1") is None


@pytest.mark.parametrize("said,reply", [
    # Somebody else's radar locks the pilot: whose can it be?
    ("Colt 1, spiked", "spike is hostile, bearing 347, 40 miles, Angels 20, "
                       "hot, single."),
    ("Colt 1, spiked 12 o'clock", "spike is hostile, bearing 347"),
    ("Colt 1, spike 077", "friendly on that bearing, 10 miles."),
    ("Colt 1, spike 180", "no aircraft on that bearing, possible ground "
                          "threat."),
    # A contact to identify, however its place is given.
    ("Colt 1, bogey, 12 o'clock, 40 miles", "hostile."),
    ("Colt 1, contact 347 for 40, 20 thousand", "hostile."),
    ("Colt 1, two bogeys, bearing 347, 40 miles", "hostile."),
    ("Colt 1, bogey, 3 o'clock high", "friendly."),
    ("Colt 1, bogey, 9 o'clock", "clean."),
    ("Colt 1, bandit bullseye 200 for 80", "clean."),
    ("Colt 1, bogey in sight", "say the position: Bulls bearing and range, or "
                               "o'clock."),
    ("Colt 1, raygun 077", "friendly."),
    # Trouble.
    ("Colt 1, bandit on my six", "bearing 347, 40 miles, Angels 20, hot, "
                                 "single."),
    ("Colt 1, I'm hit", "copy hit. Kutaisi, heading 256, 36 miles."),
    ("Colt 1, ejecting", "copy, marking your position."),
    # The end of the fight.
    ("Colt 1, splash one", "Stingray, roger."),
    ("Colt 1, knock it off", "Stingray, roger."),
    ("Colt 1, winchester fox three", "Stingray, roger."),
    ("Colt 1, cleared to engage?", "follow the briefed rules of engagement."),
    ("Colt 1, request BRAA", "bearing 347, 40 miles"),
    ("Colt 1, say threats", "1 group."),
])
def test_what_awacs_answers(airfield, said, reply):
    sc = on_stingray(airfield, BANDIT, FORD)
    before = state(sc)
    assert reply in sc.say(said, S)
    assert state(sc) == before


@pytest.mark.parametrize("said", [
    "Colt 1, winchester", "Colt 1, winchester, RTB", "Colt 1, bugout",
    "Colt 1, bugging out", "Colt 1, joker", "Colt 1, bingo",
    "Colt 1, splash one, RTB", "Colt 1, I'm hit, returning to base"])
def test_going_home_is_still_heard_first(airfield, said):
    assert "copy, RTB" in on_stingray(airfield, BANDIT).say(said, S)


def test_the_answer_can_be_repeated_and_asked_for_again(airfield):
    sc = on_stingray(airfield, BANDIT)
    told = sc.say("Colt 1, spiked", S)
    assert sc.say("Colt 1, 347, 40 miles", S) == ""
    assert sc.say("Colt 1, say again", S) == told


def test_shouting_in_a_fight_is_not_answered_with_say_again(airfield):
    sc = on_stingray(airfield, BANDIT)
    shouting = "He's right behind me!"
    assert "say again" in sc.say(shouting, S)
    sc.say("Colt 1, engaging", S)
    assert sc.say(shouting, S) == ""
    # A call to Stingray by name still gets an answer.
    assert "say again" in sc.say("Stingray, Colt 1, bla bla", S)


def test_need_help_is_the_trainer_unless_there_is_a_fight(airfield):
    sc = on_stingray(airfield, BANDIT)
    assert "you are with Stingray" in sc.say("Colt 1, need help", S)
    sc.say("Colt 1, defending", S)
    assert "bearing 347" in sc.say("Colt 1, need help", S)


def test_the_wrong_radio_on_the_tactical_leg(airfield):
    """Going hot on Control's frequency is not a request to come home."""
    sc = on_stingray(airfield, BANDIT)
    assert sc.say("Colt 1, going hot", C) == ""
    assert sc.phase() == Phase.STINGRAY
    sc.say("Control, Colt 1", C)
    assert sc.phase() == Phase.INBOUND


def test_the_first_call_to_stingray_can_be_a_shout(airfield):
    sc = fly_to(airfield, CHECK_IN)
    assert sc.say("Colt 1, fox three", S) == ""
    assert sc.phase() == Phase.STINGRAY


def test_a_shout_leaves_an_owed_readback_owed(airfield):
    sc = fly_to(airfield, JOIN_READBACK)
    assert sc.say("Missile! Missile!", C) == ""
    assert "descend" in sc.say(JOIN_READBACK, C)


def test_without_a_radar_picture_a_fighting_pilot_is_left_alone(airfield):
    sc = fly_to(airfield, RTB)
    sc._traffic[:] = []
    assert sc.say("Colt 1, spiked", S) == ""


# ---- AWACS on its own: the threat call ----

def threat(sc, name="Colt 1-1"):
    return sc.brain.check_threat(name, sc._track(), sc._traffic, "Pilot")


@pytest.mark.parametrize("unit,called", [
    (("Bandit", 0, 34, 1, 180), True),
    (("Bandit", 0, 40, 1, 180), False),   # not close yet
    (("Bandit", 0, 30, 1, 0), False),     # flying away
    (("Bandit", 0, 14, 1, 0), True),      # but this is close
    (("Ford21", 0, 14, 2, 180), False),
    (("Airliner", 0, 14, 0, 180), False),
])
def test_an_enemy_that_comes_close_is_called_out(airfield, unit, called):
    said = threat(on_stingray(airfield, unit))
    assert bool(said) == called
    if called:
        assert said.startswith("Colt 1-1, Stingray, threat, bearing 347, ")


def test_a_threat_is_called_once_and_again_when_it_comes_back(airfield):
    sc = on_stingray(airfield, ("Bandit", 0, 30, 1, 180))
    assert threat(sc)
    assert threat(sc) is None
    sc._traffic[1].lat += 1  # 60 miles further away
    assert threat(sc) is None
    sc._traffic[1].lat -= 1
    assert threat(sc)


def test_no_threat_call_to_who_knows_already(airfield):
    near = ("Bandit", 0, 30, 1, 180)
    for known in ("Colt 1, bogey dope", "Colt 1, fox three"):
        sc = on_stingray(airfield, near)
        sc.say(known, S)
        assert threat(sc) is None, known


def test_one_threat_call_for_a_whole_flight(airfield):
    sc = on_stingray(airfield, ("Bandit", 0, 30, 1, 180))
    wingman = sc.brain._pilot("Colt 1-2")
    wingman.phase, wingman.last_controller = Phase.STINGRAY, "stingray"
    assert threat(sc)
    assert threat(sc, "Colt 1-2") is None


def test_no_threat_call_off_the_tactical_leg(airfield):
    sc = fly_to(airfield, JOIN_READBACK)
    sc._traffic[:] = [live_unit(sc, "Bandit", 0, 20, 20000.0, side=1)]
    assert threat(sc) is None


def test_the_threat_call_goes_out_on_stingrays_frequency(airfield, monkeypatch):
    sky = Sky(airfield, monkeypatch)
    colt = sky.pilots[0]
    colt.lat, colt.lon = colt.from_field(90, 50)
    colt.alt, colt.speed = 20000, 400
    sky.tick()
    colt.say("Stingray, Colt 1", S)
    sky.state.ai = [live_unit(colt, "Bandit", 0, 30, 20000.0, side=1)]
    sky.tick()
    assert [(h.agency, "threat" in h.text) for h in sky.heard[1:]] == [(S, True)]


@pytest.mark.parametrize("said,tactical,kind", [
    ("foxtrot, two five", False, None),        # a taxiway
    ("clear of runway 25, good chute", False, None),
    ("going down to 5000 feet", True, None),
    ("breaking left", False, None),            # the overhead break
    ("right away", True, None),
    ("got it", True, None),
    ("contact tower on channel 7", True, None),
    ("where is ford 2, engaging", True, None),
    ("gear down", True, None),
])
def test_ordinary_words_are_not_combat(said, tactical, kind):
    call = combat.parse(said, tactical)
    assert (call.kind if call else None) == kind
