"""Assigned altitudes must keep an aircraft above the ground."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

import terrain
from airspace import Airspace, bearing_distance
from brain import Phase
from scenario import Scenario, _bearing_range_point
from state_client import StateClient
from terrain import Terrain
from test_main_flow import C, G, S, _from_field, _new_flight, fly_to

BODY = Path(__file__).parents[2] / "bridge" / "dcs_state_body.lua"


def _field(name):
    return Airspace.load().get(name)


# ---- the terrain itself ----

def test_known_heights():
    ground = terrain.for_airfield(_field("Kutaisi"))
    assert ground.highest(42.1773, 42.4794) < 500  # the airfield
    assert ground.highest(43.35, 42.44, 3) > 18000  # Elbrus
    assert ground.highest(10.0, 10.0) is None  # not on this map
    assert ground.highest_between((42.1, 42.53), (10.0, 10.0)) is None


def test_every_airfield_lies_low_inside_its_terrain_file():
    space = Airspace.load()
    for name in space.names():
        airfield = space.get(name)
        ground = terrain.for_airfield(airfield).highest(
            airfield.ctr.center_lat, airfield.ctr.center_lon, 0.5)
        assert 0 <= ground - airfield.elevation_ft < 500, name


class _Dcs:
    """Answers terrain requests like the bridge: one high cell, else sea."""

    def __init__(self, lat, lon, metres):
        self.lat, self.lon, self.metres, self.calls = lat, lon, metres, 0

    def terrain(self, south, west, size, count):
        self.calls += 1
        assert 1 <= count <= 25
        return [self.metres if south <= self.lat < south + size
                and west + n * size <= self.lon < west + (n + 1) * size else 0
                for n in range(count)]


def test_an_airfield_without_a_file_learns_the_ground_from_dcs():
    airfield = _field("Kutaisi")
    airfield.terrain_file = ""
    ground = terrain.for_airfield(airfield)
    lat, lon = airfield.ctr.center_lat, airfield.ctr.center_lon
    assert ground.highest(lat + 0.5, lon) == 0
    assert ground.read_from_dcs(_Dcs(lat + 0.5, lon, 2000), lat, lon,
                                pause_s=0) == 1
    assert ground.highest(lat + 0.5, lon) == 6600
    assert ground.highest(lat - 0.5, lon) == 0


def test_dcs_only_raises_the_stored_ground():
    ground = Terrain(42, 42, 50, [[90] * 50 for _ in range(50)])
    assert ground.read_from_dcs(_Dcs(42.5, 42.5, 100), 42.5, 42.5, 10,
                                pause_s=0) == 0
    assert ground.highest(42.5, 42.5) == 9000


@pytest.mark.skipif(not shutil.which("lua5.1"), reason="needs Lua 5.1")
def test_the_bridge_answers_a_terrain_request(tmp_path):
    """Runs the real mission-side code on a stubbed DCS."""
    script = tmp_path / "run.lua"
    script.write_text(f"""
        coord = {{ LLtoLO = function(lat, lon)
            return {{ x = lat, y = 0, z = lon }} end }}
        land = {{ getHeight = function(p)  -- a hill in the second cell
            return (p.y > 42.03 and p.y < 42.04) and 1500.2 or 12 end }}
        net = {{ lua2json = function(t)
            if not t.ok then return t.error end
            return table.concat(t.result.heights, ' ') end }}
        local body = io.open('{BODY}'):read('*a')
        local function ask(req)
            local f = assert(loadstring('local req = ...\\n' .. body))
            print(f(req))
        end
        ask {{ id = 'a', op = 'terrain', south = 42, west = 42, size = 0.02,
               count = 3 }}
        ask {{ id = 'a', op = 'terrain', south = 42, west = 42, size = 0.02,
               count = 5000 }}
        ask {{ id = 'a', op = 'terrain' }}
    """)
    run = subprocess.run(["lua5.1", str(script)], capture_output=True,
                         text=True)
    assert run.stdout.split("\n")[:3] == [
        "12 1501 12", "INVALID_TERRAIN_REQUEST",
        "INVALID_TERRAIN_REQUEST"], run.stderr


def test_client_reads_heights_and_reports_an_old_bridge(monkeypatch):
    client, sent = StateClient(), {}
    monkeypatch.setattr(client, "exchange", lambda op, **fields: sent.update(
        op=op, **fields) or {"ok": True, "result": {"heights": [1, 2]}})
    assert client.terrain(42.0, 41.0, 0.02, 2) == [1, 2]
    assert sent == {"op": "terrain", "south": 42.0, "west": 41.0,
                    "size": 0.02, "count": 2}
    monkeypatch.setattr(client, "exchange", lambda op, **fields: {
        "ok": False, "error": "UNKNOWN_OP"})
    with pytest.raises(RuntimeError, match="UNKNOWN_OP"):
        client.terrain(42.0, 41.0, 0.02, 2)


# ---- arrivals ----

def _fly_home(airfield, bearing, readbacks=True):
    """Fly home obeying every altitude; returns the calls and the clearance.

    "When clear of high terrain" is flown as a pilot would: down, but never
    closer than 500 ft to the ground.
    """
    sc = _new_flight(airfield, airfield.active_runway)
    brain = sc.brain
    _from_field(bearing, 42, 15000.0, (bearing + 180) % 360, 350.0)(sc)
    calls, target, visual, closest = [], 15000, False, 99999

    def hear(reply):
        nonlocal target, visual
        if reply:
            calls.append(reply)
            told = re.search(r"(?:maintain|descend to) (\d+) feet", reply)
            if told and int(told[1]) == 1500:
                # Not sooner than needed while high ground is still ahead.
                _, left = bearing_distance(sc.lat, sc.lon, *gate)
                ahead = brain.terrain.highest_between((sc.lat, sc.lon), gate)
                assert (ahead <= 1000 or left <= 8
                        or "contact Tower" in reply), reply
                assert ("when clear" in reply) is (ahead > 1000)
            if told:
                target, visual = int(told[1]), "when clear" in reply

    hear(sc.say("Control, Colt 1, inbound 42 miles, angels 15", C))
    pilot = brain._pilot("Colt 1-1")
    gate = airfield.gates[pilot.entry_gate.split()[-1]]
    hear(sc.say(f"heading {pilot.arrival_join_heading} to join via "
                f"{pilot.entry_gate}, Colt 1", C))
    if readbacks:
        hear(sc.say(f"descending {target} feet, Colt 1", C))
    for _ in range(400):
        heading, distance = bearing_distance(sc.lat, sc.lon, *gate)
        if distance < 0.4:
            break
        sc.lat, sc.lon = _bearing_range_point(sc.lat, sc.lon, heading, 0.25)
        sc.heading = heading
        ground = brain.terrain.highest(sc.lat, sc.lon, 0.3)
        sc.alt = max(target, sc.alt - 150)
        if visual:
            sc.alt = max(sc.alt, ground + 500)
        closest = min(closest, sc.alt - ground)
        hear(brain.check_arrival_descent("Colt 1-1", sc._track()))
        handoff = brain.check_arrival_tower_handoff("Colt 1-1", sc._track())
        hear(handoff)
        if handoff:
            break
    return calls, closest


@pytest.mark.parametrize("readbacks", [True, False])
@pytest.mark.parametrize("bearing", range(0, 360, 15))
@pytest.mark.parametrize("name", ["Kutaisi", "Gudauta"])
def test_obeying_control_never_meets_the_ground(name, bearing, readbacks):
    calls, closest = _fly_home(_field(name), bearing, readbacks)
    assert closest >= 500, calls
    assert "Tower on channel 7" in calls[-1]
    down = [call for call in calls if "descend" in call]
    assert "1500 feet" in down[-1]
    assert len(down) <= 4  # steps, not a stream of calls
    levels = [int(re.search(r"(\d+) feet", call)[1]) for call in down]
    assert levels == sorted(set(levels), reverse=True)


@pytest.mark.parametrize("said", [
    "descend and maintain 11000 feet, Colt 1",
    "Down to eleven thousand due to terrain, Colt 1",
    "Descending 11,000, Colt 1", "11000 feet, Colt 1"])
def test_terrain_step_readback_is_accepted(airfield, said):
    sc = _new_flight(airfield)
    _from_field(0, 35, 15000.0, 180.0)(sc)
    sc.say("Control, Colt 1, inbound 35 miles north, angels 15", C)
    pilot = sc.brain._pilot("Colt 1-1")
    reply = sc.say(f"heading {pilot.arrival_join_heading} to join via "
                   f"{pilot.entry_gate}, Colt 1", C)
    assert reply == ("Colt 1-1, Control, descend and maintain 11000 feet due "
                     "to terrain.")
    assert sc.say(said, C) == ""
    assert sc.say("Colt 1, say again", C) == reply


# ---- departures ----

def _leave_south(airfield):
    sc = fly_to(airfield, "Ground, Colt 1, ready to copy clearance")
    return sc, sc.say("Ground, Colt 1, request clearance, exit south", G)


def test_clearance_warns_of_high_ground_beyond_the_exit(airfield):
    sc, reply = _leave_south(airfield)
    assert "Exit South, 1500 ft or below." in reply
    assert reply.endswith("High terrain beyond the exit, expect immediate "
                          "climb.")
    # Nothing extra to read back.
    assert sc.say("After departure turn left exit south, 1500 feet or below, "
                  "Colt 1", G) == (
        "Colt 1-1, Ground, readback correct, advise when ready for taxi.")
    assert "cleared taxi" in sc.say("Ground, Colt 1, requesting taxi", G)


def test_tower_lets_a_flight_climb_before_the_mountains(airfield):
    sc, _ = _leave_south(airfield)
    pilot = sc.brain._pilot("Colt 1-1")
    pilot.phase = Phase.TAKEOFF
    lat, lon = sc.airfield.gates["South"]
    ctr = sc.airfield.ctr
    bearing, miles = bearing_distance(ctr.center_lat, ctr.center_lon, lat, lon)
    _from_field(bearing, miles - 1, 1400.0, bearing)(sc)
    sc.brain.check_departure_handoff("Colt 1-1", sc._track())
    _from_field(bearing, miles + 1, 1400.0, bearing)(sc)
    assert sc.brain.check_departure_handoff("Colt 1-1", sc._track()) == (
        "Colt 1-1, Tower, high terrain ahead, climb when clear of the zone, "
        "contact Control on channel 8.")
    assert "climb to Angels" in sc.say("Control, Colt 1, at 1500 feet", C)


def test_only_mountain_exits_are_called_high(airfield):
    brain = _new_flight(airfield).brain
    assert [g for g in airfield.gates if brain._high_exit(g)] == \
        ["South", "North"]


@pytest.mark.parametrize("name", ["Kutaisi", "Gudauta"])
def test_the_climb_level_clears_the_ground_off_every_exit(name):
    airfield = _field(name)
    for gate in airfield.gates:
        brain = _new_flight(airfield, airfield.active_runway).brain
        pilot = brain._pilot("Colt 1-1")
        pilot.exit_gate = gate
        brain._issue_departure_climb("Colt 1-1", pilot)
        assert pilot.departure_climb_angels * 1000 >= \
            brain._ground_beyond(gate, 30) + 1000, gate


def test_a_training_task_is_above_the_ground(airfield, monkeypatch):
    sc = fly_to(airfield, "Stingray, Colt 1, Miller Time, requesting RTB")
    monkeypatch.setattr(sc.airfield, "random_stingray_training_target",
                        lambda: (43.35, 42.44))  # Elbrus, 18,500 ft
    reply = sc.say("Stingray, Colt 1, request training task", S)
    assert int(re.search(r"Angels (\d+)", reply)[1]) >= 19


# ---- whole thousands, one flight per level ----

def _second(sc, name="Ford 2-1"):
    sc.brain.remember_speaker("Two", name)
    return Scenario(sc.airfield, sc.brain, callsign=name, speaker="Two")


def _inbound_north(sc, name):
    _from_field(0, 35, 16000.0, 180.0)(sc)
    sc.say(f"Control, {name}, inbound 35 miles north, angels 16", C)
    pilot = sc.brain._pilot(sc.callsign)
    reply = sc.say(f"heading {pilot.arrival_join_heading} to join via "
                   f"{pilot.entry_gate}, {name}", C)
    return int(re.search(r"maintain (\d+) feet", reply)[1])


@pytest.mark.parametrize("ground_ft", range(0, 17000, 700))
def test_altitudes_are_whole_thousands(airfield, monkeypatch, ground_ft):
    """Whatever the ground is, nobody hears "climb to 12345"."""
    monkeypatch.setattr(Terrain, "highest", lambda *a, **k: ground_ft)
    sc = _new_flight(airfield)
    pilot = sc.brain._pilot("Colt 1-1")
    pilot.exit_gate = "West"
    climb = sc.brain._issue_departure_climb("Colt 1-1", pilot)
    angels = re.search(r"climb to Angels (\d+)\.$", climb)[1]
    assert ground_ft + 1000 <= int(angels) * 1000
    sc = _new_flight(airfield)
    step = _inbound_north(sc, "Colt 1") if ground_ft < 14000 else 0
    assert step % 1000 == 0


def test_arrivals_over_the_mountains_get_their_own_levels(airfield):
    first = _new_flight(airfield)
    assert _inbound_north(first, "Colt 1") == 11000
    assert _inbound_north(_second(first), "Ford 2") == 12000


def test_a_formation_shares_its_level(airfield):
    first = _new_flight(airfield)
    assert _inbound_north(first, "Colt 1") == 11000
    assert _inbound_north(_second(first, "Colt 1-2"), "Colt 1-2") == 11000


def test_a_departure_avoids_an_arrival_and_the_next_departure(airfield):
    sc = _new_flight(airfield)
    arrival = sc.brain._pilot("Colt 1-1")
    arrival.phase, arrival.descend_step_ft = Phase.INBOUND, 12000
    given = []
    for name in ("Ford 2-1", "Ford 3-1", "Ford 4-1"):
        pilot = sc.brain._pilot(name)
        pilot.phase, pilot.exit_gate = Phase.AIRBORNE, "North"
        sc.brain._issue_departure_climb(name, pilot)
        given.append(pilot.departure_climb_angels)
    assert given == [13, 14, 15]


def test_an_arrival_avoids_a_climbing_departure(airfield):
    sc = _new_flight(airfield)
    departure = sc.brain._pilot("Ford 2-1")
    departure.phase, departure.climb_issued = Phase.AIRBORNE, True
    departure.departure_climb_angels = 11
    assert _inbound_north(sc, "Colt 1") == 12000
