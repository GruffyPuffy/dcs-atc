"""Touch-and-go, going around and silence, for one aircraft and for a flight.

The rules are in ATC.md, "The circuit". Radar decides when a clearance is used
up, the lead talks for the flight, and a wingman never has to say a word.
"""

import re

import pytest

import flights
import simulator
import suite
from brain import Phase
from flights import T, call, circuit, half_turn, south
from test_formation import fly as fly_formation  # noqa: F401
from test_formation import to, to_wings

TOUCH, OVER, STOP = "touch", "over", "stop"


@pytest.fixture
def fly(fly_formation):  # noqa: F811
    """As in test_formation.py, with everybody coming home to a ramp."""
    def run(scenario, watch=lambda sim: None, runway="25"):
        def look(sim):
            for pilot in sim.brain.pilots.values():
                pilot.origin_ramp = "Ramp South"
            watch(sim)
        return fly_formation(scenario, look, runway)
    return run


def home(p):
    """To a half-mile final, with a landing clearance unless the runway is
    taken."""
    yield
    yield from flights.come_home(p)
    yield from flights.pattern(p)


def finish(p, how):
    """How the approach ends."""
    field = p.airfield.elevation_ft
    if how == TOUCH:
        yield from p.go(p.runway(0.2), 140, field + 5)
        yield from p.go(p.runway(0.7), 150, field + 5)
    elif how == OVER:
        yield from p.go(p.runway(0.2), 160, field + 400)
    else:
        yield from p.go(p.runway(0.1), 140, field)
        yield from p.go(p.runway(0.8), 100, field)
        yield from p.go(p.runway(1.1), 40, field)
        yield from p.wait(5)
        yield from p.go(p.runway(1.1, south(p) * 0.08), 15, field)
        yield from p.wait(10)
        return
    p.landing_read_back = False
    yield from p.go(p.runway(2), 200, 1500)


def says(p, words):
    if words:
        call(p, words, T)
        yield


def one(sim, name="Colt 1-1", miles=32):
    return simulator._inbound(sim, name, 90, miles)


def pair(sim, lead_flies, wing_flies):
    lead, wing = one(sim), one(sim, "Colt 1-2")
    lead.wing, lead.wings = wing, [wing]
    return [(lead, lead_flies(lead)), (wing, wing_flies(wing, lead))]


def behind(p, lead, ticks, until=lambda p: False):
    """The same way as the lead, some ticks later."""
    trail = []
    while lead.flight is not None or trail:
        if lead.flight is not None:
            trail.append((lead.lat, lead.lon, lead.alt, lead.heading,
                          lead.speed))
        if len(trail) > ticks or lead.flight is None:
            p.lat, p.lon, p.alt, p.heading, p.speed = trail.pop(0)
        if until(p):
            return
        yield


def short_final(lead):
    return lambda p: (lead.breaks and flights.on_final(p, 0.6)
                      and p.alt < 900)


def after(sim, callsign, words):
    """What this one heard after the first call with `words`."""
    calls = [h.text for h in sim.heard if h.callsign == callsign]
    first = next(n for n, text in enumerate(calls) if words in text)
    return calls[first + 1:]


def told(sim, callsign="Colt 1-1"):
    """The runway calls to this one, shortened."""
    found = []
    for h in sim.heard:
        words = re.search(r"cleared to land|cleared touch and go|go around|"
                          r"rejoin|vacate|contact Ground|continue approach|"
                          r"say again|without clearance", h.text)
        if h.callsign == callsign and words:
            found.append(words[0])
    return found


# ---- one aircraft: every way an approach can end ----

@pytest.mark.parametrize("runway", ["25", "07"])
@pytest.mark.parametrize("how, words, called", [
    (TOUCH, "", "rejoin"), (OVER, "", "rejoin"),
    (OVER, "Tower, Colt 1, going around", "rejoin"),
    (OVER, "Tower, Colt 1, waving off", "rejoin")])
def test_a_landing_clearance_is_for_one_approach(fly, how, words, called,
                                                 runway):
    """Said or not: told once where to go, and cleared again on the next."""
    def flight(p):
        yield from home(p)
        yield from says(p, words)
        yield from finish(p, how)
        yield from circuit(p)
        yield from flights.land(p)
        yield from flights.vacate(p)
    sim, broken = fly(lambda sim: [(p := one(sim), flight(p))], runway=runway)
    assert broken == []
    assert told(sim) == ["cleared to land", called, "cleared to land",
                         "vacate", "contact Ground"]


def test_going_around_said_after_the_touchdown(fly):
    """As flown on 26 December: "going around" with the wheels just up."""
    def flight(p):
        yield from home(p)
        yield from p.go(p.runway(0.7), 140, p.airfield.elevation_ft + 5)
        yield from p.go(p.runway(1.2), 180, 600)
        yield from says(p, "Tower, Colt 1, going around")
        p.landing_read_back = False
        yield from p.go(p.runway(2), 200, 1500)
        yield from circuit(p)
        yield from flights.down(p)
    sim, broken = fly(lambda sim: [(p := one(sim), flight(p))])
    assert broken == []
    assert told(sim)[:3] == ["cleared to land", "rejoin", "cleared to land"]


ASKED = "Tower, Colt 1, request touch and go"


@pytest.mark.parametrize("words", [
    ASKED, "Tower, Colt 1, on final, touch and go",
    "Tower, Colt 1, on final for touch and go",
    "Tower, Colt 1, we'd like a touch and go",
    "Tower, Colt 1, request the option"])
@pytest.mark.parametrize("on_the_go", ["", "Tower, Colt 1, on the go"])
def test_touch_and_go_then_a_full_stop(fly, words, on_the_go):
    """The next one is a full stop unless they ask again."""
    def flight(p):
        yield from home(p)
        yield from says(p, words)
        yield from finish(p, TOUCH)
        yield from says(p, on_the_go)
        yield from circuit(p)
        yield from flights.down(p)
    sim, broken = fly(lambda sim: [(p := one(sim), flight(p))])
    assert broken == []
    assert told(sim) == ["cleared to land", "cleared touch and go",
                         *["rejoin"] * bool(on_the_go), "cleared to land",
                         "vacate", "contact Ground"]


def test_stopping_on_a_touch_and_go_clearance_is_a_landing(fly):
    def flight(p):
        yield from home(p)
        yield from says(p, ASKED)
        yield from finish(p, STOP)
    sim, broken = fly(lambda sim: [(p := one(sim), flight(p))])
    assert broken == []
    assert told(sim)[-2:] == ["vacate", "contact Ground"]


def test_the_wish_lives_through_a_go_around(fly):
    def flight(p):
        yield from home(p)
        yield from says(p, ASKED)
        yield from says(p, "Tower, Colt 1, going around")
        yield from finish(p, OVER)
        yield from circuit(p)
        yield from finish(p, TOUCH)
        yield from circuit(p)
        yield from flights.down(p)
    sim, broken = fly(lambda sim: [(p := one(sim), flight(p))])
    assert broken == []
    assert told(sim) == [
        "cleared to land", "cleared touch and go", "rejoin",
        "cleared touch and go", "cleared to land", "vacate", "contact Ground"]


def test_full_stop_takes_the_wish_back(fly):
    def flight(p):
        yield from home(p)
        yield from says(p, ASKED)
        yield from says(p, "Tower, Colt 1, going around")
        yield from finish(p, OVER)
        yield from says(p, "Tower, Colt 1, this will be a full stop")
        yield from circuit(p)
        yield from flights.down(p)
    sim, broken = fly(lambda sim: [(p := one(sim), flight(p))])
    assert broken == []
    assert told(sim)[3:] == ["cleared to land", "vacate", "contact Ground"]


# ---- with others about ----

def asks_on_downwind(p, when=lambda: True):
    """The break, and the request on downwind."""
    yield
    yield from flights.come_home(p)
    flights.check_in(p, T)
    p.say(f"Tower, {p.callsign}, "
          f"{p.brain._pilot(p.callsign).entry_gate}", T)
    p.say(f"Report runway in sight, {p.callsign}", T)
    yield from p.go(p.runway(-4), 300, 1500)
    call(p, "Colt 1-1, runway in sight", T)
    yield
    call(p, "Cleared for left overhead break runway 25, Colt 1-1", T)
    side = south(p)
    yield from p.go(p.runway(0.4), 300, 1500)
    p.breaks += 1
    yield from half_turn(p, 0.4, side, 300, 190, 1400)
    yield from p.until(when, 200)
    call(p, ASKED, T)
    yield from p.go(p.runway(-1.1, side * 2 * flights.TURN_NM), 170, 1250)
    yield from half_turn(p, -1.1, side, 185, 150, 800, to_final=True)
    yield from p.go(p.runway(-0.5), 140, 500)


def blocks(ford, colt, seconds):
    yield from ford.until(lambda: colt.breaks, 1000)
    ford.lat, ford.lon = ford.runway(0.6)
    yield from ford.wait(seconds // 2)
    ford.lat, ford.lon = ford.airfield.parking_areas["Ramp South"]
    yield


@pytest.mark.parametrize("seconds", [60, 100])
def test_asked_with_somebody_on_the_runway(fly, seconds):
    """Too early to go around: they wait for the runway, and get it."""
    def scenario(sim):
        colt, ford = one(sim), simulator._parked(sim, "Ford 2-1")

        def flight():
            yield from asks_on_downwind(colt)
            yield from finish(colt, TOUCH)
            yield from circuit(colt)
            yield from flights.down(colt)
        return [(colt, flight()), (ford, blocks(ford, colt, seconds))]
    sim, broken = fly(scenario)
    assert broken == []
    assert told(sim) == ["continue approach", "cleared touch and go",
                         "cleared to land", "vacate", "contact Ground"]


@pytest.mark.parametrize("miles", [2.5, 1.2])
def test_asked_with_another_on_final(fly, miles):
    """Never two clearances for the runway at the same time (suite.Rules)."""
    def scenario(sim):
        colt, ford = one(sim, miles=30), one(sim, "Ford 2-1", 33)
        ford.reports_turns = True

        def flight():
            yield from asks_on_downwind(colt, lambda: (
                ford.breaks and flights.on_final(ford, miles)
                and ford.alt < 1200))
            if colt.told("cleared touch and go"):
                yield from finish(colt, TOUCH)
            else:
                yield from says(colt, "Tower, Colt 1, going around")
                yield from finish(colt, OVER)
            yield from circuit(colt)
            yield from finish(colt, STOP)
        return [(colt, flight()), (ford, flights.arrival(ford))]
    sim, broken = fly(scenario)
    assert broken == []
    assert "cleared touch and go" in told(sim)
    assert "cleared to land" in told(sim, "Ford 2-1")


def test_nobody_enters_the_runway_before_a_cleared_touch_and_go(fly):
    """Cleared already on downwind: a departure waits."""
    def scenario(sim):
        colt, ford = one(sim), simulator._parked(sim, "Ford 2-1")

        def flight():
            yield from asks_on_downwind(colt)
            yield from finish(colt, TOUCH)
            yield from circuit(colt)
            yield from flights.down(colt)
        return [(colt, flight()), (ford, flights.departure_when(
            ford, lambda: colt.told("cleared touch and go")))]
    sim, broken = fly(scenario)
    assert broken == []
    assert to(sim, "Ford 2-1", "hold short")
    assert to(sim, "Ford 2-1", "cleared for takeoff")


# ---- two ships ----

GAPS = [1, 4, 8]  # ticks of two seconds behind the lead


@pytest.mark.parametrize("gap", GAPS)
@pytest.mark.parametrize("words", ["", ASKED, "Tower, Colt 1, going around"])
def test_they_fly_on_together_and_stay_a_flight(fly, gap, words):
    """One call for both, and "2-ship" again at the next clearance."""
    def lead(p):
        yield from home(p)
        yield from says(p, words)
        yield from finish(p, OVER if "around" in words else TOUCH)
        yield from circuit(p)
        yield from flights.down(p)
    sim, broken = fly(lambda sim: pair(
        sim, lead, lambda wing, first: behind(wing, first, gap)))
    assert broken == []
    assert to_wings(sim) == []
    clearances = to(sim, "Colt 1-1", ", cleared to")
    assert len(clearances) == (3 if words == ASKED else 2)
    assert all(text.startswith("2-ship Colt 1-1") for text in clearances)


@pytest.mark.parametrize("gap", GAPS)
@pytest.mark.parametrize("words", ["", "Tower, Colt 1, going around", ASKED])
def test_the_lead_flies_on_and_the_wingman_lands(fly, gap, words):
    """The wingman is on their own, and told where to go."""
    def lead(p):
        yield from home(p)
        yield from says(p, words)
        yield from finish(p, TOUCH)
        yield from circuit(p)
        yield from flights.down(p)

    def wing(p, first):
        yield from behind(p, first, gap, short_final(first))
        yield from finish(p, STOP)
    sim, broken = fly(lambda sim: pair(sim, lead, wing))
    assert broken == []
    assert told(sim, "Colt 1-2") == ["vacate", "contact Ground"]
    assert not to(sim, "Colt 1-2", "read back")
    last = to(sim, "Colt 1-1", "cleared to land")[-1]
    assert last.startswith("Colt 1-1")  # a single now
    assert told(sim)[-3:] == ["cleared to land", "vacate", "contact Ground"]


@pytest.mark.parametrize("words, speaker", [
    ("", 1), ("Tower, Colt 1-2, going around", 1),
    ("Tower, Colt 1, two is going around", 0),
    ("Tower, Colt 1, lead landing, two going around", 0),
    ("Tower, Colt 1, my wingman is going around", 0)])
def test_the_lead_lands_and_the_wingman_flies_on(fly, words, speaker):
    """Number two leads the rest: called by name, and cleared by radar without
    a word. The lead keeps the clearance, also when they speak for two."""
    def lead(p):
        yield from home(p)
        yield from flights.land(p)
        yield from flights.vacate(p)

    def wing(p, first):
        yield from behind(p, first, 8, short_final(first))
        if words:
            (first, p)[speaker].say(words, T)
        yield from finish(p, OVER)
        yield from circuit(p)
        yield from finish(p, STOP)
    sim, broken = fly(lambda sim: pair(sim, lead, wing))
    assert broken == []
    assert told(sim) == [
        "cleared to land", *["rejoin"] * (bool(words) and not speaker),
        "vacate", "contact Ground"]
    calls = [h.text for h in sim.heard if "rejoin" in h.text]
    assert len(calls) == 1 and calls[0].startswith("Colt 1-2")
    assert told(sim, "Colt 1-2")[-3:] == ["cleared to land", "vacate",
                                          "contact Ground"]
    assert not to(sim, "Colt 1-2", "read back")


def test_three_fly_on_without_their_lead(fly):
    """A four-ship: number two leads the three who are left."""
    def scenario(sim):
        ships = [one(sim, f"Colt 1-{n}") for n in (1, 2, 3, 4)]
        lead, two, three, four = ships
        lead.wing, lead.wings = two, ships[1:]

        def first():
            yield from home(lead)
            yield from flights.land(lead)
            yield from flights.vacate(lead)

        def second():
            yield from behind(two, lead, 6, short_final(lead))
            yield from finish(two, OVER)
            yield from circuit(two)
            yield from finish(two, STOP)
        return [(lead, first()), (two, second()),
                (three, behind(three, two, 3)), (four, behind(four, two, 6))]
    sim, broken = fly(scenario)
    assert broken == []
    cleared = [h.text for h in sim.heard if "cleared to land" in h.text]
    assert [text.split(",")[0] for text in cleared] == [
        "4-ship Colt 1-1", "3-ship Colt 1-2"]
    assert not to(sim, "Colt 1-3", "rejoin") and to(sim, "Colt 1-2", "rejoin")


def test_a_silent_wingman_without_a_name_is_left_alone(fly):
    """A dynamic slot: there is no callsign to call them by."""
    def lead(p):
        yield from home(p)
        yield from flights.land(p)
        yield from flights.vacate(p)

    def wing(p, first):
        yield from behind(p, first, 8, short_final(first))
        yield from finish(p, OVER)
        yield from circuit(p)
        yield from finish(p, STOP)

    def scenario(sim):
        both = pair(sim, lead, wing)
        both[1][0].unit_name = "Kutaisi_F/A-18C Lot 20_2-"
        both[1][0].say = lambda text, controller: ""
        return both
    sim, broken = fly(scenario)
    assert broken == []
    assert {h.callsign for h in sim.heard} == {"Colt 1-1"}


@pytest.mark.parametrize("gap", [4, 8])
def test_tower_knows_that_a_silent_wingman_is_landing(fly, gap):
    """Also on the second try. Else the runway counts as free while the last
    one still rolls out."""
    phases = set()

    def watch(sim):
        wing = sim.pilots[1]
        state = sim.brain.pilots.get(wing.callsign)
        if state and wing.alt < 200 and 20 < wing.speed < 145:
            phases.add(state.phase)

    def lead(p):
        yield from home(p)
        yield from says(p, "Tower, Colt 1, going around")
        yield from finish(p, OVER)
        yield from circuit(p)
        yield from finish(p, STOP)
    sim, broken = fly(lambda sim: pair(
        sim, lead, lambda p, first: behind(p, first, gap)), watch)
    assert broken == []
    assert phases and phases <= {Phase.LANDING, Phase.TAXI}


def test_the_lead_goes_around_again_before_a_new_clearance(fly):
    """What the lead says is for the wingman beside them, also this time."""
    def lead(p, ford):
        yield from home(p)
        yield from says(p, "Tower, Colt 1, going around")
        yield from finish(p, OVER)
        ford.lat, ford.lon = ford.runway(0.8)
        for _ in circuit(p):
            if p.told("continue approach"):
                break  # and says so before Tower does
            yield
        yield from says(p, "Tower, Colt 1, going around")
        yield from finish(p, OVER)
        ford.lat, ford.lon = ford.airfield.parking_areas["Ramp South"]
        yield from circuit(p)
        yield from finish(p, STOP)

    def scenario(sim):
        ford = simulator._parked(sim, "Ford 2-1")
        both = pair(sim, lambda p: lead(p, ford),
                    lambda p, first: behind(p, first, 1))
        return both + [(ford, ford.wait(3000))]
    sim, broken = fly(scenario)
    assert broken == []
    assert told(sim).count("rejoin") == 2
    assert to_wings(sim) == []
    assert to(sim, "Colt 1-1", "2-ship Colt 1-1, Tower, wind")


# ---- nothing of this in a normal flight ----

@pytest.mark.parametrize("ships", [1, 2, 4])
@pytest.mark.parametrize("gap", [0, 3, 8])
def test_a_normal_landing_uses_the_clearance_once(fly, ships, gap):
    """Radar never takes the clearance from somebody who is landing."""
    around = set()

    def watch(sim):
        around.update(name for name, pilot in sim.brain.pilots.items()
                      if pilot.go_around_circuit or pilot.alone
                      or pilot.flew_away_at)

    def scenario(sim):
        if ships == 1:
            colt = one(sim)
            return [(colt, flights.arrival(colt))]
        return simulator._formation(sim, "Colt 1", ships, 0, gap,
                                    flight=flights.arrival,
                                    start=lambda name: one(sim, name))
    sim, broken = fly(scenario, watch)
    assert broken == [] and not around
    assert told(sim) == ["cleared to land", "vacate", "contact Ground"]
