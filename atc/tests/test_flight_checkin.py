"""The flight checks in with each other: "Echo 2", "two", "three".

It is not a call to ATC, so nobody answers. The count tells how many they are.
"""

import pytest

from brain import Controller, Phase

AGENCIES = list(Controller)
LEAD, TWO = "Lead", "Wing"


@pytest.fixture
def flight(brain):
    brain.sync_speakers([(LEAD, "Colt11"), (TWO, "Colt12")])
    return brain


def online(brain, *callsigns):
    brain.set_active_pilots(callsigns)


@pytest.mark.parametrize("controller", AGENCIES)
@pytest.mark.parametrize("words", [
    "Colt 1", "Colt one.", "Colt 1 flight", "Colt one, check",
    "Colt 1, check in", "Colt 1 flight, check-in"])
def test_a_flight_name_alone_is_never_answered(flight, controller, words):
    """Two are online; nobody said "two-ship" yet. Also the second time."""
    online(flight, "Colt 1-1", "Colt 1-2")
    for _ in range(2):
        assert flight.handle(words, controller=controller, speaker=LEAD) == ""
        assert flight.handle("two", controller=controller, speaker=TWO) == ""


@pytest.mark.parametrize("controller", AGENCIES)
def test_the_call_to_the_agency_is_answered(flight, controller):
    online(flight, "Colt 1-1", "Colt 1-2")
    flight.handle("Colt 1", controller=controller, speaker=LEAD)
    reply = flight.handle(f"{controller.value}, Colt 1",
                          controller=controller, speaker=LEAD)
    assert reply.startswith("Colt 1-1, ")


@pytest.mark.parametrize("others", [(), ("Colt 2-1",), ("Ford 1-2",)])
def test_somebody_alone_is_answered(flight, others):
    """Another flight on the server does not make them a flight."""
    online(flight, "Colt 1-1", *others)
    assert flight.handle("Colt 1", controller=Controller.TOWER,
                         speaker=LEAD) == "Colt 1-1, Tower."


def test_a_lead_known_only_by_voice(brain):
    """Kept as "Colt 1": that is not one more than "Colt 1-1"."""
    for names, reply in ((["Colt 1-1"], "Colt 1-1, Tower."),
                         (["Colt 1-1", "Colt 1-2"], "")):
        online(brain, *names)
        assert brain.handle("Colt 1", controller=Controller.TOWER) == reply


def test_who_said_single_ship_is_answered(flight):
    online(flight, "Colt 1-1", "Colt 1-2")
    flight.handle("Ground, Colt 1, single ship", speaker=LEAD,
                  controller=Controller.GROUND)
    assert flight.handle("Colt 1", controller=Controller.TOWER,
                         speaker=LEAD) == "Colt 1-1, Tower."


@pytest.mark.parametrize("count, size", [
    (["two"], 2), (["Too."], 2), (["2", "3"], 3), (["two", "three", "four"], 4)])
def test_the_flight_counts_off(flight, count, size):
    """By wingmen nobody knows (dynamic slots): the count tells the size."""
    flight.handle("Colt 1", controller=Controller.GROUND, speaker=LEAD)
    for n, word in enumerate(count):
        assert not flight.handle(word, controller=Controller.GROUND,
                                 speaker=f"Somebody {n}")
    assert flight._pilot("Colt 1-1").formation == size
    assert flight.handle("Colt 1", controller=Controller.TOWER,
                         speaker=LEAD) == ""


def test_what_the_lead_says_wins(flight):
    flight.handle("Ground, Colt 1, two-ship", speaker=LEAD,
                  controller=Controller.GROUND)
    flight.handle("Colt 1", controller=Controller.GROUND, speaker=LEAD)
    flight.handle("four", controller=Controller.GROUND, speaker="Somebody")
    assert flight._pilot("Colt 1-1").formation == 2


@pytest.mark.parametrize("word, speaker, controller, wait", [
    ("two", "Somebody", Controller.TOWER, 0),     # another channel
    ("two", "Somebody", Controller.GROUND, 60),   # long after
    ("two", "Ford", Controller.GROUND, 0),        # another flight
    ("three", TWO, Controller.GROUND, 0),         # misheard
    ("two", LEAD, Controller.GROUND, 0)])
def test_not_every_number_is_a_count(flight, monkeypatch, word, speaker,
                                     controller, wait):
    flight.sync_speakers([(LEAD, "Colt11"), (TWO, "Colt12"),
                          ("Ford", "Ford22")])
    flight.handle("Colt 1", controller=Controller.GROUND, speaker=LEAD)
    lead, at = flight._flight_calls["ground"]
    flight._flight_calls["ground"] = lead, at - wait
    flight.handle(word, controller=controller, speaker=speaker)
    assert flight._pilot("Colt 1-1").formation == 0


def test_a_readback_still_owed_is_asked_for(flight):
    """Not at once, on top of the flight, but by the usual reminder."""
    online(flight, "Colt 1-1", "Colt 1-2")
    pilot = flight._pilot("Colt 1-1")
    flight.handle("Ground, Colt 1", controller=Controller.GROUND, speaker=LEAD)
    pilot.phase, pilot.readback_pending = Phase.TAXI, True
    pilot.readback_reminder_expected = "cleared taxi Alpha"
    pilot.readback_reminder_deadline = 1.0
    assert flight.handle("Colt 1", controller=Controller.GROUND,
                         speaker=LEAD) == ""
    assert flight.handle("two", controller=Controller.GROUND,
                         speaker=TWO) == ""
    assert pilot.readback_pending and pilot.readback_reminder_deadline == 1.0
