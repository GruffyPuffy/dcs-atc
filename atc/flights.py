"""The parts of a flight, and whole flights, for simulated pilots.

Every function flies one `flying.Pilot` and is a generator: one `yield` is one
tick. The calls are the SOP wording for "Colt 1" on runway 25; `words` turns
them into the pilot's own callsign and the runway in use.
"""

from __future__ import annotations

import math
import random
import re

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
    for text in (f"Ground, Colt 1, single Hornet on {ramp} with "
                 "information Oscar",
                 "Runway 25 in use, QNH 2992, Colt 1",
                 "Ground, Colt 1, ready to copy clearance"):
        call(p, text, G)
        yield from p.wait(2)
    p.say(f"After departure Exit {assigned_exit(p)}, 1500 ft or below, "
          f"{p.callsign[:-2]}", G)
    yield from p.wait(2)
    for text in ("Ground, Colt 1, requesting taxi",
                 "Cleared taxi Sierra Echo and hold short runway 25, Colt 1"):
        call(p, text, G)
        yield from p.wait(2)
    yield from p.go(p.runway(-0.05, south(p) * 0.06), 20, field)
    p.speed = 0
    call(p, "Colt 1, holding short runway 25", G)
    yield
    call(p, "Channel 7, Colt 1", T)
    yield


def line_up(p):
    call(p, "Line up and wait runway 25, Colt 1", T)
    yield from p.go(p.runway(0.01), 10, p.airfield.elevation_ft)
    p.heading, p.speed = p.airfield.runway_heading(), 0
    yield from p.until(lambda: p.phase() == Phase.TAKEOFF)


def take_off(p, reads_back=True):
    field = p.airfield.elevation_ft
    if reads_back:
        turnout = re.search(r"(?:left|right) turnout", p.last_heard())
        p.say(f"{turnout[0].capitalize() if turnout else 'Runway heading'}, "
              f"cleared for takeoff runway {p.brain.runway}, "
              f"{p.callsign[:-2]}", T)
    yield from p.go(p.runway(0.3), 80, field)
    yield from p.go(p.runway(0.9), 150, field)
    yield from p.go(p.runway(3), 250, 1400)


def get_airborne(p):
    """Report ready, and wait as long as Tower says hold short."""
    call(p, "Tower, Colt 1, at runway 25, ready for departure", T)
    yield
    yield from p.until(lambda: p.told("line up") or p.told("cleared for "
                                                           "takeoff"), 400)
    yield from line_up(p)
    yield from take_off(p)


def leave(p, talks=True):
    """Out over the exit and up to where Stingray takes over."""
    bearing, miles = p.to_gate(assigned_exit(p))
    yield from p.go(p.from_field(bearing, miles + 12), 300, 1400,
                    until=lambda: p.phase() == Phase.AIRBORNE)
    if talks:
        call(p, "Channel 8, Colt 1", T)
        yield
        call(p, "Control, Colt 1, at 1500 ft", C)
        yield from p.go(p.from_field(bearing, miles + 12), 300, 1400,
                        until=lambda: p.climb())
        call(p, f"Climbing to Angels {p.angels()}, Colt 1", C)
    yield from p.go(p.from_field(bearing, miles + 12), 300, 1400,
                    until=lambda: p.climb())
    yield from p.go(p.from_field(bearing, miles + 25), 350, p.angels() * 1000)


def mission(p, out=None):
    """Out to 60 miles and back to 35, against the landing direction or in
    the direction `out`."""
    call(p, "Channel 3, Colt 1", C)
    yield
    call(p, "Stingray, Colt 1", S)
    if out is None:
        out = 90 if p.brain.runway == "25" else 270
    yield from p.go(p.from_field(out, 60), 480, p.alt)
    call(p, "Stingray, Colt 1, Miller Time, requesting RTB", S)
    yield from p.go(p.from_field(out, 35), 400, p.alt)


def come_home(p, talks=True):
    """From the check-in with Control to the entry, obeying every altitude."""
    p.cleared, p.when_clear = 0.0, False
    p.say(f"Kutaisi Control, {p.callsign[:-2]}, inbound {where(p)}", C)
    yield
    if talks:
        pilot = p.brain._pilot(p.callsign)
        p.say(f"heading {pilot.arrival_join_heading} to join via "
              f"{pilot.entry_gate}, {p.callsign}", C)
        yield
        if p.cleared:
            p.say(f"descending {p.cleared:.0f} feet, {p.callsign}", C)
    else:
        p.cleared = p.alt
    gate = p.gate(p.brain._pilot(p.callsign).entry_gate)
    last = p.cleared
    while bearing_distance(p.lat, p.lon, *gate)[1] > 0.3:
        yield from p.go(gate, 350, until=lambda: p.cleared != last)
        if p.cleared != last and talks:
            p.say(f"descending {p.cleared:.0f} feet, {p.callsign}", C)
        last = p.cleared


def pattern(p):
    """Entry report, overhead break, and round to a two-mile final."""
    p.say(f"Tower, {p.callsign[:-2]}, "
          f"{p.brain._pilot(p.callsign).entry_gate}", T)
    yield from p.go(p.runway(-4), 300, 1500)
    call(p, "Tower, Colt 1, runway in sight", T)
    yield
    call(p, "Cleared left overhead break runway 25, Colt 1", T)
    yield from circuit(p, 300)


def circuit(p, kt=250):
    """The break, downwind and the turn to final, as real pilots flew them in
    the recorded flights: 0.7 miles radius, and rolling out a mile from the
    runway. Ends when cleared to land, or half a mile out without."""
    side = south(p)
    width = side * 2 * TURN_NM
    yield from p.go(p.runway(0.4), kt, 1500)
    yield from half_turn(p, 0.4, side, kt, 190, 1400)
    yield from p.go(p.runway(-1.1, width), 170, 1250)
    yield from half_turn(p, -1.1, side, 185, 150, 800, to_final=True)
    yield from p.go(p.runway(-0.5), 140, 500,
                    until=lambda: p.told("cleared to land"))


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
    call(p, "Cleared to land runway 25, Colt 1", T)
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
    call(p, "Channel 6, Colt 1", T)
    yield
    for _ in range(3):
        reply = call(p, "Ground, Colt 1, requesting taxi to parking", G)
        yield
        if "taxi to" in reply:
            p.say(f"{reply.split('Ground, ')[-1]} {p.callsign}", G)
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
        if p.told("cleared to land"):
            if (yield from land(p, stops_for)):
                break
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
    call(p, "Channel 8, Colt 1", T)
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
    call(p, "Channel 3, Colt 1", C)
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
    yield from p.go(p.from_field(90 if p.brain.runway == "25" else 270, 35),
                    400, 12000)
    call(p, "Channel 8, Colt 1", S)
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
    call(p, "Channel 7, Colt 1", G)
    yield from get_airborne(p)
    yield from ask(T, "what is my exit", "how high can I go")
    yield from leave(p)
    yield from ask(C, "what altitude am I cleared to", "how far to base",
                   "which channel is Stingray")
    call(p, "Channel 3, Colt 1", C)
    call(p, "Stingray, Colt 1", S)
    out = 90 if p.brain.runway == "25" else 270
    yield from p.go(p.from_field(out, 40), 480, 12000)
    yield from ask(S, "where am I", "what time is it", "any traffic near me")
    call(p, "Stingray, Colt 1, requesting RTB", S)
    yield from ask(S, "which channel is Control")
    yield from p.go(p.from_field(out, 32), 400, 12000)
    call(p, "Channel 8, Colt 1", S)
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


# What speech recognition makes of words on a bad day.
_MISHEARD = {"tower": "power", "colt": "cold", "ford": "for", "uzi": "easy",
             "dodge": "dodged", "runway": "run away", "cleared": "clear",
             "ground": "round", "ready": "red", "land": "lend", "two": "to",
             "exit": "exist", "entry": "and three", "climbing": "climbin",
             "descending": "ascending", "departure": "the parter"}


def mumbled(p, how_much=0.08):
    """Makes the radio of a pilot bad: words are lost or misheard. Told to say
    again, or not answered, the pilot repeats it, clearly the third time."""
    clear = p.say

    def garble(word):
        if random.random() > how_much:
            return word
        return random.choice(("", _MISHEARD.get(word.lower().strip(","), "")))

    def say(text, controller):
        # The pilot who reads something back does not expect an answer.
        asks = re.match(r"(?:Kutaisi )?(?:Ground|Tower|Control|Stingray),", text)
        for attempt in range(3):
            said = text if attempt == 2 else " ".join(
                filter(None, map(garble, text.split())))
            reply = clear(said or "uh", controller)
            if "say again" not in reply and (reply or not asks):
                break
        return reply
    p.say = say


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
