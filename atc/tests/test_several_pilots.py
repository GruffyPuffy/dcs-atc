"""Several flights on the radio at once."""

import pytest

from scenario import Scenario, Unit
from test_main_flow import (FLIGHT, C, G, S, T, Auto, _final, _new_flight,
                            _threshold, fly_to)

LINE_UP = "Tower, Colt 1, at runway 25, ready for departure"
TAKEOFF = "Line up and wait runway 25, Colt 1"


def _as(text: str, name: str) -> str:
    return text.replace("Colt 1-1", f"{name}-1").replace("Colt 1", name)


@pytest.mark.parametrize("behind", [1, 2, 3, 5, 8, 11, 14, 17, 20, 24])
def test_three_flights_taking_turns_each_fly_the_script(airfield, behind,
                                                        monkeypatch):
    """Whatever the others are doing, each flight gets its own script."""
    first = _new_flight(airfield)
    # The script has one climb level. Separation is tested in test_terrain.py.
    monkeypatch.setattr(first.brain, "_levels_in_use", lambda callsign: set())
    brain, flights = first.brain, [("Colt 1", first)]
    for name in ("Ford 2", "Colt 3"):
        brain.remember_speaker(name, f"{name}-1")
        flights.append((name, Scenario(first.airfield, brain,
                                       callsign=f"{name}-1", speaker=name)))
    for turn in range(len(FLIGHT) + 2 * behind):
        for order, (name, sc) in enumerate(flights):
            number = turn - order * behind
            if not 0 <= number < len(FLIGHT):
                continue
            step = FLIGHT[number]
            # Climb levels rotate per departure; hold the scripted one.
            brain._next_departure_climb_angels = 12
            if step.at is not None:
                _place(step.at, sc, first)
            if isinstance(step, Auto):
                reply = getattr(brain, step.check)(f"{name}-1", sc._track())
            else:
                reply = sc.say(_as(step.say, name), step.to)
            assert (reply, sc.phase()) == \
                (_as(step.reply, name), step.phase), (name, number)


def _place(move, sc, first):
    """`_past_exit` looks up Colt 1-1's exit; all have the same one here."""
    pilot = first.brain._pilot("Colt 1-1")
    kept, pilot.exit_gate = pilot.exit_gate, pilot.exit_gate or "West"
    move(sc)
    pilot.exit_gate = kept


def _on_runway(sc, player="Other") -> Unit:
    lat, lon = sc.airfield.runway_threshold("25")
    return Unit("Ford21", lat, lon, sc.airfield.elevation_ft, player=player)


@pytest.mark.parametrize("said", [
    LINE_UP, "Colt 1, ready", "Tower, Colt 1, holding short runway 25"])
def test_no_line_up_while_the_runway_is_taken(airfield, said):
    sc = fly_to(airfield, LINE_UP)
    sc._traffic[:] = [_on_runway(sc)]
    assert "hold short" in sc.say(said, T).lower()
    sc._traffic.clear()
    assert "line up and wait" in sc.say(LINE_UP, T)


@pytest.mark.parametrize("said", [
    "Tower, Colt 1, ready for departure", "Colt 1, ready", TAKEOFF])
def test_no_takeoff_while_someone_else_is_on_the_runway(airfield, said):
    sc = fly_to(airfield, TAKEOFF)
    sc._traffic[:] = [_on_runway(sc)]
    assert "cleared for takeoff" not in sc.say(said, T)
    sc._traffic.clear()
    assert "cleared for takeoff" in sc.say(
        "Tower, Colt 1, ready for departure", T)


def test_no_landing_clearance_while_someone_is_on_the_runway(airfield):
    sc = fly_to(airfield, "Tower, Colt 1, on final")
    _final(sc)
    sc._traffic[:] = [_on_runway(sc)]
    assert "cleared to land" not in sc.say("Tower, Colt 1, on final", T)
    sc._traffic.clear()
    assert "cleared to land" in sc.say("Tower, Colt 1, on final", T)


def test_say_again_gives_each_pilot_their_own_clearance(airfield):
    sc = fly_to(airfield, "Climbing to Angels 12, Colt 1")
    sc.brain.remember_speaker("Two", "Ford 2-1")
    other = Scenario(sc.airfield, sc.brain, callsign="Ford 2-1",
                     speaker="Two").park("Ramp South")
    other.say("Ground, Ford 2, single Hornet on Ramp South with information "
              "Oscar", G)
    assert other.say("Ford 2, say again", G) == \
        "Ford 2-1, Ground, runway 25 in use, QNH 2992."
    assert sc.say("Colt 1, say again", C) == \
        "Colt 1-1, Control, radar contact, climb to Angels 12."


def test_radar_takeoff_clearance_waits_for_a_free_runway(airfield):
    sc = fly_to(airfield, TAKEOFF)
    sc._traffic[:] = [_on_runway(sc)]
    assert sc.say(TAKEOFF, T) == ""
    check = sc.brain.check_lineup
    assert check("Colt 1-1", sc._track(), sc._traffic, "Pilot") is None
    assert "cleared for takeoff" in check("Colt 1-1", sc._track(), [],
                                          "Pilot")


def test_a_formation_can_take_off_together(airfield):
    sc = fly_to(airfield, TAKEOFF)
    wingman = _on_runway(sc, "Wing")
    wingman.callsign = "Colt12"
    sc._traffic[:] = [wingman]
    assert "cleared for takeoff" in sc.say(TAKEOFF, T)


@pytest.mark.parametrize("other,covered", [("Colt 1-2", True),
                                           ("Colt 2-1", False)])
def test_a_landing_clearance_covers_only_the_own_flight(airfield, other,
                                                        covered):
    sc = fly_to(airfield, "Tower, Colt 1, on final")
    second = fly_to(airfield, "Tower, Colt 1, on final").brain.pilots[
        "Colt 1-1"]
    second.callsign = other
    second.break_cleared = False
    sc.brain.pilots[other] = second
    _final(sc)
    assert "cleared to land" in sc.say("Tower, Colt 1, on final", T)
    assert second.cleared_landing is covered


@pytest.mark.parametrize("speaker", ["[MA] Frefeh", "Backseater"])
@pytest.mark.parametrize("alone", [True, False])
def test_one_identified_pilot_does_not_silence_the_others(speaker, alone):
    """A dynamic slot has no callsign in its name; the pilot must say it."""
    from brain import AtcBrain, Controller
    from callsigns import CallsignRegistry
    brain = AtcBrain(callsigns=CallsignRegistry(["Savage", "Ford"]))
    online = [("Al", "Ford11")]
    if not alone:
        online.append(("[MA] Frefeh", "Kutaisi_F-4E_2- 1"))
    brain.sync_speakers(online)
    brain.set_pilot_count(len(online))
    brain.set_active_pilots(brain.known_callsigns([p for p, _ in online]))
    assert brain.active_pilots == ["Ford 1-1"]
    text = "Kutaisi Ground, Savage 1-1, radio check"
    reply = brain.handle(text, None, controller=Controller.GROUND,
                         speaker=speaker)
    if alone:  # as before: a lone pilot's garbled call is not someone else
        assert "Savage" not in (reply or "")
    else:
        assert reply == "Savage 1-1, Ground."
        assert brain.extract_callsign(text, speaker) == "Savage 1-1"
    # The identified pilot stays who they are, whatever was heard.
    assert brain.extract_callsign(text, "Al") == "Ford 1-1"
