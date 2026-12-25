"""What a controller notices on the radar when a pilot does something else than
cleared: a takeoff without clearance, high ground ahead, the wrong entry, a
climb or descent that does not begin, too much speed in the control zone.

`find` looks at one pilot each radar tick and names at most one deviation, as a
phrase of phraseology.json with its fields. Everything is mentioned once, in the
tone of a trainer; only a warning for terrain is given twice.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from airspace import _destination, bearing_distance

TOO_FAST_KT = 50  # this much over the limit of the control zone ...
TOO_FAST_TICKS = 3  # ... for this many radar ticks
LEVEL_WAIT_S = 75.0  # a climb or descent should have begun by then
LEVEL_BEGUN_FT = 500
LEVEL_OFF_FT = 2000  # nearer than this to the cleared altitude is fine
TERRAIN_AHEAD_NM = (0.0, 0.7, 1.4, 2.1)
TERRAIN_MARGIN_FT = 300
TERRAIN_REPEAT_S = 45.0
TERRAIN_WARNINGS = 2  # after that, the pilot has decided to fly low
AT_ENTRY_NM = 3.0


@dataclass
class Watch:
    """What the radar remembers about one pilot."""

    fast_ticks: int = 0
    last_alt_ft: float = 0.0
    terrain_at: float = -1e9
    terrain_warnings: int = 0
    at_entry: bool = False  # has been at the assigned entry
    leaving_ticks: int = 0  # flying away from it, inside the zone
    # The altitude to reach, the altitude when it was given, and when.
    level: tuple[float, float, float] | None = None
    told: set[str] = field(default_factory=set)

    def once(self, what: str) -> bool:
        if what in self.told:
            return False
        self.told.add(what)
        return True


def find(brain, pilot, track, watch: Watch, now: float):
    """(phrase, fields) of what this pilot must be told now, or None."""
    field_ = brain.airfield
    above = track.alt_ft - field_.elevation_ft
    in_zone = field_.ctr.contains_horizontal(track.lat, track.lon)
    climbing = track.alt_ft > watch.last_alt_ft + 30
    watch.last_alt_ft = track.alt_ft
    if above < 200 or track.speed_kt < 100:
        watch.fast_ticks = 0
        if above < 50 and track.speed_kt < 60:
            watch.told.clear()  # a new flight begins
            watch.at_entry, watch.terrain_warnings = False, 0
        return None
    phase = pilot.phase.value
    if phase in ("Clearance", "Taxi", "Holding", "Lineup"):
        return _took_off(brain, pilot, watch)
    arriving = phase in ("Inbound", "Landing")
    if arriving and not in_zone:
        found = _terrain(brain, track, watch, now, climbing)
        if found:
            return found
    if arriving:
        found = _entry(brain, pilot, track, watch, in_zone)
        if found:
            return found
    return (_level(brain, pilot, track, watch, now)
            or _speed(brain, pilot.callsign, phase, track, watch, in_zone))


def _took_off(brain, pilot, watch):
    # The takeoff clearance of a flight is given to its lead.
    if brain.takeoff_covered(pilot):
        return None
    if any(brain.pilots[name].phase.value in ("Takeoff", "Airborne")
           for name in brain._flight_members(pilot.callsign)
           if name in brain.pilots) or not watch.once("takeoff"):
        return None
    brain.begin_departure(pilot)
    if not pilot.exit_gate:
        return "takeoff_uncleared", {}
    return "takeoff_uncleared_exit", {
        "gate": brain._exit_label(pilot.exit_gate)}


def _terrain(brain, track, watch, now, climbing):
    if (climbing or watch.terrain_warnings >= TERRAIN_WARNINGS
            or now - watch.terrain_at < TERRAIN_REPEAT_S):
        return None
    ahead = [brain.terrain.highest(*_destination(
        track.lat, track.lon, track.heading, miles), 0.3)
        for miles in TERRAIN_AHEAD_NM]
    ground = max((g for g in ahead if g is not None), default=0)
    if track.alt_ft >= ground + TERRAIN_MARGIN_FT:
        return None
    watch.terrain_at = now
    watch.terrain_warnings += 1
    around = brain.terrain.highest(track.lat, track.lon, 5.0) or ground
    return "terrain_alert", {"altitude": f"{brain._above_ground(around)} feet"}


def _entry(brain, pilot, track, watch, in_zone):
    """In the zone and going to the field, without having been at the entry."""
    gate = brain.airfield.gates.get((pilot.entry_gate or "?").split()[-1])
    if (gate is None or not pilot.arrival_join_issued or pilot.break_cleared
            or pilot.go_around_circuit):
        return None
    bearing, miles = bearing_distance(track.lat, track.lon, *gate)
    watch.at_entry = watch.at_entry or miles < AT_ENTRY_NM
    away = abs((track.heading - bearing + 180) % 360 - 180) > 90
    watch.leaving_ticks = watch.leaving_ticks + 1 if in_zone and away else 0
    if (watch.at_entry or watch.leaving_ticks < 3
            or pilot.checked_in_at != "tower" or not watch.once("entry")):
        return None
    return "entry_deviation", {"assigned_gate": pilot.entry_gate}


def _level(brain, pilot, track, watch, now):
    """A climb or descent that was cleared and does not begin."""
    phase, target = pilot.phase.value, None
    if phase == "Airborne" and pilot.climb_issued:
        target = (pilot.departure_climb_angels or 0) * 1000
    elif phase == "Inbound" and pilot.descend_issued:
        target = 1500
    elif phase == "Inbound" and pilot.descend_step_ft:
        target = pilot.descend_step_ft
    if not target:
        watch.level = None
        return None
    if watch.level is None or watch.level[0] != target:
        watch.level = target, track.alt_ft, now
        return None
    _, start, since = watch.level
    up = target > start
    if up != (phase == "Airborne"):
        return None  # below a descent: that is for the terrain warning
    if (now - since < LEVEL_WAIT_S or abs(target - track.alt_ft) < LEVEL_OFF_FT
            or (track.alt_ft - start) * (1 if up else -1) > LEVEL_BEGUN_FT):
        return None
    # "When clear of high terrain" is the pilot's own decision.
    if not up and brain._arrival_ground(track, pilot.entry_gate) > 1000:
        return None
    if not watch.once(f"level {target}"):
        return None
    actual = round(track.alt_ft / 100) * 100
    return ("climb_reminder", {"actual": actual, "angels": target // 1000}
            ) if up else ("descend_reminder",
                          {"actual": actual, "altitude": f"{target} feet"})


def _speed(brain, callsign, phase, track, watch, in_zone):
    limit = brain.airfield.ctr_speed_limit_kt
    fast = (in_zone and track.alt_ft < 5000 and limit
            and track.speed_kt > limit + TOO_FAST_KT
            and phase in ("Takeoff", "Airborne", "Inbound", "Landing")
            # MA: a wingman may be faster, to rejoin the lead.
            and not brain._flies_as_wingman(callsign))
    watch.fast_ticks = watch.fast_ticks + 1 if fast else 0
    if watch.fast_ticks < TOO_FAST_TICKS or not watch.once("speed"):
        return None
    return "speed_reminder", {"speed": round(limit)}
