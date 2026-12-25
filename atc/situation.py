"""Capture and restore the exact situation a pilot call was judged in.

A *situation* is everything `AtcBrain.handle` looked at for one transmission:
the pilots' ATC state, the radar track, nearby traffic and the airfield setup.
The bot stores one per pilot call in the debrief file, and `cases.py` rebuilds
a brain from it, so a problem from a real flight can be replayed offline.

Only values that differ from a fresh `PilotState` are stored. That keeps the
debrief small and lets old situations survive new fields being added.
"""

from __future__ import annotations

import dataclasses
import math

from airspace import Airspace
from brain import AtcBrain, Controller, Phase, Phraseology, PilotState
from callsigns import CallsignRegistry
from ctr import AircraftTrack
from tactical import is_flying

SCHEMA = 1
# Nearest units kept per situation. Sequencing only looks at the runway and
# the gates, so far-away traffic cannot change a reply.
MAX_TRAFFIC = 40
TRAFFIC_RADIUS_NM = 15.0  # Stingray instead sees everything in the air
_TACTICAL_FIELDS = ("type", "heading", "speed_kt", "coalition", "category")

# Monotonic-clock values: meaningless in another process.
_CLOCK_FIELDS = frozenset({
    "rtb_control_handoff_not_before", "readback_reminder_deadline"})
_PILOT_FIELDS = {f.name for f in dataclasses.fields(PilotState)} \
    - {"callsign"} - _CLOCK_FIELDS


@dataclasses.dataclass
class Unit:
    """A traffic unit, with the fields the runway checks read."""

    callsign: str
    lat: float
    lon: float
    alt_ft: float
    player: str = ""
    type: str = ""
    heading: float = 0.0
    speed_kt: float = 0.0
    coalition: int = 2
    category: int = 0


# Every tick writes every pilot's state: the defaults are worked out once.
_DEFAULTS = sorted((name, value)
                   for name, value in vars(PilotState(callsign="")).items()
                   if name in _PILOT_FIELDS)


def pilot_to_dict(pilot: PilotState) -> dict:
    """The pilot's state as JSON-ready values, leaving out defaults."""
    result = {}
    values = vars(pilot)
    for name, default in _DEFAULTS:
        value = values[name]
        if value == default:
            continue
        if isinstance(value, Phase):
            value = value.value
        elif isinstance(value, list):
            value = [dict(v) if isinstance(v, dict) else v for v in value]
        result[name] = value
    return result


def check_fields(names) -> None:
    """Reject misspelled or since-renamed state fields with a clear message."""
    unknown = sorted(set(names) - _PILOT_FIELDS)
    if unknown:
        raise ValueError(f"unknown PilotState field(s): {', '.join(unknown)}")


def apply_pilot(pilot: PilotState, values: dict) -> None:
    """Set stored values on a pilot."""
    check_fields(values)
    for name, value in values.items():
        if name == "phase":
            value = Phase(value)
        elif isinstance(value, list):
            value = [dict(v) if isinstance(v, dict) else v for v in value]
        setattr(pilot, name, value)


def capture(brain: AtcBrain, speaker: str, text: str, controller: Controller,
            track: AircraftTrack | None, traffic: list | None) -> dict:
    """Snapshot what `brain.handle` is about to see. Call with the lock held."""
    bound = brain.callsign_for_speaker(speaker) if speaker else ""
    callsign = bound if bound and bound != speaker else ""
    if not callsign:
        callsign = brain.extract_callsign(text, speaker) or ""
    airfield = brain.airfield
    units = []
    if airfield is not None:
        ranked = sorted(
            ((airfield.ctr.distance_nm(u.lat, u.lon), i, u)
             for i, u in enumerate(traffic or [])))
        units = [{"callsign": u.callsign, "player": getattr(u, "player", ""),
                  "lat": u.lat, "lon": u.lon, "alt_ft": u.alt_ft,
                  **{name: getattr(u, name) for name in _TACTICAL_FIELDS
                     if hasattr(u, name)}}
                 for distance, _i, u in ranked
                 if (is_flying(u) if controller == Controller.STINGRAY
                     else distance <= TRAFFIC_RADIUS_NM)][:MAX_TRAFFIC]
    return {
        "schema": SCHEMA,
        "airfield": airfield.name if airfield is not None else "",
        "runway": brain.runway,
        "wind": brain.wind,
        "qnh": brain.qnh,
        "weather": brain.weather,
        "bullseye": list(brain.bullseye) if brain.bullseye else None,
        "next_climb_angels": brain._next_departure_climb_angels,
        "mode": brain.mode,
        "solo": brain.solo_mode,
        "active_pilots": list(brain.active_pilots),
        "flights": list(brain.callsigns.names),
        "speaker": speaker,
        "speaker_known": bool(bound and bound != speaker),
        "callsign": callsign,
        "agency": controller.value,
        "text": text,
        "pilots": {cs: pilot_to_dict(p) for cs, p in brain.pilots.items()},
        "track": ({"lat": track.lat, "lon": track.lon, "alt_ft": track.alt_ft,
                   "heading": track.heading, "speed_kt": track.speed_kt}
                  if track is not None else None),
        "traffic": units,
    }


def restore(situation: dict) -> AtcBrain:
    """A fresh brain in the stored situation."""
    # Loaded per brain: the airfield carries the active runway, so sharing one
    # would let situations affect each other.
    airfield = Airspace.load().get(situation.get("airfield") or "Kutaisi")
    if airfield is None:
        raise ValueError(f"unknown airfield {situation.get('airfield')!r}")
    runway = situation.get("runway") or airfield.active_runway
    airfield.set_active_runway(runway)
    callsign = situation.get("callsign") or ""
    registry = CallsignRegistry(situation.get("flights") or None)
    registry.add([callsign] if callsign else [])
    brain = AtcBrain(
        tower=airfield.tower, runway=runway, phraseology=Phraseology.load(),
        callsigns=registry, ground=airfield.ground, control=airfield.control,
        stingray=airfield.stingray, gates=list(airfield.gates),
        gate_locator=airfield.nearest_gate, airfield=airfield)
    brain.wind = situation.get("wind") or brain.wind
    brain.qnh = situation.get("qnh") or brain.qnh
    brain.weather = situation.get("weather") or ""
    brain._next_departure_climb_angels = (
        situation.get("next_climb_angels")
        or brain._next_departure_climb_angels)
    brain.mode = situation.get("mode") or brain.mode
    brain.solo_mode = bool(situation.get("solo", True))
    brain.set_active_pilots(
        situation.get("active_pilots") or ([callsign] if callsign else []))
    if situation.get("bullseye"):
        brain.set_bullseye(*situation["bullseye"])
    for cs, values in (situation.get("pilots") or {}).items():
        apply_pilot(brain._pilot(cs), values)
    if callsign and situation.get("speaker_known", True):
        brain.remember_speaker(situation.get("speaker") or "Pilot", callsign)
    return brain


def make_track(brain: AtcBrain, callsign: str,
               values: dict | None) -> AircraftTrack | None:
    """Rebuild the radar track from its stored position."""
    if not values:
        return None
    ctr = brain.airfield.ctr
    lat, lon, alt = values["lat"], values["lon"], values["alt_ft"]
    if not all(math.isfinite(v) for v in (lat, lon, alt)):
        return None
    return AircraftTrack(
        callsign=callsign, inside=ctr.contains(lat, lon, alt), lat=lat,
        lon=lon, alt_ft=alt, distance_nm=ctr.distance_nm(lat, lon),
        relative=ctr.relative_position(lat, lon),
        heading=values.get("heading") or 0.0,
        speed_kt=values.get("speed_kt") or 0.0)


def make_traffic(situation: dict) -> list[Unit]:
    return [Unit(**unit) for unit in situation.get("traffic") or []]
