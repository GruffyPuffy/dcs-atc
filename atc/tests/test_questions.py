"""Any question, on any agency, at any time: answered, and nothing changes."""

import copy

import pytest

import questions
from brain import Controller, Phase
from scenario import live_unit
from test_main_flow import SCRIPTS, S, Auto, _new_flight

AGENCIES = list(Controller)

# (wording, kind). The first of each kind is also used in the flight below.
WORDINGS = [
    ("say my speed", "speed"), ("speed check", "speed"),
    ("what's my ground speed", "speed"), ("how fast am I going", "speed"),
    ("any speed restrictions", "speed_limit"),
    ("is there a speed limit", "speed_limit"),
    ("say my cleared airspeed", "speed_limit"),
    ("any speed restriction inside the control zone", "speed_limit"),
    ("what speed should I fly", "speed_limit"),
    ("say altimeter", "qnh"), ("request QNH", "qnh"),
    ("what's the current pressure at the field", "qnh"),
    ("can I get the altimeter setting please", "qnh"),
    ("how's the weather", "weather"), ("request weather", "weather"),
    ("what's the weather like over there", "weather"),
    ("say time", "time"), ("what time is it", "time"), ("time check", "time"),
    ("what's the field elevation", "elevation"),
    ("is the runway clear", "runway_clear"),
    ("is there anyone on the runway", "runway_clear"),
    ("any traffic on runway 25", "runway_clear"),
    ("what number am I for landing", "sequence"),
    ("who is ahead of us", "sequence"), ("am I number one", "sequence"),
    ("how many in the pattern", "pattern"), ("anyone on final", "pattern"),
    ("is the pattern busy", "pattern"),
    ("any other planes in the pattern", "pattern"),
    ("any traffic near me", "traffic"),
    ("request traffic information", "traffic"),
    ("do you see any traffic around us", "traffic"),
    ("anyone else up here", "traffic"),
    ("any delay for departure", "delay"),
    ("how long do I have to wait", "delay"),
    ("am I cleared to land", "cleared_land"),
    ("confirm we are cleared to land", "cleared_land"),
    ("am I cleared for takeoff", "cleared_takeoff"),
    ("which exit do I use", "exit"), ("what's my exit gate", "exit"),
    ("say my entry", "entry"), ("which entry do we take", "entry"),
    ("what's my assigned altitude", "altitude"),
    ("which way is the break", "break"),
    ("left or right break", "break"),
    ("where am I", "position"), ("say my position", "position"),
    ("how far out are we", "position"),
    ("do you have me on radar", "position"),
    ("are we inside the control zone", "zone"),
    ("what's the minimum safe altitude here", "terrain"),
    ("any high terrain ahead", "terrain"),
    ("what channel is Tower on", "channel"),
    ("where can I find Stingray", "channel"),
    ("who am I talking to", "identity"),
    ("what's my callsign", "callsign"),
    ("can you hear me", "hear"), ("are you there", "hear"),
    ("request low approach", "low_approach"),
    ("where is the tanker", "tanker"),
    ("any bandits around", "hostiles"),
    ("where is my wingman", "friend"),
    ("uh, quick question, can you tell me what is the QNH", "qnh"),
]
KINDS = {kind: text for text, kind in reversed(WORDINGS)}

# These have content for the normal flow, or state something.
NOT_QUESTIONS = [
    "on final, wind check", "ready for departure, any traffic",
    "request taxi", "request clearance", "traffic in sight",
    "traffic on the runway in sight, going around", "runway in sight",
    "QNH 2992", "confirm QNH 2992", "runway 25 in use, QNH 2992",
    "cleared to land runway 25", "clear of the runway", "request landing",
    "can I land", "inbound for landing", "at Entry East, 1500 feet",
    "exit west 1500 feet or below", "request exit north",
    "request entry north", "request vectors", "request picture",
    "request Stingray", "position is 15 miles east", "say again",
    "what's my clearance", "request information", "holding short, runway 25",
    "climbing to angels 12", "number one, runway in sight", "2", "",
]


@pytest.mark.parametrize(("text", "kind"), WORDINGS)
def test_wordings(text, kind):
    assert questions.parse(text).kind == kind


@pytest.mark.parametrize("text", NOT_QUESTIONS)
def test_other_calls_are_left_alone(text):
    assert questions.parse(text) is None


def test_no_sop_wording_is_a_question(brain):
    for script in SCRIPTS.values():
        for step in script:
            if not isinstance(step, Auto):
                for text in (step.say, *step.also):
                    assert brain._question(text, step.to) is None, text


def _company(sc):
    return [live_unit(sc, "Colt11", 0, 0, sc.alt, speed_kt=sc.speed),
            live_unit(sc, "Colt12", 90, 1, sc.alt),
            live_unit(sc, "Ford11", 45, 5, 8000.0),
            live_unit(sc, "Red1", 0, 40, 22000.0, side=1)]


@pytest.mark.parametrize("runway", SCRIPTS)
def test_every_question_before_every_sop_call(airfield, runway):
    """The whole flight stays word for word, whoever is asked whatever."""
    sc = _new_flight(airfield, runway)
    asked = 0
    for number, step in enumerate(SCRIPTS[runway]):
        if step.at is not None:
            step.at(sc)
        pilot = sc.brain._pilot("Colt 1-1")
        sc._traffic[:] = _company(sc)
        for agency in AGENCIES:
            for kind, text in KINDS.items():
                if agency == S and kind in questions.TACTICAL \
                        or agency in (S, Controller.CONTROL) \
                        and kind == "altitude":
                    continue  # part of that agency's own flow
                before = copy.deepcopy(pilot)
                reply = sc.say(f"Colt 1, {text}", agency)
                where = f"step {number}, {agency.value}: {text!r} -> {reply!r}"
                assert reply and "say again" not in reply, where
                # Asked again with "say again", also when a readback is owed.
                assert sc.say("Colt 1, say again", agency) == reply, where
                pilot.question_reply = before.question_reply
                assert pilot == before, where
                asked += 1
        sc._traffic.clear()
        if isinstance(step, Auto):
            reply = getattr(sc.brain, step.check)("Colt 1-1", sc._track())
        else:
            reply = sc.say(step.say, step.to)
        assert (reply, sc.phase()) == (step.reply, step.phase), \
            f"step {number}"
    assert asked > 2000


@pytest.fixture
def flight(airfield):
    """Six miles east at 1500 ft, flying west, with others around."""
    sc = _new_flight(airfield)
    sc.lat, sc.lon = airfield.ctr.center_lat, airfield.ctr.center_lon + 0.13
    sc.alt, sc.heading, sc.speed = 1500.0, 270.0, 300.0
    return sc


def _ask(sc, text, agency=Controller.TOWER, phase=None):
    if phase:
        sc.brain._pilot("Colt 1-1").phase = phase
    prefix = "Colt 1-1, "
    reply = sc.say(f"Colt 1, {text}", agency)
    assert reply.startswith(prefix)
    return reply.removeprefix(prefix).split(", ", 1)[1]


def test_traffic_is_given_from_the_nose(flight):
    flight._traffic[:] = [
        live_unit(flight, "Colt11", 0, 0, 1500.0),
        live_unit(flight, "Colt12", 270, 1, 1500.0),    # own wingman
        live_unit(flight, "Ford11", 330, 5, 8000.0),    # 60 degrees right
        live_unit(flight, "Parked", 270, 2, 50.0, speed_kt=0.0)]
    assert _ask(flight, "any traffic") \
        == "traffic, 2 o'clock, 5 miles, Angels 8."
    del flight._traffic[2]
    assert _ask(flight, "any traffic") == "no traffic within 20 miles."


def test_landing_number_counts_only_those_who_are_closer(flight):
    flight._traffic[:] = [
        live_unit(flight, "Colt11", 0, 0, 1500.0),
        live_unit(flight, "Ford11", 270, 4, 1000.0),
        live_unit(flight, "Ford21", 180, 1, 1500.0)]
    assert _ask(flight, "what number am I").startswith(
        "you are number 2, traffic ahead is 2 miles east")
    # Someone who is leaving is not in the way.
    flight.brain._pilot("Ford 1-1").phase = Phase.TAKEOFF
    assert _ask(flight, "what number am I") == "you are number 1."
    assert _ask(flight, "how many in the pattern").startswith(
        "2 other aircraft in the control zone, nearest 9 o'clock")


def test_the_runway_is_never_called_clear(flight, airfield):
    flight._traffic[:] = [live_unit(flight, "Colt11", 0, 0, 1500.0)]
    assert _ask(flight, "is the runway clear") == "no traffic on runway 25."
    flight.traffic_on_runway("25")
    assert _ask(flight, "is the runway clear") == "traffic on runway 25."
    assert "short delay" in _ask(flight, "any delay")


@pytest.mark.parametrize(("phase", "cleared", "answer"), [
    (Phase.LANDING, True, "affirm, runway 25, cleared to land."),
    (Phase.LANDING, False, "negative, continue approach."),
    (Phase.AIRBORNE, False, "negative."),
])
def test_am_i_cleared_to_land(flight, phase, cleared, answer):
    flight.brain._pilot("Colt 1-1").cleared_landing = cleared
    assert _ask(flight, "am I cleared to land", phase=phase) == answer


def test_am_i_cleared_for_takeoff(flight):
    flight.at_threshold("25").set_alt(100.0)
    ask = "am I cleared for takeoff"
    assert _ask(flight, ask, phase=Phase.TAKEOFF) \
        == "affirm, cleared for takeoff runway 25."
    # "Takeoff" is only said to a pilot who has the clearance.
    for phase in set(Phase) - {Phase.TAKEOFF}:
        answer = _ask(flight, ask, phase=phase)
        assert answer.startswith("negative") and "takeoff" not in answer


def test_answers_about_the_flight_itself(flight):
    pilot = flight.brain._pilot("Colt 1-1")
    assert _ask(flight, "where am I").startswith("I show you 6 miles east of")
    assert _ask(flight, "are we inside the control zone") \
        == "you are inside the control zone."
    assert _ask(flight, "which exit do I use") == "no exit assigned yet."
    pilot.exit_gate = "West"
    assert _ask(flight, "which exit do I use") == "your exit is Exit West."
    assert _ask(flight, "what's my assigned altitude", phase=Phase.HOLDING) \
        == "1500 ft or below until clear of the control zone."
    safe = _ask(flight, "say minimum safe altitude", Controller.CONTROL)
    assert "000 feet within 5 miles" in safe
    assert _ask(flight, "what channel is Stingray") \
        == "Stingray is on channel 3."


def test_wingman_and_other_flights(flight):
    flight._traffic[:] = [live_unit(flight, "Colt11", 0, 0, 1500.0),
                          live_unit(flight, "Colt12", 90, 3, 6000.0)]
    assert _ask(flight, "where is my wingman").startswith("Colt 1-2 is 9 miles")
    assert flight.say("Control, Colt 1, where is Ford 2",
                      Controller.CONTROL).endswith("negative, no Ford 2 on radar.")


def test_mission_time(flight, monkeypatch):
    assert "unable" in _ask(flight, "say time")
    now = [100.0]
    monkeypatch.setattr("brain.time.monotonic", lambda: now[0])
    flight.brain.set_mission_time(9 * 3600 + 34 * 60 + 50)
    now[0] += 15
    assert _ask(flight, "say time") == "time 0935."


def test_without_radar_the_answer_is_honest(flight):
    assert _ask(flight, "any traffic") == "unable, no radar picture."


def test_a_question_keeps_the_readback_reminder(brain):
    brain.remember_speaker("Pilot", "Colt 1")
    pilot = brain._pilot("Colt 1")
    pilot.readback_pending, pilot.readback_reminder_deadline = True, 123.0
    brain.handle("Colt 1, say altimeter", controller=Controller.GROUND,
                 speaker="Pilot")
    assert pilot.readback_pending and pilot.readback_reminder_deadline == 123.0


def test_speed_and_its_limit(flight, airfield):
    assert _ask(flight, "say my speed") == (
        "ground speed 300 knots, "
        "300 knots or less inside the control zone.")
    assert _ask(flight, "any speed restrictions") == (
        "300 knots or less inside the control zone.")
    flight.lon = airfield.ctr.center_lon + 1
    assert _ask(flight, "speed check", Controller.CONTROL) == (
        "ground speed 300 knots, no speed restriction.")
    assert _ask(flight, "say my cleared airspeed", Controller.CONTROL) == (
        "no speed restriction.")
