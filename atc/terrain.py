"""Ground height, so assigned altitudes never point an aircraft at a mountain.

A terrain file holds the highest ground of every cell (about 1 NM) of one DCS
map, made from public SRTM data by `scripts/make_terrain.py`. It works without
DCS. `airspace.json` names the file: `terrain` under `defaults`, or on an
airfield that lies on another map. `read_from_dcs` then asks the running game
for its own ground, and the higher of the two is kept. An airfield without a
file starts with flat ground and gets all its terrain that way.

Heights are feet above sea level. A position outside the grid gives None: the
caller then behaves as if it knew nothing about terrain.
"""

from __future__ import annotations

import json
import math
import time
from functools import lru_cache
from pathlib import Path

from airspace import bearing_distance

FT_PER_M = 3.28084
DCS_CELLS_PER_REQUEST = 20


class Terrain:
    def __init__(self, south: float, west: float, cells_per_degree: int,
                 rows: list[list[int]]):
        self.south, self.west = south, west
        self.cells = cells_per_degree
        self.rows = rows  # hundreds of feet, south row first
        self.dcs = "not read"  # for the debrief: what `read_from_dcs` did

    @classmethod
    def load(cls, path: Path | str) -> "Terrain":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(data["south"], data["west"], data["cells_per_degree"],
                   data["rows"])

    @classmethod
    def flat(cls, lat: float, lon: float) -> "Terrain":
        """Empty ground around a point, for `read_from_dcs` to fill in."""
        dlat, cells = 1.5, 50
        dlon = dlat / math.cos(math.radians(lat))
        return cls(lat - dlat, lon - dlon, cells,
                   [[0] * int(2 * dlon * cells)
                    for _ in range(int(2 * dlat * cells))])

    def _cell(self, lat: float, lon: float) -> tuple[int, int]:
        return (math.floor((lat - self.south) * self.cells),
                math.floor((lon - self.west) * self.cells))

    def highest(self, lat: float, lon: float,
                radius_nm: float = 1.0) -> int | None:
        """Highest ground within `radius_nm`, rounded out to whole cells."""
        dlat = radius_nm / 60.0
        dlon = dlat / math.cos(math.radians(lat))
        r0, c0 = self._cell(lat - dlat, lon - dlon)
        r1, c1 = self._cell(lat + dlat, lon + dlon)
        if (r0 < 0 or c0 < 0 or r1 >= len(self.rows)
                or c1 >= len(self.rows[0])):
            return None
        return 100 * max(max(row[c0:c1 + 1]) for row in self.rows[r0:r1 + 1])

    def highest_between(self, start: tuple[float, float],
                        end: tuple[float, float],
                        radius_nm: float = 1.0) -> int | None:
        """Highest ground along the straight line from `start` to `end`."""
        _, distance = bearing_distance(*start, *end)
        steps = max(1, math.ceil(distance))
        found = [self.highest(start[0] + (end[0] - start[0]) * n / steps,
                              start[1] + (end[1] - start[1]) * n / steps,
                              radius_nm) for n in range(steps + 1)]
        return None if None in found else max(found)

    def read_from_dcs(self, state, lat: float, lon: float,
                      radius_nm: float = 50.0, pause_s: float = 0.1) -> int:
        """Raise cells to DCS's own ground around a point; how many changed.

        Asks for a few cells at a time with a pause between, so the game never
        spends a noticeable part of a frame on it. Errors from the bridge
        (`OSError`, `RuntimeError`) go to the caller; what was read is kept.
        """
        dlat = radius_nm / 60.0
        dlon = dlat / math.cos(math.radians(lat))
        r0, c0 = self._cell(lat - dlat, lon - dlon)
        r1, c1 = self._cell(lat + dlat, lon + dlon)
        raised = 0
        for r in range(max(0, r0), min(len(self.rows), r1 + 1)):
            last = min(len(self.rows[0]), c1 + 1)
            for c in range(max(0, c0), last, DCS_CELLS_PER_REQUEST):
                count = min(DCS_CELLS_PER_REQUEST, last - c)
                heights = state.terrain(self.south + r / self.cells,
                                        self.west + c / self.cells,
                                        1 / self.cells, count)
                for n, metres in enumerate(heights[:count]):
                    feet = math.ceil(float(metres) * FT_PER_M / 100)
                    if feet > self.rows[r][c + n]:
                        self.rows[r][c + n] = feet
                        raised += 1
                time.sleep(pause_s)
        self.dcs = f"read, {raised} cells raised"
        return raised


@lru_cache
def _shared(file: str) -> Terrain:
    return Terrain.load(Path(__file__).with_name(file))


def for_airfield(airfield) -> Terrain:
    """The terrain of the airfield's map; one copy per file."""
    if airfield is None:
        return Terrain(0, 0, 1, [])
    if airfield.terrain_file:
        return _shared(airfield.terrain_file)
    return Terrain.flat(airfield.ctr.center_lat, airfield.ctr.center_lon)
