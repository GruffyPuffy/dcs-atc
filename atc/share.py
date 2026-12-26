"""The debug page for friends, passed on by the public viewer.

A narrow proxy: the page itself comes from `web/`, as for the bot's own `/debug`, and
its data from two fixed addresses of the bot. Nothing a visitor sends reaches the bot.

Everyone has their own address, `/k/<SRS name>-<signature>/debug`, made from their
name on SRS and a secret. So there is no list to keep. It shows data only while that
name is on SRS.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
import urllib.request
from pathlib import Path
from urllib.parse import quote, unquote

from map_server import OVERLAYS, WEB
from state_client import norm_identity

FRESH_S = 1.0  # however many look, the bot is asked once in this time
GRACE_S = 120.0  # SRS may drop out for a moment in the middle of a flight
JSON = "application/json; charset=utf-8"
PAGES = {"debug": ("debug.html", "text/html; charset=utf-8"),
         "debug/test": ("debug_test.html", "text/html; charset=utf-8"),
         "debug.js": ("debug.js", "text/javascript; charset=utf-8")}


def _secret(path: Path) -> bytes:
    """Kept in a file, so that addresses still work after a restart."""
    try:
        return bytes.fromhex(path.read_text(encoding="ascii"))
    except FileNotFoundError:
        secret = secrets.token_bytes(32)
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                  "w", encoding="ascii") as file:
            file.write(secret.hex())
        return secret


class DebugShare:
    def __init__(self, bot_url: str, secret_file: Path):
        self.bot_url = bot_url.rstrip("/")
        self._key = _secret(secret_file)
        self._lock = threading.Lock()
        self._answers: dict[str, tuple[float, dict | None]] = {}
        self._seen: dict[str, float] = {}  # who was on SRS, and when

    # ---- the addresses ----

    def _sign(self, name: str) -> str:
        return hmac.new(self._key, name.encode(), hashlib.sha256).hexdigest()[:32]

    def path_for(self, name: str) -> str:
        return f"/k/{quote(name, safe='')}-{self._sign(name)}/debug"

    def _name_in(self, part: str) -> str | None:
        name, _, signature = unquote(part).rpartition("-")
        good = hmac.compare_digest(signature.encode(), self._sign(name).encode())
        return name if name and good else None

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
                self._seen[norm_identity(name)] = now
            return answer

    def links(self) -> dict:
        """Everyone on SRS now and their address, for who has logged in."""
        data = self._ask("/api/debug")
        return {"bot": data is not None, "links": [
            {"name": name, "path": self.path_for(name)}
            for name in (data or {}).get("on_srs", [])]}

    def _data(self, name: str) -> tuple[int, dict]:
        data = self._ask("/api/debug")
        if data is None:
            return 503, {"error": "The bot does not answer"}
        seen = self._seen.get(norm_identity(name), float("-inf"))
        if time.monotonic() - seen > GRACE_S:
            return 403, {"error": f"Not logged in. Connect to SRS as {name}."}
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
        name = self._name_in(part)
        if name is None:
            return 404, b"Not found", "text/plain"
        if rest in PAGES:
            file, kind = PAGES[rest]
            return 200, (WEB / file).read_bytes(), kind
        if rest in ("api/debug", "api/debug/airfield"):
            status, data = self._data(name) if rest == "api/debug" else self._airfield()
            return status, json.dumps(data, separators=(",", ":")).encode(), JSON
        if rest.startswith("tiles/"):
            url = self._tile_url(rest[len("tiles/"):])
            tile = fetch_tile(url) if url else None
            if tile is not None:
                return 200, tile, "image/png"
        if rest.startswith("overlays/") and rest.endswith(".png"):
            overlay = OVERLAYS / Path(rest).name
            if overlay.is_file():
                return 200, overlay.read_bytes(), "image/png"
        return 404, b"Not found", "text/plain"
