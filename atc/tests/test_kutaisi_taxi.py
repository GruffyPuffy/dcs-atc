"""Every taxi route at Kutaisi, read from the aerodrome chart.

North of the runway: Alpha (west end, to Ramp West), Bravo, Charlie, Delta (east
end), joined by November. South of it: Whiskey (west end) and Echo (east end),
joined by Sierra.
"""

import dataclasses

import pytest

from brain import Controller, Phase

# Taxiways that meet, and the runway ends they lead to.
MEETS = {"Alpha": {"November", "Whiskey"}, "Bravo": {"November"},
         "Charlie": {"November"}, "Delta": {"November", "Echo"},
         "Echo": {"Sierra", "Delta"}, "Whiskey": {"Sierra", "Alpha"},
         "November": {"Alpha", "Bravo", "Charlie", "Delta"},
         "Sierra": {"Echo", "Whiskey"}}
AT_END = {"25": {"Delta", "Echo"}, "07": {"Alpha", "Whiskey"}}
AT_RAMP = {"Ramp West": {"Alpha"}, "Ramp North": {"November"},
           "Ramp East": {"Echo", "Sierra"}, "Ramp South": {"Whiskey", "Sierra"}}


def _joined(route):
    words = route.split()
    return all(b in MEETS[a] for a, b in zip(words, words[1:]))


def test_every_route_follows_taxiways_that_meet(airfield):
    for runway, routes in airfield.taxi_routes.items():
        assert set(routes) == set(AT_RAMP)
        for ramp, route in routes.items():
            assert _joined(route), route
            assert route.split()[0] in AT_RAMP[ramp], (ramp, route)
            assert route.split()[-1] in AT_END[runway], (runway, route)
    starts = {"B": {"Bravo"}, "C": {"Charlie"}, **AT_END}
    for exit_name, routes in airfield.parking_routes_by_exit.items():
        for ramp, route in routes.items():
            assert _joined(route), route
            assert route.split()[0] in starts[exit_name], (exit_name, route)
            assert route.split()[-1] in AT_RAMP[ramp], (ramp, route)


@pytest.mark.parametrize("lat, lon, ramp, to_25, to_07", [
    # Where flights really started.
    (42.18328, 42.49757, "Ramp North", "November Delta", "November Alpha"),
    (42.1720, 42.4680, "Ramp South", "Sierra Echo", "Whiskey"),
    (42.1721, 42.4686, "Ramp South", "Sierra Echo", "Whiskey"),
    (42.1725, 42.4721, "Ramp South", "Sierra Echo", "Whiskey")])
def test_real_starting_points(airfield, lat, lon, ramp, to_25, to_07):
    assert airfield.nearest_parking_area(lat, lon) == ramp
    assert airfield.taxi_route(lat, lon, "25") == to_25
    assert airfield.taxi_route(lat, lon, "07") == to_07


def test_stands_and_ramps(airfield):
    assert len(airfield.stands) == 42
    for name, (ramp, position) in airfield.stands.items():
        north = name[0] == "N"
        assert ramp == ("Ramp North" if north else "Ramp South")
        assert airfield._across_runway(*position) == airfield._ramp_side(ramp)
        assert airfield.taxi_route(*position, "25") == (
            "November Delta" if north else "Whiskey Sierra Echo"), name
        assert airfield.taxi_route(*position, "07") == (
            "November Alpha" if north else "Whiskey"), name
    for ramp, position in airfield.parking_areas.items():
        assert airfield.nearest_parking_area(*position) == ramp


def test_without_a_position_the_starting_ramp_decides(airfield, brain):
    pilot = brain._pilot("Colt 1-1")
    pilot.phase, pilot.origin_ramp = Phase.CLEARANCE, "Ramp North"
    reply = brain.handle("Colt 1-1, ready for taxi", None, Controller.GROUND)
    assert "cleared taxi November Delta" in reply


@pytest.mark.parametrize("runway, ramp, route", [
    ("25", "Ramp South", "Whiskey"), ("25", "Ramp East", "Whiskey Sierra"),
    ("07", "Ramp South", "Echo Sierra"), ("07", "Ramp East", "Echo"),
    ("25", "Ramp North", "Alpha November")])
def test_told_to_vacate_left_they_do_not_get_an_exit_on_the_right(
        airfield, runway, ramp, route):
    """Rolling out past Bravo, on the runway (debrief 2026-12-25)."""
    field = dataclasses.replace(airfield, active_runway=runway)
    if ramp != "Ramp North":
        assert field.parking_route(42.17624, 42.47127, ramp) == route
    assert field.parking_route(None, None, ramp) == route
    # Already off at Bravo, on the wrong side: from there.
    at_bravo = field.runway_exit_points["B"]
    assert field.parking_route(*at_bravo, ramp).startswith("Bravo November")
