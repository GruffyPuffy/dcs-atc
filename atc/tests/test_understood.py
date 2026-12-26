"""What people read of a pilot's call: the call as the bot understood it."""

import pytest

from brain import Controller
from callsigns import CallsignRegistry


@pytest.mark.parametrize("agency, heard, understood", [
    ("ground", "Adder one, one ship Hornet, on ramp south",
     "Adder 1, one ship Hornet, on ramp south"),
    ("ground", "Q5 in use, add a one", "25 in use, Adder 1"),
    ("tower", "runway two-five, cleared to land, Adder one",
     "Runway 25, cleared to land, Adder 1"),
    ("tower", "Adder one in the brake.", "Adder 1 in the break."),
    ("control", "turn left heading zero five seven, enter east, Adder one",
     "Turn left heading 057, entry east, Adder 1"),
    ("stingray", "Adder one, marking goes 266, 4, 41, Angels 12",
     "Adder 1, marking Bulls 266 for 41, Angels 12"),
    ("ground", "Adder 1-1, 2-5 in use", "Adder 1-1, 25 in use"),
    ("tower", "Tower, Ford 2-1 is behind us, Adder 1",
     "Tower, Ford 2-1 is behind us, Adder 1"),
    # Not understood stays as it was heard.
    ("tower", "Adder one, purple elephants", "Adder 1, purple elephants"),
    ("tower", "2", "2"),
])
def test_understood(brain, agency, heard, understood):
    brain.callsigns = CallsignRegistry(["Adder", "Colt"])
    brain.remember_speaker("Goose", "Adder 1")
    brain.handle(heard, controller=Controller(agency), speaker="Goose")
    assert brain.understood == understood
