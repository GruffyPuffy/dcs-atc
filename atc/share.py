"""The debug page for friends, passed on by the public viewer.

A narrow proxy: the page itself comes from `web/`, as for the bot's own `/debug`, and
its data from two fixed addresses of the bot. Nothing a visitor sends reaches the bot.

Everyone has their own address, `/k/<SRS name>/debug`, so there is no list to keep. It
can be guessed, and that is fine: it shows data only while that name is on SRS, and
nobody can change anything.

Who has logged in to the viewer sees the same page at `/watch/debug`, also without SRS.
"""

from __future__ import annotations

import json
import re
import threading
import time
import unicodedata
import urllib.request
from pathlib import Path
from urllib.parse import quote, unquote

from map_server import OVERLAYS, WEB

FRESH_S = 1.0  # however many look, the bot is asked once in this time
GRACE_S = 120.0  # SRS may drop out for a moment in the middle of a flight
JSON = "application/json; charset=utf-8"
PAGES = {"debug": ("debug.html", "text/html; charset=utf-8"),
         "debug/test": ("debug_test.html", "text/html; charset=utf-8"),
         "debug.js": ("debug.js", "text/javascript; charset=utf-8")}


def link_name(name: str) -> str:
    """A name on SRS as it is in the address: "[MA] Åke" is "MA_Ake"."""
    plain = "".join(letter for letter in unicodedata.normalize("NFKD", name)
                    if not unicodedata.combining(letter))
    return re.sub(r"\W+", "_", plain).strip("_")


class DebugShare:
    def __init__(self, bot_url: str):
        self.bot_url = bot_url.rstrip("/")
        self._lock = threading.Lock()
        self._answers: dict[str, tuple[float, dict | None]] = {}
        self._seen: dict[str, float] = {}  # who was on SRS, and when

    def path_for(self, name: str) -> str:
        return f"/k/{quote(link_name(name))}/debug"

    def _is_here(self, who: str) -> bool:
        """On SRS now, or a moment ago."""
        self._ask("/api/debug")
        return time.monotonic() - self._seen.get(who, float("-inf")) <= GRACE_S

    def _may_look(self, who: str | None) -> bool:
        """`who` is None for somebody with a login."""
        return who is None or self._is_here(who.casefold())

    # ---- the bot ----

    def _ask(self, path: str) -> dict | None:
        """What the bot says at one of our two addresses; None if it is silent."""
        with self._lock:
            at, answer = self._answers.get(path, (float("-inf"), None))
            if time.monotonic() - at < FRESH_S:
                return answer
            try:
                with urllib.request.urlopen(self.bot_url + path, timeout=3) as got:
                    answer = json.load(got)
            except (OSError, ValueError):
                answer = None
            now = time.monotonic()
            self._answers[path] = now, answer
            for name in (answer or {}).get("on_srs", ()):
                self._seen[link_name(name).casefold()] = now
            return answer

    def links(self) -> dict:
        """Everyone on SRS now and their address, for who has logged in."""
        data = self._ask("/api/debug")
        return {"bot": data is not None, "links": [
            {"name": name, "path": self.path_for(name)}
            for name in (data or {}).get("on_srs", [])]}

    def _data(self, who: str | None) -> tuple[int, dict]:
        data = self._ask("/api/debug")
        if data is None:
            return 503, {"error": "The bot does not answer"}
        if not self._may_look(who):
            return 403, {"error": f"Not logged in: {who} is not on SRS."}
        return 200, {key: value for key, value in data.items() if key != "on_srs"}

    def _airfield(self) -> tuple[int, dict]:
        field = self._ask("/api/debug/airfield")
        if field is None:
            return 503, {"error": "The bot does not answer"}
        # Their browser gets all but the OpenStreetMap from here: a page on
        # https may not load tiles from http.
        base = dict(field["basemap"])
        if base["url"].startswith("http://"):
            base["url"] = "tiles/" + base["url"]
        field = {**field, "basemap": base}
        if field.get("overlay"):
            field["overlay"] = {**field["overlay"],
                                "url": field["overlay"]["url"].lstrip("/")}
        return 200, field

    def _tile_url(self, url: str) -> str | None:
        """Only tiles of the map in use, and no other address of that server."""
        base = ((self._ask("/api/debug/airfield") or {}).get("basemap") or {}).get("url", "")
        pattern = re.escape(base)
        for axis in "zxy":
            pattern = pattern.replace(re.escape("{%s}" % axis), r"\d{1,7}")
        return url if base.startswith("http://") and re.fullmatch(pattern, url) else None

    # ---- what a visitor gets ----

    def answer(self, path: str, fetch_tile) -> tuple[int, bytes, str]:
        """(status, body, type) for a path that starts with /k/."""
        part, _, rest = path[len("/k/"):].partition("/")
        who = link_name(unquote(part))
        if not who or len(who) > 64:
            return 404, b"Not found", "text/plain"
        return self.page(rest, who, fetch_tile)

    def page(self, rest: str, who: str | None, fetch_tile) -> tuple[int, bytes, str]:
        """The page or something it asks for; `who` is None with a login."""
        if rest in PAGES:
            file, kind = PAGES[rest]
            return 200, (WEB / file).read_bytes(), kind
        if rest in ("api/debug", "api/debug/airfield"):
            status, data = self._data(who) if rest == "api/debug" else self._airfield()
            return status, json.dumps(data, separators=(",", ":")).encode(), JSON
        if rest.startswith("tiles/") and self._may_look(who):
            url = self._tile_url(rest[len("tiles/"):])
            tile = fetch_tile(url) if url else None
            if tile is not None:
                return 200, tile, "image/png"
        if rest.startswith("overlays/") and rest.endswith(".png"):
            overlay = OVERLAYS / Path(rest).name
            if overlay.is_file():
                return 200, overlay.read_bytes(), "image/png"
        return 404, b"Not found", "text/plain"
