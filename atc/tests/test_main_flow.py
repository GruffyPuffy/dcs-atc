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

from dataclasses import dataclass, field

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


def _threshold(sc):
    sc.at_threshold("25").set_alt(sc.airfield.elevation_ft)


def _past_exit_west(sc):
    from airspace import bearing_distance
    ctr = sc.airfield.ctr
    bearing, miles = bearing_distance(
        ctr.center_lat, ctr.center_lon, *sc.airfield.gates["West"])
    _from_field(bearing, miles + 2, 1400.0, 250.0)(sc)


def _bullseye(bearing, miles, alt):
    def move(sc):
        sc.lat, sc.lon = _bearing_range_point(
            *sc.brain.bullseye, bearing - sc.brain.cockpit_bearing_offset_deg,
            miles)
        sc.alt, sc.speed = alt, 350.0
    return move


def _final(sc):
    sc.on_final("25", nm=3.0).set_alt(1100.0)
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
             "Ground, Colt 1, request clearance",
             "Colt 1 is ready to copy our clearance",
             "Ground, Colt 1, ready to copy clearance, exit west",
             "Colt 1, request departure clearance, intention to leave exit "
             "west",
         ]),
    Call(G, "After departure Exit West, 1500 ft or below, Colt 1", "",
         Phase.CLEARANCE, also=[
             "Exit west, 1,500 feet or below, Colt 1",
             "After departure exit west, not above 1500 feet, Colt 1",
         ]),
    Call(G, "Ground, Colt 1, requesting taxi",
         "Colt 1-1, Ground, cleared taxi Sierra Echo and hold short runway "
         "25.", Phase.TAXI, also=[
             "Ground, Colt 1, ready to taxi",
             "Colt 1, ready for taxi to active",
             "Kutaisi Ground, Colt 1, request taxi",
         ]),
    Call(G, "Cleared taxi Sierra Echo and hold short runway 25, Colt 1", "",
         Phase.TAXI, also=[
             "Taxi via Sierra Echo, hold short runway two five, Colt 1",
             "Sierra Echo, hold short 25, Colt 1",
         ]),
    Call(G, "Colt 1, holding short runway 25",
         "Colt 1-1, Ground, contact Tower on channel 7.", Phase.HOLDING,
         _threshold, also=[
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
             "Kutaisi Tower, good day, Colt 1, ready, holding point runway 25",
             "Tower, Colt 1, holding short runway 25, ready for departure",
             "Tower, Colt 1, ready for takeoff",
         ]),
    Call(T, "Line up and wait runway 25, Colt 1",
         "Colt 1-1, Tower, fly runway heading, cleared for takeoff runway "
         "25.", Phase.TAKEOFF, also=[
             "Lining up and waiting, runway two five, Colt 1",
             "Line up and wait, 25, Colt 1",
         ]),
    Call(T, "Runway heading, cleared for takeoff runway 25, Colt 1", "",
         Phase.TAKEOFF, also=[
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
         _past_exit_west),
    # ---- Control, departure ----
    Call(C, "Control, Colt 1, at 1500 ft",
         "Colt 1-1, Control, radar contact, climb to Angels 12.",
         Phase.AIRBORNE, also=[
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
             "Stingray, Colt 1, marking bulls zero six five for forty, "
             "angels 12",
             "Colt 1, marking bulls at zero six five four forty",
             "Colt 1, bullseye at 065 for 40, angels twelve",
         ]),
    Call(S, "Stingray, Colt 1, Miller Time, requesting RTB",
         "Colt 1-1, Stingray, copy, RTB.", Phase.STINGRAY, also=[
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
             "Two six zero to join via entry east, Colt 1",
             "Two, six, zero, for entry east, Colt 1",
             "Heading 260, entry east, Colt 1",
         ]),
    Call(C, "Descend to 5000 feet, Colt 1", "", Phase.INBOUND, also=[
        "Descending 5000 feet, Colt 1",
        "Down to five thousand, Colt 1",
    ]),
    # ---- Tower, arrival ----
    Call(T, "Tower, Colt 1, Entry East",
         "Colt 1-1, Tower, report runway in sight.", Phase.LANDING,
         _from_field(83, 8, 1500.0, 250.0), also=[
             "Kutaisi Tower, Colt 1, entry east, requesting overhead break",
             "Kutaisi Tower, good afternoon, Colt 1, entry east, 1500 feet",
         ]),
    Call(T, "Tower, Colt 1, runway in sight",
         "Colt 1-1, Tower, cleared for left overhead break runway 25.",
         Phase.LANDING, also=[
             "Colt 1, visual with the runway",
             "Runway in sight, Colt 1",
         ]),
    Call(T, "Cleared left overhead break runway 25, Colt 1", "",
         Phase.LANDING, also=[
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
             "Kutaisi Ground, Colt 1, runway vacated, request parking",
             "Ground, Colt 1, vacated runway 25, request taxi to the ramp",
         ]),
]


def _new_flight(airfield):
    brain = AtcBrain(
        tower=airfield.tower, runway="25", phraseology=Phraseology.load(),
        callsigns=CallsignRegistry(["Colt", "Ford"]), ground=airfield.ground,
        control=airfield.control, stingray=airfield.stingray,
        gates=list(airfield.gates), gate_locator=airfield.nearest_gate,
        airfield=airfield)
    brain.set_bullseye(42.05, 42.40)
    brain.remember_speaker("Pilot", "Colt 1-1")
    return Scenario(airfield, brain, callsign="Colt 1-1", speaker="Pilot")


def _fly(airfield, swap=None, wording=""):
    """Fly the whole script, replacing the call at `swap` with `wording`."""
    sc = _new_flight(airfield)
    for number, step in enumerate(FLIGHT):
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


def test_the_sop_flight_word_for_word(airfield):
    _fly(airfield)


@pytest.mark.parametrize("number,wording", [
    pytest.param(number, wording, id=f"{number}-{wording[:50]}")
    for number, step in enumerate(FLIGHT) if isinstance(step, Call)
    for wording in step.also])
def test_natural_wording_joins_the_same_flight(airfield, number, wording):
    _fly(airfield, number, wording)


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
