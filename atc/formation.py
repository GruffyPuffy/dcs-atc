"""Who is flying together: the flights as radar sees them.

A flight is handled as one unit. Its lead talks, and the clearances of the lead
count for everybody who is with them, on the runway, in the overhead break and
on final. `Formations` knows the two things that callsigns alone do not say:

* who of a flight is *with* the lead now, and not still parked or 40 miles off;
* which player without a known callsign (a dynamic slot, and never spoke) is
  the silent wingman of a lead who said "two-ship" or more.

`brain.AtcBrain` asks it; the radar monitor feeds it every tick.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from airspace import bearing_distance

TOGETHER_NM = 3.0        # so far apart is still one flight, also in the break
ON_WING_NM = 0.5         # lands with the lead, and goes around with them
SAME_TRIP_NM = 10.0      # on the map: still joining up, or a long line
CLOSE_NM = 1.0           # a silent aircraft here, flying along, is a wingman
CLOSE_FT = 1500.0
CLOSE_TICKS = 5          # for so many radar updates in a row
RUNWAY_NM = 0.3          # lines up with the lead
QUEUE_NM = 0.3           # waits behind the lead on the taxiway
FLYING_KT = 100.0


def element(callsign: str) -> int:
    """3 for "Colt 1-3", 0 without an element number."""
    match = re.search(r"-(\d+)$", callsign)
    return int(match[1]) if match else 0


@dataclass
class Seen:
    """One player on radar."""

    name: str       # callsign, or the player name when that is not known
    unit: object
    named: bool
    flying: bool


@dataclass
class Formations:
    seen: dict[str, Seen] = field(default_factory=dict)
    # Player name of a silent wingman -> callsign of the lead.
    lead_of: dict[str, str] = field(default_factory=dict)
    _close: dict[tuple[str, str], int] = field(default_factory=dict)

    def update(self, seen: list[Seen], sizes: dict[str, int],
               lined_up: set[str], same_flight) -> None:
        """`sizes`: how many ships each lead said; `lined_up`: the leads who
        are cleared onto the runway."""
        self.seen = {s.name: s for s in seen}
        self.lead_of = {name: lead for name, lead in self.lead_of.items()
                        if name in self.seen and not self.seen[name].named
                        and lead in self.seen and sizes.get(lead, 0) >= 2}
        close = {}
        for stranger in (s for s in seen if not s.named
                         and s.name not in self.lead_of):
            for lead in (s for s in seen if s.named):
                with_lead = sum(same_flight(s.name, lead.name) for s in seen)
                if sizes.get(lead.name, 0) <= with_lead:
                    continue  # the flight is complete
                miles = _miles(stranger.unit, lead.unit)
                if (lead.name in lined_up and not stranger.flying
                        and miles < RUNWAY_NM):
                    self.lead_of[stranger.name] = lead.name
                    break
                if (stranger.flying and lead.flying and miles < CLOSE_NM
                        and abs(stranger.unit.alt_ft - lead.unit.alt_ft)
                        < CLOSE_FT and _same_way(stranger.unit, lead.unit)):
                    key = stranger.name, lead.name
                    close[key] = self._close.get(key, 0) + 1
                    if close[key] >= CLOSE_TICKS:
                        self.lead_of[stranger.name] = lead.name
                        break
        self._close = close

    def together(self, one: str, other: str,
                 within: float = TOGETHER_NM) -> bool:
        """Both in the air and near each other."""
        a, b = self.seen.get(one), self.seen.get(other)
        return bool(a and b and a.flying and b.flying
                    and _miles(a.unit, b.unit) < within)

    def near(self, one: str, other: str) -> bool:
        """On the way together, in the air or on the ground."""
        a, b = self.seen.get(one), self.seen.get(other)
        return bool(a and b and _miles(a.unit, b.unit) < SAME_TRIP_NM)

    def on_the_ground(self, name: str):
        """The unit of a pilot who is not flying, or None."""
        seen = self.seen.get(name)
        return seen.unit if seen and not seen.flying else None

    def flying(self, name: str) -> bool:
        seen = self.seen.get(name)
        return bool(seen and seen.flying)


def _miles(a, b) -> float:
    return bearing_distance(a.lat, a.lon, b.lat, b.lon)[1]


def _same_way(a, b) -> bool:
    return abs((a.heading - b.heading + 180) % 360 - 180) < 30
