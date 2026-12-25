"""Thanks, goodbyes, noise and unfinished calls never disturb the flight."""

import copy

import pytest

import smalltalk
from brain import Controller, Phase
from test_main_flow import FLIGHT, Auto, fly_to

CALLS = [step for step in FLIGHT if not isinstance(step, Auto)]
NOISE = ("Thank you for watching!", "Thank you.", "Bye.", "uh", "you",
         "Subtitles by the Amara.org community",
         "Please subscribe to my channel")


@pytest.mark.parametrize(("body", "addressed", "kind"), [
    *((text, False, "noise") for text in NOISE),
    # With a callsign a pilot really said something.
    ("thank you for watching", True, "thanks"),
    ("thank you", True, "thanks"),
    ("uh", True, "filler"),
    ("thanks for the great service today", False, "thanks"),
    ("thanks for the help, good night", False, "farewell"),
    ("have a good one", True, "farewell"),
    ("okay, thank you very much, goodbye", True, "farewell"),
    ("good morning", True, "greeting"),
    # Anything with content is left to the normal rules.
    ("thanks, request taxi", True, ""),
    ("thank you for the vector, runway in sight", True, ""),
    ("channel 7, good day", True, ""),
    ("roger, thank you", True, ""),
    ("on final", True, ""),
    ("", True, ""),
])
def test_classify(body, addressed, kind):
    assert smalltalk.classify(body, addressed=addressed) == kind


@pytest.mark.parametrize("text", NOISE + (
    "Colt 1, thank you", "Thanks for the help, Colt 1",
    "Colt 1, have a good one"))
@pytest.mark.parametrize("step", CALLS, ids=lambda step: step.say[:30])
def test_it_never_changes_the_flight(airfield, text, step):
    sc = fly_to(airfield, step.say)
    pilot = sc.brain._pilot("Colt 1-1")
    before = copy.deepcopy(pilot)

    reply = sc.say(text, step.to)

    assert pilot == before
    assert "say again" not in reply and "suggests" not in reply
    assert not sc.brain.take_unparsed_say_again()
    if text in NOISE or before.readback_pending:
        assert reply == ""
    else:
        assert "welcome" in reply or "good day" in reply


@pytest.mark.parametrize(("agency", "text", "reply"), [
    (Controller.GROUND, "Colt 1, thank you", "Colt 1-1, Ground, you're welcome."),
    (Controller.TOWER, "Good night, Colt 1", "Colt 1-1, Tower, good night."),
    (Controller.CONTROL, "Thanks, good day, Colt 1", "Colt 1-1, Control, good day."),
    (Controller.STINGRAY, "Colt 1, bye bye", "Colt 1-1, Stingray, good day."),
])
def test_every_agency_answers(brain, agency, text, reply):
    pilot = brain._pilot("Colt 1")
    pilot.last_controller = pilot.checked_in_at = agency.value
    assert brain.handle(text, controller=agency) == reply


def test_good_day_to_a_new_agency_is_a_checkin(brain):
    pilot = brain._pilot("Colt 1")
    pilot.last_controller = pilot.checked_in_at = "ground"
    assert brain.handle("Kutaisi Tower, good day, Colt 1",
                        controller=Controller.TOWER) == "Colt 1-1, Tower."
    assert pilot.checked_in_at == "tower"


def test_thanks_for_the_help_is_not_a_call_for_help(brain):
    reply = brain.handle("Ground, Colt 1, thanks for the help, request taxi",
                         controller=Controller.GROUND)
    assert "cleared taxi" in reply


def _at(brain, agency, phase=Phase.TAXI):
    pilot = brain._pilot("Colt 1")
    pilot.phase = phase
    pilot.last_controller = pilot.checked_in_at = agency.value
    return pilot


def test_unfinished_request_and_stand_by(brain):
    pilot = _at(brain, Controller.GROUND)
    pilot.readback_pending = True

    def say(text):
        return brain.handle(text, controller=Controller.GROUND)

    assert say("Colt 1, request...") == \
        "Colt 1-1, Ground, go ahead with your request."
    assert say("Colt 1, stand by") == ""
    assert pilot.readback_pending
    assert "Stingray" in say("Colt 1, request Stingray")


def test_a_call_we_cannot_understand_leaves_the_readback_owed(brain):
    pilot = _at(brain, Controller.GROUND)
    pilot.readback_pending = True
    reply = brain.handle("Colt 1, purple bicycle", controller=Controller.GROUND)
    assert "say again" in reply
    assert pilot.readback_pending


def test_plain_report_and_cut_off_sentence(brain):
    _at(brain, Controller.STINGRAY, Phase.STINGRAY)
    brain.remember_speaker("Pilot", "Colt 1")
    assert brain.handle("Colt 1, established on course",
                        controller=Controller.STINGRAY) \
        == "Colt 1-1, Stingray, roger."
    assert brain.handle("let's go to the", controller=Controller.STINGRAY,
                        speaker="Pilot") == ""
    assert not brain.take_unparsed_say_again()


@pytest.mark.parametrize(("clearance", "said", "missing"), [
    ("after departure Exit West, 1500 ft or below",
     "exit rest, 1500 or below", None),
    ("after departure Exit East, 1500 ft or below",
     "exit rest, 1500 or below", "Exit East"),
    ("cleared taxi Sierra and hold short runway 07",
     "see era, hold short runway zero seven", None),
    ("descend and maintain 5000 feet", "down to five thousand", None),
    ("descend and maintain 5000 feet", "down to six thousand",
     "altitude 5000 ft"),
    ("cleared taxi to Ramp East via Whiskey", "ramp beast via whiskey", None),
    ("cleared taxi to Ramp North via Whiskey", "via whiskey", None),
    # This used to pass as correct.
    ("cleared taxi to Ramp North via Whiskey", "ramp south via whiskey",
     "Ramp North"),
])
def test_misheard_readbacks(brain, clearance, said, missing):
    assert brain._readback_item(said, clearance) == missing


@pytest.mark.parametrize(("agency", "phase", "text", "expected"), [
    (Controller.GROUND, Phase.CLEARANCE,
     "we are good to roll out to the runway", "cleared taxi"),
    (Controller.GROUND, Phase.TAXI,
     "I'm here at the runway now, waiting for takeoff", "contact Tower"),
    (Controller.STINGRAY, Phase.STINGRAY,
     "I feel it's time for me to return to the base", "RTB"),
    (Controller.STINGRAY, Phase.STINGRAY,
     "it's time for me to go home", "RTB"),
])
def test_own_words(brain, agency, phase, text, expected):
    _at(brain, agency, phase)
    assert expected in brain.handle(f"Colt 1, {text}", controller=agency)
