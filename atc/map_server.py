"""Live map view for the ATC trainer (stdlib HTTP server + Leaflet).

Serves a single-page map showing the airfield (CTR, gates, runways, taxi
routes, parking) and every player aircraft with its callsign, flight phase and
controller. Data comes from the same live sources the bot uses:

- positions: the DCS state bridge (`state_client.StateClient`)
- phases:    the shared `AtcBrain` (per-callsign `PilotState`)
- geometry:  `airspace.json` (via `airspace.Airfield`)

No third-party Python dependencies: `http.server` for the server, Leaflet from
a CDN for the map. Run it from the bot with `--map-port`, or standalone:

    uv run map_server.py --airfield Kutaisi --port 8080
    uv run map_server.py --airfield Gudauta --replay debrief/tracks_*.json
"""

from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
import traceback
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

import transponder
from airspace import Airfield
from brain import AtcBrain
from debug_page import DebugPage
from session_log import SessionLog
from state_client import StateClient, norm_identity
from topgun import BUST_RADIUS_M

# Debrief saving is best-effort, but a *silent* failure is what let a whole
# sortie go missing. `MapService` takes the bot's own `log()` callable and
# dumps every save problem (with a traceback) through it, so the next
# occurrence shows up in the bot log instead of vanishing.
def _noop_log(_line: str) -> None:
    pass


WEB = Path(__file__).with_name("web")
OVERLAYS = WEB / "overlays"

# AI aircraft are sent within this radius of the airfield (bounds the payload);
# the map page then filters to the current viewport, so zoom/pan declutters.
AI_RADIUS_NM = 150.0

# How many chatter-log entries to keep for the map's log drawer.
CHATTER_LIMIT = 200
# How many radio events, pilot calls and automatic calls to hold for the
# debrief files, for all pilots together. Those from before the oldest open
# flight are dropped, so this is only reached if something is very wrong.
SAVED_MAX = 20000

# Flight-path trails. Keep about three hours at the observed rate of roughly
# one recorded point per second. Nothing is time-expired — the trail stays
# until the aircraft leaves the mission (or the server restarts).
TRACK_MAX_POINTS = 10800
# Don't add a point unless the aircraft has moved at least this far, so a parked
# or orbiting aircraft does not fill the trail with near-identical points.
TRACK_MIN_MOVE_NM = 0.02
# Even a stationary aircraft gets a radar breadcrumb at least this often.
TRACK_SAMPLE_INTERVAL_S = 2.0
# How many radio calls to keep per aircraft (comm markers on the path).
COMM_MAX = 1000
# How often (seconds of wall clock) to autosave the track history when a
# `tracks_file` is configured. Cheap (a few KB of JSON at most).
TRACKS_SAVE_INTERVAL = 10.0

# Where saved sortie snapshots ("debriefs") live, and their filename pattern:
#   <DEBRIEF_DIR>/tracks_<airfield>_<player>_<callsign>_<YYYYMMDD-HHMMSS>.json
# A fresh file per pilot spawn, so a tester can later pick the exact sortie.
DEBRIEF_DIR = Path(__file__).with_name("debrief")

# Process exit code the bot uses to ask its supervisor (run_server.sh) to
# relaunch it (e.g. after a web-driven airfield switch). Any other code stops
# the supervisor, so a normal exit or a crash never triggers a restart loop.
RESTART_EXIT_CODE = 75


class ControlPlane:
    """Web-driven restart / airfield selection.

    The map server runs *inside* the bot process, so it cannot restart the bot
    itself. Instead this writes the requested airfield to a small state file and
    asks the bot to exit with `RESTART_EXIT_CODE`; the outer `run_server.sh`
    loop reads the state file and relaunches the bot with the new airfield. The
    split keeps the dangerous part (spawning a process) out of the web server.

    Airfields are validated against the loaded config (an allowlist), so the
    endpoint can never be made to launch an arbitrary `--airfield`.
    """

    def __init__(self, airfields: list[str], state_file: Path | str,
                 on_exit: Callable[[str, str, bool], None], current: str,
                 debug: bool = False):
        self.airfields = sorted(airfields)
        self.state_file = Path(state_file)
        self.on_exit = on_exit
        self.current = current
        # Current session's debug state, so a restart can preserve it (the web
        # echoes this back; a restart must not silently drop --debug).
        self.debug = bool(debug)
        self._pending: tuple[str, str, bool] | None = None

    def payload(self) -> dict:
        return {"airfields": self.airfields, "current": self.current,
                "debug": self.debug}

    def restart(self, airfield: str, save_debrief: bool) -> dict:
        """Record a restart request. Returns a result; the actual exit happens
        via `run_pending()` *after* the HTTP response has been flushed."""
        if airfield not in self.airfields:
            return {"ok": False, "error": f"unknown airfield {airfield!r}"}
        # Plain key=value so run_server.sh can read it with sed (no JSON shell).
        self.state_file.write_text(
            f"ATC_AIRFIELD={airfield}\nATC_DEBUG={1 if save_debrief else 0}\n",
            encoding="utf-8")
        self._pending = ("restart", airfield, save_debrief)
        return {"ok": True, "restarting": True, "airfield": airfield}

    def stop(self) -> dict:
        """Ask the bot to exit *without* relaunch (the supervisor stops too)."""
        self._pending = ("stop", self.current, False)
        return {"ok": True, "stopping": True}

    def run_pending(self) -> None:
        """Fire the pending action (exits the process). Called after the
        response is sent so the browser sees the result, not a reset."""
        if self._pending is not None:
            action, airfield, save = self._pending
            self._pending = None
            self.on_exit(action, airfield, save)




def _debrief_slug(text: str) -> str:
    """Filename-safe slug (alnum kept, everything else becomes a hyphen)."""
    return "".join(c if c.isalnum() else "-" for c in (text or "").lower()).strip("-")


def debrief_filename(airfield: str, when: float | None = None,
                     player: str = "", callsign: str = "") -> str:
    """A timestamped debrief filename (one file per pilot spawn).

    ``tracks_<airfield>_<player>_<callsign>_<YYYYMMDD-HHMMSS>.json``.
    Player/callsign are omitted when empty so a session-wide or replay name
    still works (``tracks_gudauta_20261010-105236.json``).
    """
    stamp = (time.strftime("%Y%m%d-%H%M%S", time.localtime(when))
             if when is not None else time.strftime("%Y%m%d-%H%M%S"))
    parts = ["tracks", _debrief_slug(airfield)]
    if player:
        parts.append(_debrief_slug(player))
    if callsign:
        parts.append(_debrief_slug(callsign))
    parts.append(stamp)
    return "_".join(p for p in parts if p) + ".json"


def flight_label(data: dict) -> str:
    """When a saved flight was flown, "16:34-16:51", and which scenario."""
    times = [point[4] for track in data.get("tracks", {}).values()
             for point in track if len(point) > 4 and point[4]]
    clock = [time.strftime("%H:%M", time.localtime(when))
             for when in (min(times), max(times))] if times else []
    return " ".join(filter(None, ("-".join(clock), data.get("simulation"))))


class TrackHistory:
    """Per-callsign flight-path trails + comm markers for the map.

    Keeps a bounded deque of recent positions per aircraft, plus the radio calls
    made at those positions (so the map can show *where* a pilot called and
    *where* the reply came). It does not matter how far away the aircraft is.
    Points closer than `min_move_nm` are skipped, so the trail is a clean path
    rather than a cloud of dots.

    Trails are **retained** after an aircraft leaves the mission (or the pilot
    quits the slot): this is a debrief tool, so a completed sortie must stay
    reviewable — a pilot who logs off should still see their whole flight.
    Retained tracks are marked `active=False` in the snapshot and drawn dimmed;
    they are only ever removed by a `reset`, a server restart without a
    `tracks_file`, or (optionally) loading a saved file. See `save`/`load`.
    """

    def __init__(self, max_points: int = TRACK_MAX_POINTS,
                 min_move_nm: float = TRACK_MIN_MOVE_NM,
                 comm_max: int = COMM_MAX,
                 log: Callable[[str], None] | None = None):
        self.max_points = max_points
        self.min_move_nm = min_move_nm
        self.comm_max = comm_max
        # Where to report save failures (the bot's log()); no-op by default.
        self.log = log or _noop_log
        self._tracks: dict[str, deque[tuple[float, float, float, str,
                                           float | None, float | None,
                                           float | None]]] = {}
        self._comms: dict[str, deque[dict]] = {}
        self._active: set[str] = set()
        # Last known position per callsign, also when it has no trail (any
        # more). Used to pin a radio call to a position.
        self._last_pos: dict[str, tuple[float, float]] = {}

    def update(self, callsign: str, lat: float, lon: float,
               alt_ft: float = 0.0,
               agency: str = "", speed_kt: float | None = None,
               heading_deg: float | None = None,
               ts: float | None = None) -> None:
        """Record a timed radar sample, keeping a periodic trail."""
        ts = time.time() if ts is None else float(ts)
        self._active.add(callsign)
        self._last_pos[callsign] = (lat, lon)
        track = self._tracks.get(callsign)
        if track is None:
            track = deque(maxlen=self.max_points)
            self._tracks[callsign] = track
        if track:
            plat, plon = track[-1][0], track[-1][1]
            moved_nm = _nm_between(plat, plon, lat, lon)
            previous_ts = track[-1][4]
            elapsed = (ts - previous_ts if previous_ts is not None
                       else TRACK_SAMPLE_INTERVAL_S)
            if (moved_nm < self.min_move_nm
                    and track[-1][3] == agency
                    and elapsed < TRACK_SAMPLE_INTERVAL_S):
                return  # barely moved
        track.append((lat, lon, alt_ft, agency, ts, speed_kt, heading_deg))

    def add_comm(self, callsign: str, lat: float, lon: float, kind: str,
                 text: str, controller: str = "", t: str = "",
                 ts: float | None = None) -> None:
        """Attach a radio call (or state event) to a position on the path."""
        comms = self._comms.get(callsign)
        if comms is None:
            comms = deque(maxlen=self.comm_max)
            self._comms[callsign] = comms
        comms.append({"lat": lat, "lon": lon, "kind": kind, "text": text,
                      "understood": "", "controller": controller, "t": t,
                      "ts": time.time() if ts is None else float(ts)})

    def understood(self, ts: float, text: str, understood: str) -> None:
        """Note how the bot understood the pilot's call made at `ts`."""
        for comms in list(self._comms.values()):
            for comm in list(comms)[-5:]:
                if comm["ts"] == ts and comm["text"] == text:
                    comm["understood"] = understood

    def last_position(self, callsign: str) -> tuple[float, float] | None:
        track = self._tracks.get(callsign)
        if track:
            return (track[-1][0], track[-1][1])
        # Off-station (no trail point recorded): fall back to the last known
        # position so a call is still pinned somewhere on the map.
        return self._last_pos.get(callsign)

    def path(self, callsign: str) -> list[list[float | str]]:
        return [[lat, lon, alt, agency, ts, speed, heading]
                for lat, lon, alt, agency, ts, speed, heading
                in self._tracks.get(callsign, ())]

    def comms(self, callsign: str) -> list[dict]:
        return list(self._comms.get(callsign, ()))

    def is_active(self, callsign: str) -> bool:
        return callsign in self._active

    def callsigns(self) -> list[str]:
        """Every callsign with a recorded trail (active or retained)."""
        return list(self._tracks)

    def point_count(self) -> int:
        """Total recorded points across every trail."""
        return sum(len(t) for t in self._tracks.values())

    def is_empty(self) -> bool:
        """True if no trail has any points (nothing worth saving)."""
        return self.point_count() == 0

    def forget(self, callsign: str) -> None:
        self._tracks.pop(callsign, None)
        self._comms.pop(callsign, None)
        self._active.discard(callsign)

    def set_active(self, active: set[str]) -> None:
        """Mark which callsigns are currently in the mission.

        Trails are **not** dropped for the ones no longer present — they are
        retained for debrief. This only flips the `active` flag used to dim
        completed trails on the map.
        """
        self._active = set(active)

    def to_json(self, callsigns: set[str] | None = None) -> dict:
        """Serialisable snapshot of every trail + comm marker.

        Pass `callsigns` to keep only those aircraft (one pilot's spawn).
        """
        if callsigns is None:
            track_items = self._tracks.items()
            comm_items = self._comms.items()
        else:
            track_items = ((cs, pts) for cs, pts in self._tracks.items()
                           if cs in callsigns)
            comm_items = ((cs, calls) for cs, calls in self._comms.items()
                          if cs in callsigns)
        return {
            "tracks": {cs: [list(p) for p in pts] for cs, pts in track_items},
            "comms": {cs: list(c) for cs, c in comm_items},
        }

    def load_json(self, data: dict) -> None:
        """Merge a `to_json()` snapshot (used to restore a saved debrief)."""
        if not isinstance(data, dict):
            return
        for cs, pts in (data.get("tracks") or {}).items():
            track = deque(maxlen=self.max_points)
            for p in pts:
                try:
                    track.append((float(p[0]), float(p[1]),
                                  float(p[2]) if len(p) > 2 else 0.0,
                                  str(p[3]) if len(p) > 3 else "",
                                  float(p[4]) if len(p) > 4 and p[4] is not None else None,
                                  float(p[5]) if len(p) > 5 and p[5] is not None else None,
                                  float(p[6]) if len(p) > 6 and p[6] is not None else None))
                except (TypeError, ValueError, IndexError):
                    continue
            if track:
                self._tracks[cs] = track
        for cs, calls in (data.get("comms") or {}).items():
            comms = deque(maxlen=self.comm_max)
            for c in calls:
                if isinstance(c, dict):
                    comms.append(c)
            if comms:
                self._comms[cs] = comms

    def save(self, path: Path) -> None:
        """Write the tracks to `path` atomically (temp file + rename)."""
        self.save_json(self.to_json(), path)

    def save_json(self, data: dict, path: Path) -> None:
        """Write a debrief payload (tracks + optional chatter) atomically.

        Best-effort: a debrief file must never take the map/bot down. But a
        failure is *logged* (with a traceback) rather than swallowed, so a
        missing sortie is diagnosable. The payload is sanitised first, so a
        stray non-serialisable value (e.g. an enum that leaked into a field)
        degrades to a string instead of aborting the whole save.
        """
        try:
            text = json.dumps(_json_safe(data))
        except (TypeError, ValueError) as error:
            self.log(f"[!] debrief serialise failed for {path}: {error}\n"
                     f"{traceback.format_exc()}")
            return
        try:
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(text)
            os.replace(tmp, path)
        except OSError as error:
            self.log(f"[!] debrief write failed for {path}: {error}\n"
                     f"{traceback.format_exc()}")
        except Exception as error:  # noqa: BLE001 - never lose the trail silently
            self.log(f"[!] debrief save failed for {path}: {error}\n"
                     f"{traceback.format_exc()}")

    def load(self, path: Path) -> None:
        """Restore tracks from `path`, if it exists and parses."""
        try:
            if path.exists():
                self.load_json(json.loads(path.read_text()))
        except (OSError, ValueError):
            pass

    @staticmethod
    def read_chatter(path: Path) -> list[dict]:
        """The saved radio log from a debrief file (empty if none/absent)."""
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            return []
        return [c for c in (data.get("chatter") or []) if isinstance(c, dict)]

    @staticmethod
    def read_debug_markers(path: Path) -> list[dict]:
        """Saved DEBUG points (empty for older debriefs)."""
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            return []
        return [m for m in (data.get("debug_markers") or [])
                if isinstance(m, dict)]

    @staticmethod
    def read_bullseye(path: Path) -> list[float] | None:
        """The saved coalition bullseye from a debrief file, or None.

        Saved with the sortie so the viewer can draw it without a live bridge.
        """
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            return None
        bullseye = data.get("bullseye")
        if isinstance(bullseye, list) and len(bullseye) == 2:
            return [float(bullseye[0]), float(bullseye[1])]
        return None

    @staticmethod
    def read_stingray_training(path: Path) -> dict:
        """Saved Stingray task circles, or empty for older files."""
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            return {}
        tasks = data.get("stingray_training_tasks") or {}
        return tasks if isinstance(tasks, dict) else {}


# Saved flights are never deleted. When there are many, or the disk fills up, the
# log and the viewer say so, and somebody can tidy up.
FLIGHTS_WARN = 500
DISK_WARN_GB = 5.0


def storage_warning(directory: Path) -> str:
    """What to tell about the saved flights, or "" when all is well."""
    try:
        count = sum(1 for _ in directory.glob("tracks_*.json"))
        free_gb = shutil.disk_usage(directory).free / 1e9
    except OSError:
        return ""
    if free_gb < DISK_WARN_GB:
        return (f"Only {free_gb:.1f} GB left on the disk with the saved flights. "
                "New flights may be lost.")
    if count > FLIGHTS_WARN:
        return (f"{count} saved flights. Nothing is deleted by itself: "
                "time to tidy up?")
    return ""


_labels: dict[str, tuple] = {}


def saved_debriefs(directory: Path) -> list[dict]:
    """The saved flights that have a trail, newest first.

    Pages ask every few seconds and there may be hundreds, so a file is only
    read when it is new or has changed."""
    out: list[dict] = []
    for path in directory.glob("tracks_*.json"):
        try:
            stat = path.stat()
            version = stat.st_mtime_ns, stat.st_size
            known = _labels.get(str(path))
            if known is None or known[0] != version:
                data = json.loads(path.read_text())
                known = version, (flight_label(data) if data.get("tracks") else None)
                _labels[str(path)] = known
        except (OSError, ValueError):
            continue
        if known[1] is not None:
            out.append({"name": path.name, "flown": known[1],
                        "mtime": stat.st_mtime})
    out.sort(key=lambda d: d["mtime"], reverse=True)
    for d in out:
        d["time"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(d["mtime"]))
    return out


def _nm_between(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in NM (small helper; avoids importing airspace)."""
    import math
    r = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a)) / 1852.0


def _json_safe(value):
    """Coerce a value into something `json.dumps` can always serialise.

    The debrief payload is built from live data (positions, brain state, STT
    text). A single stray non-serialisable value (an enum, a set, a custom
    object) would otherwise abort the *entire* save. This walks the structure
    and replaces anything unknown with its `str()`, so the trail is still
    written. `json.dumps` already escapes control characters and non-ASCII
    (including lone surrogates from odd STT bytes), so text needs no special
    handling here.
    """
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset, deque)):
        return [_json_safe(v) for v in value]
    return str(value)


def _overlay_payload(airfield: Airfield) -> dict | None:
    """Georeferenced chart overlay for an airfield, if one has been generated.

    `georef.py` writes `<name>.png` (north-up) + `<name>.json` (lat/lon bounds)
    into `web/overlays/`. Returns the URL + bounds for a Leaflet imageOverlay.
    """
    name = airfield.name.lower()
    png = OVERLAYS / f"{name}.png"
    meta = OVERLAYS / f"{name}.json"
    if not (png.exists() and meta.exists()):
        return None
    bounds = json.loads(meta.read_text())
    return {
        "url": f"/overlays/{name}.png",
        "bounds": [[bounds["south"], bounds["west"]],
                   [bounds["north"], bounds["east"]]],
    }


def _airspace_payload(airfield: Airfield, basemap: str | None = None,
                      runway: str | None = None) -> dict:
    """Static geometry for the map (CTR, gates, runways, taxi, parking)."""
    return {
        "name": airfield.name,
        "tower": airfield.tower,
        "elevation_ft": airfield.elevation_ft,
        "active_runway": airfield.active_runway,
        "center": [airfield.ctr.center_lat, airfield.ctr.center_lon],
        # Instrument bearing convention (see ATC.md): geodesic true minus this
        # offset = what the pilot's instruments/rulers display. The review
        # needs it to compare spoken BRA digits with the recorded position
        # while still drawing everything in the truthful geodesic frame.
        "cockpit_bearing_offset_deg":
            -(airfield.magnetic_variation_deg + airfield.map_rotation_deg),
        "ctr": {
            "ceiling_ft_agl": airfield.ctr.ceiling_ft_agl,
            "polygon": [list(p) for p in airfield.ctr.polygon_latlon],
        },
        "gates": {name: list(pos) for name, pos in airfield.gates.items()},
        "runways": {name: list(pos) for name, pos in airfield.runways.items()},
        "taxi_routes": airfield.taxi_routes,
        "parking_routes": airfield.parking_routes,
        "parking_routes_by_exit": airfield.parking_routes_by_exit,
        "parking_exit_points": {
            name: list(pos) for name, pos in airfield.parking_exit_points().items()
        },
        "parking_areas": {name: list(pos) for name, pos in airfield.parking_areas.items()},
        "holding_points": {name: list(pos) for name, pos in airfield.holding_points.items()},
        # The areas the bot actually checks, derived from the same parameters
        # the brain uses (so the map can't drift from the logic).
        "checks": {
            "holding": airfield.holding_zone_geometry(),
            "exits": airfield.parking_exit_zone_geometry(),
            "final": airfield.final_zone_geometry(),
            "runway": airfield.runway_corridor_geometry(),
            "lineup": airfield.lineup_zone_geometry(),
            "gate_arcs": airfield.gate_arc_geometry(),
            "departure_climb_fallback": (
                airfield.departure_climb_fallback_geometry(runway)),
            "arrival_handoff_zones": airfield.arrival_handoff_zone_geometry(),
            "pattern": airfield.pattern_zones_geometry(),
        },
        "overlay": _overlay_payload(airfield),
        # Base map layer (OSM or DCS tiles) chosen by config/CLI.
        "basemap": _basemap_payload(airfield, basemap),
        # Agencies for the chatter-log filter checkboxes (shown even before
        # they have transmitted, so the filter list is stable).
        "agencies": _agencies(airfield),
    }


def _midfield_pos(airfield: Airfield) -> list[float]:
    """Fallback wind-arrow origin when DCS has not given a tower position."""
    if airfield.runways:
        lats = [p[0] for p in airfield.runways.values()]
        lons = [p[1] for p in airfield.runways.values()]
        return [sum(lats) / len(lats), sum(lons) / len(lons)]
    return [airfield.ctr.center_lat, airfield.ctr.center_lon]


KT_PER_MS = 1.943844  # DCS weather is m/s; the map shows knots


def _wind_payload(brain: AtcBrain) -> dict:
    """Live wind for the map arrow (dir = meteorological FROM, speed in kt)."""
    ms = float(getattr(brain, "wind_speed", 0.0) or 0.0)
    return {
        "dir": round(float(getattr(brain, "wind_dir", 0.0) or 0.0), 1),
        "speed": round(ms * KT_PER_MS),
        "text": getattr(brain, "wind", "calm"),
    }


def _basemap_payload(airfield: Airfield, choice: str | None) -> dict:
    """The base-map tile layer for the map.

    Reads `airspace.json` `map.layers` (with a fallback), picks `choice`
    (CLI --base-map) or `map.base` (config) or 'osm'. Returns the Leaflet
    tileLayer options the page needs: url, attribution, maxZoom,
    maxNativeZoom, tms.
    """
    cfg = airfield.map_config or {}
    layers = cfg.get("layers") or {}
    name = choice or cfg.get("base") or "osm"
    spec = layers.get(name) or _FALLBACK_LAYERS.get(name) or _FALLBACK_LAYERS["osm"]
    payload = {
        "name": name,
        "url": spec["url"],
        "attribution": spec.get("attribution", ""),
        "maxZoom": spec.get("maxZoom", 19),
        "maxNativeZoom": spec.get("maxNativeZoom", spec.get("maxZoom", 19)),
        "tms": bool(spec.get("tms", False)),
    }
    wms = spec.get("wms") or {}
    if wms.get("url") and wms.get("layers"):
        payload["wms"] = {"url": wms["url"], "layers": wms["layers"]}
    return payload


# Used when airspace.json has no `map` section.
_FALLBACK_LAYERS = {
    "osm": {"url": "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
            "attribution": "&copy; OpenStreetMap contributors", "maxZoom": 19},
    "dcs": {"url": "http://dcsmaps.com/caucasus/{z}/{x}/{y}.png",
            "attribution": "&copy; dcsmaps.com", "maxZoom": 16,
            "maxNativeZoom": 12, "tms": True,
            "wms": {"url": "http://dcsmaps.com/cgi-bin/mapserv?map=CAUCASUS_MAPFILE",
                    "layers": "Airbases,Cities,Towns,Roads,Railroad,Landmarks,"
                              "TACAN,VOR,NDB,DME,DB"}},
}


def _agencies(airfield: Airfield) -> list[str]:
    """Radio agencies for the chatter filter: ground/tower/control/stingray/atis."""
    out = []
    if airfield.ground_frequency_mhz:
        out.append("ground")
    if airfield.frequency_mhz:
        out.append("tower")
    if airfield.control_frequency_mhz:
        out.append("control")
    if airfield.stingray_frequency_mhz:
        out.append("stingray")
    if airfield.atis_frequency_mhz:
        out.append("atis")
    return out


class MapService:
    """Builds the JSON the map page polls, from live state + brain phases."""

    def __init__(self, airfield: Airfield, brain: AtcBrain,
                 state: StateClient | None, lock: threading.RLock | None = None,
                 basemap: str | None = None,
                 tracks_file: Path | str | None = None,
                 replay: bool = False,
                 control: "ControlPlane | None" = None,
                 log: Callable[[str], None] | None = None,
                 debrief_dir: Path | str | None = None):
        self.airfield = airfield
        self.brain = brain
        self.state = state
        self.lock = lock or threading.RLock()
        self.basemap = basemap  # base-map layer name override (else config)
        # Web-driven restart/airfield selection (None when running standalone).
        self.control = control
        # Optional explicit point-in-time DEBUG capture, installed by atc_bot.
        self.debug_marker_callback: Callable[[], None] | None = None
        self.recorder = None  # voice_recorder.py, installed by atc_bot
        # The bot's own log() callable, used to report save failures (with a
        # traceback) instead of swallowing them. Defaults to a no-op so the
        # standalone map server / tests need no logger.
        self.log = log or _noop_log
        # Chatter log: recent radio traffic (rx + tx) for the map's log drawer.
        self._chatter: deque[dict] = deque(maxlen=CHATTER_LIMIT)
        self._chatter_lock = threading.Lock()
        # The same for the debrief files, long enough for a full evening.
        self._saved_chatter: deque[dict] = deque(maxlen=SAVED_MAX)
        self._storage_warned = False  # say it once
        # Flight-path trails (per callsign), for the map's path overlay.
        self.tracks = TrackHistory(log=self.log)
        # A selected debrief is only a display source. Live data continues to
        # record and save in these separate histories while it is selected.
        self._replay_tracks: TrackHistory | None = None
        self._replay_chatter: list[dict] = []
        self._replay_stingray_training_tasks: dict = {}
        # Optional debrief file: restore saved trails on startup and autosave
        # them periodically, so a sortie survives a bot/map restart. When set
        # and the file already exists it is a startup *replay*: it is restored
        # read-only so a tester cannot overwrite it by accident.
        self.tracks_file = Path(tracks_file) if tracks_file else None
        self.debrief_dir = Path(debrief_dir) if debrief_dir else None
        # player name -> current spawn file / callsign (one debrief per spawn)
        self._spawn_files: dict[str, Path] = {}
        self._spawn_callsigns: dict[str, str] = {}
        self._spawn_started_at: dict[str, float] = {}
        self._spawn_debug_markers: dict[str, list[dict]] = {}
        # SRS name -> DCS player, for those who use different names.
        self._speaker_players: dict[str, str] = {}
        self._heard_speakers: set[str] = set()  # every SRS name that called
        self._debug_markers: list[dict] = []
        # The state each pilot call was judged in, for `cases.py`. Saved with
        # the debrief only; deliberately not part of the live map payload.
        self._situations: deque[dict] = deque(maxlen=SAVED_MAX)
        # The same for every call ATC made by itself, from radar.
        self._automatic: deque[dict] = deque(maxlen=SAVED_MAX)
        # Live view only shows markers recorded since its most recent return
        # from replay. The full list remains available for debrief saving.
        self._live_debug_marker_start = 0
        self._replay_debug_markers: list[dict] = []
        self._last_saved = 0.0
        # Held while files are written; always taken before `lock`.
        self._save_lock = threading.RLock()
        existed = self.tracks_file is not None and self.tracks_file.is_file()
        if existed:
            self.tracks.load(self.tracks_file)
            # Restore the saved radio log too, so the chatter window mirrors a
            # replayed sortie (older files simply have none).
            self._saved_chatter.extend(
                TrackHistory.read_chatter(self.tracks_file))
            self._chatter.extend(self._saved_chatter)
            self._debug_markers = TrackHistory.read_debug_markers(self.tracks_file)
            self._replay_stingray_training_tasks = (
                TrackHistory.read_stingray_training(self.tracks_file))
        # `replay` true forces read-only startup review; an existing tracks_file
        # also defaults to replay (don't clobber a saved sortie).
        self.replay = bool(replay or existed)
        # A startup/CLI replay remains read-only. Web replay selection only
        # changes the display and does not affect live recording.
        self._recording_enabled = not self.replay
        self._replay_path = self.tracks_file if self.replay else None
        if self.replay:
            self._replay_tracks = self.tracks
            self._replay_chatter = list(self._saved_chatter)
            self._replay_debug_markers = list(self._debug_markers)
        # What happened to the bot and to everyone (see session_log.py).
        self.about: dict = {}  # more about this bot, from atc_bot
        self.srs_clients: Callable[[], dict] = dict  # who is on SRS, and where
        self.srs_seats: Callable[[], dict] = dict  # in which aircraft, and seat
        self.srs_transponders: Callable[[], dict] = dict  # and what they squawk
        self._squawks: deque[dict] = deque(maxlen=2000)  # changes, by speaker
        self._squawk_failed = False
        self._session_pilots: set[str] = set()
        self.session = (
            SessionLog(self.debrief_dir, airfield.name, self.log,
                       lambda: {**self._bot_info(), **self.about})
            if self.debrief_dir is not None and self._recording_enabled
            else None)
        # The simulator, when this map shows one (see simulator.py): it has
        # `payload()` for the page and `commands(lines)` for its controls.
        self.simulation = None
        # Last seen phase per callsign, to record phase transitions on the path.
        self._last_phase: dict[str, str] = {}
        # Live DCS tower/dispatcher lat/lon (TopGun uses the same bridge op).
        self._tower_pos: list[float] | None = None
        # The players as the radar monitor last saw them, and when.
        self.live_players: tuple[float, list] = (float("-inf"), [])
        self.debug_page = DebugPage(self)  # `/debug`, for OpenKneeboard

    def save_tracks(self) -> None:
        """Write current trails to per-spawn files, or `tracks_file`.

        An empty history is **not** written, so a run that captured no trail
        never leaves an empty debrief file behind (which would show up in the
        map's load dropdown as an unusable entry).
        """
        if not self._recording_enabled:
            return
        self._last_saved = time.monotonic()
        # Only collecting needs the lock that the radio uses; turning hours of
        # flying into files is slow and must not hold up a reply.
        with self._save_lock:
            with self.lock:
                pending = [(path, self._spawn_data(player))
                           for player, path in self._spawn_files.items()]
                if (not pending and self.tracks_file is not None
                        and not self.tracks.is_empty()):
                    pending = [(self.tracks_file, self._session_data())]
            for path, data in pending:
                if data is not None:
                    self.tracks.save_json(data, path)
        if pending:
            warning = storage_warning(self.debrief_dir or DEBRIEF_DIR)
            if warning and not self._storage_warned:
                self.log(f"[!] {warning}")
            self._storage_warned = bool(warning)

    def _session_data(self) -> dict:
        """Everything of this run, for a single `tracks_file`."""
        data = self.tracks.to_json()
        # Include the radio log, so a replay restores the chatter
        # window too (not just the trails).
        with self._chatter_lock:
            data["chatter"] = list(self._saved_chatter)
        if self.brain.bullseye:
            data["bullseye"] = list(self.brain.bullseye)
        data["debug_markers"] = list(self._debug_markers)
        data["airfield"] = self.airfield.name
        data["situations"] = list(self._situations)
        data["automatic"] = list(self._automatic)
        data["transponder"] = list(self._squawks)
        data["bot"] = self._bot_info()
        data["stingray_training_tasks"] = (
            self._stingray_training_tasks(include_inactive=True))
        return data

    def _spawn_track_keys(self, player: str) -> set[str]:
        """Callsigns (and raw player name) whose trail belongs to this spawn."""
        speakers = self._speakers(player)
        for name in speakers:
            known = self.brain.callsign_for_speaker(name)
            if known and known != name:
                self._spawn_callsigns[player] = known
                break
        keys = set(speakers)
        cs = self._spawn_callsigns.get(player) or ""
        if cs:
            keys.add(cs)
        return keys

    def _speakers(self, player: str) -> list[str]:
        """Everyone who talks for this aircraft, the DCS player first.

        That is the player under another SRS name, or a second crew member: an
        SRS name bound to the same callsign that flies no aircraft itself.
        """
        callsign = self.brain.callsign_for_speaker(player)
        if callsign == player:
            callsign = self._spawn_callsigns.get(player) or ""
        return [player] + [
            who for who in sorted(self._heard_speakers)
            if who != player and who not in self._spawn_files
            and (self._speaker_players.get(who) == player
                 or (callsign and who not in self._speaker_players
                     and self.brain.callsign_for_speaker(who) == callsign))]

    def speaker_matched(self, who: str, player: str) -> None:
        """Note which DCS player an SRS name belongs to ("" if unknown)."""
        if not self._recording_enabled or not who:
            return
        if player and player != who:
            with self.lock:
                self._speaker_players[who] = player
        self.session_state(**{f"speaker {who}": player or "no aircraft"})

    def session_note(self, event: str, **data) -> None:
        """Add an event to the session file, if there is one."""
        if self.session is not None:
            self.session.note(event, **data)

    def session_state(self, **values) -> None:
        """Add changes of the general state to the session file."""
        if self.session is not None:
            self.session.state(**values)

    def _general_state(self, players) -> dict:
        """What the bot believes right now. Call with the lock held."""
        brain = self.brain
        pilots = {callsign: {
            "phase": pilot.phase.value, "agency": pilot.last_controller,
            "handoff_to": pilot.pending_handoff_to,
            "readback_owed": pilot.readback_pending,
            "entry": pilot.entry_gate, "exit": pilot.exit_gate,
            "cleared_to_land": pilot.cleared_landing}
            for callsign, pilot in brain.pilots.items()}
        gone = self._session_pilots - set(pilots)
        self._session_pilots = set(pilots)
        return {
            "bridge": "up", "online": sorted(ac.player for ac in players),
            "runway": brain.runway, "wind": brain.wind, "qnh": brain.qnh,
            "weather": brain.weather,
            "bullseye": list(brain.bullseye) if brain.bullseye else None,
            "mode": brain.mode, "solo": brain.solo_mode,
            "terrain_from_dcs": brain.terrain.dcs,
            "callsigns": dict(brain.speaker_callsigns),
            **{f"pilot {callsign}": None for callsign in gone},
            **{f"pilot {callsign}": state
               for callsign, state in pilots.items()}}

    def squawk_of(self, player: str) -> dict | None:
        """The transponder in this player's aircraft, or None if unknown."""
        squawks = self.srs_transponders()
        if not squawks:
            return None
        with self.lock:
            crew = self.debug_page._crew(player, self.srs_clients(),
                                         self.srs_seats())
        return transponder.of_crew(crew, squawks)

    def _note_transponders(self) -> dict[str, str]:
        """Keep what changed for the debriefs, and give it for the session file.
        Call with the lock held. Only for the logs, so it never stops the radar."""
        try:
            return self._changed_transponders()
        except Exception as error:  # noqa: BLE001 - a debrief aid only
            if not self._squawk_failed:
                self._squawk_failed = True
                self.log(f"[!] transponder log failed: {error}")
            return {}

    def _changed_transponders(self) -> dict[str, str]:
        now, latest = time.time(), {}
        for entry in self._squawks:
            latest[entry["speaker"]] = entry
        squawks = self.srs_transponders()
        for speaker, squawk in squawks.items():
            before = latest.get(speaker, {})
            if any(before.get(key) != value for key, value in squawk.items()):
                self._squawks.append({
                    "ts": now, "t": time.strftime("%H:%M:%S"),
                    "speaker": speaker, **squawk,
                    "listed": transponder.listed_callsign(squawk["code"])})
        return {f"squawk {speaker}": transponder.described(squawk)
                for speaker, squawk in squawks.items()}

    def _transponder_of(self, speakers: list[str], started: float) -> list[dict]:
        """The changes of these speakers since `started`, and before those what
        each had set then. Call with the lock held."""
        names = {norm_identity(name) for name in speakers}
        mine = [entry for entry in self._squawks
                if norm_identity(entry["speaker"]) in names]
        before = {entry["speaker"]: entry for entry in mine
                  if entry["ts"] < started}
        return [*before.values(),
                *(entry for entry in mine if entry["ts"] >= started)]

    def _drop_finished(self) -> None:
        """Forget events from before the oldest open flight."""
        if self.debrief_dir is None:
            return
        oldest = min(self._spawn_started_at.values(), default=time.time())
        with self._chatter_lock:
            for events in (self._saved_chatter, self._situations,
                           self._automatic):
                while events and events[0]["ts"] < oldest:
                    events.popleft()

    def _filter_chatter(self, player: str, callsign: str,
                        since: float = 0.0) -> list[dict]:
        speakers = {name.lower() for name in self._speakers(player)}
        names = set(speakers)
        if callsign:
            names.add(callsign.lower())
        result = []
        for event in self._saved_chatter:
            if event["ts"] < since:
                continue
            who = (event.get("who") or "").lower()
            event_callsign = (event.get("callsign") or "").lower()
            if event.get("kind") == "rx" and who:
                # Incoming audio belongs to the SRS transmitter. Its spoken
                # callsign may name another flight and must not copy the call
                # into that flight's debrief.
                if who in speakers:
                    result.append(event)
            elif who in names or event_callsign in names:
                result.append(event)
        return result

    def _stingray_training_tasks(
            self, callsigns: set[str] | None = None,
            since: float | None = None,
            include_inactive: bool = False) -> dict[str, list[dict]]:
        """Copy active tasks for live view, or full task history for debriefs."""
        result = {}
        with self.lock:
            for callsign, pilot in self.brain.pilots.items():
                if callsigns is not None and callsign not in callsigns:
                    continue
                tasks = [dict(task) for task in pilot.stingray_training_tasks
                         if (include_inactive or
                             (not task["completed"] and not task["abandoned"]))
                         and (since is None
                              or task.get("assigned_at", 0) >= since)]
                if tasks:
                    result[callsign] = tasks
        return result

    def _write_spawn(self, player: str, path: Path) -> None:
        data = self._spawn_data(player)
        if data is not None:
            self.tracks.save_json(data, path)

    def _spawn_data(self, player: str) -> dict | None:
        """The debrief of one flight, or None if there is nothing to save."""
        keys = self._spawn_track_keys(player)
        data = self.tracks.to_json(keys)
        debug_markers = self._spawn_debug_markers.get(player, [])
        callsign = self._spawn_callsigns.get(player) or ""
        training_tasks = self._stingray_training_tasks(
            {callsign}, since=self._spawn_started_at.get(player),
            include_inactive=True)
        if not data.get("tracks") and not debug_markers and not training_tasks:
            return None
        data["player"] = player
        data["callsign"] = callsign
        if self.simulation is not None:
            data["simulation"] = self.about.get("simulation", "")
        data["debug_markers"] = list(debug_markers)
        data["airfield"] = self.airfield.name
        if self.session is not None:
            data["session"] = self.session.name
        started = self._spawn_started_at.get(player, 0.0)
        speakers = self._speakers(player)
        data["situations"] = [
            s for s in self._situations
            if s["ts"] >= started
            and (s["speaker"] in speakers
                 or (callsign and s["callsign"] == callsign))]
        data["transponder"] = self._transponder_of(speakers, started)
        data["automatic"] = [a for a in self._automatic if a["ts"] >= started
                             and a["speaker"] == player]
        data["bot"] = self._bot_info()
        data["stingray_training_tasks"] = training_tasks
        with self._chatter_lock:
            data["chatter"] = self._filter_chatter(player, callsign, started)
        if self.brain.bullseye:
            data["bullseye"] = list(self.brain.bullseye)
        return data

    def begin_spawn(self, player: str, callsign: str = "",
                    unit: str = "") -> None:
        """Open a new debrief file for this player's DCS spawn."""
        if not self._recording_enabled or self.debrief_dir is None or not player:
            return
        cs = callsign if callsign and callsign != player else ""
        name = debrief_filename(self.airfield.name, player=player, callsign=cs)
        path = self.debrief_dir / name
        if path.exists():
            stem, n = path.stem, 2
            while True:
                cand = path.with_name(f"{stem}-{n}.json")
                if not cand.exists():
                    path = cand
                    break
                n += 1
        extra = f" unit={unit!r}" if unit else ""
        with self._save_lock, self.lock:
            if player in self._spawn_files:
                self._end_spawn_locked(player)
            self._spawn_files[player] = path
            self._spawn_callsigns[player] = cs
            self._spawn_started_at[player] = time.time()
            self._spawn_debug_markers[player] = []
            self._drop_finished()
        self.session_note("join", player=player, unit=unit, callsign=cs,
                          debrief=path.name)
        self.log(f"[*] Debrief spawn: {path.name}  player={player}"
                 f"  callsign={cs or '-'}{extra}")

    def end_spawn(self, player: str) -> None:
        """Flush and close this player's current spawn debrief."""
        if not player:
            return
        with self._save_lock, self.lock:
            known = player in self._spawn_files
            self._end_spawn_locked(player)
            self._drop_finished()
        if known:
            self.session_note("leave", player=player)

    def _end_spawn_locked(self, player: str) -> None:
        path = self._spawn_files.pop(player, None)
        keys = self._spawn_track_keys(player)
        if path is not None:
            self._write_spawn(player, path)
            for key in keys:
                self.tracks.forget(key)
                self._last_phase.pop(key, None)
        for who in [who for who, name in self._speaker_players.items()
                    if name == player]:
            del self._speaker_players[who]
        self._spawn_callsigns.pop(player, None)
        self._spawn_started_at.pop(player, None)
        self._spawn_debug_markers.pop(player, None)

    def record_situation(self, who: str, situation: dict) -> None:
        """Keep the situation of one pilot call for the debrief file."""
        if not self._recording_enabled:
            return
        with self.lock:
            now = time.time()
            self._situations.append({
                **situation, "ts": now,
                "t": time.strftime("%H:%M:%S", time.localtime(now))})

    def record_automatic(self, situation: dict) -> None:
        """Keep the situation behind one unprompted ATC call."""
        if not self._recording_enabled:
            return
        with self.lock:
            now = time.time()
            self._automatic.append({
                **situation, "ts": now,
                "t": time.strftime("%H:%M:%S", time.localtime(now))})

    def _bot_info(self) -> dict:
        """Which bot flew this sortie."""
        return {"version": os.environ.get("ATC_VERSION") or "dev",
                "commit": os.environ.get("ATC_GIT_SHA") or "unknown",
                "terrain": self.airfield.terrain_file or "none",
                "terrain_from_dcs": self.brain.terrain.dcs}

    def record_debug_marker(self, marker: dict) -> None:
        """Attach one GUID marker to every currently active pilot debrief."""
        with self._save_lock, self.lock:
            self._debug_markers.append(dict(marker))
            positions = marker.get("positions") or {}
            for player, path in list(self._spawn_files.items()):
                callsign = self._spawn_callsigns.get(player) or ""
                position = positions.get(callsign) or positions.get(player)
                per_pilot = {key: value for key, value in marker.items()
                             if key != "positions"}
                per_pilot["callsign"] = callsign
                if position:
                    per_pilot.update(position)
                else:
                    per_pilot.update({"lat": None, "lon": None})
                self._spawn_debug_markers.setdefault(player, []).append(per_pilot)
                self._write_spawn(player, path)
            if not self._spawn_files and self.tracks_file is not None:
                self.save_tracks()

    def _visible_debug_markers(self) -> list[dict]:
        """Flatten session/replay marker positions for the map overlay."""
        source = (self._replay_debug_markers if self.replay else
                  self._debug_markers[self._live_debug_marker_start:])
        out = []
        for marker in source:
            if isinstance(marker.get("positions"), dict):
                for callsign, position in marker["positions"].items():
                    if not isinstance(position, dict):
                        continue
                    out.append({**{k: v for k, v in marker.items()
                                  if k != "positions"},
                                "callsign": callsign, **position})
            elif marker.get("lat") is not None and marker.get("lon") is not None:
                out.append(marker)
        return out

    def _maybe_save_tracks(self) -> None:
        """Autosave the trails at most every `TRACKS_SAVE_INTERVAL` seconds."""
        if not self._recording_enabled:
            return
        if self.tracks_file is None and not self._spawn_files:
            return
        now = time.monotonic()
        if now - self._last_saved < TRACKS_SAVE_INTERVAL:
            return
        self.save_tracks()

    def start_autosave(self, interval: float = TRACKS_SAVE_INTERVAL) -> None:
        """Save the trails on a wall-clock timer, independent of any caller.

        `record()`/`snapshot()` already autosave, but only while they are being
        called (a live monitor tick or an open map page). This timer guarantees
        the debrief file is refreshed on a fixed cadence regardless, so a
        missed/blocked caller — or a crash — still leaves a recent file on disk.
        No-op for a replay or when neither `tracks_file` nor `debrief_dir`
        is configured.
        """
        if not self._recording_enabled or (self.tracks_file is None and self.debrief_dir is None):
            return

        def _loop() -> None:
            while True:
                time.sleep(interval)
                try:
                    self.save_tracks()
                except Exception as error:  # noqa: BLE001 - keep the timer alive
                    self.log(f"[!] periodic debrief save failed: {error}\n"
                             f"{traceback.format_exc()}")

        threading.Thread(target=_loop, daemon=True,
                         name="atc-debrief-autosave").start()

    def record(self, players) -> None:
        """Record positions + phase events for the live players (no map needed).

        Called on the bot's monitor tick so the debrief trail is captured whether
        or not a browser is polling the map. `players` is the list of live
        `Aircraft`. Idempotent with `snapshot`, which records the same way when
        the map *is* open. Selecting a replay changes only the map's view.
        """
        self.live_players = (time.monotonic(), list(players))
        if not self._recording_enabled:
            return
        with self.lock:
            for ac in players:
                callsign = self.brain.callsign_for_speaker(ac.player)
                pilot = self.brain.pilots.get(callsign)
                radio = self.brain.on_the_radio_for(callsign)
                self.tracks.update(callsign, ac.lat, ac.lon, ac.alt_ft,
                                   radio.checked_in_at if radio else "",
                                   speed_kt=ac.speed_kt,
                                   heading_deg=ac.heading)
                phase = pilot.phase.value if pilot else "Unknown"
                if pilot is not None and self._last_phase.get(callsign) != phase:
                    self._last_phase[callsign] = phase
                    self.tracks.add_comm(
                        callsign, ac.lat, ac.lon, "state", phase,
                        pilot.last_controller, time.strftime("%H:%M:%S"),
                        ts=time.time())
            self.tracks.set_active(
                {self.brain.callsign_for_speaker(ac.player) for ac in players})
            state = (self._general_state(players)
                     if players and self.session is not None else None)
            squawks = self._note_transponders() if players else {}
        if state is not None:
            self.session_state(srs=self.srs_clients(), **squawks, **state)
        self._maybe_save_tracks()

    def log_chatter(self, kind: str, freq_mhz: float, who: str,
                    text: str, controller: str = "",
                    speech: dict | None = None,
                    recording: dict | None = None, clip=None) -> None:
        """Record one radio event (kind: 'rx' pilot, 'tx' ATC, 'coach' note).

        `speech` tells how well a pilot call was heard, `recording` the file with
        its sound and when it began. `clip` is an `AtcClip`, whose sound may still
        have to go on the air (both in voice_recorder.py).
        """
        # Resolve the flight callsign only from the SRS/DCS speaker binding.
        # Transcript content cannot assign a call to another pilot's log.
        callsign = ""
        if kind == "rx" and who:
            with self.lock:
                self._heard_speakers.add(who)
                callsign = self.brain.callsign_for_speaker(who)
                if callsign == who:
                    callsign = ""
        elif kind == "tx":
            # An ATC reply always opens with the callsign; use it to pin the
            # reply to the pilot's position on the path.
            with self.lock:
                callsign = self.brain.callsigns.extract(text) or ""
        elif kind in {"coach", "llm", "llm_request", "llm_response"} and who:
            # Private coach/LLM diagnostics are pinned to ONE pilot's position
            # and retained in that pilot's per-spawn debrief.
            callsign = who
        event_ts = time.time()
        stamp = time.strftime("%H:%M:%S", time.localtime(event_ts))
        entry = {
            "t": stamp,
            "kind": kind,
            "freq": round(freq_mhz, 3),
            "who": who,
            "callsign": callsign,
            "text": text,
            "controller": controller,
            "ts": event_ts,
        }
        if speech:
            entry["speech"] = speech
        entry.update(recording or {})
        if clip is not None:
            clip.log_line(entry)
        if kind == "rx":
            entry["understood"] = ""  # until the brain has it, see `understood`
        with self._chatter_lock:
            self._chatter.append(entry)
            self._saved_chatter.append(entry)
        if self._recording_enabled:
            self.session_note("radio", by_bot=kind == "tx",
                              **{key: value for key, value in entry.items()
                                 if key not in ("t", "understood")
                                 and (clip is None or key not in (
                                     "sound", "said_at", "seconds"))})
        # Attach the call to the aircraft's path, so the map can show *where*
        # the pilot called and *where* the reply came. ATC replies (tx) are
        # pinned to the pilot's last known position.
        #
        # A pilot transmission that could not be tied to a callsign (the first
        # call before the brain learned the speaker, or a garbled/understood-less
        # call) is still attached — under the raw speaker name, which is how the
        # trail is keyed until the mapping is learned. This keeps *every* spoken
        # transmission on the trail, not just the recognised ones.
        key = callsign
        if not key and kind == "rx" and who:
            key = who
        if key:
            map_kind = kind
            if kind == "tx" and re.search(
                    r"\bcontact\s+(?:(?:kutaisi|[\w-]+)\s+)?"
                    r"(?:ground|tower|control|stingray)\b", text, re.I):
                map_kind = "handoff"
            elif kind == "rx" and re.search(
                    r"\b(?:request(?:ing)?|ask(?:ing)? for|permission to|"
                    r"can i|when can i)\b.*\b(?:channel|ground|tower|"
                    r"control|stingray|awacs|magic|overlord)\b", text, re.I):
                map_kind = "request"
            elif kind == "rx":
                with self.lock:
                    pilot = self.brain.pilots.get(key)
                    if pilot and pilot.pending_handoff_to == controller.lower():
                        map_kind = "checkin"
            pos = self.tracks.last_position(key)
            if pos is None and who and who != key:
                pos = self.tracks.last_position(who)
            if pos is None and who in self._speaker_players:
                pos = self._live_position(self._speaker_players[who])
            if pos is None:
                # No recorded position yet (e.g. the very first exchange, before
                # the trail has a point): ask the live state for it, so no call
                # is ever dropped from the trail.
                pos = self._live_position(who or key)
            if pos is not None:
                self.tracks.add_comm(key, pos[0], pos[1], map_kind, text,
                                     controller, stamp, ts=event_ts)

    def understood(self, who: str, text: str, understood: str) -> None:
        """How the bot understood the latest call `text` of `who`.

        People read this one. `text` stays what speech recognition wrote: that
        is what `cases.py` replays, and what shows us what was misheard. The
        key is there from the start, as others may be reading the entry now.
        """
        with self._chatter_lock:
            entry = next((e for e in reversed(self._chatter)
                          if e["kind"] == "rx" and e["who"] == who
                          and e["text"] == text), None)
            if entry is None:
                return
            entry["understood"] = understood
        self.tracks.understood(entry["ts"], text, understood)
        if understood != text and self._recording_enabled:
            self.session_note("understood", who=who, text=text,
                              understood=understood)

    def _live_position(self, who: str) -> tuple[float, float] | None:
        """Live lat/lon for a pilot (SRS/DCS name), or None."""
        if self.state is None or not who:
            return None
        try:
            for ac in self.state.aircraft():
                if ac.player == who or ac.callsign == who:
                    return (ac.lat, ac.lon)
        except (OSError, RuntimeError):
            return None
        return None

    def chatter(self) -> list[dict]:
        with self._chatter_lock:
            return list(self._chatter)

    def list_debriefs(self) -> list[dict]:
        """Saved debrief files that contain a trail, newest first.

        Empty files (no recorded points) are skipped: they are unusable as a
        replay and would only clutter the map's load dropdown.
        """
        return saved_debriefs(self.debrief_dir or DEBRIEF_DIR)

    def load_debrief(self, name: str) -> dict:
        """Load a saved debrief by filename and switch to read-only replay.

        Only a bare filename inside the debrief folder is accepted (no path
        traversal), so the web endpoint can never read an arbitrary file.
        Returns a small status dict; on error, `ok` is False and nothing
        changes.
        """
        base = Path(name).name  # strip any directory components
        if not base or base != name or not base.endswith(".json"):
            return {"ok": False, "error": "invalid name"}
        folder = (self.debrief_dir or DEBRIEF_DIR).resolve()
        path = (folder / base).resolve()
        if path.parent != folder or not path.is_file():
            return {"ok": False, "error": "not found"}
        loaded = TrackHistory(log=self.log)
        loaded.load(path)
        if loaded.is_empty():
            return {"ok": False, "error": "empty debrief — no trail was recorded"}
        # Restore the saved radio log too, so the chatter window mirrors the
        # replayed sortie (falls back to empty for older files without it).
        chatter = TrackHistory.read_chatter(path)
        debug_markers = TrackHistory.read_debug_markers(path)
        training_tasks = TrackHistory.read_stingray_training(path)
        with self.lock:
            self._replay_tracks = loaded
            self._replay_chatter = chatter
            self._replay_debug_markers = debug_markers
            self._replay_stingray_training_tasks = training_tasks
            self._replay_path = path
            self.replay = True
        return {"ok": True, "name": base}

    def unload_debrief(self) -> dict:
        """Return the display to live data without changing recording state."""
        with self.lock:
            # Keep historical DEBUG markers in saved debriefs, but start a
            # fresh live-map view from this point onward.
            self._live_debug_marker_start = len(self._debug_markers)
            self._replay_tracks = None
            self._replay_chatter = []
            self._replay_debug_markers = []
            self._replay_stingray_training_tasks = {}
            self._replay_path = None
            self.replay = False
        return {"ok": True}

    @staticmethod
    def _retained_entry(callsign: str, path: list, comms: list) -> dict:
        """A trail shown with no live aircraft (completed, or a replay).

        Older debriefs do not store pilot state alongside every point, so
        recover the assigned entry from Control's recorded join clearance for
        the viewer's handoff-zone overlay.
        """
        entry_gate = ""
        gate_names = r"north(?:east|west)?|south(?:east|west)?|east|west"
        for event in comms:
            if (str(event.get("kind", "")).lower() != "tx"
                    or str(event.get("controller", "")).lower() != "control"):
                continue
            match = re.search(rf"\bjoin via (?:entry\s+)?({gate_names})\b",
                              str(event.get("text", "")), re.I)
            if match:
                entry_gate = f"Entry {match.group(1).title()}"
        return {
            "callsign": callsign,
            "player": "",
            "type": "",
            "lat": None,
            "lon": None,
            "alt_ft": None,
            "heading": None,
            "coalition": 0,
            "phase": "",
            "controller": "",
            "entry_gate": entry_gate,
            "arrival_join_issued": bool(entry_gate),
            "review_handoff_zone": bool(entry_gate),
            "exit_gate": "",
            "active": False,
            "path": path,
            "comms": comms,
        }

    def _live_tower_pos(self) -> list[float]:
        """Chart TWR if configured; else live DCS; else mid-runway.

        DCS `getDispatcherTowerPos` often geocodes to the Caucasus origin
        (Crimea); those points are rejected. Chart coords come from the
        overlay TWR star (`airspace.json` `tower_pos`).
        """
        if self.airfield.tower_pos:
            return [self.airfield.tower_pos[0], self.airfield.tower_pos[1]]
        if self._tower_pos is not None:
            return self._tower_pos
        getter = getattr(self.state, "tower", None) if self.state else None
        if getter is not None:
            try:
                info = getter(self.airfield.name)
            except (OSError, RuntimeError):
                info = None
            if info and info.get("lat") is not None and info.get("lon") is not None:
                lat, lon = float(info["lat"]), float(info["lon"])
                if self.airfield.ctr.distance_nm(lat, lon) <= 3.0:
                    self._tower_pos = [lat, lon]
                    return self._tower_pos
        return _midfield_pos(self.airfield)

    def snapshot(self) -> dict:
        """One map frame: airspace geometry + live aircraft with their state."""
        aircraft: list[dict] = []
        ai_air: list[dict] = []
        error = None
        active: set[str] = set()
        if self.state is not None and not self.replay:
            try:
                players = self.state.aircraft()
                all_units = self.state.all_units()
            except (OSError, RuntimeError) as exc:
                players, all_units = [], []
                error = str(exc)
            with self.lock:
                for ac in players:
                    callsign = self.brain.callsign_for_speaker(ac.player)
                    pilot = self.brain.pilots.get(callsign)
                    radio = self.brain.on_the_radio_for(callsign)
                    self.tracks.update(callsign, ac.lat, ac.lon, ac.alt_ft,
                                   radio.checked_in_at if radio else "",
                                   speed_kt=ac.speed_kt,
                                   heading_deg=ac.heading)
                    phase = pilot.phase.value if pilot else "Unknown"
                    # Record a phase transition as a timeline event, so the path
                    # shows *when* the brain changed state (not just the calls).
                    if pilot is not None and self._last_phase.get(callsign) != phase:
                        self._last_phase[callsign] = phase
                        self.tracks.add_comm(
                            callsign, ac.lat, ac.lon, "state", phase,
                            pilot.last_controller,
                            time.strftime("%H:%M:%S"), ts=time.time())
                    if not self.replay:
                        aircraft.append({
                            "callsign": callsign,
                            "player": ac.player,
                            "type": ac.type,
                            "lat": ac.lat,
                            "lon": ac.lon,
                            "alt_ft": round(ac.alt_ft),
                            "heading": round(ac.heading),
                            "coalition": ac.coalition,
                            "phase": phase,
                            "controller": radio.last_controller if radio else "",
                            "checked_in_at": radio.checked_in_at if radio else "",
                            "pending_handoff_to": (pilot.pending_handoff_to
                                                   if pilot else ""),
                            "requested_handoff_to": (pilot.requested_handoff_to
                                                     if pilot else ""),
                            "entry_gate": pilot.entry_gate if pilot else "",
                            "arrival_join_issued": bool(
                                pilot and pilot.arrival_join_issued),
                            "exit_gate": pilot.exit_gate if pilot else "",
                            "active": True,
                            "path": self.tracks.path(callsign),
                            "comms": self.tracks.comms(callsign),
                        })
                # Mark which aircraft are present, so the map can dim the rest.
                # Trails are *retained* (not pruned) for debrief after a pilot
                # leaves the mission or quits the slot.
                active = ({self.brain.callsign_for_speaker(ac.player)
                           for ac in players} if not self.replay else set())
                self.tracks.set_active(active)
                for callsign in list(self._last_phase):
                    if callsign not in active:
                        del self._last_phase[callsign]
            # AI air traffic (planes/helicopters) near the field, for
            # situational awareness. The map page filters these to the current
            # viewport, so zoom/pan declutters without a server-side radius.
            for ac in all_units:
                if ac.player or ac.category not in (0, 1):
                    continue
                if self.airfield.ctr.distance_nm(ac.lat, ac.lon) > AI_RADIUS_NM:
                    continue
                ai_air.append({
                    "callsign": ac.callsign,
                    "type": ac.type,
                    "lat": ac.lat,
                    "lon": ac.lon,
                    "alt_ft": round(ac.alt_ft),
                    "heading": round(ac.heading),
                    "coalition": ac.coalition,
                })
        # Retained trails: completed sorties (still visible after a pilot logs
        # off) and — with no live state — a loaded replay, so a saved event can
        # be reviewed on the map without DCS running.
        with self.lock:
            shown_tracks = self._replay_tracks if self.replay else self.tracks
            for callsign in shown_tracks.callsigns():
                if callsign in active:
                    continue
                aircraft.append(self._retained_entry(
                    callsign, shown_tracks.path(callsign),
                    shown_tracks.comms(callsign)))
        self._maybe_save_tracks()  # keep the debrief file reasonably fresh
        airfield = _airspace_payload(self.airfield, self.basemap,
                                     self.brain.runway)
        airfield["tower_pos"] = self._live_tower_pos()
        airfield["wind"] = _wind_payload(self.brain)
        airfield["topgun"] = {"radius_m": BUST_RADIUS_M}
        # Coalition bullseye from the mission (None until the bridge supplies
        # it). Drawn on the map so a bullseye call can be checked by eye.
        airfield["bullseye"] = (list(self.brain.bullseye)
                                if self.brain.bullseye else None)
        return {
            "version": os.environ.get("ATC_VERSION", ""),
            "airfield": airfield,
            "aircraft": aircraft,
            "ai_air": ai_air,
            "chatter": (self._replay_chatter if self.replay
                        else self.chatter()),
            "debug_markers": self._visible_debug_markers(),
            "stingray_training_tasks": (
                self._replay_stingray_training_tasks if self.replay
                else self._stingray_training_tasks()),
            "error": error,
            "replay": self.replay,
            "debug_mark_enabled": (not self.replay
                                   and self.debug_marker_callback is not None),
            "replay_name": (self._replay_path.name
                            if self.replay and self._replay_path else ""),
            # The REC button (None when this bot cannot record).
            "recording": (self.recorder.payload() if self.recorder is not None
                          else None),
            # Web-driven restart/airfield selection (None when not wired).
            "control": self.control.payload() if self.control else None,
            "simulation": (self.simulation.payload()
                           if self.simulation is not None else None),
        }


def make_handler(service: MapService):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:  # keep the bot log clean
            pass

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            try:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                # The browser closed the tab / refreshed mid-response. Normal
                # for a polling client; nothing to do but drop the connection.
                self.close_connection = True

        def do_GET(self) -> None:
            try:
                self._route()
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True  # client hung up; not an error

        def do_POST(self) -> None:
            try:
                self._route_post()
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True

        def _json_body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            try:
                return json.loads(self.rfile.read(length) or b"{}")
            except (ValueError, TypeError):
                return {}

        def _route_post(self) -> None:
            path = urlsplit(self.path).path
            restart = False
            if path == "/api/debrief/load":
                result = service.load_debrief(self._json_body().get("name", ""))
            elif path == "/api/debrief/unload":
                result = service.unload_debrief()
            elif path == "/api/control/restart":
                body = self._json_body()
                if service.control is None:
                    self.send_error(404)
                    return
                # Preserve the current debug state unless the caller overrides.
                debug = body.get("debug")
                if debug is None:
                    debug = service.control.debug
                result = service.control.restart(
                    str(body.get("airfield") or service.airfield.name),
                    bool(debug))
                restart = bool(result.get("ok"))
            elif path == "/api/control/stop":
                # Stop without relaunch: tell the supervisor not to loop.
                if service.control is None:
                    self.send_error(404)
                    return
                service.control.stop()
                result = {"ok": True, "stopping": True}
                restart = True  # exit now; the wrapper stops on the sentinel
            elif path == "/api/simulation":
                if service.simulation is None:
                    self.send_error(404)
                    return
                lines = self._json_body().get("commands") or []
                result = {"ok": True, "output": service.simulation.commands(
                    [str(line) for line in lines])}
            elif path == "/api/record":
                on = self._json_body().get("on")
                if service.recorder is None or not isinstance(on, bool):
                    self.send_error(404 if service.recorder is None else 400)
                    return
                try:
                    service.recorder.turn(on)
                    service.session_note("rec", by_bot=True, on=on)
                    result = {"ok": True, **service.recorder.payload()}
                except OSError as error:
                    service.log(f"[!] REC could not be changed: {error}")
                    result = {"ok": False, "error": str(error)}
            elif path == "/api/debug/mark":
                if service.replay or service.debug_marker_callback is None:
                    result = {"ok": False, "error": "DEBUG marking is unavailable in replay mode"}
                else:
                    try:
                        service.debug_marker_callback()
                        result = {"ok": True, "marked": True}
                    except Exception as error:  # keep the map server alive
                        service.log(f"DEBUG mark request failed: {error}")
                        result = {"ok": False, "error": "DEBUG mark failed; see bot log"}
            else:
                self.send_error(404)
                return
            body = json.dumps(result).encode()
            self._send(200 if result.get("ok") else 400, body,
                       "application/json; charset=utf-8")
            # Only after the response is flushed: exit so the browser sees
            # "restarting" rather than a connection reset.
            if restart:
                service.control.run_pending()

        def _route(self) -> None:
            path = urlsplit(self.path).path
            if path == "/api/atc":
                body = json.dumps(service.snapshot(), separators=(",", ":")).encode()
                self._send(200, body, "application/json; charset=utf-8")
                return
            if path == "/api/debug":
                body = json.dumps(service.debug_page.payload(),
                                  separators=(",", ":")).encode()
                self._send(200, body, "application/json; charset=utf-8")
                return
            if path == "/api/debug/airfield":
                body = json.dumps(_airspace_payload(
                    service.airfield, service.basemap, service.brain.runway),
                    separators=(",", ":")).encode()
                self._send(200, body, "application/json; charset=utf-8")
                return
            if path == "/api/debriefs":
                body = json.dumps({"debriefs": service.list_debriefs()}).encode()
                self._send(200, body, "application/json; charset=utf-8")
                return
            files = {
                "/": (WEB / "index.html", "text/html; charset=utf-8"),
                "/map.js": (WEB / "map.js", "text/javascript; charset=utf-8"),
                "/map.css": (WEB / "map.css", "text/css; charset=utf-8"),
                "/debug": (WEB / "debug.html", "text/html; charset=utf-8"),
                "/debug/test": (WEB / "debug_test.html",
                                "text/html; charset=utf-8"),
                "/debug.js": (WEB / "debug.js", "text/javascript; charset=utf-8"),
            }
            if path.startswith("/overlays/") and path.endswith(".png"):
                overlay = OVERLAYS / Path(path).name
                if overlay.exists():
                    self._send(200, overlay.read_bytes(), "image/png")
                    return
            if path not in files:
                self.send_error(404)
                return
            file_path, content_type = files[path]
            self._send(200, file_path.read_bytes(), content_type)

    return Handler


def serve(service: MapService, host: str, port: int) -> ThreadingHTTPServer:
    """Serve the map page on a daemon thread. Raises OSError if in use."""
    server = ThreadingHTTPServer((host, port), make_handler(service))
    threading.Thread(target=server.serve_forever, daemon=True,
                     name="atc-map").start()
    return server


def start_map_server(airfield: Airfield, brain: AtcBrain,
                     state: StateClient | None, port: int,
                     host: str = "0.0.0.0",
                     lock: threading.RLock | None = None,
                     log: Callable[[str], None] = print,
                     basemap: str | None = None,
                     tracks_file: Path | str | None = None,
                     replay: bool = False,
                     control: "ControlPlane | None" = None,
                     debrief_dir: Path | str | None = None,
                     ) -> tuple[ThreadingHTTPServer | None, MapService]:
    """Start the map server on a daemon thread.

    Returns (server, service). `server` is None (and a warning is logged) if the
    port is already in use, so a busy map port never takes the ATC bot down.
    The `service` is returned so the bot can push chatter-log entries to it.

    `tracks_file`, when set, restores saved trails on startup and autosaves them
    during the run (plus once at process exit). `debrief_dir` writes one file
    per pilot spawn instead of a single session file.
    """
    service = MapService(airfield, brain, state, lock, basemap=basemap,
                         tracks_file=tracks_file, replay=replay, control=control,
                         log=log, debrief_dir=debrief_dir)
    if service.replay and tracks_file is not None:
        log(f"[*] Debrief replay (read-only): {Path(tracks_file)}")
    elif tracks_file is not None or debrief_dir is not None:
        import atexit
        atexit.register(service.save_tracks)
        # A wall-clock timer, so the debrief is refreshed even if the
        # monitor tick or the map page never calls record()/snapshot().
        service.start_autosave()
        if tracks_file is not None:
            log(f"[*] Flight-track debrief file: {Path(tracks_file)} "
                f"(autosave every {TRACKS_SAVE_INTERVAL:.0f}s)")
        else:
            log(f"[*] Flight-track debrief dir: {Path(debrief_dir)} "
                f"(one file per pilot spawn, "
                f"autosave every {TRACKS_SAVE_INTERVAL:.0f}s)")
    try:
        server = serve(service, host, port)
    except OSError as error:
        log(f"[!] Map view disabled: cannot bind {host}:{port} ({error})")
        return None, service
    log(f"[*] Map view on http://{host}:{port}/  (airfield {airfield.name})")
    return server, service


def main() -> None:
    import argparse

    from airspace import Airspace

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--airfield", default="Kutaisi")
    parser.add_argument("--airspace", default=None)
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--state-host", default="127.0.0.1")
    parser.add_argument("--state-port", type=int, default=10309)
    parser.add_argument("--no-state", action="store_true")
    parser.add_argument("--base-map", default=None,
                        help="base map layer: 'dcs' (DCS tiles) or 'osm' "
                             "(default: airspace.json map.base)")
    parser.add_argument("--tracks-file", default=None,
                        help="save/restore flight trails here (debrief). "
                             "Set automatically with --debug.")
    parser.add_argument("--replay", default=None,
                        help="load a saved debrief file and review it read-only")
    parser.add_argument("--list-debriefs", action="store_true",
                        help="list saved debrief files and exit")
    parser.add_argument("--debug", action="store_true",
                        help="save flight trails for after-action review")
    args = parser.parse_args()

    if args.list_debriefs:
        for path in sorted(DEBRIEF_DIR.glob("tracks_*.json")):
            print(path)
        return

    tracks_file = args.replay or args.tracks_file
    if tracks_file is None and args.debug:
        DEBRIEF_DIR.mkdir(parents=True, exist_ok=True)
        tracks_file = DEBRIEF_DIR / debrief_filename(args.airfield)

    airspace = Airspace.load(args.airspace) if args.airspace else Airspace.load()
    airfield = airspace.get(args.airfield)
    if airfield is None:
        raise SystemExit(f"airfield {args.airfield!r} not found in airspace.json")
    brain = AtcBrain(tower=airfield.tower, runway=airfield.active_runway,
                     ground=airfield.ground, control=airfield.control,
                     gates=list(airfield.gates), gate_locator=airfield.nearest_gate,
                     airfield=airfield)
    state = None if args.no_state else StateClient(args.state_host, args.state_port)
    server, _service = start_map_server(airfield, brain, state, args.port, args.host,
                                        basemap=args.base_map,
                                        tracks_file=tracks_file,
                                        replay=bool(args.replay))
    if server is None:
        raise SystemExit("map server could not start")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        _service.save_tracks()


if __name__ == "__main__":
    main()
