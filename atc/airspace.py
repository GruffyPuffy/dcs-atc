"""Airspace geometry: load CTR definitions and test aircraft containment.

CTRs are defined in `airspace.json` as lat/lon polygons (or a radius around the
airfield). Shapely works in a planar coordinate system, so we project lat/lon to
a local metric plane (equirectangular, centred on the airfield) — accurate to
well under a metre over a 5 NM control zone.

DCS gives us positions as lat/lon (via the state bridge), so everything here is
in WGS84 degrees and feet.
"""

from __future__ import annotations

import json
import math
import random
from dataclasses import dataclass, field
from pathlib import Path

from shapely.geometry import Point, Polygon

EARTH_RADIUS_M = 6_371_000.0
M_PER_NM = 1852.0
HOLDING_THRESHOLD_RADIUS_NM = 0.1
RUNWAY_HALF_WIDTH_M = 35.0
RUNWAY_EXIT_RADIUS_NM = 0.15
FT_PER_M = 3.280839895

DEFAULT_CONFIG = Path(__file__).with_name("airspace.json")


def _project(lat: float, lon: float, lat0: float, lon0: float) -> tuple[float, float]:
    """Equirectangular projection to local metres around (lat0, lon0)."""
    x = math.radians(lon - lon0) * math.cos(math.radians(lat0)) * EARTH_RADIUS_M
    y = math.radians(lat - lat0) * EARTH_RADIUS_M
    return x, y


def _haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(a)) / M_PER_NM


def _bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Initial bearing from point 1 to point 2, degrees true (0-360)."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


def _compass(bearing: float) -> str:
    """8-point compass name for a bearing in degrees."""
    names = ["north", "northeast", "east", "southeast",
             "south", "southwest", "west", "northwest"]
    return names[int((bearing + 22.5) % 360 // 45)]


def _offset(lat: float, lon: float, north_m: float,
            east_m: float) -> tuple[float, float]:
    """Offset a lat/lon by metres north/east (local flat-earth approximation)."""
    dlat = math.degrees(north_m / EARTH_RADIUS_M)
    dlon = math.degrees(east_m / (EARTH_RADIUS_M * math.cos(math.radians(lat))))
    return lat + dlat, lon + dlon


def bearing_distance(lat1: float, lon1: float, lat2: float,
                     lon2: float) -> tuple[float, float]:
    """Bearing (degrees true) and distance (NM) from point 1 to point 2."""
    return _bearing(lat1, lon1, lat2, lon2), _haversine_nm(lat1, lon1, lat2, lon2)


def _destination(lat: float, lon: float, bearing_deg: float,
                  distance_nm: float) -> tuple[float, float]:
    """WGS84 destination point for a true bearing and great-circle distance."""
    angular = distance_nm * M_PER_NM / EARTH_RADIUS_M
    bearing = math.radians(bearing_deg)
    lat1, lon1 = math.radians(lat), math.radians(lon)
    lat2 = math.asin(math.sin(lat1) * math.cos(angular)
                     + math.cos(lat1) * math.sin(angular) * math.cos(bearing))
    lon2 = lon1 + math.atan2(
        math.sin(bearing) * math.sin(angular) * math.cos(lat1),
        math.cos(angular) - math.sin(lat1) * math.sin(lat2))
    return math.degrees(lat2), (math.degrees(lon2) + 540) % 360 - 180


GATE_ARC_HALF_ANGLE_DEG = 18.0
DEPARTURE_CLIMB_RADAR_FALLBACK_MARGIN_NM = 0.3


@dataclass
class ControlZone:
    """A control zone: a horizontal polygon with a vertical ceiling (AGL)."""

    name: str
    ceiling_ft_agl: float
    airfield_elevation_ft: float
    polygon: Polygon
    center_lat: float
    center_lon: float
    gates: dict[str, tuple[float, float]] = field(default_factory=dict)
    # Original CTR outline in lat/lon (for map display); the shapely `polygon`
    # is projected to local metres and not directly usable as WGS84.
    polygon_latlon: list[tuple[float, float]] = field(default_factory=list)

    @property
    def ceiling_ft_msl(self) -> float:
        return self.airfield_elevation_ft + self.ceiling_ft_agl

    def contains(self, lat: float, lon: float, alt_ft_msl: float) -> bool:
        """True if the position is inside the CTR horizontally and vertically."""
        if alt_ft_msl > self.ceiling_ft_msl:
            return False
        return self.contains_horizontal(lat, lon)

    def contains_horizontal(self, lat: float, lon: float) -> bool:
        """True if the position is inside the CTR outline, ignoring altitude.

        Used for the altitude-bust check: an aircraft inside the CTR footprint
        but above the ceiling has left the CTR vertically.
        """
        x, y = _project(lat, lon, self.center_lat, self.center_lon)
        return self.polygon.contains(Point(x, y))

    def distance_nm(self, lat: float, lon: float) -> float:
        """Distance from the airfield reference point, nautical miles."""
        return _haversine_nm(self.center_lat, self.center_lon, lat, lon)

    def bearing_from_airfield(self, lat: float, lon: float) -> float:
        return _bearing(self.center_lat, self.center_lon, lat, lon)

    def relative_position(self, lat: float, lon: float) -> str:
        """e.g. '4 miles north' — distance + compass from the airfield."""
        distance = self.distance_nm(lat, lon)
        unit = "mile" if round(distance) == 1 else "miles"
        return f"{distance:.0f} {unit} {_compass(self.bearing_from_airfield(lat, lon))}"

    def nearest_gate(self, lat: float, lon: float) -> str | None:
        """Name of the entry/exit gate closest to a position, or None."""
        if not self.gates:
            return None
        return min(self.gates, key=lambda g: _haversine_nm(
            lat, lon, self.gates[g][0], self.gates[g][1]))


@dataclass
class Airfield:
    name: str
    tower: str
    frequency_mhz: float
    elevation_ft: float
    active_runway: str
    ctr: ControlZone
    # Terrain file of the DCS map this airfield is on (terrain.py).
    terrain_file: str = ""
    ctr_speed_limit_kt: float | None = None
    # Arrival handoff lead-in sector, centered on each assigned entry. The
    # configured angle is the full sector width (200° extends 10° beyond a
    # semicircle on either side).
    arrival_tower_handoff_zone_angle_deg: float = 200.0
    arrival_tower_handoff_zone_radius_nm: float = 5.0
    # Runway used when the wind is calm (can't pick by headwind). Usually the
    # same as `active_runway`; set explicitly to match what DCS/the mission uses
    # so AI and player traffic agree (DCS picks a terrain/mission default, not
    # the wind — see choose_active_runway).
    default_runway: str = ""
    atis_frequency_mhz: float = 0.0
    ground: str = ""
    ground_frequency_mhz: float = 0.0
    control: str = ""
    control_frequency_mhz: float = 0.0
    # AWACS / tactical agency (Master Arms "Stingray" on the package channel).
    # Optional: an airfield without it simply has no Stingray controller.
    stingray: str = ""
    stingray_frequency_mhz: float = 0.0
    # How the cockpit displays bearings, in two separate pieces (both add up
    # to a clockwise offset subtracted from geodesic true; measured against
    # the 2026-10-25 Kutaisi test flight — see ATC.md §5b).
    #   magnetic_variation_deg — REAL physics: local declination, east
    #     positive (Caucasus ≈ 7°E; the jet's TACAN page detects MVAR
    #     E 6°39'). Also drives magnetic-format wind calls later.
    #   map_rotation_deg — DCS-quirk (not physics): the F10 map image and its
    #     ruler's "T" field sit a few degrees off the world's true meridian
    #     (ED forum thread "Heading offset?": the ruler measures against the
    #     XYZ grid in a rotated view). Cockpit bullseye readouts and course
    #     dials inherit the same rotation.
    # Total cockpit convention: cockpit_display = true − variation − rotation.
    # Kutaisi: −13° total = cockpit 056 where truth is 070; HSI courses 068
    # (runway 07) / 248 (runway 25) where the drawn runway is 080/260 true.
    # 0.0 = the cockpit reads geodesic true.
    magnetic_variation_deg: float = 0.0
    map_rotation_deg: float = 0.0
    runways: dict[str, tuple[float, float]] = field(default_factory=dict)
    gates: dict[str, tuple[float, float]] = field(default_factory=dict)
    # Taxi routes to the runway, per runway and per starting ramp:
    #   {runway: {ramp_name: "Sierra Echo"}}. The ramp is chosen by the
    #   aircraft's live position (nearest parking area).
    taxi_routes: dict[str, dict[str, str]] = field(default_factory=dict)
    # Taxi route from the runway back to a ramp (post-landing):
    #   {ramp_name: "Whiskey"}.
    parking_routes: dict[str, str] = field(default_factory=dict)
    # Post-landing route by runway exit and destination ramp. Route keys match
    # `runway_exit_points` or runway threshold names.
    parking_routes_by_exit: dict[str, dict[str, str]] = field(default_factory=dict)
    # Preferred landing exit side by active runway and departure ramp. This is
    # training guidance only; the taxi route still follows the exit actually used.
    landing_exit_sides: dict[str, dict[str, str]] = field(default_factory=dict)
    parking_areas: dict[str, tuple[float, float]] = field(default_factory=dict)
    # Single stands along the taxiways: {"N57": ("Ramp North", (lat, lon))}.
    stands: dict[str, tuple[str, tuple[float, float]]] = field(
        default_factory=dict)
    # Where a row of stands ("W") has another route than its ramp, by runway.
    stand_taxi_routes: dict[str, dict[str, str]] = field(default_factory=dict)
    # Explicitly charted holding positions, lat/lon.
    holding_points: dict[str, tuple[float, float]] = field(default_factory=dict)
    # Runway exits that are not runway thresholds, keyed by taxiway name.
    # Runway thresholds themselves are also considered runway-end exits.
    runway_exit_points: dict[str, tuple[float, float]] = field(default_factory=dict)
    # Control-tower building (lat, lon), georeferenced from the chart TWR
    # symbol when DCS does not give a usable dispatcher position.
    tower_pos: tuple[float, float] | None = None
    # Overhead-break direction per runway ("left"/"right"), e.g. Kutaisi's
    # "overhead break is south": 25 -> left, 07 -> right. A runway not listed
    # falls back to `default_break_direction`.
    break_directions: dict[str, str] = field(default_factory=dict)
    default_break_direction: str = "left"
    # Radio preset channel numbers, per agency (Master Arms SOP). These are
    # per-airfield (a preset is a property of the airfield's radio plan), so
    # they live here rather than in the global phraseology variables.
    channels: dict[str, str] = field(default_factory=dict)
    # Tankers by name ("Texaco 2"): channel, slow, by_name_only.
    tankers: dict[str, dict] = field(default_factory=dict)
    # When true, ATC addresses a flight lead by their individual element
    # callsign (e.g. Adder 1-1), even when the flight reports as one-ship.
    # False keeps the legacy formation-sensitive rule (solo uses Adder 1).
    address_lead_by_individual_callsign: bool = False
    # Optional Stingray training annulus centered on the airfield reference.
    # Spoken task points are converted to Bullseye BRA from the mission bullseye.
    stingray_training_inner_range_nm: float = 0.0
    stingray_training_outer_range_nm: float = 0.0
    stingray_training_target_radius_nm: float = 2.0
    stingray_training_altitude_tolerance_ft: float = 500.0
    # Base-map config for the live map: {base: "dcs"|"osm", layers: {...}}.
    # Global (not per-airfield) but carried on the airfield for convenience.
    map_config: dict = field(default_factory=dict)

    def random_stingray_training_target(self, rng=None
                                        ) -> tuple[float, float] | None:
        """Choose a uniform-area WGS84 point in the configured annulus."""
        inner = self.stingray_training_inner_range_nm
        outer = self.stingray_training_outer_range_nm
        if inner < 0 or outer <= inner or outer <= 0:
            return None
        chooser = rng or random
        # Square-root sampling makes targets uniform by area rather than
        # clustering around the inner edge of the ring.
        radius = math.sqrt(inner ** 2 + chooser.random() *
                           (outer ** 2 - inner ** 2))
        bearing = chooser.uniform(0.0, 360.0)
        return _destination(self.ctr.center_lat, self.ctr.center_lon,
                            bearing, radius)

    @property
    def has_stingray_training_zone(self) -> bool:
        return (self.stingray_training_inner_range_nm >= 0
                and self.stingray_training_outer_range_nm
                > self.stingray_training_inner_range_nm)

    def taxi_route(self, lat: float | None, lon: float | None,
                   runway: str | None = None,
                   ramp: str | None = None) -> str | None:
        """Taxi route to the runway from the aircraft's position.

        Routes are configured per runway and per starting ramp
        (`taxi_routes`: {runway: {ramp: route}}). The ramp is the parking area
        nearest the aircraft; without a position it is `ramp`, else the first.
        """
        rwy = runway or self.active_runway
        routes = self.taxi_routes.get(rwy)
        if not routes:
            return None
        if lat is not None and lon is not None and self.parking_areas:
            stand = self._nearest_place(lat, lon)
            row = self.stand_taxi_routes.get(rwy, {}).get(stand[:1])
            if stand in self.stands and row:
                return row
            ramp = self.nearest_parking_area(lat, lon)
        if ramp in routes:
            return routes[ramp]
        return next(iter(routes.values()))

    def parking_route(self, lat: float | None, lon: float | None,
                      ramp: str | None = None) -> str | None:
        """Return route from inferred runway exit to `ramp`, if configured.

        Exit inference uses the nearest configured runway end or taxiway exit,
        but only when the aircraft is within the exit-zone radius. Older
        airfields and uncertain positions keep using the legacy ramp route.
        """
        if ramp is None and lat is not None and lon is not None:
            ramp = self.nearest_parking_area(lat, lon)
        if (lat is not None and lon is not None and ramp
                and self.parking_routes_by_exit):
            exit_points = self.parking_exit_points()
            candidates = [
                (name, pos) for name, pos in exit_points.items()
                if ramp in self.parking_routes_by_exit.get(name, {})
                # Still on the runway they can choose, so not an exit on the
                # other side of it than their ramp.
                and not (self._across_runway(lat, lon) == 0
                         and self._across_runway(*pos)
                         and self._across_runway(*pos)
                         == -self._ramp_side(ramp))
            ]
            if candidates:
                exit_key, exit_pos = min(
                    candidates,
                    key=lambda item: _haversine_nm(lat, lon, *item[1]))
                if _haversine_nm(lat, lon, *exit_pos) <= RUNWAY_EXIT_RADIUS_NM:
                    return self.parking_routes_by_exit[exit_key][ramp]
        # Still rolling, or not known where: they vacate at the far end.
        far_end = self._opposite_runway(self.active_runway)
        if (ramp in self.parking_routes_by_exit.get(far_end, {})
                and (lat is None or lon is None
                     or self._rolling_out(lat, lon))):
            return self.parking_routes_by_exit[far_end][ramp]
        if not self.parking_routes:
            return None
        if ramp in self.parking_routes:
            return self.parking_routes[ramp]
        return next(iter(self.parking_routes.values()))

    def parking_exit_points(self) -> dict[str, tuple[float, float]]:
        """Coordinates used to choose a post-landing taxi route.

        Legacy airfields may still define exits as holding points. Explicit
        taxiway exits and the far runway threshold are included. The active
        runway threshold is reserved for hold-short checks; the opposite end
        is the runway-end exit for the current landing direction.
        """
        points = {
            name.removeprefix("Holding "): pos
            for name, pos in self.holding_points.items()
        }
        points.update(self.runway_exit_points)
        far_end = self._opposite_runway(self.active_runway)
        if far_end in self.runways:
            points[far_end] = self.runways[far_end]
        return points

    def parking_exit_zone_geometry(self) -> list[dict]:
        """Configured route-selection circles shown on the map."""
        return [
            {"center": [pos[0], pos[1]], "radius_nm": RUNWAY_EXIT_RADIUS_NM,
             "label": name}
            for name, pos in self.parking_exit_points().items()
            if name in self.parking_routes_by_exit
        ]

    def landing_exit_side(self, runway: str | None,
                          origin_ramp: str | None) -> str | None:
        """Configured left/right runway exit guidance for a returning flight."""
        if not runway or not origin_ramp:
            return None
        side = self.landing_exit_sides.get(runway, {}).get(origin_ramp)
        return side if side in ("left", "right") else None

    def nearest_parking_area(self, lat: float, lon: float,
                             max_distance_nm: float | None = None) -> str | None:
        """Name of the parking area (ramp) nearest a position, or None."""
        if not self.parking_areas:
            return None
        nearest = self._nearest_place(lat, lon)
        ramp, position = self.stands.get(nearest) or (
            nearest, self.parking_areas[nearest])
        if (max_distance_nm is not None
                and _haversine_nm(lat, lon, *position) > max_distance_nm):
            return None
        return ramp

    def _nearest_place(self, lat: float, lon: float) -> str:
        """The ramp or the single stand nearest a position, by name."""
        places = {**self.parking_areas,
                  **{name: pos for name, (_, pos) in self.stands.items()}}
        return min(places, key=lambda p: _haversine_nm(lat, lon, *places[p]))

    def _across_runway(self, lat: float, lon: float) -> int:
        """Side of the active runway: -1 or 1, and 0 on the runway itself."""
        start = self.runway_threshold(self.active_runway)
        heading = self.runway_heading(self.active_runway)
        if start is None or heading is None:
            return 0
        east, north = _project(lat, lon, *start)
        along = math.radians(heading)
        across = east * math.cos(along) - north * math.sin(along)
        return 0 if abs(across) <= RUNWAY_HALF_WIDTH_M else (
            1 if across > 0 else -1)

    def _rolling_out(self, lat: float, lon: float) -> bool:
        """On the active runway, and past its beginning."""
        start = self.runway_threshold(self.active_runway)
        length = self.runway_length_nm(self.active_runway)
        if start is None or not length or self._across_runway(lat, lon):
            return False
        bearing, distance = bearing_distance(*start, lat, lon)
        ahead = abs((bearing - self.runway_heading(self.active_runway)
                     + 180) % 360 - 180) < 90
        return ahead and RUNWAY_EXIT_RADIUS_NM < distance <= length

    def _ramp_side(self, ramp: str | None) -> int:
        position = self.parking_areas.get(ramp or "")
        return self._across_runway(*position) if position else 0

    def nearest_holding_point(self, lat: float, lon: float) -> str | None:
        """Name of the runway holding position nearest a position, or None."""
        if not self.holding_points:
            return None
        return min(self.holding_points, key=lambda h: _haversine_nm(
            lat, lon, self.holding_points[h][0], self.holding_points[h][1]))

    def default_exit_gate(self, runway: str | None = None) -> str | None:
        """Exit gate that best matches the departure direction for a runway.

        After takeoff you fly the runway heading, so the natural exit is the
        gate whose bearing from the airfield is closest to the runway heading.
        Returns the gate name (e.g. "East"), or None if no gates are configured.
        """
        if not self.gates:
            return None
        rwy_hdg = self.runway_heading(runway)
        if rwy_hdg is None:
            return next(iter(self.gates))
        lat0, lon0 = self.ctr.center_lat, self.ctr.center_lon

        def offset(name: str) -> float:
            g = self.gates[name]
            bearing = _bearing(lat0, lon0, g[0], g[1])
            return abs((bearing - rwy_hdg + 180) % 360 - 180)

        return min(self.gates, key=offset)

    def departure_gates(self, runway: str | None = None) -> list[str]:
        """Exit gates usable for a departure from `runway`, best-first.

        The gate on the **approach side** is excluded: you join the CTR from
        there to land, so it is not a departure exit (for Kutaisi 07 the entry
        is West, so departures use East/North/South). Ordered by how closely the
        gate matches the runway heading, so the straight-out gate comes first.
        """
        if not self.gates:
            return []
        entry = self.best_entry_gate(runway)
        candidates = [g for g in self.gates if g != entry] or list(self.gates)
        rwy_hdg = self.runway_heading(runway)
        if rwy_hdg is None:
            return candidates
        lat0, lon0 = self.ctr.center_lat, self.ctr.center_lon

        def offset(name: str) -> float:
            g = self.gates[name]
            bearing = _bearing(lat0, lon0, g[0], g[1])
            return abs((bearing - rwy_hdg + 180) % 360 - 180)

        return sorted(candidates, key=offset)

    def exit_turn(self, gate: str, runway: str | None = None) -> str:
        """Turn from the runway heading to an exit gate: "left"/"right"/"".

        Empty string means the gate is roughly straight ahead (within 20°), so
        the clearance reads "after departure Exit West" rather than a turn.
        """
        rwy_hdg = self.runway_heading(runway)
        target = self.gates.get(gate.split()[-1]) if gate else None
        if rwy_hdg is None or target is None:
            return "right"
        lat0, lon0 = self.ctr.center_lat, self.ctr.center_lon
        bearing = _bearing(lat0, lon0, target[0], target[1])
        delta = (bearing - rwy_hdg + 540) % 360 - 180
        if abs(delta) < 20:
            return ""
        return "right" if delta > 0 else "left"

    def turn_to_heading(self, current_heading: float,
                        target_heading: float) -> str:
        """Turn direction from the current heading to a target: "left"/"right"/"".

        Empty string means the target is roughly straight ahead (within 20°), so
        the clearance reads "fly heading 040" rather than "turn right heading
        040" — matching real ATC (there is no "straight to" phrase).
        """
        delta = (target_heading - current_heading + 540) % 360 - 180
        if abs(delta) < 20:
            return ""
        return "right" if delta > 0 else "left"

    def break_direction(self, runway: str | None = None) -> str:
        """Overhead-break direction for a runway: "left" or "right".

        Per-airfield, per-runway (Master Arms: at Kutaisi the overhead break is
        flown on the south side — left for 25, right for 07). A runway not
        configured falls back to `default_break_direction`.
        """
        rwy = runway or self.active_runway
        direction = self.break_directions.get(rwy, self.default_break_direction)
        return direction if direction in ("left", "right") else "left"

    def best_entry_gate(self, runway: str | None = None) -> str | None:
        """Entry gate that best sets up a landing on a runway.

        You join the CTR from the **approach side**, so the common-sense entry
        is the gate whose bearing from the field is closest to the reciprocal of
        the landing direction. For Kutaisi runway 25 (heading ~260) that is the
        East gate; for 07 (~080) the West gate — matching the Master Arms
        practice of always joining from the straight-in side, regardless of
        where the pilot happens to be. Returns the gate name, or None if no
        gates are configured.
        """
        if not self.gates:
            return None
        rwy_hdg = self.runway_heading(runway)
        if rwy_hdg is None:
            return next(iter(self.gates))
        approach = (rwy_hdg + 180) % 360  # the side you land *from*
        lat0, lon0 = self.ctr.center_lat, self.ctr.center_lon

        def offset(name: str) -> float:
            g = self.gates[name]
            bearing = _bearing(lat0, lon0, g[0], g[1])
            return abs((bearing - approach + 180) % 360 - 180)

        return min(self.gates, key=offset)

    def holding_zone_geometry(self, runway: str | None = None,
                              thr_nm: float = HOLDING_THRESHOLD_RADIUS_NM,
                              point_nm: float = 0.2) -> list[dict]:
        """The areas where a 'holding short' report is accepted, as map circles.

        Mirrors `is_holding_short`: a circle at the threshold plus one at each
        named holding point. Returns [{center, radius_nm, label}, ...].
        """
        zones: list[dict] = []
        thr = self.runway_threshold(runway)
        if thr is not None:
            zones.append({"center": [thr[0], thr[1]], "radius_nm": thr_nm,
                          "label": "threshold"})
        for name, (hlat, hlon) in self.holding_points.items():
            zones.append({"center": [hlat, hlon], "radius_nm": point_nm,
                          "label": name})
        return zones

    def exit_zone_geometry(self, runway: str | None = None,
                           radius_nm: float = 1.5) -> list[dict]:
        """Legacy point-radius display geometry retained for older clients."""
        zones: list[dict] = []
        for gate in self.departure_gates(runway):
            pos = self.gates.get(gate)
            if pos is None:
                continue
            zones.append({"center": [pos[0], pos[1]], "radius_nm": radius_nm,
                          "label": f"Exit {gate}", "gate": gate})
        return zones

    def gate_arc_geometry(self, half_angle_deg: float = GATE_ARC_HALF_ANGLE_DEG
                          ) -> list[dict]:
        """Gate arcs around the CTR reference, used by arrivals and departures.

        Each arc uses the configured gate's bearing and distance from the CTR
        reference. A pilot passes the arc through its angular window, then
        crosses its radius in the appropriate direction.
        """
        result = []
        for gate, (lat, lon) in self.gates.items():
            bearing, radius = bearing_distance(
                self.ctr.center_lat, self.ctr.center_lon, lat, lon)
            result.append({
                "gate": gate,
                "center": [self.ctr.center_lat, self.ctr.center_lon],
                "radius_nm": radius,
                "bearing_deg": bearing,
                "point": [lat, lon],
                "half_angle_deg": half_angle_deg,
                "start_deg": (bearing - half_angle_deg) % 360,
                "end_deg": (bearing + half_angle_deg) % 360,
            })
        return result

    def departure_climb_fallback_geometry(
            self, runway: str | None = None,
            margin_nm: float = DEPARTURE_CLIMB_RADAR_FALLBACK_MARGIN_NM
            ) -> dict | None:
        """Outer fallback circle beyond the configured gate handoff zones."""
        radii = [bearing_distance(
            self.ctr.center_lat, self.ctr.center_lon,
            self.gates[gate][0], self.gates[gate][1])[1]
            for gate in self.gates]
        if not radii:
            return None
        gate_radius = max(radii)
        handoff_radius = self.arrival_tower_handoff_zone_radius_nm
        return {
            "center": [self.ctr.center_lat, self.ctr.center_lon],
            # Arrival handoff zones are outward-facing sectors centered at
            # each gate. This conservative circle encloses every sector, then
            # adds the same buffer used beyond a departure exit.
            "radius_nm": gate_radius + handoff_radius + margin_nm,
            "margin_nm": margin_nm,
            "handoff_zone_radius_nm": handoff_radius,
            "label": "Missed check-in climb fallback (outside gate zones)",
        }

    def gate_arc_position(self, lat: float, lon: float, gate: str
                          ) -> tuple[float, float, float] | None:
        """Return (bearing, range, gate radius) relative to the CTR reference."""
        target = self.gates.get(gate.split()[-1])
        if target is None:
            return None
        bearing, distance = bearing_distance(
            self.ctr.center_lat, self.ctr.center_lon, lat, lon)
        _, gate_radius = bearing_distance(
            self.ctr.center_lat, self.ctr.center_lon, target[0], target[1])
        return bearing, distance, gate_radius

    def in_arrival_handoff_zone(self, lat: float, lon: float, gate: str,
                                angle_deg: float | None = None,
                                radius_nm: float | None = None) -> bool:
        """Whether a position is in the outward-facing lead-in sector of a gate.

        The sector is centered on the entry and oriented away from the airfield.
        `angle_deg` is its full width, so 200° describes a widened outward
        sector with a 10° margin around each side of a semicircle.
        """
        angle_deg = (self.arrival_tower_handoff_zone_angle_deg
                     if angle_deg is None else angle_deg)
        radius_nm = (self.arrival_tower_handoff_zone_radius_nm
                     if radius_nm is None else radius_nm)
        target = self.gates.get(gate.split()[-1])
        if target is None or radius_nm <= 0 or not 0 < angle_deg <= 360:
            return False
        aircraft_bearing, distance = bearing_distance(
            target[0], target[1], lat, lon)
        if distance > radius_nm:
            return False
        outward_bearing, _ = bearing_distance(
            self.ctr.center_lat, self.ctr.center_lon, target[0], target[1])
        difference = abs((aircraft_bearing - outward_bearing + 180) % 360 - 180)
        return difference <= angle_deg / 2

    def arrival_handoff_zone_geometry(self) -> list[dict]:
        """Map geometry for potential entry lead-in sectors.

        The viewer draws all gates faintly as reference geometry and emphasizes
        only the sector assigned to each active inbound aircraft.
        """
        angle = self.arrival_tower_handoff_zone_angle_deg
        radius = self.arrival_tower_handoff_zone_radius_nm
        result = []
        for gate, (lat, lon) in self.gates.items():
            outward_bearing, _ = bearing_distance(
                self.ctr.center_lat, self.ctr.center_lon, lat, lon)
            result.append({
                "gate": gate,
                "center": [lat, lon],
                "outward_bearing_deg": outward_bearing,
                "angle_deg": angle,
                "radius_nm": radius,
            })
        return result

    def in_gate_arc_sector(self, lat: float, lon: float, gate: str,
                           half_angle_deg: float = GATE_ARC_HALF_ANGLE_DEG
                           ) -> bool:
        """Whether a position lies in the angular corridor for a named gate."""
        position = self.gate_arc_position(lat, lon, gate)
        if position is None:
            return False
        bearing, _, _ = position
        target = self.gates[gate.split()[-1]]
        gate_bearing, _ = bearing_distance(
            self.ctr.center_lat, self.ctr.center_lon, target[0], target[1])
        difference = abs((bearing - gate_bearing + 180) % 360 - 180)
        return difference <= half_angle_deg

    def gate_arc_crossed_outbound(self, previous_range_nm: float,
                                  previous_bearing_deg: float,
                                  lat: float, lon: float, gate: str,
                                  half_angle_deg: float = GATE_ARC_HALF_ANGLE_DEG
                                  ) -> bool:
        """True when the sampled path crosses a gate arc outward.

        Interpolate the bearing where the aircraft crosses the gate radius;
        checking only the newest bearing can accept a turn made after the arc.
        """
        position = self.gate_arc_position(lat, lon, gate)
        if position is None:
            return False
        current_bearing, current_range, gate_radius = position
        radial_delta = current_range - previous_range_nm
        if not (previous_range_nm < gate_radius <= current_range
                and radial_delta > 0):
            return False
        fraction = (gate_radius - previous_range_nm) / radial_delta
        bearing_delta = ((current_bearing - previous_bearing_deg + 180)
                         % 360) - 180
        crossing_bearing = (previous_bearing_deg
                            + fraction * bearing_delta) % 360
        target = self.gates.get(gate.split()[-1])
        if target is None:
            return False
        gate_bearing, _ = bearing_distance(
            self.ctr.center_lat, self.ctr.center_lon, target[0], target[1])
        difference = abs((crossing_bearing - gate_bearing + 180) % 360 - 180)
        return difference <= half_angle_deg

    def gate_arc_crossed_inbound(self, previous_range_nm: float,
                                 previous_bearing_deg: float,
                                 lat: float, lon: float, gate: str,
                                 half_angle_deg: float = GATE_ARC_HALF_ANGLE_DEG
                                 ) -> bool:
        """True when a sampled inbound path crosses a gate arc inward."""
        position = self.gate_arc_position(lat, lon, gate)
        if position is None:
            return False
        current_bearing, current_range, gate_radius = position
        radial_delta = previous_range_nm - current_range
        if not (previous_range_nm > gate_radius >= current_range
                and radial_delta > 0):
            return False
        fraction = (previous_range_nm - gate_radius) / radial_delta
        bearing_delta = ((current_bearing - previous_bearing_deg + 180)
                         % 360) - 180
        crossing_bearing = (previous_bearing_deg
                            + fraction * bearing_delta) % 360
        target = self.gates.get(gate.split()[-1])
        if target is None:
            return False
        gate_bearing, _ = bearing_distance(
            self.ctr.center_lat, self.ctr.center_lon, target[0], target[1])
        difference = abs((crossing_bearing - gate_bearing + 180) % 360 - 180)
        return difference <= half_angle_deg

    def gate_arc_passed_outbound(self, lat: float, lon: float, gate: str,
                                 half_angle_deg: float = GATE_ARC_HALF_ANGLE_DEG
                                 ) -> bool:
        """Whether the aircraft is beyond a gate arc in its angular corridor."""
        position = self.gate_arc_position(lat, lon, gate)
        return bool(position and position[1] >= position[2]
                    and self.in_gate_arc_sector(lat, lon, gate,
                                                half_angle_deg))

    def final_zone_geometry(self, runway: str | None = None,
                            max_nm: float = 5.0,
                            max_offset_deg: float = 30.0) -> dict | None:
        """The final-approach area, as a wedge (sector) for the map.

        Mirrors `is_on_final`: within `max_nm` of the threshold, on the approach
        side, within `max_offset_deg` of the runway centreline. Returns a
        Leaflet-friendly {center, radius_nm, start_deg, end_deg} or None.
        """
        thr = self.runway_threshold(runway)
        rwy_hdg = self.runway_heading(runway)
        if thr is None or rwy_hdg is None:
            return None
        # The approach comes from the reciprocal of the landing direction.
        inbound = (rwy_hdg + 180) % 360
        return {
            "runway": runway or self.active_runway,
            "center": [thr[0], thr[1]],
            "radius_nm": max_nm,
            "start_deg": (inbound - max_offset_deg) % 360,
            "end_deg": (inbound + max_offset_deg) % 360,
            "heading": rwy_hdg,
        }

    def runway_corridor_geometry(self, runway: str | None = None,
                                 length_nm: float = 1.6,
                                 half_width_nm: float = 0.02,
                                 margin_nm: float = 0.25) -> dict | None:
        """The runway-occupancy corridor as a rectangle for the map.

        Mirrors `runway_occupied`: the full runway length plus `margin_nm` at
        both ends. Returns {corners: [[lat,lon], ...]} or None.
        """
        thr = self.runway_threshold(runway)
        rwy_hdg = self.runway_heading(runway)
        if thr is None or rwy_hdg is None:
            return None
        length = self.runway_length_nm(runway) or length_nm
        along = math.radians(rwy_hdg)
        ax, ay = math.sin(along), math.cos(along)      # east, north
        px, py = ay, -ax                               # perpendicular
        start_m = -margin_nm * M_PER_NM
        end_m = (length + margin_nm) * M_PER_NM
        half_m = half_width_nm * M_PER_NM
        corners = []
        for along_m, across_m in ((start_m, -half_m), (end_m, -half_m),
                                  (end_m, half_m), (start_m, half_m)):
            north_m = along_m * ay + across_m * py
            east_m = along_m * ax + across_m * px
            corners.append(list(_offset(thr[0], thr[1], north_m, east_m)))
        return {"corners": corners}

    def lineup_zone_geometry(self, runway: str | None = None,
                             max_along_nm: float = 0.2,
                             behind_nm: float = 0.03,
                             max_across_nm: float = 0.025) -> list[dict]:
        """The line-up corridor(s) as map rectangles.

        Mirrors `is_lined_up`: the area at the threshold end of the runway where
        the bot accepts the aircraft as lined up (and so issues the takeoff
        clearance). Returns [{runway, corners: [[lat,lon], ...]}, ...] — one per
        runway, so both ends are visible on the map.
        """
        zones: list[dict] = []
        for rwy in self.runways:
            thr = self.runway_threshold(rwy)
            rwy_hdg = self.runway_heading(rwy)
            if thr is None or rwy_hdg is None:
                continue
            along = math.radians(rwy_hdg)
            ax, ay = math.sin(along), math.cos(along)   # east, north
            px, py = ay, -ax                            # perpendicular
            start_m = -behind_nm * M_PER_NM
            end_m = max_along_nm * M_PER_NM
            half_m = max_across_nm * M_PER_NM
            corners = []
            for along_m, across_m in ((start_m, -half_m), (end_m, -half_m),
                                      (end_m, half_m), (start_m, half_m)):
                north_m = along_m * ay + across_m * py
                east_m = along_m * ax + across_m * px
                corners.append(list(_offset(thr[0], thr[1], north_m, east_m)))
            zones.append({"runway": rwy, "corners": corners})
        return zones

    def pattern_zones_geometry(self, runway: str | None = None,
                               radius_nm: float = 3.0) -> list[dict]:
        """The pattern "turn slices" for the map, BOTH sides of every runway.

        Mirrors the planned positional landing-clearance arming: a short-arc
        sector around each runway end, from abeam (90° off) back to the edge of
        the final cone (30° off) — the slices meet the final-approach wedge
        exactly, no overlap and no gap. Rendered for both sides because the
        future arming logic will accept either (STT often mangles left/right,
        and break directions vary) — the side only affects which slice the
        pilot naturally flies through.

        Returns [{runway, side, center, radius_nm, start_deg, end_deg}, ...]
        where angles are bearings FROM the runway end on the approach side
        (0 = dead ahead on final, ±90 = abeam).
        """
        zones: list[dict] = []
        for rwy in self.runways:
            thr = self.runway_threshold(rwy)
            rwy_hdg = self.runway_heading(rwy)
            if thr is None or rwy_hdg is None:
                continue
            inbound = (rwy_hdg + 180) % 360
            for side, offs in (("left", (-90.0, -30.0)),
                               ("right", (30.0, 90.0))):
                zones.append({
                    "runway": rwy,
                    "side": side,
                    "center": [thr[0], thr[1]],
                    "radius_nm": radius_nm,
                    "start_deg": (inbound + offs[0]) % 360,
                    "end_deg": (inbound + offs[1]) % 360,
                    "heading": rwy_hdg,
                })
        return zones

    def runway_threshold(self, runway: str | None = None) -> tuple[float, float] | None:
        """Threshold (lat, lon) for a runway (default: the active runway)."""
        return self.runways.get(runway or self.active_runway)

    def set_active_runway(self, runway: str) -> None:
        """Update the active runway (e.g. when the wind shifts).

        The brain and the airfield must agree, or the go-around / final /
        occupancy checks would use a different runway than the clearances.
        """
        if runway and runway in self.runways:
            self.active_runway = runway

    def runway_length_nm(self, runway: str | None = None) -> float | None:
        """Runway length in NM (threshold to opposite threshold), or None."""
        rwy = runway or self.active_runway
        opposite = self._opposite_runway(rwy)
        thr = self.runways.get(rwy)
        opp_thr = self.runways.get(opposite) if opposite else None
        if thr and opp_thr:
            return _haversine_nm(thr[0], thr[1], opp_thr[0], opp_thr[1])
        return None

    def runway_heading(self, runway: str | None = None) -> float | None:
        """Runway heading in degrees true.

        Prefers the actual bearing between the two thresholds (accurate); falls
        back to the runway number (magnetic, rounded to 10°) if the opposite
        threshold is not defined.
        """
        rwy = runway or self.active_runway
        if not rwy:
            return None
        opposite = self._opposite_runway(rwy)
        thr = self.runways.get(rwy)
        opp_thr = self.runways.get(opposite) if opposite else None
        if thr and opp_thr:
            return _bearing(thr[0], thr[1], opp_thr[0], opp_thr[1])
        if rwy[:2].isdigit():
            return (int(rwy[:2]) * 10) % 360
        return None

    def _opposite_runway(self, runway: str) -> str | None:
        """The reciprocal runway designator (25 <-> 07), if defined."""
        if not runway[:2].isdigit():
            return None
        number = int(runway[:2])
        opposite = (number + 18) % 36 or 36
        candidate = f"{opposite:02d}"
        for name in self.runways:
            if name[:2] == candidate:
                return name
        return None

    def distance_to_threshold_nm(self, lat: float, lon: float,
                                 runway: str | None = None) -> float | None:
        """Distance from a position to the runway threshold, nautical miles."""
        thr = self.runway_threshold(runway)
        if thr is None:
            return None
        return _haversine_nm(lat, lon, thr[0], thr[1])

    def nearest_gate(self, lat: float, lon: float) -> str | None:
        """Name of the entry/exit gate closest to a position, or None."""
        return self.ctr.nearest_gate(lat, lon)

    def is_at_runway(self, lat: float, lon: float, runway: str | None = None,
                     max_nm: float = HOLDING_THRESHOLD_RADIUS_NM) -> bool:
        """True if the position is at/near the runway threshold (holding point).

        Used to cross-check a pilot's "holding short" / "ready for departure"
        report against their live position.
        """
        thr = self.runway_threshold(runway)
        if thr is None:
            return False
        return _haversine_nm(lat, lon, thr[0], thr[1]) <= max_nm

    def is_over_runway(self, lat: float, lon: float,
                       runway: str | None = None,
                       margin_nm: float = 0.25) -> bool:
        """True if the position is over the runway corridor (either direction).

        Used to hold the Tower->Control departure handoff until the aircraft is
        past the runway. Checks both runway ends, so it works whichever way the
        active runway points.
        """
        for rwy in (runway or self.active_runway, self._opposite_runway(
                runway or self.active_runway)):
            if rwy is None:
                continue
            thr = self.runway_threshold(rwy)
            hdg = self.runway_heading(rwy)
            if thr is None or hdg is None:
                continue
            length = self.runway_length_nm(rwy) or 1.6
            along_dir = math.radians(hdg)
            ax, ay = math.sin(along_dir), math.cos(along_dir)
            ex, ny = _project(lat, lon, thr[0], thr[1])
            along = ex * ax + ny * ay
            across = ex * ay - ny * ax
            if (-margin_nm * M_PER_NM <= along
                    <= (length + margin_nm) * M_PER_NM
                    and abs(across) <= 0.1 * M_PER_NM):
                return True
        return False

    def is_holding_short(self, lat: float, lon: float,
                         runway: str | None = None,
                         point_nm: float = 0.2,
                         thr_nm: float = HOLDING_THRESHOLD_RADIUS_NM) -> bool:
        """True if the position is near the active threshold or a named hold.

        Airfields may configure explicit holding points in addition to the
        active runway threshold circle.
        """
        if self.is_at_runway(lat, lon, runway, thr_nm):
            return True
        for hlat, hlon in self.holding_points.values():
            if _haversine_nm(lat, lon, hlat, hlon) <= point_nm:
                return True
        return False

    def vector_heading(self, lat: float, lon: float, runway: str | None = None,
                       intercept_nm: float = 10.0) -> float | None:
        """Heading to fly to intercept the extended centreline of a runway.

        Returns the bearing from the aircraft to a point `intercept_nm` before
        the threshold on the approach side — i.e. the heading a controller would
        give as "fly heading X, vectors for runway Y".
        """
        thr = self.runway_threshold(runway)
        rwy_hdg = self.runway_heading(runway)
        if thr is None or rwy_hdg is None:
            return None
        # The approach comes from the reciprocal of the landing direction, so
        # the intercept point sits `intercept_nm` back along (rwy_hdg + 180).
        back = math.radians((rwy_hdg + 180) % 360)
        north_m = intercept_nm * M_PER_NM * math.cos(back)
        east_m = intercept_nm * M_PER_NM * math.sin(back)
        ip_lat = thr[0] + math.degrees(north_m / EARTH_RADIUS_M)
        ip_lon = thr[1] + math.degrees(
            east_m / (EARTH_RADIUS_M * math.cos(math.radians(thr[0]))))
        bearing, _ = bearing_distance(lat, lon, ip_lat, ip_lon)
        return bearing

    def join_heading(self, lat: float, lon: float, gate: str) -> float | None:
        """Heading to fly to join the CTR via a named gate, from the pilot's
        live position. Used for the Control join clearance ("turn heading X to
        join via Entry East") so the heading is computed, not canned."""
        target = self.gates.get(gate.split()[-1]) if gate else None
        if target is None:
            return None
        bearing, _ = bearing_distance(lat, lon, target[0], target[1])
        return bearing

    def is_lined_up(self, lat: float, lon: float, heading: float,
                    runway: str | None = None, max_along_nm: float = 0.2,
                    behind_nm: float = 0.03, max_across_nm: float = 0.025,
                    max_offset_deg: float = 30.0,
                    max_speed_kt: float = 15.0,
                    speed_kt: float | None = None) -> bool:
        """True if the aircraft looks like it is lined up on the runway.

        Heuristic for the takeoff clearance: **on the runway centreline at the
        threshold end**, pointing down the runway (within `max_offset_deg`), and
        essentially stationary (`speed_kt` <= `max_speed_kt`). A pilot who has
        only *read back* "line up and wait" but has not yet taxied onto the
        runway is not lined up, so the takeoff clearance is withheld until they
        are.

        The position test is a **runway corridor**, not a radius: within
        `max_along_nm` of the threshold *along* the runway (and no more than
        `behind_nm` before it), and within `max_across_nm` of the centreline.
        A radius would wrongly accept a pilot at a holding point beside the
        runway — at Kutaisi, Holding A/N is only 387 m from the 07 threshold but
        387 m *sideways*, and Holding B is 565 m down the runway on a taxiway.

        `speed_kt` is optional: without it (no live speed) only the position and
        heading are checked, so the trainer still works offline.
        """
        thr = self.runway_threshold(runway)
        rwy_hdg = self.runway_heading(runway)
        if thr is None or rwy_hdg is None:
            return False
        along_dir = math.radians(rwy_hdg)
        ax, ay = math.sin(along_dir), math.cos(along_dir)
        ex, ny = _project(lat, lon, thr[0], thr[1])
        along = ex * ax + ny * ay
        across = ex * ay - ny * ax
        if not (-behind_nm * M_PER_NM <= along <= max_along_nm * M_PER_NM):
            return False
        if abs(across) > max_across_nm * M_PER_NM:
            return False
        if abs((heading - rwy_hdg + 180) % 360 - 180) > max_offset_deg:
            return False
        return speed_kt is None or speed_kt <= max_speed_kt

    def in_pattern_turn(self, lat: float, lon: float, runway: str | None = None,
                        radius_nm: float = 3.0) -> bool:
        """True if the position is inside a pattern "turn slice".

        The slices are the short-arc sectors around the threshold from abeam
        (90° off the inbound course) back to the edge of the final cone
        (30° off) — see `pattern_zones_geometry`. Either side counts: STT
        mangles left/right and the break direction varies, so the *position*
        alone decides whether the aircraft is still in the turn.

        Inside a slice the aircraft is turning base — NOT established on
        final — so a landing clearance must not be issued yet (the zones
        exist to tell "on final after the break" apart from "still turning").
        """
        thr = self.runway_threshold(runway)
        rwy_hdg = self.runway_heading(runway)
        if thr is None or rwy_hdg is None:
            return False
        if _haversine_nm(lat, lon, thr[0], thr[1]) > radius_nm:
            return False
        inbound = (rwy_hdg + 180) % 360
        # Bearing FROM the threshold TO the aircraft, expressed as offset from
        # the inbound course (0 = dead ahead on final, ±90 = abeam).
        bearing_to_ac = _bearing(thr[0], thr[1], lat, lon)
        off = (bearing_to_ac - inbound + 180) % 360 - 180
        return 29.0 <= abs(off) <= 91.0

    def is_established_final(self, lat: float, lon: float, heading: float,
                             runway: str | None = None,
                             max_nm: float = 5.0,
                             max_offset_deg: float = 30.0) -> bool:
        """True if the aircraft is established on final approach.

        Like `is_on_final` but with the tighter ±30° cone that meets the
        pattern slices exactly: inside the cone AND outside the turn slices
        means the aircraft has rolled out and is flying the final. A base
        turner (inside a slice) is not established, even though the loose
        `is_on_final` cone (±40°) would accept them.

        The default range is **pattern range** (5 NM): a post-break final is
        flown from ~3 NM in, so anything further out is still inbound — an
        arrival reporting "runway in sight" 8 NM out on the centreline (debrief
        2026-10-18 20:49:55) must not read as established, or the radar clears
        to land before the break. The voice path (`is_on_final`) keeps the
        wider 12 NM cone for straight-in arrivals.
        """
        thr = self.runway_threshold(runway)
        rwy_hdg = self.runway_heading(runway)
        if thr is None or rwy_hdg is None:
            return False
        if _haversine_nm(lat, lon, thr[0], thr[1]) > max_nm:
            return False
        bearing_to_thr = _bearing(lat, lon, thr[0], thr[1])
        offset = abs((bearing_to_thr - rwy_hdg + 180) % 360 - 180)
        if offset > max_offset_deg:
            return False
        hdg_offset = abs((heading - rwy_hdg + 180) % 360 - 180)
        return hdg_offset <= max_offset_deg

    def is_on_final(self, lat: float, lon: float, heading: float,
                    runway: str | None = None, max_nm: float = 5.0,
                    max_offset_deg: float = 30.0,
                    max_heading_offset_deg: float = 50.0) -> bool:
        """True if the aircraft looks like it is on final approach.

        Heuristic: within `max_nm` of the threshold, in the runway's approach
        corridor (within `max_offset_deg`), and roughly aligned with the runway
        (within `max_heading_offset_deg`). The heading allowance is wider than
        the positional corridor because DCS heading samples can lag or the
        aircraft may still be correcting onto final when the pilot reports it.
        """
        thr = self.runway_threshold(runway)
        rwy_hdg = self.runway_heading(runway)
        if thr is None or rwy_hdg is None:
            return False
        dist = _haversine_nm(lat, lon, thr[0], thr[1])
        if dist > max_nm:
            return False
        # bearing from aircraft to threshold should match the runway heading
        bearing_to_thr = _bearing(lat, lon, thr[0], thr[1])
        offset = abs((bearing_to_thr - rwy_hdg + 180) % 360 - 180)
        if offset > max_offset_deg:
            return False
        # aircraft heading should also be roughly aligned with the runway
        hdg_offset = abs((heading - rwy_hdg + 180) % 360 - 180)
        return hdg_offset <= max_heading_offset_deg

    def runway_occupied(self, units, runway: str | None = None,
                        exclude: str | None = None, length_nm: float = 1.6,
                        half_width_nm: float = 0.02,
                        max_alt_ft_agl: float = 500.0,
                        margin_nm: float = 0.25,
                        on_runway: bool = True) -> bool:
        """True if any unit is on the runway (within a corridor around it).

        The corridor runs the length of the runway and extends `margin_nm`
        beyond **both** ends, so an aircraft just entering or rolling out past
        the far threshold still counts as occupying the runway.

        The half-width is the **real runway half-width** (~30 m for Kutaisi's
        60 m runway), not a generous margin: a wider corridor would swallow the
        parallel taxiway holding positions (P1/P2 are only ~50 m from the
        centreline) and wrongly block landing for a pilot holding short.

        `on_runway=True` (default) additionally requires the unit to be between
        the two thresholds — i.e. actually on the runway, not in the overrun
        margin. This is what sequencing uses, so a pilot **holding short** (just
        before the threshold) does not count as occupying the runway and block
        another aircraft's line-up or landing.

        `units` is any iterable of objects with `.lat`, `.lon`, `.alt_ft` and
        optionally `.callsign`/`.player`. `exclude` skips one aircraft (e.g. the
        aircraft we are clearing, so it does not count itself) — matched against
        both the unit name and the player name, since the brain works in flight
        callsigns while the live units are keyed by DCS unit name.
        """
        thr = self.runway_threshold(runway)
        rwy_hdg = self.runway_heading(runway)
        if thr is None or rwy_hdg is None:
            return False
        # The runway extends from the threshold in the landing direction; use
        # the real threshold-to-threshold length when both ends are known.
        length = self.runway_length_nm(runway) or length_nm
        along_dir = math.radians(rwy_hdg)
        ax, ay = math.sin(along_dir), math.cos(along_dir)  # east, north
        for unit in units:
            if exclude is not None and exclude in (
                    getattr(unit, "callsign", None),
                    getattr(unit, "player", None)):
                continue
            if unit.alt_ft - self.elevation_ft > max_alt_ft_agl:
                continue
            # offset from threshold in local metres (east, north)
            ex, ny = _project(unit.lat, unit.lon, thr[0], thr[1])
            along = ex * ax + ny * ay
            across = ex * ay - ny * ax
            if on_runway and not (0.0 <= along <= length * M_PER_NM):
                continue  # in the overrun margin, not on the runway proper
            if (-margin_nm * M_PER_NM <= along
                    <= (length + margin_nm) * M_PER_NM
                    and abs(across) <= half_width_nm * M_PER_NM):
                return True
        return False


class Airspace:
    """All airfields/CTRs loaded from airspace.json."""

    def __init__(self, airfields: dict[str, Airfield]):
        self.airfields = airfields

    @classmethod
    def load(cls, path: Path | str = DEFAULT_CONFIG) -> "Airspace":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        defaults = data.get("defaults", {})
        map_config = data.get("map", {})
        airfields: dict[str, Airfield] = {}
        for name, spec in data.get("airfields", {}).items():
            airfields[name] = _build_airfield(name, spec, defaults, map_config)
            airfields[name].tankers = {
                k: v for k, v in data.get("tankers", {}).items()
                if isinstance(v, dict)}
        return cls(airfields)

    def get(self, name: str) -> Airfield | None:
        return self.airfields.get(name)

    def names(self) -> list[str]:
        """Every configured airfield name (sorted), for allowlists/UI menus."""
        return sorted(self.airfields)

    def nearest(self, lat: float, lon: float) -> Airfield | None:
        """Airfield whose reference point is closest to the given position."""
        if not self.airfields:
            return None
        return min(self.airfields.values(),
                   key=lambda a: a.ctr.distance_nm(lat, lon))


def _build_airfield(name: str, spec: dict, defaults: dict,
                    map_config: dict | None = None) -> Airfield:
    ctr_spec = spec.get("ctr", {})
    elevation = float(spec.get("elevation_ft", 0.0))
    ceiling_agl = float(ctr_spec.get("ceiling_ft_agl",
                                      defaults.get("ctr_ceiling_ft_agl", 1500)))

    polygon_pts = ctr_spec.get("polygon")
    if polygon_pts:
        # centre = centroid of the polygon (used for projection + distance)
        center_lat = sum(p[0] for p in polygon_pts) / len(polygon_pts)
        center_lon = sum(p[1] for p in polygon_pts) / len(polygon_pts)
        projected = [_project(p[0], p[1], center_lat, center_lon) for p in polygon_pts]
        polygon = Polygon(projected)
        polygon_latlon = [(float(p[0]), float(p[1])) for p in polygon_pts]
    else:
        # circular CTR around the airfield reference point
        ref = (ctr_spec.get("reference") or spec.get("reference")
               or spec.get("runways", {}).get("25", {}).get("threshold"))
        if not ref:
            raise ValueError(f"airfield {name!r} needs a ctr.polygon or a reference point")
        center_lat, center_lon = float(ref[0]), float(ref[1])
        radius_nm = float(ctr_spec.get("radius_nm", defaults.get("ctr_radius_nm", 5.0)))
        radius_m = radius_nm * M_PER_NM
        polygon = Point(0.0, 0.0).buffer(radius_m, quad_segs=64)
        # Sample the circle back to lat/lon for the map.
        polygon_latlon = []
        for i in range(64):
            angle = 2 * math.pi * i / 64
            dlat = math.degrees(radius_m * math.cos(angle) / EARTH_RADIUS_M)
            dlon = math.degrees(radius_m * math.sin(angle)
                                / (EARTH_RADIUS_M * math.cos(math.radians(center_lat))))
            polygon_latlon.append((center_lat + dlat, center_lon + dlon))

    gates = {g: (float(v[0]), float(v[1])) for g, v in spec.get("gates", {}).items()}
    runways = {r: (float(v["threshold"][0]), float(v["threshold"][1]))
               for r, v in spec.get("runways", {}).items()}
    taxi_routes = {r: dict(v) for r, v in spec.get("taxi_routes", {}).items()}
    parking_routes = dict(spec.get("parking_routes", {}))
    parking_routes_by_exit = {
        str(exit_name): dict(routes)
        for exit_name, routes in spec.get("parking_routes_by_exit", {}).items()
    }
    landing_exit_sides = {
        str(runway): {str(ramp): str(side).lower()
                      for ramp, side in ramps.items()}
        for runway, ramps in spec.get("landing_exit_sides", {}).items()
    }
    parking_areas = {p: (float(v[0]), float(v[1]))
                     for p, v in spec.get("parking_areas", {}).items()}
    holding_points = {h: (float(v[0]), float(v[1]))
                      for h, v in spec.get("holding_points", {}).items()}
    runway_exit_points = {
        str(name): (float(v[0]), float(v[1]))
        for name, v in spec.get("runway_exit_points", {}).items()
    }
    stingray_training_spec = spec.get("stingray_training_zone") or {}
    stingray_training_inner_range_nm = float(
        stingray_training_spec.get("inner_range_nm", 0.0))
    stingray_training_outer_range_nm = float(
        stingray_training_spec.get("outer_range_nm", 0.0))
    stingray_training_target_radius_nm = float(
        stingray_training_spec.get("target_radius_nm", 2.0))
    stingray_training_altitude_tolerance_ft = float(
        stingray_training_spec.get("altitude_tolerance_ft", 500.0))
    if (stingray_training_inner_range_nm < 0
            or stingray_training_outer_range_nm < 0
            or (stingray_training_inner_range_nm > 0
                and stingray_training_outer_range_nm == 0)
            or (stingray_training_outer_range_nm > 0
                and stingray_training_outer_range_nm
                <= stingray_training_inner_range_nm)
            or stingray_training_target_radius_nm <= 0
            or stingray_training_altitude_tolerance_ft < 0):
        raise ValueError(
            f"airfield {name!r} has invalid Stingray training tolerances")
    tower_raw = spec.get("tower_pos")
    tower_pos = (float(tower_raw[0]), float(tower_raw[1])) if tower_raw else None

    ctr = ControlZone(
        name=f"{name} CTR",
        ceiling_ft_agl=ceiling_agl,
        airfield_elevation_ft=elevation,
        polygon=polygon,
        center_lat=center_lat,
        center_lon=center_lon,
        gates=gates,
        polygon_latlon=polygon_latlon,
    )
    return Airfield(
        name=name,
        tower=spec.get("tower", f"{name} Tower"),
        frequency_mhz=float(spec.get("frequency_mhz", 0.0)),
        elevation_ft=elevation,
        terrain_file=str(spec.get("terrain", defaults.get("terrain", ""))),
        active_runway=str(spec.get("active_runway", "")),
        default_runway=str(spec.get("default_runway", spec.get("active_runway", ""))),
        ctr=ctr,
        ctr_speed_limit_kt=(float(ctr_spec["speed_limit_kt"])
                            if ctr_spec.get("speed_limit_kt") is not None
                            else None),
        arrival_tower_handoff_zone_angle_deg=float(spec.get(
            "arrival_tower_handoff_zone_angle_deg",
            defaults.get("arrival_tower_handoff_zone_angle_deg", 200))),
        arrival_tower_handoff_zone_radius_nm=float(spec.get(
            "arrival_tower_handoff_zone_radius_nm",
            defaults.get("arrival_tower_handoff_zone_radius_nm", 5.0))),
        atis_frequency_mhz=float(spec.get("atis_frequency_mhz", 0.0)),
        ground=spec.get("ground", f"{name} Ground"),
        ground_frequency_mhz=float(spec.get("ground_frequency_mhz", 0.0)),
        control=spec.get("control", f"{name} Control"),
        control_frequency_mhz=float(spec.get("control_frequency_mhz", 0.0)),
        stingray=spec.get("stingray", "Stingray"),
        stingray_frequency_mhz=float(spec.get("stingray_frequency_mhz", 0.0)),
        magnetic_variation_deg=float(spec.get("magnetic_variation_deg", 0.0)),
        map_rotation_deg=float(spec.get("map_rotation_deg", 0.0)),
        runways=runways,
        gates=gates,
        taxi_routes=taxi_routes,
        parking_routes=parking_routes,
        parking_routes_by_exit=parking_routes_by_exit,
        landing_exit_sides=landing_exit_sides,
        parking_areas=parking_areas,
        stands={str(name): (str(ramp), (float(pos[0]), float(pos[1])))
                for ramp, stands in spec.get("stands", {}).items()
                for name, pos in stands.items()},
        stand_taxi_routes={str(r): dict(v) for r, v in
                           spec.get("stand_taxi_routes", {}).items()},
        holding_points=holding_points,
        runway_exit_points=runway_exit_points,
        tower_pos=tower_pos,
        break_directions={str(k): str(v).lower()
                          for k, v in spec.get("break_directions", {}).items()},
        default_break_direction=str(
            spec.get("default_break_direction", "left")).lower(),
        channels={k: str(v) for k, v in spec.get("channels", {}).items()},
        address_lead_by_individual_callsign=bool(
            spec.get("address_lead_by_individual_callsign", False)),
        stingray_training_inner_range_nm=(
            stingray_training_inner_range_nm),
        stingray_training_outer_range_nm=(
            stingray_training_outer_range_nm),
        stingray_training_target_radius_nm=stingray_training_target_radius_nm,
        stingray_training_altitude_tolerance_ft=(
            stingray_training_altitude_tolerance_ft),
        map_config=map_config or {},
    )
