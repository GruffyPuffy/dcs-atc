"""Stingray as a service: any request, in any order, and always a way home."""

import random

import pytest

import situation
import tactical
from brain import Phase
from scenario import live_unit
from test_main_flow import FLIGHT, S, Auto, _bullseye, _new_flight



@pytest.fixture
def flight(airfield):
    """Airborne at Bulls 065 for 40, with company, and no call made yet."""
    sc = _new_flight(airfield)
    _bullseye(65, 40, 15000.0)(sc)
    own = live_unit(sc, "Colt11", 0, 0, 15000.0)
    own.player = "Pilot"
    sc._traffic[:] = [
        own,
        live_unit(sc, "Colt12", 90, 3, 15400.0),
        live_unit(sc, "Colt21", 200, 25, 9000.0),
        live_unit(sc, "TEXACO1 101Y (USAF)", 270, 60, 20000.0,
                  kind="KC-135"),
        live_unit(sc, "Red1", 0, 40, 22000.0, side=1),
        live_unit(sc, "Red2", 2, 41, 22000.0, side=1),
        live_unit(sc, "Red3", 80, 70, 5000.0, side=1, heading=80.0),
        live_unit(sc, "Parked", 80, 30, 50.0, side=1, speed_kt=0.0),
        live_unit(sc, "Sam", 10, 20, 100.0, side=1, category=2, speed_kt=30.0),
        live_unit(sc, "Neutral", 0, 30, 9000.0, side=0),
    ]
    return sc


def ask(sc, text):
    return sc.say(f"Stingray, Colt 1, {text}", S)


def _cockpit(sc, bearing):
    return sc.brain._format_cockpit_bearing(bearing)


@pytest.mark.parametrize("text", [
    "picture", "request picture", "any bandits in the area",
    "ready for tasking, request picture"])
def test_picture_groups_flying_enemies_from_bulls(flight, text):
    reply = ask(flight, text)
    assert reply.startswith("Colt 1-1, Stingray, 2 groups. Bulls ")
    assert "Angels 22, 2 aircraft. Bulls " in reply
    assert reply.endswith("Angels 5, single.")
    # A first call with a request in it is a check-in too.
    assert flight.phase() == Phase.STINGRAY


def test_picture_clean_is_not_the_same_as_no_data(flight):
    flight._traffic[:] = flight._traffic[:3]
    assert ask(flight, "picture") == "Colt 1-1, Stingray, picture clean."
    assert ask(flight, "bogey dope") == "Colt 1-1, Stingray, picture clean."
    flight._traffic.clear()
    assert ask(flight, "picture") == \
        "Colt 1-1, Stingray, unable, no radar picture."


def test_picture_is_short_enough_for_the_radio(flight):
    for n in range(8):
        flight._traffic.append(live_unit(
            flight, f"More{n}", 100 + n * 20, 80, 10000.0, side=1))
    reply = ask(flight, "picture")
    assert "10 groups, nearest." in reply
    assert reply.count("Bulls") == tactical.MAX_PICTURE_GROUPS


@pytest.mark.parametrize("text", [
    "bogey dope", "bogie dope please", "snap",
    "request vector to nearest bandit"])
def test_bogey_dope_is_the_nearest_group_from_the_pilot(flight, text):
    assert ask(flight, text) == (
        f"Colt 1-1, Stingray, bearing {_cockpit(flight, 0)}, 40 miles, "
        "Angels 22, hot, 2 aircraft.")


def test_a_red_pilot_gets_blue_as_the_enemy(flight):
    flight._traffic[0].coalition = 1
    assert "3 miles, Angels 15" in ask(flight, "bogey dope")


@pytest.mark.parametrize("bearing,miles,answer", [
    (0, 40, "hostile"), (200, 25, "friendly"), (0, 30, "neutral"),
    (140, 30, "clean")])
def test_declare_from_bulls(flight, bearing, miles, answer):
    from airspace import bearing_distance
    spot = live_unit(flight, "x", bearing, miles, 0.0)
    b, r = bearing_distance(*flight.brain.bullseye, spot.lat, spot.lon)
    assert ask(flight, f"declare, bulls {_cockpit(flight, b)} for {r:.0f}") \
        == f"Colt 1-1, Stingray, {answer}."


def test_declare_mixed_and_without_a_position(flight):
    flight._traffic.append(live_unit(flight, "Colt31", 0, 39, 20000.0))
    assert ask(flight, f"declare {_cockpit(flight, 0)} for 40").endswith(
        "furball.")
    assert "say Bulls bearing and range" in ask(flight, "declare")


@pytest.mark.parametrize("text,contains", [
    ("vector to home plate", "Kutaisi, heading"),
    ("request heading to Kutaisi", "Kutaisi, heading"),
    ("how far to base", "Kutaisi, heading"),
    ("vector to tanker", "Texaco 1, heading"),
    ("bingo, request vector to the tanker", "Texaco 1, heading"),
    ("where is Colt 2", "Colt 2-1, heading"),
    ("where's my wingman", "Colt 1-2, heading"),
    ("vector to number two", "Colt 1-2, heading"),
    ("where is Ford 1", "no Ford 1 on radar"),
    ("request vector to bullseye", "Bulls, heading"),
])
def test_vectors(flight, text, contains):
    assert contains in ask(flight, text)
    assert not flight.brain.pilots["Colt 1-1"].rtb_requested


def test_no_tanker_on_station(flight):
    flight._traffic[:] = flight._traffic[:3]
    assert "no boom tanker on radar" in ask(flight, "vector to tanker")


def test_a_repeated_vector_is_a_readback_and_can_be_replayed(flight):
    # An older clearance from Control must not be replayed instead.
    flight.brain._pilot("Colt 1-1").last_clearance = "Colt 1-1, Control, old."
    vector = ask(flight, "bogey dope")
    heading = _cockpit(flight, 0)
    assert ask(flight, "say again") == vector
    assert flight.say(f"{heading}, 40 miles, Colt 1", S) == ""
    assert "say again" in flight.say("150, 40 miles, Colt 1", S)


@pytest.mark.parametrize("text,reply", [
    ("on station", "roger"), ("fuel state 6.5", "roger"),
    ("splash one", "roger"), ("heading to bulls 090 for 30", "roger"),
    ("tally two bandits", ""), ("no joy", ""), ("defending", "")])
def test_reports_are_understood(flight, text, reply):
    answer = ask(flight, text)
    assert answer == (f"Colt 1-1, Stingray, {reply}." if reply else "")


@pytest.mark.parametrize("text,contains", [
    # Going home always wins, whatever else is in the call.
    ("splash one, RTB", "copy, RTB"),
    ("bingo, heading home", "copy, RTB"),
    ("picture clean, returning to base", "copy, RTB"),
    ("request Control", "contact Control"),
    ("request Kutaisi Control", "contact Control"),
    ("inbound for landing", "contact Kutaisi Control"),
    ("request vectors for runway 25", "vectors for runway 25"),
    # A position call is still checked.
    ("on station, bulls 250 for 10", "Confirm your position"),
    ("bullseye 065 for 40, angels 15, as fragged", "radar contact"),
    ("declaring an emergency", "copy your emergency"),
])
def test_services_do_not_swallow_the_sop_calls(flight, text, contains):
    assert contains in ask(flight, text)


def test_tasking_needs_no_earlier_call(flight):
    assert "training task: proceed to Bulls" in ask(flight, "request tasking")
    task = flight.brain.pilots["Colt 1-1"].stingray_training_tasks[-1]
    # A service in the middle leaves the task and its readback alone.
    assert "groups" in ask(flight, "picture")
    assert "readback correct" in flight.say(
        f"Proceed to Bulls {task['bearing']} for {task['range']}, Angels "
        f"{task['angels']}, Colt 1", S)
    assert not task["abandoned"]


@pytest.mark.parametrize("change", ["cancel RTB", "continuing mission",
                                    "request tasking"])
def test_a_pilot_can_change_their_mind_about_going_home(flight, change):
    ask(flight, "RTB")
    pilot = flight.brain.pilots["Colt 1-1"]
    ask(flight, "request Control")
    ask(flight, change)
    assert not pilot.rtb_requested and not pilot.pending_handoff_to
    assert flight.phase() == Phase.STINGRAY
    assert ask(flight, "RTB") == "Colt 1-1, Stingray, copy, RTB."


def test_calling_stingray_from_the_ramp_does_not_disturb_the_departure(
        airfield):
    sc = _new_flight(airfield)
    FLIGHT[0].at(sc)
    for step in FLIGHT[:3]:
        assert sc.say(step.say, step.to) == step.reply
        phase = sc.phase()
        assert "unable tasking" in ask(sc, "request tasking")
        ask(sc, "picture")
        assert sc.phase() == phase


REQUESTS = [
    "picture", "bogey dope", "declare, bulls 065 for 40", "vector to tanker",
    "vector to home plate", "where is Colt 2", "on station", "fuel state 6.5",
    "tally one", "splash one", "request tasking", "cancel tasking",
    "request CAP", "RTB", "cancel RTB", "request Control",
    "bullseye 065 for 40, angels 15", "bullseye 250 for 10", "say again",
    "what's my position from bulls", "as fragged", "radio check", "",
    "heading to bulls 090 for 30", "never mind", "help",
]


@pytest.mark.parametrize("seed", range(25))
def test_any_order_and_the_way_home_is_still_the_sop(flight, seed):
    """Twenty requests in random order, then the scripted RTB and arrival."""
    pick = random.Random(seed)
    for _ in range(20):
        text = pick.choice(REQUESTS)
        reply = ask(flight, text)
        assert reply is not None
        if text != "say again":
            assert "say again" not in reply.lower(), text
        assert flight.phase() in (Phase.STINGRAY, Phase.IDLE), text
    start = next(n for n, step in enumerate(FLIGHT)
                 if not isinstance(step, Auto) and "Miller Time" in step.say)
    ask(flight, "cancel RTB")  # so that the scripted RTB is the first one
    # Company out of the way: the arrival script has the runway to itself.
    flight._traffic.clear()
    for step in FLIGHT[start:]:
        if step.at is not None:
            step.at(flight)
        reply = (getattr(flight.brain, step.check)("Colt 1-1", flight._track())
                 if isinstance(step, Auto) else flight.say(step.say, step.to))
        assert (reply, flight.phase()) == (step.reply, step.phase), \
            (seed, step)


def test_a_saved_situation_keeps_what_stingray_saw(flight):
    before = ask(flight, "picture")
    saved = situation.capture(flight.brain, "Pilot", "x", S, flight._track(),
                              flight._traffic)
    assert not any(u["callsign"] in ("Parked", "Sam") for u in saved["traffic"])
    brain = situation.restore(saved)
    assert brain.handle(
        "Stingray, Colt 1, picture",
        situation.make_track(brain, "Colt11", saved["track"]), controller=S,
        traffic=situation.make_traffic(saved), speaker="Pilot") == before
