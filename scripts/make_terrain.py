"""Build a terrain file, the highest ground per map cell, from SRTM tiles.

The bot uses it to keep assigned altitudes above the ground (see
atc/terrain.py). Needed once per DCS map; `airspace.json` names the file:

    mkdir /tmp/srtm    # then fetch the 1x1 degree tiles, for example
    curl -o /tmp/srtm/N42E042.hgt.gz \\
      https://s3.amazonaws.com/elevation-tiles-prod/skadi/N42/N42E042.hgt.gz
    cd atc && uv run python ../scripts/make_terrain.py /tmp/srtm \\
        terrain_caucasus.json

All tiles of the rectangle must be there. Terrain data: NASA/USGS SRTM.
"""

import gzip
import json
import re
import sys
from pathlib import Path

import numpy as np

CELLS = 50  # per degree: 0.02 degrees, about 1.2 x 0.9 NM


def main() -> None:
    tiles, out = {}, Path(sys.argv[2])
    for path in Path(sys.argv[1]).glob("*.hgt.gz"):
        lat, lon = map(int, re.match(r"N(\d+)E(\d+)", path.name).groups())
        data = np.frombuffer(gzip.open(path).read(), ">i2")
        side = round(len(data) ** 0.5)
        tiles[lat, lon] = data.reshape(side, side)[::-1]  # south row first
    south, west = min(k[0] for k in tiles), min(k[1] for k in tiles)
    north, east = max(k[0] for k in tiles) + 1, max(k[1] for k in tiles) + 1
    grid = np.zeros(((north - south) * CELLS, (east - west) * CELLS), int)
    for lat in range(south, north):
        for lon in range(west, east):
            tile = tiles[lat, lon]
            step = (tile.shape[0] - 1) // CELLS
            for r in range(CELLS):
                for c in range(CELLS):
                    metres = tile[r * step:(r + 1) * step + 1,
                                  c * step:(c + 1) * step + 1].max()
                    grid[(lat - south) * CELLS + r, (lon - west) * CELLS + c] \
                        = max(0, int(np.ceil(metres * 3.28084 / 100)))
    rows = ",\n".join(json.dumps(row.tolist(), separators=(",", ":"))
                      for row in grid)
    out.write_text(
        '{"_comment": "Highest ground per cell in hundreds of feet, south row '
        'first. Made by scripts/make_terrain.py from NASA/USGS SRTM.",\n'
        f'"south": {south}, "west": {west}, "cells_per_degree": {CELLS},\n'
        f'"rows": [\n{rows}\n]}}\n', encoding="utf-8")
    print(out, grid.shape, "highest", grid.max() * 100, "ft")


if __name__ == "__main__":
    main()
