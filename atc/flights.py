"""The parts of a flight, and whole flights, for simulated pilots.

Every function flies one `flying.Pilot` and is a generator: one `yield` is one
tick. The calls are the SOP wording for "Colt 1" on runway 25; `words` turns
them into the pilot's own callsign and the runway in use.
"""

from __future__ import annotations

import math
import random
import re

import misheard
from airspace import bearing_distance
from brain import Controller, Phase
from monitor import TICK_S
from scenario import _bearing_range_point as bearing_range_point
from scenario import _runway_point as runway_point

G, T, C, S = (Controller.GROUND, Controller.TOWER, Controller.CONTROL,
              Controller.STINGRAY)

# The same flight on runway 07: out through the east, home from the west.
_ON_07 = [("25", "07"), ("two five", "zero seven"),
          ("two, five", "zero, seven"), ("Sierra Echo", "Whiskey"),
          ("Sierra, Echo", "Whiskey"), ("260", "083"),
          ("two six zero", "zero eight three"),
          ("two, six, zero", "zero, eight, three")]
_SWAP = {"east": "west", "west": "east", "left": "right", "right": "left"}


def on_07(text: str) -> str:
    for old, new in _ON_07:
        text = re.sub(re.escape(old), new, text, flags=re.IGNORECASE)

    def swap(match):
        word = _SWAP[match[0].lower()]
        return word.capitalize() if match[0][0].isupper() else word
    return re.sub(r"\b(?:east|west|left|right)\b", swap, text,
                  flags=re.IGNORECASE)

def words(p, text):
    """The SOP wording for this pilot's name and the runway in use."""
    text = text.replace("Colt 1", p.callsign[:-2])
    return on_07(text) if p.brain.runway == "07" else text


def call(p, text, to):
    return p.say(words(p, text), to)


CHANNELS = {"Ground": 6, "Tower": 7, "Control": 8, "Stingray": 3}


def push(p, agency, on):
    """The SOP answer to "contact Tower on channel 7", on the old frequency:
    different for a single aircraft and for a flight."""
    channel = CHANNELS[agency]
    if p.wing is not None:
        return call(p, f"Colt 1, channel {channel}, push", on)
    return p.say(f"{agency} on {channel}, {p.callsign}", on)


def check_in(p, agency):
    """A flight checks in on a new channel before the lead calls ATC."""
    if p.wing is not None:
        call(p, "Colt 1", agency)
        for number, wing in enumerate(p.wings or [p.wing], 2):
            wing.say(str(number), agency)


def go_and_push(p, point, kt, alt, agency, on):
    """Fly on to `point`; answer the handoff the moment it comes."""
    def told():
        return re.search(rf"contact (?:Kutaisi )?{agency}", p.last_heard())
    yield from p.go(point, kt, alt, until=told)
    if told():
        push(p, agency, on)
        yield from p.go(point, kt, alt)


def ships(p):
    size = {1: "two", 2: "three", 3: "four"}.get(len(p.wings), "two")
    return f"{size}-ship Hornets" if p.wing else "single Hornet"


def south(p):
    """Which side of the runway the southern taxiway is on."""
    return -1 if p.brain.runway == "25" else 1


def assigned_exit(p):
    """The exit, or straight out for a pilot who never got one."""
    return (p.brain._pilot(p.callsign).exit_gate
            or p.airfield.departure_gates(p.brain.runway)[0])


def where(p):
    """The position report of an inbound flight: miles, direction, angels."""
    ctr = p.airfield.ctr
    bearing, miles = bearing_distance(ctr.center_lat, ctr.center_lon,
                                      p.lat, p.lon)
    side = ("north", "northeast", "east", "southeast", "south", "southwest",
            "west", "northwest")[round(bearing / 45) % 8]
    return f"{miles:.0f} miles {side} at Angels {p.alt / 1000:.0f}"


def ahead(p, miles):
    """The point that many miles in front of the aircraft."""
    return bearing_range_point(p.lat, p.lon, p.heading, miles)


def on_final(p, miles):
    """True once the aircraft is lined up and within `miles` of landing."""
    left = bearing_distance(p.lat, p.lon, *p.runway(0))[1]
    return (left <= miles and p.airfield.is_on_final(p.lat, p.lon, p.heading))


# ---- the parts of a flight ----

def taxi_out(p, ramp="Ramp South"):
    field = p.airfield.elevation_ft
    yield  # the monitor sees the player join
    check_in(p, G)
    for text in ("Ground, Colt 1-1",
                 f"Colt 1-1, {ships(p)} on {ramp} with information Oscar",
                 "25 in use, QNH 2992, Colt 1-1",
                 "Colt 1-1, ready to copy clearance"):
        call(p, text, G)
        yield from p.wait(2)
    turn = re.search(r"turn (?:left|right)", p.last_heard())
    p.say(f"After departure{f' {turn[0]},' if turn else ''} "
          f"Exit {assigned_exit(p)}, 1500 ft or below, {p.callsign}", G)
    yield from p.wait(2)
    for text in ("Colt 1-1, requesting taxi",
                 "Cleared taxi Sierra Echo and hold short Runway 25, Colt 1-1"):
        call(p, text, G)
        yield from p.wait(2)
    yield from p.go(p.runway(-0.05, (p.from_side or south(p)) * 0.06), 20,
                    field)
    p.speed = 0
    call(p, "Colt 1-1 holding short, Runway 25", G)
    yield
    push(p, "Tower", G)
    yield
    check_in(p, T)


def line_up(p):
    call(p, "Line up and wait 25, Colt 1-1", T)
    yield from p.go(p.runway(0.01), 10, p.airfield.elevation_ft)
    p.heading, p.speed = p.airfield.runway_heading(), 0
    yield from p.until(lambda: p.phase() == Phase.TAKEOFF)


def take_off(p, reads_back=True):
    field = p.airfield.elevation_ft
    if reads_back:
        turnout = re.search(r"(?:left|right) turnout", p.last_heard())
        turn = (turnout[0].capitalize().replace("turnout", "turn out")
                if turnout else "Runway heading")
        p.say(f"{turn}, cleared for take-off, {p.brain.runway}, {p.callsign}", T)
    yield from p.go(p.runway(0.3), 80, field)
    yield from p.go(p.runway(0.9), 150, field)
    yield from p.go(p.runway(3), 250, 1400)


def get_airborne(p):
    """Report ready, and wait as long as Tower says hold short."""
    call(p, "Tower, Colt 1-1, at runway 25, ready for departure", T)
    yield
    yield from p.until(lambda: p.told("line up") or p.told("cleared for "
                                                           "takeoff"), 1000)
    yield from line_up(p)
    yield from take_off(p)


def leave(p, talks=True, pushes=True):
    """Out over the exit and up to where Stingray takes over."""
    bearing, miles = p.to_gate(assigned_exit(p))
    yield from p.go(p.from_field(bearing, miles + 12), 300, 1400,
                    until=lambda: p.phase() == Phase.AIRBORNE)
    if talks:
        push(p, "Control", T)
        yield
        check_in(p, C)
        call(p, "Control, Colt 1-1, at 1500 ft", C)
        yield from p.go(p.from_field(bearing, miles + 12), 300, 1400,
                        until=lambda: p.climb())
        if not p.climb():  # not understood
            call(p, "Control, Colt 1-1, at 1500 ft", C)
        if p.climb():
            call(p, f"Climbing to Angels {p.angels()}, Colt 1-1", C)
    yield from p.go(p.from_field(bearing, miles + 12), 300, 1400,
                    until=lambda: p.climb())
    far, high = p.from_field(bearing, miles + 25), (p.angels() or 12) * 1000
    if talks and pushes:
        yield from go_and_push(p, far, 350, high, "Stingray", C)
    else:
        yield from p.go(far, 350, high)


def mission(p, out=None):
    """Out to 60 miles and back to 35, against the landing direction or in
    the direction `out`."""
    yield
    check_in(p, S)
    call(p, "Stingray, Colt 1-1", S)
    yield from p.wait(2)
    call(p, f"Colt 1-1, Bullseye {p.sky.bulls(p)}, "
            f"Angels {p.alt / 1000:.0f}, as fragged", S)
    if out is None:
        out = 90 if p.brain.runway == "25" else 270
    yield from p.wait(2)
    call(p, "Colt 1 pushing", S)
    yield from p.go(p.from_field(out, 60), 480, p.alt)
    call(p, "Colt 1-1, one away", S)
    if p.wing is not None:
        for wing in p.wings or [p.wing]:
            wing.say(f"{wing.callsign}, one away", S)
    yield from p.wait(2)
    call(p, "Colt 1 Miller Time, requesting RTB", S)
    yield from go_and_push(p, p.from_field(out, 35), 400, p.alt, "Control", S)


def come_home(p, talks=True):
    """From the check-in with Control to the entry, obeying every altitude."""
    p.cleared, p.when_clear = 0.0, False
    if talks:
        check_in(p, C)
        p.say(f"Kutaisi Control, {p.callsign}", C)
        yield
        for _ in range(3):
            miles, high = where(p).split(" at ")
            p.say(f"{p.callsign}, {ships(p)}, inbound, {miles} of Kutaisi at "
                  f"{high}, lowest state 4.5", C)
            if p.brain._pilot(p.callsign).entry_gate:
                break
            yield from p.wait(5)
    else:
        p.say(f"Kutaisi Control, {p.callsign[:-2]}, inbound {where(p)}", C)
    yield
    if talks:
        pilot = p.brain._pilot(p.callsign)
        p.say(f"{pilot.arrival_join_heading} to join via "
              f"{pilot.entry_gate}, {p.callsign}", C)
        yield
        if p.cleared:
            p.say(f"Descend to {p.cleared:.0f} feet, {p.callsign}", C)
    else:
        p.cleared = p.alt
    gate = p.gate(p.brain._pilot(p.callsign).entry_gate)
    last, pushed = p.cleared, not talks
    while bearing_distance(p.lat, p.lon, *gate)[1] > 0.3:
        yield from p.go(gate, 350, until=lambda: p.cleared != last or (
            not pushed and p.told("contact Tower")))
        if not pushed and p.told("contact Tower"):
            push(p, "Tower", C)
            pushed = True
        if p.cleared != last and talks:
            p.say(f"Descend to {p.cleared:.0f} feet, {p.callsign}", C)
        last = p.cleared


def pattern(p):
    """Entry report, overhead break, and round to a two-mile final."""
    check_in(p, T)
    p.say(f"Tower, {p.callsign}, "
          f"{p.brain._pilot(p.callsign).entry_gate}", T)
    if p.told("report runway in sight"):
        p.say(f"Report runway in sight, {p.callsign}", T)
    yield from p.go(p.runway(-4), 300, 1500)
    call(p, "Colt 1-1, runway in sight", T)
    yield
    call(p, "Cleared for left overhead break runway 25, Colt 1-1", T)
    yield from circuit(p, 300, reports=p.reports_turns)


def circuit(p, kt=250, reports=False):
    """The break, downwind and the turn to final, as real pilots flew them in
    the recorded flights: 0.7 miles radius, and rolling out a mile from the
    runway. Ends when cleared to land, or half a mile out without."""
    side = south(p)
    width = side * 2 * TURN_NM
    yield from p.go(p.runway(0.4), kt, 1500)
    p.breaks += 1
    if reports:
        call(p, "Colt 1-1, in the break", T)
    yield from half_turn(p, 0.4, side, kt, 190, 1400)
    yield from p.go(p.runway(-1.1, width), 170, 1250)
    if reports:
        call(p, "Colt 1-1, turning final", T)
        if p.told("cleared to land"):
            read_back_landing(p)
    yield from half_turn(p, -1.1, side, 185, 150, 800, to_final=True)
    if reports and not p.landing_read_back:
        call(p, "Colt 1-1 on final", T)
    yield from p.go(p.runway(-0.5), 140, 500, until=lambda: (
        p.landing_read_back or p.told("cleared to land")))


def read_back_landing(p):
    if not p.landing_read_back:
        call(p, "Runway 25, cleared to land, Colt 1-1", T)
        p.landing_read_back = True


TURN_NM = 0.72


def half_turn(p, along, side, kt, kt_after, alt, to_final=False):
    """180 degrees around a point beside the runway: from over the centreline
    to downwind, or from downwind to final."""
    turned = 0.0
    while turned < math.pi:
        done = turned / math.pi
        p.speed = kt + (kt_after - kt) * done
        turned = min(math.pi,
                     turned + p.speed * TICK_S / 3600 / TURN_NM)
        forward, out = math.sin(turned), 1 - math.cos(turned)
        if to_final:
            forward, out = -forward, 2 - out
        p.lat, p.lon = p.runway(along + TURN_NM * forward,
                                side * TURN_NM * out)
        p.heading = (p.airfield.runway_heading(p.brain.runway)
                     + side * math.degrees(turned)
                     + (180 if to_final else 0)) % 360
        p.alt += max(-200.0, min(200.0, alt - p.alt))
        yield


def land(p, stops_for=0):
    """Land and roll out; `stops_for` ticks, block the runway first.

    Returns False if Tower sent the aircraft around before touchdown.
    """
    field = p.airfield.elevation_ft
    read_back_landing(p)
    p.landing_read_back = False
    yield from p.go(p.runway(0.1), 140, field,
                    until=lambda: p.told("go around"))
    if p.told("go around"):
        return False
    yield from p.go(p.runway(0.8), 100, field)
    if stops_for:
        p.speed = 0
        yield from p.wait(stops_for)
    yield from p.go(p.runway(1.1), 40, field, until=lambda: p.told("vacate"))
    side = p.airfield.landing_exit_side(p.brain.runway, "Ramp South")
    p.say(f"vacate {side}, {p.callsign}", T)
    yield from p.go(p.runway(1.1), 40, field)
    return True


def vacate(p):
    field = p.airfield.elevation_ft
    yield from p.go(p.runway(1.1, south(p) * 0.08), 15, field)
    push(p, "Ground", T)
    yield
    check_in(p, G)
    call(p, "Ground, Colt 1-1", G)
    yield
    for _ in range(3):
        reply = call(p, "Colt 1-1, runway 25 vacated, requesting taxi to "
                        "parking", G)
        yield
        if "taxi to" in reply:
            p.say(f"Cleared to {reply.split('taxi to ')[-1].rstrip('.')}, "
                  f"{p.callsign}", G)
            break
    yield from p.go(p.airfield.parking_areas["Ramp South"], 20, field)


def whole_flight(p, out=None):
    yield from taxi_out(p)
    yield from get_airborne(p)
    yield from leave(p)
    yield from mission(p, out)
    yield from come_home(p)
    yield from pattern(p)
    yield from land(p)
    yield from vacate(p)


def lead_flight(p):
    """The same, going around when there is no landing clearance."""
    yield from taxi_out(p)
    yield from get_airborne(p)
    yield from leave(p)
    yield from mission(p)
    yield from come_home(p)
    yield from pattern(p)
    yield from down(p)


def silent_flight(p):
    """A pilot who flies it right but misses every handoff and readback."""
    yield from taxi_out(p)
    call(p, "Tower, Colt 1, at runway 25, ready for departure", T)
    yield
    yield from line_up(p)
    yield from take_off(p, reads_back=False)
    yield from leave(p, talks=False)
    out = 90 if p.brain.runway == "25" else 270
    yield from p.go(p.from_field(out, 35), 480, 12000)
    yield from come_home(p, talks=False)
    yield from pattern(p)
    yield from land(p)
    yield from vacate(p)


def from_north(p, talks=True):
    yield
    p.lat, p.lon = p.from_field(0, 42)
    p.alt = 15000
    yield
    yield from come_home(p, talks)


# ---- flights for traffic scenarios: pilots who do what ATC says ----

def arrival(p, stops_for=0):
    """Home and down, going around until there is a landing clearance."""
    yield
    yield from come_home(p)
    yield from pattern(p)
    yield from down(p, stops_for)


def down(p, stops_for=0):
    """From the pattern to the ground, however many circuits it takes."""
    while True:
        if p.told("cleared to land") or (p.landing_read_back
                                         and not p.told("go around")):
            if (yield from land(p, stops_for)):
                break
        p.landing_read_back = False
        if p.told("go around"):
            call(p, "Going around, Colt 1", T)
        else:
            call(p, "Tower, Colt 1, going around, no landing clearance", T)
        yield from p.go(p.runway(0), 160, 1500)
        yield from circuit(p)
    yield from vacate(p)


def departure_when(p, moment):
    """Taxi out and hold short; report ready at the given moment."""
    yield from taxi_out(p)
    yield from p.until(moment, 1000)
    yield from get_airborne(p)
    yield from leave(p)


def stray_onto_runway(p, moment):
    """Taxi out, and roll onto the runway without a clearance."""
    yield from taxi_out(p)
    yield from p.until(moment, 1000)
    field = p.airfield.elevation_ft
    yield from p.go(p.runway(0.3), 25, field)
    p.speed = 0
    for _ in range(45):
        if p.told("without clearance"):
            break
        yield
    call(p, "Tower, Colt 1, sorry, vacating the runway", T)
    yield from p.go(p.runway(0.3, south(p) * 0.08), 25, field)
    p.speed = 0


# ---- pilots who do not do what ATC says; each breaks one thing ----

def climb_out(p, gate=None, alt=1400, kt=300, miles=12):
    """Out over a gate, the assigned one if not told otherwise; answers the
    handoff to Control and checks in, but flies `alt` whatever Control says."""
    bearing, distance = p.to_gate(gate or assigned_exit(p))
    away = p.from_field(bearing, distance + miles)
    yield from p.go(away, kt, alt, until=lambda: p.told("contact Control"))
    push(p, "Control", T)
    yield
    p.say(f"Control, {p.callsign[:-2]}, at {alt} ft", C)
    yield from p.go(away, kt, alt)
    if p.climb():
        call(p, f"Climbing to Angels {p.angels()}, Colt 1", C)
    yield from p.go(p.from_field(bearing, distance + miles + 15), kt, alt)


def departs(p, **how):
    yield from taxi_out(p)
    yield from get_airborne(p)
    yield from climb_out(p, **how)


def departs_without_clearance(p):
    """Rolls onto the runway and takes off straight from holding short."""
    yield from taxi_out(p)
    yield from p.go(p.runway(0.01), 20, p.airfield.elevation_ft)
    yield from take_off(p, reads_back=False)
    call(p, "Tower, Colt 1, airborne", T)
    yield from climb_out(p)


def arrives(p, alt=None, kt=350, gate=None, pattern_kt=300, pattern_alt=1500):
    """Home and down, at an altitude, speed or entry of the pilot's own."""
    yield
    p.say(f"Kutaisi Control, {p.callsign[:-2]}, inbound {where(p)}", C)
    yield
    assigned = p.brain._pilot(p.callsign).entry_gate
    p.say(f"heading {p.brain._pilot(p.callsign).arrival_join_heading} to join "
          f"via {assigned}, {p.callsign}", C)
    yield
    p.say(f"descending {p.cleared or alt or p.alt:.0f} feet, {p.callsign}", C)
    entry = gate or assigned
    yield from p.go(p.gate(entry), kt, alt)
    p.say(f"Tower, {p.callsign[:-2]}, Entry {entry.split()[-1]}", T)
    yield from p.go(p.runway(-5), pattern_kt, pattern_alt)
    yield from p.go(p.runway(-4), pattern_kt, pattern_alt)
    call(p, "Tower, Colt 1, runway in sight", T)
    yield
    call(p, "Cleared left overhead break runway 25, Colt 1", T)
    yield from p.go(p.runway(0.4), pattern_kt, pattern_alt)
    yield from circuit(p, min(pattern_kt, 300))
    yield from down(p)


def arrives_silent(p):
    """Straight in from outside and down, without a word on the radio."""
    yield
    yield from p.go(p.runway(-6), 350, 2000)
    yield from p.go(p.runway(-2), 200, 900)
    yield from p.go(p.runway(0.1), 140, p.airfield.elevation_ft)
    yield from p.go(p.runway(1.1), 60, p.airfield.elevation_ft)
    p.speed = 0
    yield from p.wait(20)


def ignores_go_around(p):
    """Lands on an occupied runway although told to go around."""
    yield
    yield from come_home(p)
    yield from pattern(p)
    yield from p.go(p.runway(0.1), 140, p.airfield.elevation_ft)
    yield from p.go(p.runway(0.5), 80, p.airfield.elevation_ft)
    p.speed = 0
    yield from p.wait(20)
    call(p, "Tower, Colt 1, runway vacated", T)


# ---- everything Stingray offers, and pilots who forget or are slow ----

def tasking(p):
    """Every Stingray service on the way to a training task, then home."""
    yield from taxi_out(p)
    yield from get_airborne(p)
    yield from leave(p)
    yield
    for text in ("Stingray, Colt 1",
                 "Stingray, Colt 1, as fragged",
                 "Stingray, Colt 1, picture",
                 "Colt 1, bogey dope",
                 "Colt 1, declare, Bulls {bulls}",
                 "Colt 1, vector to tanker",
                 "Colt 1, where is Ford 2",
                 "Colt 1, vector to home plate",
                 "Colt 1, request CAP",
                 "Stingray, Colt 1, fuel state 6.5",
                 "Stingray, Colt 1, requesting training tasking"):
        call(p, text.format(bulls=p.sky.bulls(p.sky.state.ai[0])), S)
        yield from p.wait(5)
    task = p.brain._pilot(p.callsign).stingray_training_tasks[-1]
    call(p, f"Proceed to Bulls {task['bearing']} for {task['range']}, "
            f"Angels {task['angels']}, Colt 1", S)
    target, high = (task["target_lat"], task["target_lon"]), task["angels"]
    yield from p.go(target, 450, high * 1000)
    yield from p.until(lambda: p.told("complete"), 30)
    call(p, "Stingray, Colt 1, picture", S)
    yield from p.wait(5)
    call(p, "Stingray, Colt 1, cancel RTB, continuing mission", S)
    yield from p.wait(5)
    call(p, "Stingray, Colt 1, Miller Time, requesting RTB", S)
    yield from go_and_push(
        p, p.from_field(90 if p.brain.runway == "25" else 270, 35), 400, 12000,
        "Control", S)
    yield from arrival(p)


def forgetful(p):
    """Asks again for everything that was just said, at every step."""
    def ask(agency, *questions):
        for question in questions:
            p.say(f"{question}, {p.callsign[:-2]}", agency)
            yield from p.wait(4)
    yield
    call(p, "Ground, Colt 1, single Hornet on Ramp South with information "
            "Oscar", G)
    yield from ask(G, "say again the QNH", "which runway is in use")
    call(p, "Runway 25 in use, QNH 2992, Colt 1", G)
    yield
    call(p, "Ground, Colt 1, ready to copy clearance", G)
    yield from ask(G, "say again", "what was my exit",
                   "what altitude was that")
    p.say(f"After departure Exit {assigned_exit(p)}, 1500 ft or below, "
          f"{p.callsign[:-2]}", G)
    yield
    call(p, "Ground, Colt 1, requesting taxi", G)
    yield from ask(G, "say again the taxi route", "how is the wind")
    call(p, "Cleared taxi Sierra Echo and hold short runway 25, Colt 1", G)
    yield from p.go(p.runway(-0.05, south(p) * 0.06), 20,
                    p.airfield.elevation_ft)
    p.speed = 0
    call(p, "Colt 1, holding short runway 25", G)
    yield from ask(G, "which channel is Tower")
    push(p, "Tower", G)
    yield from get_airborne(p)
    yield from ask(T, "what is my exit", "how high can I go")
    yield from leave(p, pushes=False)
    yield from ask(C, "what altitude am I cleared to", "how far to base",
                   "which channel is Stingray")
    push(p, "Stingray", C)
    call(p, "Stingray, Colt 1", S)
    out = 90 if p.brain.runway == "25" else 270
    yield from p.go(p.from_field(out, 40), 480, 12000)
    yield from ask(S, "where am I", "what time is it", "any traffic near me")
    call(p, "Stingray, Colt 1, requesting RTB", S)
    yield from ask(S, "which channel is Control")
    yield from p.go(p.from_field(out, 32), 400, 12000)
    push(p, "Control", S)
    yield
    p.say(f"Kutaisi Control, {p.callsign[:-2]}, inbound {where(p)}", C)
    yield from ask(C, "say again the heading", "which entry was that")
    pilot = p.brain._pilot(p.callsign)
    p.say(f"heading {pilot.arrival_join_heading} to join via "
          f"{pilot.entry_gate}, {p.callsign}", C)
    yield from ask(C, "say again the altitude", "what is the runway in use")
    yield from p.go(p.gate(pilot.entry_gate), 350)
    yield from ask(C, "am I cleared to land")
    p.say(f"Tower, {p.callsign[:-2]}, {pilot.entry_gate}", T)
    yield from ask(T, "what number am I", "how is the wind")
    yield from p.go(p.runway(-4), 300, 1500)
    call(p, "Tower, Colt 1, runway in sight", T)
    yield from ask(T, "left or right break")
    call(p, "Cleared left overhead break runway 25, Colt 1", T)
    yield from circuit(p, 300)
    yield from ask(T, "am I cleared to land")
    if (yield from land(p)):
        yield from vacate(p)


QUESTIONS = ("wind check", "what is the QNH", "which runway is in use",
             "any traffic near me", "what number am I", "where am I",
             "am I cleared to land", "what is my exit", "which entry was that",
             "what altitude am I cleared to", "is the runway clear",
             "how far to base", "what time is it", "radio check",
             "which channel is Tower", "are there others inbound",
             "how is the weather", "am I cleared for takeoff", "say again",
             "left or right break", "how high is the terrain here")


def curious(p, flight, chance=0.02):
    """Any flight, with questions at any moment to whoever it talked to last."""
    for _ in flight:
        yield
        last = p.brain.pilots.get(p.callsign)
        if last and last.last_controller and random.random() < chance:
            heard = len(p.sky.heard)
            p.say(f"{random.choice(QUESTIONS)}, {p.callsign[:-2]}",
                  Controller(last.last_controller))
            for answer in p.sky.heard[heard:]:
                answer.aside = True


# ---- combat: talk that ATC must not mistake for something else ----

SHOUTS = ("fox three", "Fox 2!", "fox 3 two-ship", "fox 1, bullseye 045 for 30",
          "rifle", "magnum, SA-6", "two away", "bombs away", "guns guns guns",
          "pitbull", "splash one", "splash one bandit, bullseye 030 for 40",
          "defending", "defending east", "notching north", "missile inbound",
          "missile! missile! break right!", "SAM launch, 2 o'clock",
          "there's a missile after me", "singer SA-11 north", "trashed",
          "mud 6, bearing 030", "spiked", "spike 030", "incoming missile")
# Only on Stingray: at the field these words have another meaning.
TACTICAL_SHOUTS = (
    "going hot", "turning cold", "in hot", "off west", "in from the north",
    "cranking left", "pumping", "committing", "engaging northern bandit",
    "tally one", "no joy", "visual", "blind", "contact, 030 for 40, 20 thousand",
    "bogey, 2 o'clock", "bandit bullseye 030 for 40, angels 20", "merged",
    "judy", "sorted", "winchester fox three", "knock it off", "naked",
    "music on", "feet dry", "fence in", "break left, bandit on your six",
    "bugout south", "check your six", "extending east", "cleared to engage?")


def shout(p, text, agency):
    """Combat talk. Whatever ATC says, it may not move the flight."""
    pilot = p.brain._pilot(p.callsign)
    before = (pilot.phase, pilot.formation, pilot.last_clearance)
    reply = p.say(text, agency)
    after = (pilot.phase, pilot.formation, pilot.last_clearance)
    if before[0] == Phase.AIRBORNE and agency == S:
        after = before  # their first call to Stingray
    if after != before or "say again" in reply:
        raise RuntimeError(f"{text!r} on {agency.value}: {before} became "
                           f"{after}, answer {reply!r}")
    for answer in p.sky.heard[-1:] if reply else []:
        answer.aside = True
    return reply


def excited(p, flight, chance=0.03):
    """Any flight, with combat talk at any moment on whatever is tuned in."""
    for _ in flight:
        yield
        last = p.brain.pilots.get(p.callsign)
        if last and last.last_controller and random.random() < chance:
            agency = Controller(last.last_controller)
            shout(p, random.choice(SHOUTS + TACTICAL_SHOUTS if agency == S
                                   else SHOUTS)
                  + random.choice(("", f", {p.callsign[:-2]}")), agency)


def closing(p, flight, kt=480, stop_nm=12):
    """A flight that the enemy aircraft in the sky fly towards."""
    for _ in flight:
        for unit in p.sky.state.ai:
            if unit.coalition == 1:
                bearing, miles = bearing_distance(unit.lat, unit.lon, p.lat,
                                                  p.lon)
                unit.heading = bearing
                if miles > stop_nm:
                    unit.lat, unit.lon = bearing_range_point(
                        unit.lat, unit.lon, bearing, kt * TICK_S / 3600)
        yield


def _bandits(p):
    return [u for u in p.sky.state.ai if u.coalition == 1]


def dogfight(p):
    """Checks in, meets two bandits, shoots them down and goes home."""
    yield
    call(p, "Stingray, Colt 1", S)
    yield from p.wait(3)
    call(p, f"Stingray, Colt 1, bullseye {p.sky.bulls(p)}, "
            f"Angels {p.alt / 1000:.0f}, as fragged", S)
    station = p.go(p.from_field(20, 60), 420, p.alt)
    yield from p.go(p.from_field(20, 60), 420, p.alt,
                    until=lambda: p.told("threat"))
    lead = _bandits(p)[0]
    shout(p, f"Colt 1, contact, group bullseye {p.sky.bulls(lead)}, 22 thousand",
          S)
    for text in ("Colt 1, committing", "Colt 1, spiked",
                 "Colt 1, fox three two-ship", "Cranking left",
                 "Pitbull, pumping", "Colt 1, defending",
                 "Missile! Missile! Breaking right!", "He's right behind me!",
                 "Colt 1, trashed, turning hot", "Colt 1, tally two, engaging",
                 "Fox 2!", "Guns, guns, guns"):
        yield from _some(station, 4)
        shout(p, text, S)
    del p.sky.state.ai[:1]
    yield from _some(station, 3)
    shout(p, "Colt 1, splash one", S)
    del p.sky.state.ai[:1]
    yield from _some(station, 5)
    shout(p, "Colt 1, splash two, winchester fox three", S)
    yield from _some(station, 5)
    shout(p, "Colt 1, knock it off, fence out", S)
    yield from _some(station, 5)
    call(p, "Stingray, Colt 1, picture", S)
    yield from _some(station, 5)
    call(p, "Stingray, Colt 1, Miller Time, requesting RTB", S)
    yield from go_and_push(
        p, p.from_field(90 if p.brain.runway == "25" else 270, 35), 420, 15000,
        "Control", S)
    yield from arrival(p)


def _some(flight, ticks):
    """A few ticks of a flight that goes on later."""
    for _ in range(ticks):
        next(flight, None)
        yield


def strike(p):
    """Attacks on the ground under fire, is hit, and limps home."""
    yield
    call(p, "Stingray, Colt 1", S)
    station = p.go(p.from_field(340, 70), 420, p.alt)
    for text in ("Colt 1, pushing", "Colt 1, fence in",
                 "Colt 1, mud SA-6, bearing 350", "Colt 1, magnum SA-6",
                 "Colt 1, in hot", "Colt 1, rifle", "Colt 1, two away",
                 "Colt 1, off west", "Colt 1, shack, good effect",
                 "Colt 1, SAM launch, 2 o'clock", "Defending!",
                 "Flares, flares, break left!", "Colt 1, cleared to engage?",
                 "Colt 1, I'm hit"):
        yield from _some(station, 6)
        shout(p, text, S)
    yield from _some(station, 5)
    call(p, "Colt 1, returning to base", S)
    yield from go_and_push(
        p, p.from_field(90 if p.brain.runway == "25" else 270, 35), 350, 15000,
        "Control", S)
    yield from arrival(p)


def wrong_radio(p):
    """Fights with the wrong radio selected, on the way out and home."""
    yield from taxi_out(p)
    yield from get_airborne(p)
    shout(p, "Colt 1, fox three", T)
    shout(p, "Colt 1, missile inbound", T)
    yield from leave(p, pushes=False)
    for text in ("Colt 1, defending", "Missile! Missile! Break right!",
                 "Colt 1, missile inbound", "Colt 1, fox 3 two-ship",
                 "Colt 1, splash one bandit, bullseye 030 for 40",
                 "Colt 1, spiked 030"):
        shout(p, text, C)
        yield from p.wait(3)
    push(p, "Stingray", C)
    yield from mission(p)
    yield from arrival(p)


# ---- more than one flight by the book ----

def wingman(p, lead, ticks=2):
    """Flies where the lead was a few seconds ago, and says nothing."""
    trail = []
    while lead.flight is not None or trail:
        if lead.flight is not None:
            trail.append((lead.lat, lead.lon, lead.alt, lead.heading,
                          lead.speed))
        if len(trail) > ticks or lead.flight is None:
            p.lat, p.lon, p.alt, p.heading, p.speed = trail.pop(0)
        yield


def _seeing(lead, trail, flight):
    """Fly, and remember where the lead flew."""
    for _ in flight:
        trail.append((lead.lat, lead.lon, lead.alt, lead.heading, lead.speed))
        yield


def in_formation(p, lead, place=1, rolls=0, gap=0, talks=False, trail=None):
    """A wingman as they really fly: number `place` + 1 of the flight.

    Lines up with the lead and rolls `rolls` ticks after the one ahead (0: a
    formation takeoff), joins up, and flies on the wing. Over the runway each
    flies straight on for `gap` ticks more before their own break and landing;
    with 0 the flight lands in formation. Says nothing, or reports the break
    and final when it `talks`. With the `trail` of the lead until now, joins up
    from where they are.
    """
    field, behind, trail = p.airfield.elevation_ft, 0.0, trail or []
    if trail:
        nearest = min(range(len(trail)), key=lambda i: bearing_distance(
            p.lat, p.lon, *trail[i][:2])[1])
        behind = float(len(trail) - 1 - nearest)
    rolling = False
    while lead.flight is not None and not (gap and lead.breaks):
        trail.append((lead.lat, lead.lon, lead.alt, lead.heading, lead.speed))
        on_runway = lead.alt < field + 30 and lead.speed > 60
        rolling = rolling or on_runway
        flying = p.alt > field + 30
        # Taxis behind the one ahead; in the air 25% faster, until joined up.
        wanted = (0 if flying else place * rolls if rolling else
                  2 * place if lead.speed else 0)
        behind = (max(wanted, behind - 0.25) if flying else
                  min(wanted, behind + 1) if wanted > behind else
                  max(wanted, behind - 1))
        del trail[:-200]
        p.lat, p.lon, p.alt, p.heading, p.speed = trail[
            -1 - min(int(behind), len(trail) - 1)]
        if flying and not on_runway and behind:
            p.speed *= 1.25
        if lead.speed or flying:
            p.lat, p.lon = bearing_range_point(
                p.lat, p.lon, p.heading + 120, 0.02 * place)
        yield
    if lead.flight is None:
        return
    # The lead has broken.
    p.breaks += 1
    yield from p.go(p.runway(0.4 + place * gap * 300 * TICK_S / 3600), 300, 1500)
    yield from _wing_lands(p, lead, talks)


def ripple_takeoff(p, lead, place, rolls=5, sleeps=False):
    """The MA "rocket ripple": #1 and #2 line up; #3 and #4 wait on the taxiway
    and take off without a stop, `rolls` ticks after the one ahead. Then in
    formation. One who `sleeps` stays there."""
    field, side = p.airfield.elevation_ft, p.from_side or south(p)
    p.queued = False
    yield from p.wait(25 + 4 * place)
    yield from p.go(p.runway(-0.05, side * (0.06 + 0.03 * place)), 20, field)
    p.speed, p.queued = 0, True
    if place == 1:
        yield from p.until(lambda: (
            p.airfield.runway_occupied([lead.unit()]) or lead.speed > 60), 1000)
        yield from p.go(p.runway(0.01, side * 0.008), 20, field)
        p.speed = 0
    yield from p.until(lambda: lead.speed > 60, 1000)
    # The way from the taxiway to the runway takes some of the time.
    trail = []
    yield from _seeing(lead, trail, p.wait(
        place * rolls - (rolls if place > 1 else 0)))
    if sleeps:
        yield from p.wait(300)
        return
    yield from _seeing(lead, trail, _rolls(p, place))
    yield from in_formation(p, lead, place, gap=3, trail=trail)


def _rolls(p, place):
    field = p.airfield.elevation_ft
    if place > 1:
        yield from p.go(p.runway(0.0), 30, field)
    yield from p.go(p.runway(0.3), 80, field)
    yield from p.go(p.runway(0.9), 150, field)
    yield from p.go(p.runway(3), 250, 1400)


def leaves_with(p, ramp, ready):
    """Taxi out from a ramp, and off when the wingmen are `ready` too."""
    yield from taxi_out(p, ramp)
    yield from p.until(ready, 1000)
    yield from get_airborne(p)
    yield from leave(p)


def _may_land(p, lead):
    """What the lead hears as "3-ship" is for all of them."""
    calls = [h.text for h in p.sky.heard
             if (h.callsign == p.callsign or h.callsign == lead.callsign
                 and "-ship " in h.text)
             and re.search("cleared to land|go around", h.text)]
    return bool(calls) and "go around" not in calls[-1]


def _wing_lands(p, lead, talks):
    field, side = p.airfield.elevation_ft, south(p)
    width = side * 2 * TURN_NM
    while True:
        if talks:
            p.say(f"{p.callsign}, in the break", T)
        yield from half_turn(p, _along(p), side, 300, 190, 1400)
        yield from p.go(p.runway(-1.1, width), 170, 1250)
        if talks:
            p.say(f"{p.callsign}, turning final", T)
        yield from half_turn(p, -1.1, side, 185, 150, 800, to_final=True)
        yield from p.go(p.runway(-0.5), 140, 500)
        if _may_land(p, lead):
            yield from p.go(p.runway(0.1), 140, field,
                            until=lambda: not _may_land(p, lead))
            if _may_land(p, lead):
                break
        yield from p.go(p.runway(0.4), 250, 1500)
    yield from p.go(p.runway(0.8), 100, field)
    yield from p.go(p.runway(1.1), 40, field)
    yield from p.go(p.runway(1.1, side * 0.08), 15, field)
    yield from p.go(p.airfield.parking_areas["Ramp South"], 20, field)


def _along(p):
    """How far past the threshold the aircraft is, along the runway."""
    bearing, miles = bearing_distance(*p.runway(0), p.lat, p.lon)
    return miles * math.cos(math.radians(
        bearing - p.airfield.runway_heading(p.brain.runway)))


def touch_and_go(p):
    """Home, one touch-and-go, and then a full stop."""
    yield
    yield from come_home(p)
    yield from pattern(p)
    call(p, "Tower, Colt 1, request touch and go", T)
    yield
    if p.told("cleared touch and go"):
        call(p, "Cleared touch and go runway 25, Colt 1", T)
        yield from p.go(p.runway(0.2), 140, p.airfield.elevation_ft + 5)
        yield from p.go(p.runway(0.7), 150, p.airfield.elevation_ft + 5)
        yield from p.go(p.runway(2), 200, 1500)
    yield from circuit(p)
    yield from down(p)


TOUCH, OVER, STOP = "touch", "over", "stop"


def finish(p, how):
    """How an approach ends: a touch-and-go, or flying over the runway."""
    field = p.airfield.elevation_ft
    if how == TOUCH:
        yield from p.go(p.runway(0.2), 140, field + 5)
        yield from p.go(p.runway(0.7), 150, field + 5)
    else:
        yield from p.go(p.runway(0.2), 160, field + 400)
    p.landing_read_back = False
    yield from p.go(p.runway(2), 200, 1500)


def _has_clearance(p):
    pilot = p.brain._pilot(p.callsign)
    return pilot.cleared_landing or pilot.touch_and_go_pending


def rounds(p, endings, talks):
    """Circuits from a half-mile final, and at last a landing. `talks` is how
    often the pilot says what they do. Without a clearance they go around."""
    endings = list(endings)
    for _ in range(12):
        how = endings[0] if endings else STOP
        if how == TOUCH and random.random() < talks:
            call(p, random.choice((
                "Tower, Colt 1, request touch and go",
                "Tower, Colt 1, on final, touch and go")), T)
            yield
        if not _has_clearance(p):
            how = OVER
        elif endings:
            endings.pop(0)
        if how == STOP:
            if (yield from land(p)):
                p.stopped = True
                yield from vacate(p)
                return
            how = OVER
        if how == OVER and random.random() < talks:
            call(p, "Tower, Colt 1, going around", T)
        yield from finish(p, how)
        if how == TOUCH and random.random() < talks / 2:
            call(p, random.choice(("Tower, Colt 1, on the go",
                                   "Tower, Colt 1, going around")), T)
        yield from circuit(p, reports=random.random() < talks / 2)


def circuits(p, endings, talks=0.5):
    yield
    yield from come_home(p)
    yield from pattern(p)
    yield from rounds(p, endings, talks)


def tags_along(p, lead, behind, splits):
    """A silent wingman: the same way as the lead, some ticks later. When
    `splits` they do the other thing once: land when the lead flies on, or fly
    on when the lead lands."""
    trail, final = [], False
    while lead.flight is not None or trail:
        if lead.flight is not None:
            trail.append((lead.lat, lead.lon, lead.alt, lead.heading,
                          lead.speed))
        if len(trail) > behind or lead.flight is None:
            p.lat, p.lon, p.alt, p.heading, p.speed = trail.pop(0)
        was, final = final, bool(lead.breaks and p.alt < 900
                                 and on_final(p, 0.6))
        if final and not was and splits and random.random() < 0.5:
            if _has_clearance(p):
                yield from rounds(p, random.choice(([], [OVER], [TOUCH])), 0)
                return
        yield


def mayday(p):
    """Calls an emergency on the way in, and lands."""
    yield
    p.say(f"Mayday mayday mayday, {p.callsign[:-2]}, engine failure, "
          "landing Kutaisi", C)
    yield
    yield from arrival(p)


def quits(p, flight, when):
    """Leaves the server in the middle of a flight."""
    for _ in flight:
        yield
        if when():
            p.online = False
            return


def mumbled(p, how_much=0.08):
    """Makes the radio of a pilot bad: words are lost or misheard, and the
    figures of a position run together. Told to say again, or not answered,
    the pilot repeats it, clearly the third time."""
    clear = p.say

    def garble(word):
        if random.random() > how_much:
            return word
        return random.choice(("", misheard.one_word(word)))

    def say(text, controller):
        # The pilot who reads something back does not expect an answer.
        asks = re.match(r"(?:Kutaisi )?(?:Ground|Tower|Control|Stingray),", text)
        for attempt in range(3):
            said = text if attempt == 2 else " ".join(filter(
                None, map(garble, misheard.any_position(text).split())))
            reply = clear(said or "uh", controller)
            if "say again" not in reply and (reply or not asks):
                break
        return reply
    p.say = say


def every_call_misheard(p):
    """The pilot says all of it right; one thing in every call is misheard."""
    clear = p.say

    def say(text, controller):
        heard = misheard.any_position(text)
        ways = [said for _, _, said in misheard.variants(heard)]
        return clear(random.choice(ways) if ways else heard, controller)
    p.say = say


def touches_squawk(p, flight, chance):
    """Flies, but sets the code of somebody else once the name is fixed."""
    for _ in flight:
        pilot = p.brain.pilots.get(p.callsign)
        if (pilot and pilot.phase.value not in ("Idle", "Clearance")
                and not pilot.parking_cleared and random.random() < chance):
            p.squawk = random.choice(("0110", "0301", "0000", "1200", "7700", ""))
        yield


def later(p, seconds, flight):
    """The same flight, some time from now."""
    yield from p.wait(int(seconds / TICK_S))
    yield from flight


def slow_to_answer(p, late=14):
    """Does everything right, but answers half a minute late every time."""
    answer = p.say

    def later(text, agency):
        waiting.append([late, text, agency])
    waiting: list[list] = []

    def talk():
        for call_ in list(waiting):
            call_[0] -= 1
            if call_[0] <= 0:
                waiting.remove(call_)
                answer(call_[1], call_[2])
    yield
    p.say(f"Kutaisi Control, {p.callsign[:-2]}, inbound {where(p)}", C)
    pilot, last = p.brain._pilot(p.callsign), ""
    entry, landed, flight = pilot.entry_gate, False, None
    later(f"heading {pilot.arrival_join_heading} to join via {entry}, "
          f"{p.callsign}", C)
    flight = p.go(p.gate(entry), 350)
    p.cleared = p.alt
    for _ in flight:
        if p.last_heard() != last and "descend" in p.last_heard():
            last = p.last_heard()
            later(f"descending {p.cleared:.0f} feet, {p.callsign}", C)
        talk()
        yield
    waiting.clear()
    p.say(f"Tower, {p.callsign[:-2]}, {entry}", T)
    yield from p.go(p.runway(-4), 300, 1500)
    call(p, "Tower, Colt 1, runway in sight", T)
    later(f"Cleared left overhead break runway {p.brain.runway}, "
          f"{p.callsign[:-2]}", T)
    for _ in circuit(p, 300):
        talk()
        yield
    if (yield from land(p)):
        yield from vacate(p)
