"""Until the taxi clearance the squawk of a pilot is their callsign."""

import pytest

import simulator
from brain import Controller, Phase
from speech import spell_atc_numbers

G = Controller.GROUND


@pytest.fixture
def sim(airfield, tmp_path):
    return simulator.repeatable(airfield, "25", tmp_path)


def join(sim, callsign, squawk="", unit="", spot=0):
    pilot = simulator._parked(sim, callsign)
    pilot.lat += spot * 0.0003
    if unit:
        pilot.unit_name = unit
    pilot.squawk = squawk
    return pilot


def wait(sim, seconds=16):
    for _ in range(seconds // 2):
        sim.tick()


def name(sim, pilot):
    return sim.brain.callsign_for_speaker(pilot.speaker)


def texts(sim, pilot):
    return [text for player, text in sim.state.messages
            if player == pilot.speaker and "radio setup" not in text]


def calls(sim, words="squawk"):
    return [heard.text for heard in sim.heard if words in heard.text]


def squawk(sim, pilot, code):
    pilot.squawk = code
    wait(sim)


def test_the_code_of_the_slot_changes_nothing(sim):
    adder = join(sim, "Adder 1-1", "0300")
    wait(sim)
    assert name(sim, adder) == "Adder 1-1"
    assert adder.say("Ground, Adder 1", G) == "Adder 1-1, Ground."
    assert texts(sim, adder) == calls(sim) == []


@pytest.mark.parametrize("code", [None, "", "0000", "1200", "7700"])
def test_no_code_or_an_unknown_one_leaves_the_name(sim, code):
    adder = join(sim, "Adder 1-1", code)
    wait(sim)
    assert name(sim, adder) == "Adder 1-1"
    squawk(sim, adder, "0204")
    squawk(sim, adder, code)
    assert name(sim, adder) == "Colt 2-1"


def test_set_before_the_first_call_only_gives_a_text(sim):
    adder = join(sim, "Adder 1-1", "0204")
    wait(sim)
    assert name(sim, adder) == "Colt 2-1"
    assert texts(sim, adder) == [
        "NEW CALLSIGN: Colt 2-1 (squawk 0204)\n"
        "You were Adder 1-1. Not right? Set 0300 before taxi."]
    assert calls(sim) == []
    assert adder.say("Ground, Colt 2", G) == "Colt 2-1, Ground."


def test_the_old_name_on_the_radio_gets_the_new_one(sim):
    adder = join(sim, "Adder 1-1", "0204")
    wait(sim)
    assert adder.say("Ground, Adder 1", G) == "Colt 2-1, Ground."


def test_after_the_check_in_ground_says_it_too(sim):
    adder = join(sim, "Adder 1-1")
    wait(sim)
    adder.say("Ground, Adder 1", G)
    squawk(sim, adder, "0204")
    assert calls(sim) == ["Adder 1-1, Ground, your squawk is 0204, "
                          "new callsign Colt 2-1."]
    assert sim.brain.pilots["Colt 2-1"].phase == Phase.IDLE
    assert "Adder 1-1" not in sim.brain.pilots
    squawk(sim, adder, "0300")
    assert name(sim, adder) == "Adder 1-1"
    assert len(texts(sim, adder)) == len(calls(sim)) == 2


def test_the_dials_pass_the_codes_of_others(sim):
    adder = join(sim, "Adder 1-1", "0300")
    wait(sim)
    for code in ("0200", "0204", "0205", "0210"):
        adder.squawk = code
        sim.tick()
        sim.tick()
    squawk(sim, adder, "0300")
    assert name(sim, adder) == "Adder 1-1" and texts(sim, adder) == []


def test_the_code_of_the_last_aircraft_does_not_count(sim):
    """SRS still tells it for a moment in the next one."""
    adder = join(sim, "Adder 1-1", "0204")
    wait(sim, 8)
    adder.squawk = ""
    wait(sim)
    assert name(sim, adder) == "Adder 1-1" and texts(sim, adder) == []


@pytest.mark.parametrize("phase", [
    Phase.TAXI, Phase.HOLDING, Phase.LINEUP, Phase.TAKEOFF, Phase.AIRBORNE,
    Phase.STINGRAY, Phase.INBOUND, Phase.LANDING])
def test_after_taxi_the_name_is_fixed(sim, phase):
    adder = join(sim, "Adder 1-1", "0300")
    wait(sim)
    pilot = sim.brain._pilot("Adder 1-1")
    pilot.phase, pilot.last_controller = phase, "ground"
    adder.squawk = "0204"
    for _ in range(20):
        pilot.phase = phase
        sim.tick()
    assert name(sim, adder) == "Adder 1-1"
    assert texts(sim, adder) == [
        "Your squawk is 0204 (Colt 2-1). You can't change callsign after "
        "taxi.\nYou are still Adder 1-1. Set 0300 again."]
    assert calls(sim, "new callsign") == []


def test_the_taxi_clearance_fixes_it(sim):
    adder = join(sim, "Adder 1-1", "0204")
    wait(sim)
    for call in ("Ground, Colt 2",
                 "Colt 2, one ship Hornet on ramp south, with information Alpha",
                 "25 in use, QNH 2992, Colt 2", "Colt 2, ready to copy clearance"):
        reply = adder.say(call, G)
    gate = reply.split("departure ")[1]
    adder.say(f"After departure {gate} Colt 2", G)
    assert "cleared taxi" in adder.say("Colt 2, requesting taxi", G)
    squawk(sim, adder, "0300")
    assert name(sim, adder) == "Colt 2-1"
    assert "still Colt 2-1. Set 0204" in texts(sim, adder)[-1]


def test_moving_without_a_clearance_does_not_change_the_name(sim):
    adder = join(sim, "Adder 1-1", "0300")
    wait(sim)
    adder.speed = 15.0
    adder.squawk = "0204"
    for _ in range(8):
        sim.tick()
    assert name(sim, adder) == "Adder 1-1"


def test_parked_again_the_code_counts_again(sim):
    adder = join(sim, "Adder 1-1", "0300")
    wait(sim)
    pilot = sim.brain._pilot("Adder 1-1")
    pilot.phase, pilot.last_controller = Phase.LANDING, "ground"
    pilot.parking_cleared = True
    squawk(sim, adder, "0204")
    assert name(sim, adder) == "Colt 2-1"


# ---- dynamic slots ----

DYNAMIC = "Kutaisi_F/A-18C Lot 20_2- 1"


def test_a_dynamic_slot_gets_its_name_from_the_code(sim):
    pilot = join(sim, "Adder 1-1", "0301", DYNAMIC)
    wait(sim)
    assert name(sim, pilot) == "Adder 1-2"
    assert texts(sim, pilot) == ["NEW CALLSIGN: Adder 1-2 (squawk 0301)"]


def test_a_dynamic_slot_without_a_code_is_who_they_say(sim):
    other = join(sim, "Ford 5-1", "0404")
    pilot = join(sim, "Adder 1-1", "", DYNAMIC)
    wait(sim)
    assert name(sim, pilot) == pilot.speaker
    assert pilot.say("Ground, Adder 1-1", G) == "Adder 1-1, Ground."
    squawk(sim, pilot, "0300")  # the same name: no news
    assert name(sim, pilot) == "Adder 1-1" and calls(sim) == []
    squawk(sim, pilot, "0205")
    assert name(sim, pilot) == "Colt 2-2" and len(calls(sim)) == 1
    assert name(sim, other) == "Ford 5-1"


def test_a_start_in_the_air_counts_until_the_first_call(sim):
    pilot = join(sim, "Adder 1-1", "0204")
    pilot.speed, pilot.alt = 300.0, 9000.0
    sim.tick()
    for _ in range(8):
        pilot.speed = 300.0
        sim.tick()
    assert name(sim, pilot) == "Colt 2-1"


# ---- more than one ----

def test_a_silent_wingman_joins_the_flight(sim):
    lead = join(sim, "Adder 1-1", "0204")
    wing = join(sim, "Adder 1-2", "0205", spot=1)
    wait(sim)
    assert (name(sim, lead), name(sim, wing)) == ("Colt 2-1", "Colt 2-2")
    assert sim.brain._same_flight("Colt 2-1", "Colt 2-2")
    assert len(texts(sim, wing)) == 1


def test_a_leader_becomes_a_wingman(sim):
    colt = join(sim, "Colt 2-1", "0204")
    adder = join(sim, "Adder 1-1", "0300", spot=1)
    wing = join(sim, "Adder 1-2", "0301", spot=2)
    wait(sim)
    adder.say("Ground, Adder 1", G)
    squawk(sim, adder, "0205")
    assert [name(sim, p) for p in (colt, adder, wing)] == [
        "Colt 2-1", "Colt 2-2", "Adder 1-2"]
    assert wing.say("Ground, Adder 1-2", G).startswith("Adder 1-2, Ground")


def test_a_code_in_use_does_not_count(sim):
    colt = join(sim, "Colt 2-1", "0204")
    adder = join(sim, "Adder 1-1", "0300", spot=1)
    wait(sim)
    adder.say("Ground, Adder 1", G)
    squawk(sim, adder, "0204")
    wait(sim)
    assert (name(sim, colt), name(sim, adder)) == ("Colt 2-1", "Adder 1-1")
    assert calls(sim) == ["Adder 1-1, Ground, your squawk is 0204, that is "
                          "already in use."]
    assert texts(sim, adder) == ["Colt 2-1 is in use by another aircraft.\n"
                                 "You are still Adder 1-1. Set 0300."]
    squawk(sim, colt, "0210")  # and now it is free
    assert (name(sim, colt), name(sim, adder)) == ("Dodge 3-1", "Colt 2-1")


def test_two_who_set_the_same_code(sim):
    one = join(sim, "Adder 1-1", "0300")
    two = join(sim, "Adder 1-2", "0301", spot=1)
    wait(sim)
    one.squawk = "0204"
    sim.tick()
    squawk(sim, two, "0204")
    assert (name(sim, one), name(sim, two)) == ("Colt 2-1", "Adder 1-2")


def test_two_who_swap_places(sim):
    one = join(sim, "Adder 1-1", "0300")
    two = join(sim, "Adder 1-2", "0301", spot=1)
    wait(sim)
    squawk(sim, one, "0301")
    assert (name(sim, one), name(sim, two)) == ("Adder 1-1", "Adder 1-2")
    squawk(sim, two, "0300")
    assert (name(sim, one), name(sim, two)) == ("Adder 1-2", "Adder 1-1")


def test_the_slot_of_a_name_in_use(sim):
    adder = join(sim, "Adder 1-1", "0204")
    wait(sim)
    late = join(sim, "Colt 2-1", "", spot=1)
    wait(sim)
    assert name(sim, adder) == "Colt 2-1"
    assert name(sim, late) == late.speaker  # as in a dynamic slot
    assert "Colt 2-1 is in use" in texts(sim, late)[0]
    squawk(sim, late, "0300")
    assert name(sim, late) == "Adder 1-1"


def test_the_back_seat_gets_the_new_name_too(sim):
    adder = join(sim, "Adder 1-1")
    wait(sim)
    sim.brain.remember_speaker("Goose", "Adder 1-1")
    squawk(sim, adder, "0204")
    assert sim.brain.callsign_for_speaker("Goose") != "Adder 1-1"


def test_a_code_that_was_left_behind_is_forgotten(sim):
    adder = join(sim, "Adder 1-1", "0204")
    wait(sim)
    sim.remove([adder])
    again = join(sim, "Adder 1-1", "")
    wait(sim)
    assert name(sim, again) == "Adder 1-1"


def test_a_whole_flight_under_the_name_of_the_code(sim):
    """The SOP flight from a slot of another name, word for word."""
    import flights
    import re

    def fly(unit, code):
        one = simulator.repeatable(sim.airfield, "25", sim.service.debrief_dir)
        pilot = join(one, "Colt 2-1", code, unit)
        wait(one)
        one.run(flights.whole_flight(pilot))
        assert one.problems == []
        return [re.sub(r"^\d\d:\d\d ", "", line) for line in one.transcript]
    assert fly("Adder11", "0204") == fly("Colt21", "0204") == fly("Colt21", None)


def test_the_code_is_said_digit_by_digit():
    assert "zero two zero four" in spell_atc_numbers(
        "Adder 1-1, Ground, your squawk is 0204, new callsign Colt 2-1.").lower()
