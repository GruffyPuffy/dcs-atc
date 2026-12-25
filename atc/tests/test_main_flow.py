"""The main road: the MA SOP flight, word for word, and the side roads onto it.

`FLIGHT` is the script from ATC.md section 12, with every reply exact. It is
the contract of the trainer: if a change alters a line here, the SOP script
itself changed, and that must be a decision and never a side effect.

`also` holds natural ways to say the same thing, as real pilots do. Each one is
flown as a complete flight: it must get the same reply and phase as the script,
and the rest of the flight must still go word for word as written. So a new
wording can widen the road but never move it.

To support a new wording, add it to `also` first and watch it fail.
"""

import copy
import re
from dataclasses import dataclass, field, replace

import pytest

from brain import AtcBrain, Controller, Phase, Phraseology
from callsigns import CallsignRegistry
from scenario import Scenario, _bearing_range_point, live_unit

G, T, C, S = (Controller.GROUND, Controller.TOWER, Controller.CONTROL,
              Controller.STINGRAY)


@dataclass
class Call:
    """One exchange. `say` is the SOP wording; `reply` is exact."""

    to: Controller
    say: str
    reply: str
    phase: Phase
    at: object = None  # moves the aircraft first
    also: list[str] = field(default_factory=list)


@dataclass
class Auto:
    """A call the bot makes by itself from radar."""

    check: object
    reply: str
    phase: Phase
    at: object = None


def _from_field(bearing, miles, alt, heading=0.0, speed=300.0):
    def move(sc):
        ctr = sc.airfield.ctr
        sc.lat, sc.lon = _bearing_range_point(
            ctr.center_lat, ctr.center_lon, bearing, miles)
        sc.alt, sc.heading, sc.speed = alt, heading, speed
    return move


def _ramp(sc):
    sc.park("Ramp South").set_alt(sc.airfield.elevation_ft)
    sc.speed = 0.0


def _threshold(sc):
    sc.at_threshold(sc.brain.runway).set_alt(sc.airfield.elevation_ft)


def _past_exit(sc):
    from airspace import bearing_distance
    ctr = sc.airfield.ctr
    gate = sc.brain._pilot("Colt 1-1").exit_gate
    bearing, miles = bearing_distance(
        ctr.center_lat, ctr.center_lon, *sc.airfield.gates[gate])
    _from_field(bearing, miles + 2, 1400.0, bearing)(sc)


def _bullseye(bearing, miles, alt):
    def move(sc):
        sc.lat, sc.lon = _bearing_range_point(
            *sc.brain.bullseye, bearing - sc.brain.cockpit_bearing_offset_deg,
            miles)
        sc.alt, sc.speed = alt, 350.0
    return move


def _final(sc):
    sc.on_final(sc.brain.runway, nm=3.0).set_alt(1100.0)
    sc.speed = 150.0


FLIGHT = [
    # ---- Ground ----
    Call(G, "Ground, Colt 1, single Hornet on Ramp South with information "
            "Oscar", "Colt 1-1, Ground, runway 25 in use, QNH 2992.",
         Phase.IDLE, _ramp, also=[
             "Kutaisi Ground, good morning, Colt 1, single F-18 on Ramp "
             "South, information Oscar",
             "Ground, Colt 1 with you, Ramp South, we have information Oscar",
         ]),
    Call(G, "Runway 25 in use, QNH 2992, Colt 1",
         "Colt 1-1, Ground, readback correct, advise when ready for "
         "clearance.", Phase.IDLE, also=[
             "25 in use, QNH two niner niner two, Colt 1",
             "Runway two five, QNH 2992, copied, Colt 1",
         ]),
    Call(G, "Ground, Colt 1, ready to copy clearance",
         "Colt 1-1, Ground, after departure Exit West, 1500 ft or below.",
         Phase.CLEARANCE, also=[
             "Colt one one, ready copy clearance",

             "Ground, Colt 1, request clearance",
             "Colt 1 is ready to copy our clearance",
             "Ground, Colt 1, ready to copy clearance, exit west",
             "Colt 1, request departure clearance, intention to leave exit "
             "west",
         ]),
    Call(G, "After departure Exit West, 1500 ft or below, Colt 1", "",
         Phase.CLEARANCE, also=[
             "After departure, exit west, one thousand five hundred feet or below, Colt 1",
             "Exit west, fifteen hundred or below, Colt 1",
             "out to departure, exit west, 1500 feet or below, Colt one",
             "after departure, exit west, 1500 feet, score below",
             "After departure, exit west one thousand five hundred feet from below, Colt one",

             "Exit west, 1,500 feet or below, Colt 1",
             "After departure exit west, not above 1500 feet, Colt 1",
         ]),
    Call(G, "Ground, Colt 1, requesting taxi",
         "Colt 1-1, Ground, cleared taxi Sierra Echo and hold short runway "
         "25.", Phase.TAXI, also=[
             "you're the one requesting taxi",
             "there's a ground, Colt one, ready to taxi",

             "Ground, Colt 1, ready to taxi",
             "Colt 1, ready for taxi to active",
             "Kutaisi Ground, Colt 1, request taxi",
         ]),
    Call(G, "Cleared taxi Sierra Echo and hold short runway 25, Colt 1", "",
         Phase.TAXI, also=[
             "taxi, Sierra Echo, hold short, two five, add a one one",

             "Taxi via Sierra Echo, hold short runway two five, Colt 1",
             "Sierra Echo, hold short 25, Colt 1",
         ]),
    Call(G, "Colt 1, holding short runway 25",
         "Colt 1-1, Ground, contact Tower on channel 7.", Phase.HOLDING,
         _threshold, also=[
             "Kutaisi Ground, Colt one, uh, holding short runway two five",
             "ground, Colt one, holding short, behind, Adder one, runway, two, five",

             "Ground, Colt 1, holding short runway two five",
             "Colt 1 is ready, holding short runway 25",
         ]),
    Call(G, "Channel 7, Colt 1", "", Phase.HOLDING, also=[
        "Over to Tower, button seven, Colt 1",
        "Switching Tower, channel seven, Colt 1",
        "Push button 7, Colt 1",
    ]),
    # ---- Tower, departure ----
    Call(T, "Tower, Colt 1, at runway 25, ready for departure",
         "Colt 1-1, Tower, line up and wait runway 25.", Phase.LINEUP, also=[
             "Kutaisi Tower is on hold short runway 25",
             "holding short runway to",

             "Kutaisi Tower, good day, Colt 1, ready, holding point runway 25",
             "Tower, Colt 1, holding short runway 25, ready for departure",
             "Tower, Colt 1, ready for takeoff",
         ]),
    Call(T, "Line up and wait runway 25, Colt 1",
         "Colt 1-1, Tower, fly runway heading, cleared for takeoff runway "
         "25.", Phase.TAKEOFF, also=[
             "line up the wait, runway 25, Colt one",
             "for one, line up and wait, two, five.",

             "Lining up and waiting, runway two five, Colt 1",
             "Line up and wait, 25, Colt 1",
         ]),
    Call(T, "Runway heading, cleared for takeoff runway 25, Colt 1", "",
         Phase.TAKEOFF, also=[
             "Colt one, cleared to take off on two five",
             "Colt one one, clear for takeoff",

             "Cleared for takeoff, runway two five, Colt 1",
             "Fly runway heading, clear for takeoff 25, Colt 1",
         ]),
    Call(T, "Tower, Colt 1, airborne", "", Phase.TAKEOFF,
         _from_field(250, 2, 900.0, 250.0), also=[
             "Colt 1, wheels up",
             "Tower, Colt 1 is off the ground",
         ]),
    Auto("check_departure_handoff",
         "Colt 1-1, Tower, contact Control on channel 8.", Phase.AIRBORNE,
         _past_exit),
    # ---- Control, departure ----
    Call(C, "Control, Colt 1, at 1500 ft",
         "Colt 1-1, Control, radar contact, climb to Angels 12.",
         Phase.AIRBORNE, also=[
             "Am I clear to elevate?",
             "Colt 1-1 just passed exit west on Kutaisi",
             "Exit west, 1,550",
             "Colt one, request higher",

             "Kutaisi Control, good day, Colt 1, passing 1500 feet",
             "Control, Colt 1, checking in, 1500 feet",
             "Control, Colt 1, departed Kutaisi exit west, inbound the range",
             "Control, Colt 1, airborne, climbing",
         ]),
    Call(C, "Climbing to Angels 12, Colt 1", "", Phase.AIRBORNE, also=[
        "Climb angels one two, Colt 1",
        "Up to angels 12, Colt 1",
    ]),
    Auto("check_stingray_handoff",
         "Colt 1-1, Control, contact Stingray on channel 3.", Phase.AIRBORNE,
         _bullseye(65, 40, 12000.0)),
    # ---- Stingray ----
    Call(S, "Stingray, Colt 1", "Colt 1-1, Stingray.", Phase.STINGRAY),
    Call(S, "Stingray, Colt 1, bullseye 065 for 40, Angels 12, as fragged",
         "Colt 1-1, Stingray, radar contact.", Phase.STINGRAY, also=[
             "Colt one one, Bulls, zero sixty-five, four forty, Angels twelve.",
             "Colt one, marking both, zero six five, four forty, twelve",
             "Dingray, Colt one, marking rules, zero, six, five, four, forty",
             "Colt one, marking goes 065, 4, 40",

             "Stingray, Colt 1, marking bulls zero six five for forty, "
             "angels 12",
             "Colt 1, marking bulls at zero six five four forty",
             "Colt 1, bullseye at 065 for 40, angels twelve",
         ]),
    Call(S, "Stingray, Colt 1, Miller Time, requesting RTB",
         "Colt 1-1, Stingray, copy, RTB.", Phase.STINGRAY, also=[
             "Stingray, Colt one, requesting R2-B",
             "Stingray, Colt one, request RGB",
             "Colt one, Miller time, requesting RGV",
             "Stingray, Colt one, requesting military R2D",

             "Stingray, Colt 1, bingo fuel, returning to base",
             "Colt 1, mission complete, heading home",
         ]),
    # ---- Control, arrival ----
    Call(C, "Kutaisi Control, Colt 1, inbound 35 miles east at Angels 12",
         "Colt 1-1, Control, radar contact, turn left heading 260 to join "
         "via Entry East.", Phase.INBOUND,
         _from_field(90, 35, 12000.0, 330.0), also=[
             "Kutaisi Control, Colt 1, RTB",
             "Control, Colt 1, 35 miles east, angels 12, inbound for landing",
             "Control, Colt 1, 35 miles east",
         ]),
    Call(C, "Left heading 260 to join via Entry East, Colt 1",
         "Colt 1-1, Control, descend and maintain 5000 feet.", Phase.INBOUND, also=[
             "now heading 260 to join via entry east, Colt one",
             "turn left heading two, six, zero, enter east, Colt one, one",
             "Colt one, turning left to 260 degrees for entry east",

             "Two six zero to join via entry east, Colt 1",
             "Two, six, zero, for entry east, Colt 1",
             "Heading 260, entry east, Colt 1",
         ]),
    Call(C, "Descend to 5000 feet, Colt 1", "", Phase.INBOUND, also=[
             "descent to 5000 feet, Colt one,",
             "descending, five thousand, fifty one",

        "Descending 5000 feet, Colt 1",
        "Down to five thousand, Colt 1",
    ]),
    # ---- Tower, arrival ----
    Call(T, "Tower, Colt 1, Entry East",
         "Colt 1-1, Tower, report runway in sight.", Phase.LANDING,
         _from_field(83, 8, 1500.0, 250.0), also=[
             "Kutaisi Tower, Colt one, close to, entry east,",
             "Colt one one, enter east, one thousand five hundred feet, for landing,",

             "Kutaisi Tower, Colt 1, entry east, requesting overhead break",
             "Kutaisi Tower, good afternoon, Colt 1, entry east, 1500 feet",
         ]),
    Call(T, "Tower, Colt 1, runway in sight",
         "Colt 1-1, Tower, cleared for left overhead break runway 25.",
         Phase.LANDING, also=[
             "and Kutaisi Tower, Colt one one, runway in use,",
             "3-4-1, runway in use",
             "and run my insight.",
             "Colt 4.1 Runway Inside",
             "Colt one, field in sight",

             "Colt 1, visual with the runway",
             "Runway in sight, Colt 1",
         ]),
    Call(T, "Cleared left overhead break runway 25, Colt 1", "",
         Phase.LANDING, also=[
             "cleared, board left hand overhead brake, runway two five,",
             "Colt one, clear left over, brake two, two, five",

             "Left overhead break, runway two five, Colt 1",
             "Leftover at break, runway 25, Colt 1",
         ]),
    Call(T, "Tower, Colt 1, on final",
         "Colt 1-1, Tower, wind calm, runway 25, cleared to land.",
         Phase.LANDING, _final, also=[
             "Colt 1, final, gear down",
             "Tower, Colt 1, short final runway 25",
             "Colt 1, on final, wind check",
         ]),
    Call(T, "Cleared to land runway 25, Colt 1", "", Phase.LANDING, also=[
        "Runway two five, cleared to land, Colt 1",
        "Clear to land 25, Colt 1",
    ]),
    Call(T, "Tower, Colt 1, runway vacated",
         "Colt 1-1, Tower, contact Ground on channel 6.", Phase.TAXI, _ramp,
         also=["Colt 1, clear of the runway", "Tower, Colt 1, off the runway"]),
    Call(G, "Ground, Colt 1, requesting taxi to parking",
         "Colt 1-1, Ground, cleared taxi to Ramp South via Whiskey.",
         Phase.TAXI, also=[
             "Ground, Colt one, at Bravo, requesting taxi.",
             "Colt one one, runway two five, vacay,",
             "Ground, Colt one one, off runway two five, exit, uh, uh, well,",
             "Colt one just vacated",
             "Correction, the Colt one is taxing to parking.",

             "Kutaisi Ground, Colt 1, runway vacated, request parking",
             "Ground, Colt 1, vacated runway 25, request taxi to the ramp",
         ]),
]


# The same flight on runway 07: out through the east, home from the west.
_ON_07 = [("25", "07"), ("two five", "zero seven"),
          ("two, five", "zero, seven"), ("Sierra Echo", "Whiskey"),
          ("Sierra, Echo", "Whiskey"), ("260", "083"),
          ("two six zero", "zero eight three"),
          ("two, six, zero", "zero, eight, three")]
_SWAP = {"east": "west", "west": "east", "left": "right", "right": "left"}


def _on_07(text: str) -> str:
    for old, new in _ON_07:
        text = re.sub(re.escape(old), new, text, flags=re.IGNORECASE)

    def swap(match):
        word = _SWAP[match[0].lower()]
        return word.capitalize() if match[0][0].isupper() else word
    return re.sub(r"\b(?:east|west|left|right)\b", swap, text,
                  flags=re.IGNORECASE)


def _step_on_07(step):
    at = {"inbound": _from_field(270, 35, 12000.0, 30.0),
          "Entry": _from_field(248, 8, 1500.0, 70.0),
          "airborne": _from_field(70, 2, 900.0, 70.0)}
    if isinstance(step, Auto):
        return step
    moved = next((move for word, move in at.items()
                  if step.at is not None and word in step.say), step.at)
    return replace(step, say=_on_07(step.say), reply=_on_07(step.reply),
                   at=moved, also=[_on_07(w) for w in step.also
                                   if "Leftover" not in w])


SCRIPTS = {"25": FLIGHT, "07": [_step_on_07(step) for step in FLIGHT]}


def _new_flight(airfield, runway="25"):
    airfield = copy.copy(airfield)
    airfield.set_active_runway(runway)
    brain = AtcBrain(
        tower=airfield.tower, runway=runway, phraseology=Phraseology.load(),
        callsigns=CallsignRegistry(["Colt", "Ford"]), ground=airfield.ground,
        control=airfield.control, stingray=airfield.stingray,
        gates=list(airfield.gates), gate_locator=airfield.nearest_gate,
        airfield=airfield)
    brain.set_bullseye(42.05, 42.40)
    brain.remember_speaker("Pilot", "Colt 1-1")
    return Scenario(airfield, brain, callsign="Colt 1-1", speaker="Pilot")


def _fly(airfield, swap=None, wording="", runway="25"):
    """Fly the whole script, replacing the call at `swap` with `wording`."""
    sc = _new_flight(airfield, runway)
    for number, step in enumerate(SCRIPTS[runway]):
        if step.at is not None:
            step.at(sc)
        if isinstance(step, Auto):
            said = step.check
            reply = getattr(sc.brain, step.check)("Colt 1-1", sc._track())
        else:
            said = wording if number == swap else step.say
            reply = sc.say(said, step.to)
        where = f"step {number}: {said!r}"
        if swap is not None and number > swap:
            where += f" (after {wording!r})"
        assert (reply, sc.phase()) == (step.reply, step.phase), where


@pytest.mark.parametrize("runway", SCRIPTS)
def test_the_sop_flight_word_for_word(airfield, runway):
    _fly(airfield, runway=runway)


@pytest.mark.parametrize("runway,number,wording", [
    pytest.param(runway, number, wording,
                 id=f"{runway}-{number}-{wording[:50]}")
    for runway, script in SCRIPTS.items()
    for number, step in enumerate(script) if isinstance(step, Call)
    for wording in step.also])
def test_natural_wording_joins_the_same_flight(airfield, runway, number,
                                               wording):
    _fly(airfield, number, wording, runway)


@pytest.mark.parametrize("remark,agency,contains", [
    ("Colt 1, say again", None, ""),
    ("Colt 1, wind check", T, "wind calm"),
    ("Colt 1, radio check", None, ""),
    ("Colt 1, request picture", None, ""),
    ("Colt 1, bogey dope", S, "bearing"),
    ("Colt 1, vector to home plate", S, "Kutaisi, heading"),
    ("Colt 1, where is my wingman", S, "Colt 1-2, heading"),
    ("Colt 1, declare, bulls 065 for 40", S, "friendly"),
    ("Colt 1, on station", S, "roger"),
    ("Colt 1, tally two bandits", S, ""),
    ("Colt 1, request CAP tasking", S, "unable CAP"),
])
def test_side_questions_never_move_the_flight(airfield, remark, agency,
                                              contains):
    """Asked after every call, the flight must still reach parking."""
    sc = _new_flight(airfield)
    for number, step in enumerate(FLIGHT):
        if step.at is not None:
            step.at(sc)
        if S == agency:
            sc._traffic[:] = [live_unit(sc, "Colt12", 90, 2, 12000.0),
                              live_unit(sc, "Bandit", 0, 40, 20000.0, side=1)]
        if isinstance(step, Auto):
            reply = getattr(sc.brain, step.check)("Colt 1-1", sc._track())
        else:
            reply = sc.say(step.say, step.to)
        assert (reply, sc.phase()) == (step.reply, step.phase), \
            f"step {number} after {remark!r}"
        if isinstance(step, Call) and agency in (None, step.to):
            answer = sc.say(remark, step.to)
            assert contains in (answer or "")
            assert sc.phase() == step.phase, f"{remark!r} after step {number}"


def test_a_second_flight_needs_no_reset(airfield):
    """Parked after landing, the next flight starts with a normal check-in."""
    sc = _new_flight(airfield)
    for flight in (1, 2, 3):
        # Control hands out a new climb level per departure; hold it still.
        sc.brain._next_departure_climb_angels = 12
        for number, step in enumerate(FLIGHT):
            if step.at is not None:
                step.at(sc)
            if isinstance(step, Auto):
                reply = getattr(sc.brain, step.check)("Colt 1-1", sc._track())
            else:
                reply = sc.say(step.say, step.to)
            assert (reply, sc.phase()) == (step.reply, step.phase), \
                f"flight {flight}, step {number}"


def test_the_stingray_checkin_and_position_call_can_be_left_out(airfield):
    """Neither is a condition for going home: the arrival stays word for word."""
    sc = _new_flight(airfield)
    skipped = 0
    for number, step in enumerate(FLIGHT):
        if step.at is not None:
            step.at(sc)
        if isinstance(step, Auto):
            reply = getattr(sc.brain, step.check)("Colt 1-1", sc._track())
        elif step.to == S and "RTB" not in step.say:
            skipped += 1
            continue
        else:
            reply = sc.say(step.say, step.to)
        assert (reply, sc.phase()) == (step.reply, step.phase), \
            f"step {number}"
    assert skipped == 2


def fly_to(airfield, call: str) -> Scenario:
    """The scripted flight, stopped just before the SOP call `call`.

    Use it to put wording from a log into an exact situation when the log does
    not hold the pilot's state itself.
    """
    sc = _new_flight(airfield)
    for step in FLIGHT:
        if step.at is not None:
            step.at(sc)
        if isinstance(step, Auto):
            getattr(sc.brain, step.check)("Colt 1-1", sc._track())
        elif step.say == call:
            return sc
        else:
            sc.say(step.say, step.to)
    raise ValueError(f"no such call in FLIGHT: {call!r}")
