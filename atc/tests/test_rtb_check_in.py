"""Back on Control after the RTB: first the turn, then the descent.

Debrief 2026-12-25: a pilot said only "Control, Adder one" and waited. Control
waited too, then sent them down to 7000 ft and gave the turn after that.
"""

import threading

import pytest

import brain as brain_module
from test_main_flow import C, _from_field, fly_to
from workers import UNHEARD, ControllerWorker, SharedState

INBOUND = "Kutaisi Control, Colt 1, inbound 35 miles east at Angels 12"
HELLO = "Colt 1-1, Control."


@pytest.fixture
def clock(monkeypatch):
    now = [5000.0]
    monkeypatch.setattr(brain_module.time, "monotonic", lambda: now[0])
    return now


@pytest.fixture
def home(airfield, clock):
    """South of the field over high ground, just answered by Control."""
    sc = fly_to(airfield, INBOUND)
    _from_field(170, 12, 12000.0, 90.0)(sc)
    assert sc.say("Kutaisi Control, Colt 1", C) == HELLO
    return sc


def _radar(sc):
    return sc.brain.check_arrival_descent("Colt 1-1", sc._track())


def test_a_silent_pilot_gets_the_turn_and_then_the_descent(home, clock):
    clock[0] += 9
    assert _radar(home) is None
    clock[0] += 2
    join = _radar(home)
    assert "radar contact, turn left heading" in join
    assert "to join via Entry East" in join and "descend" not in join
    assert _radar(home) is None  # not before the readback
    heading = home.brain._pilot("Colt 1-1").arrival_join_heading
    assert "descend" in home.say(f"{heading} to join via Entry East, Colt 1", C)


def test_far_out_the_turn_comes_too(home, clock):
    _from_field(90, 45, 12000.0, 270.0)(home)
    clock[0] += 11
    assert "to join via Entry East" in _radar(home)


def test_control_does_not_talk_over_the_position_call(home, clock):
    clock[0] += 8
    home.brain.mic_open("Pilot")
    clock[0] += 6
    assert _radar(home) is None
    assert "to join via Entry East" in home.say(
        "Colt 1, single Hornet, inbound, 12 miles south, Angels 12", C)
    home.brain.mic_closed("Pilot")


def test_a_call_that_never_ends_does_not_block_control(home, clock):
    home.brain.mic_open("Pilot")
    clock[0] += brain_module.MIC_OPEN_MAX_S + 1
    assert "to join via Entry East" in _radar(home)


@pytest.mark.parametrize("said", [
    "Colt 1, single Hornet, inbound, 12 miles south of Kutaisi at Angels 12, "
    "lowest state 4.5",
    "Colt 1, 12 miles south",
    "5 miles south",
    "Colt 1, inbound, bullseye 120 for 60, Angels 12, state 4.5",
    "Colt 1, inbound, Kutaisi 180 for 12, Angels 12",
    # As speech recognition may write it.
    "Cold one, single horn it, in bound, 12 mile south, angel 12",
    "Colt 1, unbound, 12 miles self of Kutaisi, angels 12, lowest date 4.5",
    "Colt 1, bulls I 12060, angels 12",
    "Colt 1, 12 smiles south, angles twelve, state four decimal five",
    "single Hornet, in band, twelve miles south, lowest eight 4.5",
])
def test_any_position_gets_the_turn(home, said):
    assert "to join via Entry East" in home.say(said, C)


# ---- a readback without any words in it ----

def _radio(sc):
    spoken = []

    def speak(text, _freq, _voice, _controller, callsign="", **_policy):
        spoken.append(text)
        sc.brain.mark_transmission_spoken(callsign, text, 2.0)
    return ControllerWorker(C, 1, SharedState(
        brain=sc.brain, lock=threading.RLock(),
        track_for=lambda who: sc._track(),
        transcribe=lambda pcm, *_: pcm.decode(), speak=speak,
        log=lambda line: None)), spoken


def test_an_empty_readback_is_asked_for_once(home, clock):
    control, spoken = _radio(home)
    control._handle("Pilot", b"Colt 1, inbound, 12 miles south", 3.0)
    control._handle("Pilot", UNHEARD.encode(), 4.6)
    assert spoken[1:] == ["Colt 1-1, Control, say again."]
    clock[0] += 15  # the wait for the readback starts over
    assert home.brain.pop_due_readback_reminders() == []
    control._handle("Pilot", UNHEARD.encode(), 4.6)
    assert len(spoken) == 2
    heading = home.brain._pilot("Colt 1-1").arrival_join_heading
    control._handle(
        "Pilot", f"{heading} to join via Entry East, Colt 1".encode(), 3.0)
    assert "descend" in spoken[2]


def test_a_click_or_an_unasked_empty_call_is_ignored(home):
    control, spoken = _radio(home)
    control._handle("Pilot", UNHEARD.encode(), 4.6)  # nothing to read back
    control._handle("Pilot", b"Colt 1, inbound, 12 miles south", 3.0)
    control._handle("Pilot", UNHEARD.encode(), 0.8)
    control._handle("Stranger", UNHEARD.encode(), 4.6)
    assert len(spoken) == 1


def test_no_reminder_after_a_correct_readback_without_a_descent(home, clock):
    """Already low, so Control had nothing to add (debrief 2026-12-25)."""
    _from_field(170, 12, 1200.0, 90.0)(home)
    join = home.say("Colt 1, inbound, 12 miles south", C)
    home.brain.mark_transmission_spoken("Colt 1-1", join, 5.0)
    clock[0] += 8
    heading = home.brain._pilot("Colt 1-1").arrival_join_heading
    assert home.say(f"turn left {heading} to join via entry, East Colt 1",
                    C) == ""
    clock[0] += 60
    assert home.brain.pop_due_readback_reminders() == []


@pytest.mark.parametrize("home_name", ["the field", "the airport", "Kutaisi",
                                       "Kutaisi, 2000 feet"])
def test_a_position_from_the_field_by_any_name(home, home_name):
    """Said after the join, it gets the radar position and never "say again"."""
    pilot = home.brain._pilot("Colt 1-1")
    home.say("Colt 1, inbound", C)
    home.say(f"{pilot.arrival_join_heading} to join via Entry East, Colt 1", C)
    reply = home.say(f"Colt 1, 12 miles south of {home_name}", C)
    assert "I show you Bulls" in reply
