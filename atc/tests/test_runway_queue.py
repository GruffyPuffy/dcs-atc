"""Who has the runway, and what must never bring back or lose a clearance.

Whole flights with these situations are in the suite (`suite.py`); here is each
rule by itself.
"""

import pytest

from brain import Controller, Phase
from ctr import CtrTracker
from flights import bearing_range_point
from flying import Clock
from scenario import _runway_point
from state_client import Aircraft, LastKnownTraffic

T, G, C = Controller.TOWER, Controller.GROUND, Controller.CONTROL


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    clock.run(monkeypatch.setattr)
    return clock


def unit(airfield, name, along, across=0.0, alt=None, heading=256.0, kt=0.0):
    lat, lon = _runway_point(airfield, "25", along, across)
    return Aircraft(name, name, "FA-18C_hornet", lat, lon,
                    airfield.elevation_ft if alt is None else alt, heading, 2,
                    0, kt)


def track(airfield, u):
    return CtrTracker(airfield).track("Colt 1-1", u.lat, u.lon, u.alt_ft,
                                      u.heading, u.speed_kt)


@pytest.fixture
def colt(brain, airfield, clock):
    """Colt 1-1 at the holding point, and what Tower answers there."""
    brain.remember_speaker("Colt11", "Colt 1-1")
    pilot = brain._pilot("Colt 1-1")
    pilot.phase, pilot.checked_in_at = Phase.HOLDING, "tower"
    pilot.last_controller = "tower"
    me = unit(airfield, "Colt11", -0.05, -0.06)

    def say(text, others=(), to=T, at=me):
        return brain.handle(text, track(airfield, at), to, [at, *others],
                            "Colt11")
    say.pilot, say.at = pilot, me
    return say


READY = "Tower, Colt 1, at runway 25, ready for departure"


def ford(brain, phase, **state):
    pilot = brain._pilot("Ford 2-1")
    pilot.phase = phase
    for name, value in state.items():
        setattr(pilot, name, value)


def test_line_up_when_nobody_is_there(colt):
    assert "line up and wait" in colt(READY)


def test_not_in_front_of_a_jet_on_final(colt, airfield, brain):
    ford(brain, Phase.LANDING, break_cleared=True, radar_pattern_seen=True)
    final = unit(airfield, "Ford21", -1.4, alt=700, kt=140)
    assert "traffic on final" in colt(READY, [final])


@pytest.mark.parametrize("heading", [10, 330, 300, 256])
def test_a_jet_that_rolls_out_of_the_turn_is_on_final_too(
        colt, airfield, brain, heading):
    ford(brain, Phase.LANDING, break_cleared=True, radar_pattern_seen=True)
    turning = unit(airfield, "Ford21", -1.9, 0.3, 800, heading, 170)
    assert "traffic on final" in colt(READY, [turning])


def test_a_jet_that_was_cleared_and_flies_away_blocks_nobody(
        colt, airfield, brain):
    ford(brain, Phase.LANDING, break_cleared=True, cleared_landing=True)
    away = unit(airfield, "Ford21", 1.2, 0.0, 700, 60, 200)
    assert brain._lands_next(away, brain._pilot("Ford 2-1"), 1.0) is False


# ---- an old clearance never comes back ----

def test_say_again_after_landing_does_not_repeat_the_landing(colt):
    colt.pilot.phase, colt.pilot.cleared_landing = Phase.TAXI, True
    colt.pilot.last_reply = colt.pilot.last_clearance = (
        "Colt 1-1, Tower, wind calm, runway 25, cleared to land.")
    assert "cleared to land" not in (colt("say again, Colt 1", to=G) or "")
    assert "affirm" not in colt("am I cleared to land, Colt 1", to=G)


def test_say_again_in_the_air_does_not_repeat_the_takeoff(colt, airfield):
    colt.pilot.phase = Phase.TAKEOFF
    colt.pilot.last_reply = colt.pilot.last_clearance = (
        "Colt 1-1, Tower, fly runway heading, cleared for takeoff runway 25.")
    rolling = colt("say again, Colt 1")
    assert "cleared for takeoff" in rolling
    up = unit(airfield, "Colt11", 3, alt=1300, kt=280)
    assert "cleared for takeoff" not in (colt("say again, Colt 1", at=up) or "")


@pytest.mark.parametrize("asked", [
    "am I cleared to land, Colt 1", "say again, Colt 1", "Colt 1, on final"])
def test_no_landing_clearance_is_confirmed_onto_an_occupied_runway(
        colt, airfield, asked):
    """Somebody rolled onto the runway after the clearance."""
    colt.pilot.phase, colt.pilot.cleared_landing = Phase.LANDING, True
    colt.pilot.last_reply = colt.pilot.last_clearance = (
        "Colt 1-1, Tower, wind calm, runway 25, cleared to land.")
    final = unit(airfield, "Colt11", -2, alt=800, kt=140)
    assert "cleared to land" in colt(asked, at=final)
    colt.pilot.already_cleared_landing_reminder_sent = False
    reply = colt(asked, [unit(airfield, "Ford21", 0.5)], at=final)
    assert "cleared to land" not in reply and "occupied" in reply


def test_no_takeoff_clearance_is_confirmed_onto_an_occupied_runway(
        colt, airfield):
    colt.pilot.phase = Phase.TAKEOFF
    lined_up = unit(airfield, "Colt11", 0.02)
    assert "affirm" in colt("am I cleared for takeoff, Colt 1", at=lined_up)
    other = [unit(airfield, "Ford21", 0.5)]
    assert "negative" in colt("am I cleared for takeoff, Colt 1", other,
                              at=lined_up)
    colt.pilot.last_clearance = ("Colt 1-1, Tower, fly runway heading, "
                                 "cleared for takeoff runway 25.")
    assert "hold position" in colt("say again, Colt 1", other, at=lined_up)


def test_line_up_is_not_repeated_onto_an_occupied_runway(colt, airfield):
    """Lined up, and then somebody else taxied onto the runway."""
    colt.pilot.phase = Phase.LINEUP
    lined_up = unit(airfield, "Colt11", 0.02)
    ask = "am I cleared for takeoff, Colt 1"
    assert "line up and wait" in colt(ask, at=lined_up)
    reply = colt(ask, [unit(airfield, "Ford21", 0.5)], at=lined_up)
    assert "hold position" in reply and "line up" not in reply


# ---- one misheard word does not turn a departure into an arrival ----

@pytest.mark.parametrize("phase", [Phase.HOLDING, Phase.LINEUP, Phase.TAKEOFF])
@pytest.mark.parametrize("text", [
    "are others inbound, Colt 1", "entry was, Colt 1", "far to base, Colt 1",
    "Colt 1, final", "Colt 1, down wind"])
def test_a_jet_at_the_runway_stays_a_departure(colt, phase, text):
    colt.pilot.phase, colt.pilot.awaiting_takeoff = phase, True
    reply = colt(text)
    assert colt.pilot.phase == phase and colt.pilot.awaiting_takeoff
    assert "cleared control zone entry" not in (reply or "")


def test_just_airborne_the_word_entry_changes_nothing(colt, airfield):
    colt.pilot.phase = Phase.TAKEOFF
    up = unit(airfield, "Colt11", 3, alt=1300, kt=280)
    assert "say again" in colt("the entry, Colt 1", at=up)
    assert colt.pilot.phase == Phase.TAKEOFF


def test_just_airborne_they_may_come_back(colt, airfield):
    colt.pilot.phase = Phase.TAKEOFF
    up = unit(airfield, "Colt11", 3, alt=1300, kt=280)
    colt("Tower, Colt 1, inbound for landing", at=up)
    assert colt.pilot.phase in (Phase.INBOUND, Phase.LANDING)


@pytest.mark.parametrize("ending", [", Pontiac", ", easy 3", ", Colt", ""])
def test_a_question_with_a_broken_callsign_is_still_a_question(colt, ending):
    assert "no entry assigned" in colt("which entry was that" + ending)


@pytest.mark.parametrize("heading,inbound", [(270, True), (90, False)])
def test_a_first_call_from_far_away_without_the_word_inbound(
        brain, airfield, clock, heading, inbound):
    ctr = airfield.ctr
    lat, lon = bearing_range_point(ctr.center_lat, ctr.center_lon, 90, 40)
    jet = Aircraft("Colt11", "Colt11", "FA-18C_hornet", lat, lon, 12000,
                   heading, 2, 0, 350)
    reply = brain.handle("Kutaisi Control, Colt 1, 40 miles east at Angels 12",
                         track(airfield, jet), C, [jet], "Colt11")
    assert ("to join via Entry" in reply) is inbound


@pytest.mark.parametrize("text", ["at 1500 ft", "with you", "checking in"])
def test_a_departure_that_became_an_arrival_by_mistake_gets_its_climb(
        colt, brain, airfield, text):
    colt.pilot.phase, colt.pilot.exit_gate = Phase.INBOUND, "West"
    out = unit(airfield, "Colt11", 12, alt=1500, kt=300)
    assert "climb to Angels" in colt(f"Control, Colt 1, {text}", to=C, at=out)


# ---- a flight uses the clearances of its lead ----

def test_the_wingman_takes_off_with_the_lead(brain):
    brain._pilot("Colt 1-1").phase = Phase.TAKEOFF
    brain._pilot("Colt 2-1")
    warned = {name: [brain.check_incursion(name, True) for _ in range(20)]
              for name in ("Colt 1-2", "Colt 2-1")}
    assert not any(warned["Colt 1-2"]) and any(warned["Colt 2-1"])


# ---- a touch-and-go ends when the jet is off the runway again ----

def test_after_a_touch_and_go_the_next_approach_is_cleared(
        brain, airfield, colt):
    pilot = colt.pilot
    pilot.phase, pilot.break_cleared = Phase.LANDING, True
    pilot.touch_and_go_pending = True
    for where in (unit(airfield, "Colt11", 0.3, alt=160, kt=140),
                  unit(airfield, "Colt11", 2, alt=1000, kt=180)):
        brain.check_landing_clearance("Colt 1-1", track(airfield, where))
    assert not pilot.touch_and_go_pending
    for where in (unit(airfield, "Colt11", -0.5, 1.4, 900, 76, 160),
                  unit(airfield, "Colt11", -1.2, alt=600, kt=140)):
        reply = brain.check_landing_clearance("Colt 1-1", track(airfield, where))
    assert "cleared to land" in reply


# ---- the wind turns ----

@pytest.mark.parametrize("phase", [Phase.TAXI, Phase.HOLDING, Phase.LINEUP,
                                   Phase.TAKEOFF])
def test_the_runway_does_not_change_under_a_departure(
        brain, clock, colt, phase):
    colt.pilot.phase = phase
    assert brain.change_runway("07") == "25"
    colt.pilot.phase = Phase.AIRBORNE
    assert brain.change_runway("07") == brain.runway == "07"


def test_the_runway_does_not_change_under_an_arrival(brain, clock, colt):
    colt.pilot.phase, colt.pilot.break_cleared = Phase.LANDING, True
    assert brain.change_runway("07") == "25"
    colt.pilot.landing_handoff_announced = True
    assert brain.change_runway("07") == "07"


def test_a_runway_change_does_not_wait_for_ever(brain, clock, colt):
    assert brain.change_runway("07") == "25"
    clock.now += 899
    assert brain.change_runway("07") == "25"
    clock.now += 2
    assert brain.change_runway("07") == "07"


# ---- DCS does not answer for a while ----

def test_the_last_known_traffic_counts_for_a_minute(clock):
    class State:
        units = ["jet"]

        def all_units(self):
            if self.units is None:
                raise OSError("bridge down")
            return self.units
    state = State()
    traffic = LastKnownTraffic(state, clock)
    assert traffic() == ["jet"]
    state.units = None
    clock.now += 59
    assert traffic() == ["jet"]
    clock.now += 2
    assert traffic() == []
    assert LastKnownTraffic(None, clock)() == []


def test_on_the_way_out_the_word_entry_makes_no_arrival(colt, airfield):
    colt.pilot.phase, colt.pilot.checked_in_at = Phase.AIRBORNE, "control"
    colt.pilot.last_controller = "control"
    out = unit(airfield, "Colt11", 9, alt=1400, kt=300)
    colt("which entry that, Colt 1", to=C, at=out)
    assert colt.pilot.phase == Phase.AIRBORNE
    assert "climb to Angels" in colt("Control, Colt 1, at 1500 ft", to=C,
                                     at=out)


def test_a_used_landing_clearance_is_not_said_again(colt, airfield):
    """Random flight 302: down and vacating, while the next one lines up."""
    colt.pilot.phase, colt.pilot.cleared_landing = Phase.LANDING, True
    colt.pilot.last_clearance = ("Colt 1-1, Tower, wind calm, runway 25, "
                                 "cleared to land.")
    final = unit(airfield, "Colt11", -3, alt=1200, kt=150)
    assert "cleared to land" in colt("say again, Colt 1", at=final)
    colt.pilot.landing_rollout_seen = True
    assert "cleared to land" not in (colt("say again, Colt 1") or "")


def test_a_back_seater_is_not_in_the_way_of_their_own_jet(brain, airfield,
                                                          clock):
    """Debrief 2026-12-25: DCS names only the pilot, and the other one talks."""
    brain.remember_speaker("Front", "Colt 1-1")
    brain.remember_speaker("Back", "Colt 1-1")
    lined_up = unit(airfield, "Colt11", 0.1)
    lined_up.player = "Front"
    other = unit(airfield, "Ford21", 0.3)
    assert not brain._runway_busy([lined_up], exclude="Back")
    assert brain._runway_busy([lined_up, other], exclude="Back")
    assert brain._runway_busy([lined_up], exclude="Stranger")


def test_no_takeoff_clearance_from_the_back_seat_before_lining_up(
        brain, airfield, clock):
    brain.remember_speaker("Back", "Colt 1-1")
    pilot = brain._pilot("Colt 1-1")
    pilot.phase, pilot.checked_in_at = Phase.HOLDING, "tower"
    pilot.last_controller = "tower"
    holding = unit(airfield, "Colt11", -0.05, -0.06)
    holding.player = "Front"

    def say(text):
        return brain.handle(text, track(airfield, holding), T, [holding],
                            "Back")
    assert "line up and wait" in say("Tower, Colt 1, holding short runway 25")
    assert say("Line up and wait 25, Colt 1") == ""
    assert pilot.phase == Phase.LINEUP
