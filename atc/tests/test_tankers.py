"""Stingray sends a pilot to a tanker their aircraft can use.

The unit names and types are those of the MA training mission.
"""

import pytest

from scenario import live_unit
from speech import spell_atc_numbers
from test_main_flow import S, _bullseye, _new_flight


@pytest.fixture
def flight(airfield):
    sc = _new_flight(airfield)
    _bullseye(65, 40, 15000.0)(sc)
    own = live_unit(sc, "Colt11", 0, 0, 15000.0)
    own.player = "Pilot"
    sc._traffic[:] = [
        own,
        live_unit(sc, "TEXACO2 102Y (USAF) @IFF:6102", 27, 40, 16000.0,
                  kind="KC-135"),
        live_unit(sc, "TEXACO4 104Y (USAF) @IFF:6104", 90, 20, 14000.0,
                  kind="KC-135"),
        live_unit(sc, "ARCO1 101Y (USN) @IFF:6101", 180, 30, 18000.0,
                  kind="KC135MPRS"),
        live_unit(sc, "ARCO5 105Y (USN) @IFF:6105", 270, 60, 20000.0,
                  kind="KC135MPRS"),
        live_unit(sc, "CVN_SHELL3 103Y (USN)_01#001-01", 300, 5, 8000.0,
                  kind="S-3B Tanker"),
    ]
    return sc


def ask(flight, kind, text):
    flight._traffic[0].type = kind
    return flight.say(f"Stingray, Colt 1, {text}", S)


@pytest.mark.parametrize("text", [
    "need gas", "need fuel", "vector to tanker", "request refueling",
    "request texaco"])
@pytest.mark.parametrize("kind,contains", [
    ("F-4E-45MC", "40 miles, Angels 16, TACAN 102 Yankee, channel 20."),
    ("F-16C_50", "Texaco 2, heading"),
    ("F-15ESE", "Texaco 2, heading"),
    ("A-10C_2", "20 miles, Angels 14, TACAN 104 Yankee, channel 11."),
    ("FA-18C_hornet", "30 miles, Angels 18, TACAN 101 Yankee, channel 14."),
    ("F-14B", "Arco 1, heading"),
    ("AV8BNA", "Arco 1, heading"),
    ("M-2000C", "Arco 1, heading"),
])
def test_the_tanker_that_fits_the_aircraft(flight, text, kind, contains):
    reply = ask(flight, kind, text)
    assert contains in reply
    assert "boom" not in reply and "basket" not in reply


@pytest.mark.parametrize("text,name,channel", [
    ("vector to Arco 5", "Arco 5", "12"),
    ("vector to Arco five", "Arco 5", "12"),
    ("where is Shell 3", "Shell 3", "19"),
    ("request vector to Texaco 4", "Texaco 4", "11")])
def test_a_tanker_by_name(flight, text, name, channel):
    reply = ask(flight, "F-14B", text)
    assert f"{name}, heading" in reply and f"channel {channel}." in reply


def test_a_tanker_that_does_not_fit_says_what_it_has(flight):
    assert ", boom, TACAN" in ask(flight, "FA-18C_hornet",
                                  "vector to Texaco 2")


def test_an_unknown_aircraft_gets_the_nearest_and_what_it_has(flight):
    reply = ask(flight, "Something new", "need gas")
    assert "Arco 1, heading" in reply and ", basket, TACAN" in reply


def test_no_tanker_that_fits(flight):
    flight._traffic[:] = flight._traffic[:3]
    assert "no basket tanker on radar" in ask(flight, "F-14B", "need gas")
    assert "no Arco 1 on radar" in ask(flight, "F-14B", "vector to Arco 1")


def test_the_only_boom_tanker_will_do(flight):
    del flight._traffic[1]
    assert "Texaco 4, heading" in ask(flight, "F-16C_50", "need gas")


def test_a_tanker_outside_the_settings_has_no_channel(flight):
    flight._traffic[1].callsign = "Refuel"
    reply = ask(flight, "F-4E-45MC", "need gas")
    assert "Tanker, heading" in reply
    assert reply.endswith("40 miles, Angels 16.")


@pytest.mark.parametrize("readback", [
    "Texaco 2, 102 Yankee, channel 20", "Texaco two, channel 20",
    "heading to Texaco 2"])
def test_the_readback_needs_no_answer(flight, readback):
    ask(flight, "F-4E-45MC", "need gas")
    assert ask(flight, "F-4E-45MC", readback) == ""


def test_going_home_is_still_going_home(flight):
    assert "copy, RTB" in ask(flight, "F-4E-45MC", "need fuel, RTB")


def test_tacan_is_spoken_digit_by_digit():
    assert spell_atc_numbers("TACAN 102 Yankee") == "TACAN one zero two Yankee"
