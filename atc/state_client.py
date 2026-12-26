"""Client for the DCS state bridge (JSON socket, port 10309).

The bridge is the Saved Games hook `bridge/dcs_state_hook.lua`. This module is
the bot-side reader: it fetches the live mission picture (groups, airbases,
positions) and exposes helpers to find player aircraft.

The protocol is one JSON request per connection, one JSON reply line back.
"""

from __future__ import annotations

import json
import re
import socket
import time
import uuid
from dataclasses import dataclass


def norm_identity(name: str) -> str:
    """Normalise a DCS/SRS name for identity matching.

    Lower-case and strip separators (so "Caveman_1" == "caveman-1"), but keep
    digits **significant**: DCS appends a number to make duplicate player names
    unique ("Caveman" and "Caveman-1" can be two *different* people), so
    dropping it would wrongly merge them.
    """
    return re.sub(r"[\s_-]+", "", (name or "").lower())


def slot_callsign(unit_name: str) -> str:
    """Derive the individual callsign from a DCS unit name.

    DCS unit names can be a flight name with an element attached, e.g.
    "Springfield11" -> "Springfield 1-1" (flight 1, lead aircraft 1).
    Returns "" if the name has no trailing digits to split.
    """
    m = re.match(r"^([A-Za-z]+)(\d+)$", unit_name or "")
    if not m:
        return ""
    name, digits = m.group(1), m.group(2)
    if len(digits) >= 2:
        return canonical_callsign(name, digits[0], digits[1])
    return canonical_callsign(name, digits)


def canonical_callsign(name: str, number: str, element: str | None = None) -> str:
    """Canonical key for an individual callsign.

    Keep the lead's element number: "Springfield 1" identifies the flight,
    while "Springfield 1-1" identifies its lead pilot. Speaker-aware matching
    handles a lead who uses the flight form for a flight-level check-in.

    Kept here (the identity module) so the brain (`callsigns`) and the state
    bridge (`slot_callsign`) agree on one canonical form.
    """
    name = (name or "").strip()
    if element:
        return f"{name} {number}-{element}"
    return f"{name} {number}"


def resolve_player_unit(units, srs_name: str, learned_callsign: str = "",
                        solo: bool = False, speaker_pos=None):
    """Find the live unit for a transmitting pilot, None if not resolvable.

    The SRS name and the DCS player name **need not be the same** (players can
    set one name in DCS and a different one in SRS), so matching on the player
    name alone is not enough. This resolves in confidence order and **never
    guesses when it could be wrong**:

    1. `player` equals the SRS name (the common case — SRS reports the DCS
       player name, and most players use the same name in DCS and SRS).
    2. `player` equals the individual callsign the brain already learned for
       this speaker.
    3. `player` equals the individual callsign the *unit's own name* implies
       (e.g. SRS "Springfield11" <-> unit "Springfield11" -> flight "Springfield 1-1").
    4. `speaker_pos` (the SRS-reported client position) matches exactly one live
       player unit — an independent signal that disambiguates duplicate names.
    5. The callsign learned for this speaker is the slot of exactly one live
       player unit: the back-seater of a two-seater. DCS names only its pilot.
    6. Solo training: exactly one live player unit — take it.

    Returns None when ambiguous (more than one candidate at a winning step) so
    the caller leaves the pilot unresolved rather than binding to the wrong
    aircraft. `learned_callsign` is the individual callsign the brain has mapped the
    speaker to; the caller owns that mapping.
    """
    units = list(units or [])
    if not units:
        return None

    def by_player(candidate: str):
        key = norm_identity(candidate)
        if not key:
            return []
        exact = [u for u in units if (u.player or "").lower() == candidate.lower()]
        return exact or [u for u in units if norm_identity(u.player) == key]

    # 1) SRS name == DCS player name.
    hits = by_player(srs_name)
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        return None  # ambiguous — do not guess

    # 2) The player name matches a callsign we already learned for this speaker.
    if learned_callsign:
        hits = by_player(learned_callsign)
        if len(hits) == 1:
            return hits[0]

    # 3) The SRS name is a *slot* callsign, and a unit's own name implies the
    #    same individual callsign (handles DCS name != SRS name, with a shared slot).
    want = slot_callsign(srs_name)
    if want:
        hits = [u for u in units
                if slot_callsign(u.callsign) == want
                or norm_identity(u.player) == norm_identity(want)]
        if len(hits) == 1:
            return hits[0]

    # 4) The SRS client's own reported position matches exactly one unit.
    if speaker_pos is not None:
        near = [u for u in units
                if _within_nm(speaker_pos, (u.lat, u.lon), 3.0)]
        if len(near) == 1:
            return near[0]

    # 5) Another crew member: known on the radio by the aircraft's callsign.
    if learned_callsign:
        hits = [u for u in units
                if u.player and slot_callsign(u.callsign) == learned_callsign]
        if len(hits) == 1:
            return hits[0]

    # 6) Solo: only one player online, so it must be them.
    if solo and len(units) == 1:
        return units[0]
    return None


def _within_nm(a, b, max_nm: float) -> bool:
    """True if two lat/lon points are within `max_nm` (flat-earth, small)."""
    import math
    dlat = (b[0] - a[0]) * 60.0
    dlon = (b[1] - a[1]) * 60.0 * math.cos(math.radians(a[0]))
    return math.hypot(dlat, dlon) <= max_nm


@dataclass
class Aircraft:
    callsign: str
    player: str
    type: str
    lat: float
    lon: float
    alt_ft: float
    heading: float
    coalition: int
    category: int = 0  # DCS group category: 0 plane, 1 helicopter, 2 ground, 3 ship
    speed_kt: float = 0.0  # ground speed (from the velocity vector)


def each_once(units: list[Aircraft]) -> list[Aircraft]:
    """Every aircraft once. DCS lists a group again for every other player in
    it, and an aircraft that is there twice cannot be told apart from two
    players with one name: that pilot had no position (2026-12-26)."""
    seen, once = set(), []
    for unit in units:
        key = unit.callsign, unit.player, unit.coalition
        if not (unit.callsign and key in seen):
            once.append(unit)
        seen.add(key)
    return once


class StateClient:
    """Reads live state from the DCS bridge."""

    def __init__(self, host: str = "127.0.0.1", port: int = 10309,
                 timeout: float = 5.0):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.names = None  # a `SquawkNames`, that gives pilots their callsign

    def exchange(self, operation: str, **fields: object) -> dict:
        request = {"v": 1, "id": uuid.uuid4().hex, "op": operation, **fields}
        payload = (json.dumps(request, separators=(",", ":")) + "\n").encode("utf-8")
        with socket.create_connection((self.host, self.port), timeout=self.timeout) as conn:
            conn.settimeout(self.timeout)
            conn.sendall(payload)
            with conn.makefile("rb") as stream:
                line = stream.readline(2 * 1024 * 1024 + 1)
        if not line.endswith(b"\n"):
            raise RuntimeError("No complete response from DCS bridge")
        reply = json.loads(line)
        if not isinstance(reply, dict) or reply.get("v") != 1 or reply.get("id") != request["id"]:
            raise RuntimeError("Unexpected response from DCS bridge")
        return reply

    def status(self) -> dict:
        """Raw status result: {'groups': [...], 'airbases': [...]}."""
        reply = self.exchange("status")
        if not reply.get("ok"):
            raise RuntimeError(f"state bridge error: {reply.get('error')}")
        return reply["result"]

    def _units(self, players_only: bool, slots: bool = False) -> list[Aircraft]:
        result = self.status()
        out: list[Aircraft] = []
        for group in result.get("groups", []):
            for unit in group.get("units", []):
                # Late-activated and unoccupied dynamic-slot placeholders may
                # appear in the bridge snapshot at their authored positions.
                # Keep older bridges compatible when they omit this field.
                if unit.get("active") is False:
                    continue
                if players_only and not unit.get("player"):
                    continue
                out.append(Aircraft(
                    callsign=unit.get("name", ""),
                    player=unit.get("player", ""),
                    type=unit.get("type", ""),
                    lat=float(unit["lat"]),
                    lon=float(unit["lon"]),
                    alt_ft=float(unit["alt"]) * 3.280839895,
                    heading=float(unit.get("heading", 0.0)),
                    coalition=int(group.get("coalition", 0)),
                    category=int(group.get("category", 0)),
                    speed_kt=float(unit.get("speed", 0.0)) * 1.9438444924,
                ))
        out = each_once(out)
        return self.names.renamed(out) if self.names and not slots else out

    def aircraft(self, slots: bool = False) -> list[Aircraft]:
        """All active player-occupied aircraft currently in the mission.

        `slots`: with the names DCS gives them, not those of their squawk.
        """
        return self._units(players_only=True, slots=slots)

    def all_units(self) -> list[Aircraft]:
        """Every active unit (players and AI) — used for live map/traffic checks."""
        return self._units(players_only=False)

    def airbase(self, name: str) -> dict | None:
        """Airbase entry by (case-insensitive) name."""
        for base in self.status().get("airbases", []):
            if base.get("name", "").lower() == name.lower():
                return base
        return None

    def callsigns(self) -> list[dict]:
        """Player-slot callsigns defined in the mission (env.mission)."""
        reply = self.exchange("callsigns")
        if not reply.get("ok"):
            raise RuntimeError(f"state bridge error: {reply.get('error')}")
        return reply["result"].get("callsigns", [])

    def weather(self) -> dict:
        """Mission weather with wind bearings normalized to aviation "from".

        DCS mission weather stores wind direction as the direction the wind
        blows toward. ATIS, runway selection, and radio phraseology use the
        meteorological direction the wind comes from, so invert each reported
        DCS direction once here at the bridge boundary.
        """
        reply = self.exchange("weather")
        if not reply.get("ok"):
            raise RuntimeError(f"state bridge error: {reply.get('error')}")
        weather = dict(reply["result"])
        for key in ("wind_dir", "wind_dir_2000"):
            direction = weather.get(key)
            if direction is not None:
                weather[key] = (float(direction) + 180.0) % 360.0
        return weather

    def tower(self, name: str) -> dict | None:
        """Tower/dispatcher position for an airbase, or None if unavailable."""
        reply = self.exchange("tower", airbase=name)
        if not reply.get("ok"):
            return None
        return reply["result"]

    def bullseye(self, coalition: int = 2) -> dict | None:
        """Coalition bullseye (main reference point) from the mission, or None.

        Blue is coalition 2. Returns None when the mission has no bullseye set,
        so the caller can degrade gracefully instead of inventing a point.
        """
        reply = self.exchange("bullseye", coalition=coalition)
        if not reply.get("ok"):
            if reply.get("error") == "NO_BULLSEYE":
                return None
            raise RuntimeError(f"state bridge error: {reply.get('error')}")
        return reply["result"]

    def terrain(self, south: float, west: float, size: float,
                count: int) -> list[float]:
        """Highest DCS ground (metres) in `count` cells of `size` degrees."""
        reply = self.exchange("terrain", south=south, west=west, size=size,
                              count=count)
        if not reply.get("ok"):
            raise RuntimeError(f"state bridge error: {reply.get('error')}")
        return reply["result"]["heights"]

    def message(self, text: str, player: str = "",
                duration: float = 8.0, mission: bool = False) -> bool:
        """Post text to chat, or to a named unit's mission message log.

        The default chat path is unchanged. `mission=True` selects the
        separately targeted DCS mission-message path and never broadcasts.

        Returns True only when the message was delivered to the *named* player
        (or when no player was requested). A named send that falls back to a
        mission-wide broadcast returns False, so a caller can retry until the
        player is actually in the mission (e.g. the join greeting).
        """
        fields = {"text": text, "player": player, "duration": duration}
        if mission:
            fields["mission"] = True
        reply = self.exchange("message", **fields)
        if not reply.get("ok"):
            return False
        if mission:
            return (reply.get("result") or {}).get("sent") == "mission"
        if player and (reply.get("result") or {}).get("sent") != "player":
            return False
        return True


class LastKnownTraffic:
    """Every live unit, called for each clearance. When DCS does not answer it
    serves the last known positions for a minute: with no traffic at all, the
    brain would take the runway for free."""

    KEEP_S = 60.0

    def __init__(self, state, clock=time):
        self.state, self.clock = state, clock
        self._units: list = []
        self._seen_at = float("-inf")

    def __call__(self) -> list:
        if self.state is None:
            return []
        try:
            units = self.state.all_units()
        except (OSError, RuntimeError):
            fresh = self.clock.monotonic() - self._seen_at < self.KEEP_S
            return self._units if fresh else []
        self._units, self._seen_at = units, self.clock.monotonic()
        return units
