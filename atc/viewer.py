"""Read-only public viewer for the ATC trainer (stdlib HTTP server + Leaflet).

A sidecar service for sharing the map on the Internet with *no authority*:

- GET-only: there is no POST handler, so no request can restart, stop or
  mutate anything. The stdlib answers other methods with 501.
- The map = the newest session: the debrief files (the bot autosaves one per
  pilot spawn every ~10 s) of those who flew at the same time. So it never needs
  the DCS bridge or the bot.
- The live debug page is passed on from the bot for who is on SRS, and nothing
  else of the bot is (`share.py`).
- Debrief playback is client-side: the browser fetches a saved file and renders
  it. The server holds no replay state.
- Basic auth (constant-time compare) + optional self-signed TLS, so the
  password is not sent in the clear.
- Filenames are validated against the debrief slug pattern and resolved inside
  the debrief directory (no path traversal).

It imports the payload helpers from `map_server.py` (read-only imports; the
bot's own map server is untouched) and reuses the same web assets.

Run it (from the repo root, `atc/` on the path):

    cd atc && uv run viewer.py --port 8443   # HTTPS by default (self-signed)

Credentials come from `.viewer-auth.json` next to this file (or
--username/--password). Then forward/tunnel port 8443 (or put a reverse proxy
in front). The bot's own map server should stay on 127.0.0.1 / a LAN, never
on the Internet.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import hmac
import json
import os
import re
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit


HANDSHAKE_S = 10.0
ANSWER_S = 60.0  # to send a whole sortie to a slow line


class Certificate:
    """The certificate in use. A new file is picked up without a restart."""

    def __init__(self, cert: Path, key: Path):
        self.files, self._stamp, self._context = (cert, key), None, None
        self._lock = threading.Lock()
        self.context()

    def context(self) -> ssl.SSLContext:
        with self._lock:
            try:
                stamp = [file.stat().st_mtime_ns for file in self.files]
                if stamp != self._stamp:
                    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                    context.load_cert_chain(*self.files)
                    self._context, self._stamp = context, stamp
            except OSError:  # ssl.SSLError too: half replaced, try again later
                if self._context is None:
                    raise
            return self._context


class _ViewerHTTPServer(ThreadingHTTPServer):
    """A threading server hardened against stalled clients.

    - `daemon_threads`: worker threads never block shutdown, and a pile-up
      of dead connections cannot accumulate as live threads.
    - `timeout` + overridable `handle_error`: the accept loop reaps a
      request thread that stalls (a client that opens a TCP connection but
      never completes the TLS handshake would otherwise block a thread
      forever — enough of those and the server stops accepting, seen as
      "connects but the handshake times out").
    """

    daemon_threads = True
    timeout = 30
    tls: "Certificate | None" = None
    busy = threading.BoundedSemaphore(64)  # visitors at the same moment

    def process_request(self, request, client_address) -> None:
        if not self.busy.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:  # no thread came of it
            self.busy.release()
            raise

    def process_request_thread(self, request, client_address) -> None:
        """The handshake is done here and not while accepting: there, one who
        connects and then says nothing would keep everybody else out."""
        try:
            request.settimeout(HANDSHAKE_S)
            if self.tls is not None:
                try:
                    request = self.tls.context().wrap_socket(request, server_side=True)
                except (OSError, ValueError):
                    self.shutdown_request(request)
                    return
            request.settimeout(ANSWER_S)
            super().process_request_thread(request, client_address)
        finally:
            self.busy.release()

    def handle_error(self, request, client_address) -> None:
        # A timed-out or aborted connection is routine (browsers preload,
        # scanners poke); anything else still deserves the traceback.
        import sys
        exc = sys.exception()
        if isinstance(exc, (TimeoutError, ConnectionError, ssl.SSLError)):
            return
        super().handle_error(request, client_address)

# Read-only reuse of the map server's payload helpers and constants. Nothing
# here mutates bot state; importing must not start servers or threads.
from map_server import (DEBRIEF_DIR, OVERLAYS, WEB, _airspace_payload,
                        _basemap_payload, _debrief_slug, saved_debriefs,
                        storage_warning, TrackHistory)
from share import DebugShare
from voice_recorder import FOLDER as VOICE_FOLDER, NAME as VOICE_NAME

MS_TO_KT = 1.943844  # DCS weather is m/s; the map shows knots (same as bot)
# How long the newest-debrief scan result may be reused (see newest_debrief).
_NEWEST_CACHE_S = 5.0

# A debrief filename is exactly: tracks_<slug>[_<slug>...]_<stamp>.json
# Validating the whole shape (not just "ends with .json") means the viewer can
# only ever serve files the bot itself wrote. Slugs keep alphanumerics and map
# everything else (including `_`) to `-`, so parts never contain underscores.
_STAMP_LEN = len("YYYYMMDD-HHMMSS")


def _valid_debrief_name(name: str) -> bool:
    if not name.startswith("tracks_") or not name.endswith(".json"):
        return False
    stem = name[len("tracks_"):-len(".json")]
    parts = stem.split("_")
    if len(parts) < 2 or len(parts[-1]) != _STAMP_LEN:
        return False
    stamp = parts[-1]
    if not stamp[:8].isdigit() or stamp[8] != "-" or not stamp[9:].isdigit():
        return False
    return all(_debrief_slug(p) == p and p for p in parts[:-1])


def _resolve_debrief(name: str, debrief_dir: Path) -> Path | None:
    """Absolute path for a debrief name, or None if it is not a safe match."""
    if not _valid_debrief_name(name):
        return None
    path = (debrief_dir / name).resolve()
    if path.parent != debrief_dir.resolve() or not path.is_file():
        return None
    return path


def newest_debrief(debrief_dir: Path, _cache: dict = {}) -> Path | None:
    """The most recently modified debrief that actually has a trail.

    Cached for a few seconds: the viewer polls this on every `/api/atc`
    request, and the scan re-reads and JSON-parses **every** debrief file.
    With several people watching the same map that is a lot of redundant
    disk/CPU work per tick — and a new debrief appearing a few seconds late
    is invisible to a human.
    """
    now = time.monotonic()
    cached, at = _cache.get("value"), _cache.get("at", 0.0)
    if cached is not None and now - at < _NEWEST_CACHE_S:
        return cached
    dated = []
    for path in debrief_dir.glob("tracks_*.json"):
        try:
            dated.append((path.stat().st_mtime, path))
        except OSError:
            continue
    result = None
    for _mtime, path in sorted(dated, reverse=True):
        try:
            if json.loads(path.read_text()).get("tracks"):
                result = path
                break
        except (OSError, ValueError):
            continue
    if result != cached:
        _cache["value"], _cache["at"] = result, now
    return result


def list_debriefs(debrief_dir: Path) -> list[dict]:
    """Saved debrief files with a trail, newest first (same shape as the bot)."""
    return saved_debriefs(debrief_dir)


# ---- sessions: the flights that were up at the same time ----

SESSION_GAP_S = 300.0  # crashed and back again is still the same session


_reading = threading.Lock()


def flights(debrief_dir: Path) -> list[dict]:
    """Every saved flight with a trail: who, from when to when."""
    with _reading:  # who comes second waits, and does not read it all again
        return _flights(debrief_dir)


def _flights(debrief_dir: Path, _known: dict = {}) -> list[dict]:
    """The page asks every few seconds, so a file is only read when it is new or
    has changed."""
    found, known = [], {}
    for path in debrief_dir.glob("tracks_*.json"):
        if not _valid_debrief_name(path.name):
            continue
        try:
            stat = path.stat()
            key = str(path), stat.st_mtime_ns, stat.st_size
            flight = _known.get(key) or _flight(path)
        except (OSError, ValueError, TypeError, AttributeError):
            continue  # half written or damaged: the others still show
        known[key] = flight
        if flight.get("start"):
            found.append(flight)
    _known.clear()
    _known.update(known)
    return sorted(found, key=lambda flight: (flight["start"], flight["name"]))


def _called_at(entry: dict, name: str) -> float:
    """When a call was made. Files from before December 2026 only have the
    clock; the day is in the file name. They may hold calls from before the
    flight too, so it is the nearest such moment, not the next one."""
    if entry.get("ts"):
        return float(entry["ts"])
    start = _started(name)
    clock = re.fullmatch(r"(\d\d):(\d\d):(\d\d)", str(entry.get("t") or ""))
    if not clock:
        return start
    hours, minutes, seconds = map(int, clock.groups())
    began = time.localtime(start)
    later = (hours * 3600 + minutes * 60 + seconds - began.tm_hour * 3600
             - began.tm_min * 60 - began.tm_sec)
    return start + (later + 43200) % 86400 - 43200


def _started(name: str) -> float:
    stamp = name[-len(".json") - _STAMP_LEN:-len(".json")]
    return time.mktime(time.strptime(stamp, "%Y%m%d-%H%M%S"))


def _flight(path: Path) -> dict:
    data = json.loads(path.read_text())
    tracks = data.get("tracks") or {}
    if not tracks:
        return {}
    times = [point[4] for track in tracks.values() for point in track
             if len(point) > 4 and point[4]] or [_started(path.name)]
    # Parked aircraft leave no trail, but may still talk.
    talked = [_called_at(entry, path.name)
              for entry in data.get("chatter") or []]
    longest = max(tracks, key=lambda name: len(tracks[name]))
    return {"name": path.name, "start": min(times),
            "end": max(times + talked),
            "callsign": data.get("callsign") or longest,
            "player": data.get("player") or ""}


def list_sessions(debrief_dir: Path) -> list[dict]:
    """The saved flights, those that overlap in time together, newest first.

    A session runs from when the first one appears until the last one leaves.
    Its id is the start of its first flight, so it stays the same while others
    join."""
    sessions: list[dict] = []
    for flight in flights(debrief_dir):
        if sessions and flight["start"] <= sessions[-1]["end"] + SESSION_GAP_S:
            sessions[-1]["flights"].append(flight)
            sessions[-1]["end"] = max(sessions[-1]["end"], flight["end"])
        else:
            sessions.append({
                "id": flight["name"][-len(".json") - _STAMP_LEN:-len(".json")],
                "start": flight["start"], "end": flight["end"],
                "flights": [flight]})
    for session in sessions:
        session["time"] = _clock(session, "%Y-%m-%d ")
        session["flights"] = [dict(flight, time=_clock(flight))
                              for flight in session["flights"]]
    return sessions[::-1]


def _clock_offset_s(chatter: list[dict], start: float) -> int:
    """From UTC to the clock in the radio log, for the time bar.

    The log was written on the server's clock; the reader may be elsewhere."""
    for entry in chatter:
        clock = re.fullmatch(r"(\d\d):(\d\d):(\d\d)", str(entry.get("t") or ""))
        if clock and entry.get("ts"):
            hours, minutes, seconds = map(int, clock.groups())
            ahead = hours * 3600 + minutes * 60 + seconds - entry["ts"]
            # Zones are whole quarters; the log may lag the time by a second.
            return round(((ahead + 43200) % 86400 - 43200) / 900) * 900
    return time.localtime(start).tm_gmtoff


def _clock(span: dict, day: str = "") -> str:
    """"18:44-19:47", on the clock of the radio log."""
    return (time.strftime(day + "%H:%M", time.localtime(span["start"]))
            + time.strftime("-%H:%M", time.localtime(span["end"])))


def _parse_wind_kt(text: str) -> tuple[float, float] | None:
    """(dir_deg, speed_kt) from a spoken wind phrase, or None.

    Handles the two formats the bot produces:
    - ATIS:   "wind 030 degrees, 4 meters per second" (m/s -> kt)
    - ATC:    "Wind 030, 4 knots"
    - calm:   "wind calm" -> (0, 0)
    """
    m = re.search(r"wind (\d{3})\s*(?:degrees)?,?\s*(\d+(?:\.\d+)?)\s*"
                  r"(meters? per second|m/s|knots?|kt)\b", text, re.IGNORECASE)
    if m:
        speed = float(m.group(2))
        if m.group(3).lower().startswith(("meter", "m/s")):
            speed *= MS_TO_KT
        return float(m.group(1)), speed
    if re.search(r"\bwind calm\b", text, re.IGNORECASE):
        return 0.0, 0.0
    return None


def _parse_runway(text: str) -> str | None:
    """The runway from an 'in use' phrase (ATIS/ground), e.g. '07 in use'."""
    m = re.search(r"\b(\d{2})\s*(?:L|C|R)?\s+in use\b", text, re.IGNORECASE)
    return m.group(1) if m else None


def sortie_conditions(chatter: list[dict]) -> dict:
    """Wind + active runway for a saved sortie, parsed from its own chatter.

    The debrief files carry no structured weather, but the ATIS broadcast and
    the ground/tower readbacks state both ("07 in use", "wind 030, 4 knots").
    The most recent ATIS line wins (it is the authoritative broadcast); ATC
    phrases fill in when a sortie has no ATIS chatter. Returns
    {dir, speed_kt, text, runway} with whatever was found (None otherwise).
    """
    wind: tuple[float, float] | None = None
    runway: str | None = None
    for entry in chatter:  # chronological; later entries overwrite
        text = str(entry.get("text") or "")
        controller = entry.get("controller") or ""
        if controller == "atis":
            parsed = _parse_wind_kt(text)
            if parsed:
                wind = parsed
            parsed_rwy = _parse_runway(text)
            if parsed_rwy:
                runway = parsed_rwy
        elif controller in ("ground", "tower"):
            # The first "in use" phrase wins for the runway (it does not
            # change mid-sortie), but keep reading for wind: tower phrases
            # state it later (e.g. "wind 030, 8 knots, cleared to land").
            parsed_rwy = _parse_runway(text)
            if parsed_rwy and runway is None:
                runway = parsed_rwy
            if wind is None:
                parsed = _parse_wind_kt(text)
                if parsed:
                    wind = parsed
    payload: dict = {"dir": None, "speed_kt": None, "text": "", "runway": None}
    if wind:
        speed_kt = round(wind[1])
        payload["dir"] = wind[0]
        payload["speed_kt"] = speed_kt
        payload["text"] = ("calm" if speed_kt < 1
                           else f"{wind[0]:03.0f} degrees, {speed_kt} knots")
    if runway:
        payload["runway"] = runway
    return payload


def debrief_snapshot(path: Path, airfield, basemap: str | None) -> dict:
    """The map payload of one saved flight, see `session_snapshot`."""
    return session_snapshot([path], airfield, basemap)


def _with_sound(entry: dict, folder: Path) -> dict:
    """A call that was recorded is shown from when it began on the air, so that
    sound and balloon go together. Without its file it is a call like the others."""
    if not entry.get("sound") or _voice_file(entry["sound"], folder) is None:
        return {key: value for key, value in entry.items() if key != "sound"}
    return dict(entry, ts=entry.get("said_at") or entry.get("ts"))


def _voice_file(name: str, debrief_dir: Path) -> Path | None:
    """The recording with this name, if it is still there."""
    path = debrief_dir / VOICE_FOLDER / str(name)
    return path if VOICE_NAME.fullmatch(str(name)) and path.is_file() else None


def _merge(paths: list[Path]) -> tuple[list[dict], list[dict], dict]:
    """Aircraft, radio log and training tasks of these flights together.

    Each says which file it is from (`flight`), so the page can hide a flight.
    Who flew twice gets a number: the page knows an aircraft by its callsign."""
    aircraft: list[dict] = []
    log: dict[tuple, dict] = {}
    tasks: dict[str, list] = {}
    taken: set[str] = set()
    for path in paths:
        tracks = TrackHistory()
        tracks.load(path)
        names = {}
        for callsign in tracks.callsigns():
            name, number = callsign, 1
            while name in taken:
                number += 1
                name = f"{callsign} ({number})"
            taken.add(name)
            names[callsign] = name
            aircraft.append(dict(
                _retained(name, tracks.path(callsign), tracks.comms(callsign)),
                flight=path.name))
        for mark in TrackHistory.read_debug_markers(path):
            # Said once, and saved with everybody who was there. Whose it is, is
            # only known when there was one.
            mark = _with_sound(mark, path.parent)
            at = _called_at(mark, path.name)
            note = log.setdefault(("mark", mark.get("guid")), {
                "kind": "debug", "controller": "mark", "who": "DEBUG",
                "freq": 0.0, "text": mark.get("note") or "Look at this",
                "t": mark.get("t") or "", "ts": at, "at": at, "flights": [],
                "guid": mark.get("guid"), "callsign": mark.get("callsign") or "",
                "lat": mark.get("lat"), "lon": mark.get("lon"),
                **({"sound": mark["sound"]} if "sound" in mark else {})})
            if note["flights"] and path.name not in note["flights"]:
                note["callsign"] = ""
            if note["lat"] is None:
                note.update(lat=mark.get("lat"), lon=mark.get("lon"))
            note["flights"].append(path.name)
        for entry in TrackHistory.read_chatter(path):
            # What the bot asked the language model is for its makers: the page
            # hides it until "debug" is ticked.
            if str(entry.get("kind")).startswith("llm"):
                entry = dict(entry, controller="debug")
            entry = _with_sound(entry, path.parent)
            # A call that is in the files of two pilots was made once.
            at = _called_at(entry, path.name)
            key = at, entry.get("kind"), entry.get("who"), entry.get("text")
            log.setdefault(key, dict(entry, flights=[], at=at))
            if path.name not in log[key]["flights"]:
                log[key]["flights"].append(path.name)
        for callsign, given in TrackHistory.read_stingray_training(path).items():
            tasks.setdefault(names.get(callsign, callsign), []).extend(given)
    chatter = sorted(log.values(), key=lambda entry: entry.pop("at"))
    return aircraft, chatter, tasks


def session_snapshot(paths: list[Path], airfield, basemap: str | None) -> dict:
    """A map payload built purely from saved debrief files.

    Same shape as the bot's live snapshot (so the same page renders it), but
    every aircraft is a retained trail (`active: false`) and there is no AI
    traffic or control block — the viewer has no live sources. The active
    runway and wind are recovered from the sortie's own chatter, so the zones
    (final wedge, runway corridor, line-up) are drawn for the runway the
    sortie actually used, not the config default.
    """
    aircraft, chatter, tasks = _merge(paths)
    conditions = sortie_conditions(chatter)
    # Rebuild the zone geometry for the sortie's runway. The airfield object
    # is shared/mutable, so flip the runway, derive the payload, and restore —
    # the bot (if running) must never see a viewer-driven change.
    saved_runway = airfield.active_runway
    if conditions["runway"] and conditions["runway"] in airfield.runways:
        airfield.active_runway = conditions["runway"]
    try:
        af = _airspace_payload(airfield, basemap)
    finally:
        airfield.active_runway = saved_runway
    af["tower_pos"] = list(airfield.tower_pos) if airfield.tower_pos else \
        [airfield.ctr.center_lat, airfield.ctr.center_lon]
    # The viewer has no live wind source; show the sortie's recorded wind
    # (or nothing when the chatter never stated one).
    af["wind"] = {"dir": conditions["dir"], "speed": conditions["speed_kt"],
                  "text": conditions["text"]}
    # Coalition bullseye, saved with the sortie (None for older files). Drawn
    # on the map so a bullseye call can be checked by eye during review.
    af["bullseye"] = next(
        filter(None, map(TrackHistory.read_bullseye, paths)), None)
    # The dcsmaps tiles are plain http:// — an https:// viewer page must not
    # load them directly (mixed content = blocked = black map). Rewrite the
    # URL to the viewer's own tile proxy, which fetches from dcsmaps over
    # http and re-serves the bytes on this origin (same scheme as the page).
    if af["basemap"]["url"].startswith("http://"):
        af["basemap"] = dict(af["basemap"],
                             url="/tiles/" + af["basemap"]["url"])
    # Same for the WMS vector overlay (airbases/towns/navaids): map.js builds
    # its GetMap URL from wms.url, so route it through the proxy too.
    wms = af["basemap"].get("wms")
    if wms and str(wms.get("url", "")).startswith("http://"):
        af["basemap"]["wms"] = dict(wms, url="/tiles/" + wms["url"])
    return {
        "airfield": af,
        "aircraft": aircraft,
        "ai_air": [],
        "chatter": chatter,
        "error": None,
        "replay": True,
        "replay_name": paths[0].name,
        "control": None,
        "stingray_training_tasks": tasks,
    }


def _retained(callsign: str, path: list, comms: list) -> dict:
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
        "entry_gate": "",
        "exit_gate": "",
        "active": False,
        "path": path,
        "comms": comms,
    }


def _self_signed_cert(cert: Path, key: Path, hostname: str,
                      san: str | None = None) -> bool:
    """Generate a throwaway self-signed cert (openssl must be installed).

    `san` adds extra subjectAltName entries (comma-separated), e.g. the bind
    host, so 127.0.0.1 keeps working alongside the public hostname.
    """
    cmd = ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
           "-keyout", str(key), "-out", str(cert), "-days", "3650",
           "-subj", f"/CN={hostname}"]
    if san:
        names = [san] + ([hostname] if hostname != san else [])
        cmd += ["-addext",
                "subjectAltName=" + ", ".join(
                    n if n.startswith("DNS:") or n.startswith("IP:")
                    else (f"IP:{n}" if _is_ip(n) else f"DNS:{n}")
                    for n in names)]
    try:
        subprocess.run(cmd, check=True, capture_output=True)
        return True
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"[!] Could not generate a self-signed certificate: {exc}",
              file=sys.stderr)
        return False


def _is_ip(text: str) -> bool:
    parts = text.split(".")
    return (len(parts) == 4
            and all(p.isdigit() and 0 <= int(p) <= 255 for p in parts))


def _load_auth_file(path: Path | str) -> dict[str, str]:
    """user -> password pairs from a JSON credentials file.

    The file lives outside the repo (default `atc/.viewer-auth.json`) so
    credentials are never committed and can be edited without restarting
    nothing else. Format:

        { "users": { "alice": "wonderland", "bob": "builder" } }

    Every entry is a separate account; the browser's login dialog must guess
    both the username and the password.
    """
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    users = data.get("users") if isinstance(data, dict) else None
    if not isinstance(users, dict) or not users:
        raise ValueError(f"{path}: expected {{\"users\": {{\"name\": \"pass\"}}}}")
    out = {}
    for user, password in users.items():
        user, password = str(user), str(password)
        if not user or not password:
            raise ValueError(f"{path}: empty user or password")
        out[user] = password
    return out


def _proxy_tile(service: "ViewerService", url: str) -> bytes | None:
    """Fetch an http:// tile on the viewer's behalf (mixed-content fix).

    Only URLs whose host is on the tile allowlist (the hosts named in the
    airfield's basemap config) are fetched, so the endpoint can never be used
    as an open proxy to arbitrary hosts. Small on-disk cache, since DCS tiles
    never change.
    """
    if not url.startswith("http://") or ".." in url:
        return None
    from urllib.parse import urlsplit
    host = urlsplit(url).netloc
    if host not in service.tile_hosts:
        return None
    cache_path = service.tile_cache / hashlib.sha256(url.encode()).hexdigest()
    try:
        if cache_path.is_file():
            return cache_path.read_bytes()
    except OSError:
        pass
    try:
        import urllib.request
        with urllib.request.urlopen(url, timeout=10) as response:
            data = response.read()
    except (OSError, ValueError):
        return None
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_path.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(cache_path)
    except OSError:
        pass  # cache is best-effort; the tile is still served
    return data


def make_handler(service: "ViewerService"):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:
            pass  # keep the log clean; auth failures are logged explicitly

        def _send(self, status: int, body: bytes, content_type: str,
                  referrer: str = "no-referrer", encoding: str = "") -> None:
            try:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                if encoding:
                    self.send_header("Content-Encoding", encoding)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                # The viewer is read-only; nothing here may be cached as an
                # action, and no script may be injected into the page.
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", referrer)
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True

        def _authorized(self) -> bool:
            """A valid session cookie, or a valid Basic header.

            The page logs in via the dialog (POST /api/login -> token cookie);
            Basic auth still works for API clients / bookmarked direct use.
            """
            token = self._cookie_token()
            if token and service._check_session(token):
                return True
            header = self.headers.get("Authorization") or ""
            if not header.startswith("Basic "):
                return False
            try:
                decoded = base64.b64decode(header[6:]).decode("utf-8")
            except (ValueError, UnicodeDecodeError):
                return False
            user, _, supplied = decoded.partition(":")
            return service.check_credentials(user, supplied)

        def _cookie_token(self) -> str | None:
            header = self.headers.get("Cookie") or ""
            for part in header.split(";"):
                name, _, value = part.strip().partition("=")
                if name == "atc_session" and value:
                    return value
            return None

        def _challenge(self) -> None:
            """401 with the login page (not a bare prompt).

            A browser hitting the viewer gets the styled login dialog; a
            client that *wants* Basic auth (curl with -u, an API script) sends
            `Accept: application/json` and gets a plain 401 instead.
            """
            wants_json = "application/json" in (self.headers.get("Accept") or "")
            if wants_json:
                body = b'{"error": "authentication required"}'
                self._send(401, body, "application/json; charset=utf-8")
                return
            body = (WEB / "login.html").read_bytes()
            self._send(401, body, "text/html; charset=utf-8")

        def _shared(self) -> None:
            """The debug page: /k/ is for one person, /watch/ for who has logged in."""
            if service.share is None:
                self.send_error(404)
                return
            path = urlsplit(self.path).path

            def tile(url):
                return _proxy_tile(service, url)
            self._send(*(
                service.share.page(path[len("/watch/"):], None, tile)
                if path.startswith("/watch/") else service.share.answer(path, tile)),
                referrer="strict-origin")

        def do_GET(self) -> None:
            if self.path.startswith("/k/"):
                self._shared()
                return
            if not self._authorized():
                self._challenge()
                return
            if self.path.startswith("/watch/"):
                self._shared()
                return
            try:
                self._route()
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True

        def do_POST(self) -> None:
            # The single allowed POST: the login endpoint. It only *verifies*
            # credentials and sets a cookie — it cannot restart, stop or
            # mutate anything, so the viewer stays read-only by construction.
            try:
                self._route_post()
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True

        def _route_post(self) -> None:
            path = urlsplit(self.path).path
            if path != "/api/login":
                self._send(404, b'{"error": "not found"}',
                           "application/json; charset=utf-8")
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
            except (ValueError, TypeError):
                body = {}
            user = str(body.get("user") or "")
            password = str(body.get("password") or "")
            if not service.check_credentials(user, password):
                # Small delay to make online guessing slow; constant-time
                # compares already prevent timing leaks.
                time.sleep(1.0)
                self._send(401, b'{"error": "wrong user or password"}',
                           "application/json; charset=utf-8")
                return
            token = service.new_session_token()
            cookie = (f"atc_session={token}; Path=/; Max-Age=86400; "
                      "HttpOnly; SameSite=Lax"
                      + ("; Secure" if service.tls else ""))
            try:
                self.send_response(200)
                self.send_header("Set-Cookie", cookie)
                self.send_header("Content-Type",
                                 "application/json; charset=utf-8")
                self.send_header("Content-Length", "2")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(b"{}")
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True

        def _session(self, wanted: str) -> None:
            """All flights of one session, ready to draw."""
            session = next((s for s in list_sessions(service.debrief_dir)
                            if s["id"] == wanted), None)
            if session is None:
                self._send(404, b'{"error": "not found"}',
                           "application/json; charset=utf-8")
                return
            snapshot = session_snapshot(
                [service.debrief_dir / flight["name"]
                 for flight in session["flights"]],
                service.airfield, service.basemap)
            snapshot["session"] = session
            snapshot["clock_offset_s"] = _clock_offset_s(
                snapshot["chatter"], session["start"])
            snapshot["version"] = os.environ.get("ATC_VERSION", "")
            body = json.dumps(snapshot, separators=(",", ":")).encode()
            # A big evening is some megabytes, and a tenth of it when packed.
            packed = "gzip" in (self.headers.get("Accept-Encoding") or "")
            self._send(200, gzip.compress(body, 5) if packed else body,
                       "application/json; charset=utf-8",
                       encoding="gzip" if packed else "")

        def _route(self) -> None:
            split = urlsplit(self.path)
            path = split.path
            if path == "/api/atc":
                # Replay-only viewer: /api/atc returns the newest debrief so
                # the shared map.js render path still works, but there is no
                # live feed — the page opens on the newest saved sortie.
                path = newest_debrief(service.debrief_dir)
                if path is None:
                    self._send(200, json.dumps(
                        {"error": "no saved debriefs yet",
                         "version": os.environ.get("ATC_VERSION", "")},
                        separators=(",", ":")).encode(),
                        "application/json; charset=utf-8")
                    return
                snapshot = debrief_snapshot(path, service.airfield, service.basemap)
                snapshot["version"] = os.environ.get("ATC_VERSION", "")
                self._send(200, json.dumps(
                    snapshot,
                    separators=(",", ":")).encode(),
                    "application/json; charset=utf-8")
                return
            if path == "/api/links" and service.share is not None:
                self._send(200, json.dumps(service.share.links()).encode(),
                           "application/json; charset=utf-8")
                return
            if path == "/api/debriefs":
                self._send(200, json.dumps(
                    {"debriefs": list_debriefs(service.debrief_dir)}).encode(),
                    "application/json; charset=utf-8")
                return
            if path == "/api/sessions":
                self._send(200, json.dumps(
                    {"sessions": list_sessions(service.debrief_dir),
                     "warning": storage_warning(service.debrief_dir)}).encode(),
                    "application/json; charset=utf-8")
                return
            if path.startswith("/api/voice/"):
                sound = _voice_file(path[len("/api/voice/"):], service.debrief_dir)
                if sound is None:
                    self.send_error(404)
                    return
                self._send(200, sound.read_bytes(), "audio/ogg")
                return
            if path.startswith("/api/session/"):
                self._session(path[len("/api/session/"):])
                return
            if path.startswith("/api/debrief/"):
                name = path[len("/api/debrief/"):]
                file_path = _resolve_debrief(name, service.debrief_dir)
                if file_path is None:
                    self._send(404, b'{"error": "not found"}',
                               "application/json; charset=utf-8")
                    return
                snapshot = debrief_snapshot(file_path, service.airfield,
                                            service.basemap)
                snapshot["version"] = os.environ.get("ATC_VERSION", "")
                self._send(200, json.dumps(
                    snapshot,
                    separators=(",", ":")).encode(),
                    "application/json; charset=utf-8")
                return
            if path.startswith("/tiles/http://"):
                # The path IS the origin URL (tiles end in .png; WMS GetMap
                # URLs end in mapserv with the params in the query string,
                # which map.js appends — forward that too).
                url = path[len("/tiles/"):]
                if split.query:
                    url += "?" + split.query
                tile = _proxy_tile(service, url)
                if tile is None:
                    self.send_error(404)
                    return
                self._send(200, tile, "image/png")
                return
            files = {
                "/": (WEB / "viewer.html", "text/html; charset=utf-8"),
                "/map.js": (WEB / "map.js", "text/javascript; charset=utf-8"),
                "/map.css": (WEB / "map.css", "text/css; charset=utf-8"),
                "/live": (WEB / "links.html", "text/html; charset=utf-8"),
                "/help": (WEB / "help.html", "text/html; charset=utf-8"),
                "/viewer.js": (WEB / "viewer.js", "text/javascript; charset=utf-8"),
                "/balloons.js": (WEB / "balloons.js", "text/javascript; charset=utf-8"),
                "/sound.js": (WEB / "sound.js", "text/javascript; charset=utf-8"),
                "/playback.js": (WEB / "playback.js", "text/javascript; charset=utf-8"),
            }
            if path.startswith("/help/") and path.endswith(".webp"):
                picture = WEB / "help" / Path(path).name
                if picture.is_file():
                    self._send(200, picture.read_bytes(), "image/webp")
                    return
            if path.startswith("/overlays/") and path.endswith(".png"):
                overlay = OVERLAYS / Path(path).name
                if overlay.is_file():
                    self._send(200, overlay.read_bytes(), "image/png")
                    return
            if path not in files:
                self.send_error(404)
                return
            file_path, content_type = files[path]
            # OpenStreetMap wants to know which site shows its map, or it sends
            # "Access blocked" pictures. It gets the site, not the page.
            self._send(200, file_path.read_bytes(), content_type,
                       referrer="strict-origin" if path == "/" else "no-referrer")

    return Handler


class ViewerService:
    """Stateless holder of the viewer's configuration (no mutable bot state)."""

    def __init__(self, airfield, debrief_dir: Path, basemap: str | None,
                 credentials: dict[str, str], tls: bool = False,
                 bot_url: str | None = None):
        self.airfield = airfield
        self.debrief_dir = Path(debrief_dir)
        self.basemap = basemap
        # Tile-proxy allowlist: every http:// tile host named in the airfield
        # config's basemap layers (dcsmaps.com for the Caucasus tiles).
        self.tile_hosts: set[str] = set()
        layers = (airfield.map_config or {}).get("layers") or {}
        for spec in layers.values():
            url = (spec or {}).get("url") or ""
            if url.startswith("http://"):
                from urllib.parse import urlsplit
                self.tile_hosts.add(urlsplit(url).netloc)
        # On-disk tile cache (tiles never change; keeps dcsmaps load light).
        self.tile_cache = Path(debrief_dir).parent / ".viewer-tiles"
        self.share = DebugShare(bot_url) if bot_url else None
        # user -> sha256(password); secrets are never kept in memory as-is.
        self._credentials = {
            user: hashlib.sha256(pw.encode()).digest()
            for user, pw in credentials.items()}
        self.tls = bool(tls)
        self._sessions: set[bytes] = set()
        self._sessions_lock = threading.Lock()

    def check_credentials(self, user: str, password: str) -> bool:
        """True if (user, password) matches an account (constant-time)."""
        digest = hashlib.sha256(password.encode()).digest()
        expected = self._credentials.get(user)
        if expected is None:
            # Burn the same time as a real check, so a wrong *user* is not
            # distinguishable from a wrong password by timing.
            hmac.compare_digest(digest, digest)
            return False
        return hmac.compare_digest(digest, expected)

    def new_session_token(self) -> str:
        token = hashlib.sha256(
            f"{time.time_ns()}-{threading.get_ident()}-"
            .encode() + os.urandom(32)).hexdigest()
        with self._sessions_lock:
            self._sessions.add(hashlib.sha256(token.encode()).digest())
        return token

    def _check_session(self, token: str) -> bool:
        digest = hashlib.sha256(token.encode()).digest()
        with self._sessions_lock:
            return digest in self._sessions


def start_viewer(airfield, port: int, host: str = "127.0.0.1",
                 debrief_dir: Path | str | None = None,
                 basemap: str | None = None,
                 credentials: dict[str, str] | None = None,
                 tls: bool = False,
                 tls_hostname: str | None = None,
                 bot_url: str | None = None) -> ThreadingHTTPServer | None:
    """Start the read-only viewer. Returns None if the port is busy."""
    debrief_dir = Path(debrief_dir) if debrief_dir else DEBRIEF_DIR
    service = ViewerService(airfield, debrief_dir, basemap,
                            credentials or {}, tls=tls, bot_url=bot_url)
    try:
        server = _ViewerHTTPServer((host, port), make_handler(service))
    except OSError as error:
        print(f"[!] Viewer disabled: cannot bind {host}:{port} ({error})",
              file=sys.stderr)
        return None
    if tls:
        cert = debrief_dir.parent / ".viewer-cert.pem"
        key = debrief_dir.parent / ".viewer-key.pem"
        if not (cert.is_file() and key.is_file()):
            # Name the cert for the public hostname when given (a bind host
            # of 0.0.0.0 is useless in a browser warning); include the bind
            # host as a SAN too so 127.0.0.1 keeps working.
            name = tls_hostname or host or "localhost"
            if not _self_signed_cert(cert, key, name, san=host):
                print("[!] Viewer continuing WITHOUT TLS — the password will "
                      "cross the network in the clear.", file=sys.stderr)
            else:
                print(f"[*] Generated self-signed certificate: {cert} "
                      f"(CN={name})")
        if cert.is_file() and key.is_file():
            server.tls = Certificate(cert, key)
            print(f"[*] TLS enabled ({cert})")
    # Hundreds of flights take some seconds to read: before somebody asks.
    threading.Thread(target=flights, args=(debrief_dir,), daemon=True).start()
    scheme = "https" if tls else "http"
    print(f"[*] Viewer (read-only) on {scheme}://{host}:{port}/  "
          f"(airfield {airfield.name}, debriefs: {debrief_dir})")
    thread = threading.Thread(target=server.serve_forever, daemon=True,
                              name="atc-viewer")
    thread.start()
    return server


def main() -> None:
    import argparse

    from airspace import Airspace

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--airfield", default="Kutaisi")
    parser.add_argument("--airspace", default=None)
    parser.add_argument("--port", type=int, default=8443)
    parser.add_argument("--host", default="127.0.0.1",
                        help="bind address; keep 127.0.0.1 and expose via a "
                             "tunnel/proxy, or set 0.0.0.0 to face the "
                             "Internet directly")
    parser.add_argument("--debrief-dir", default=None,
                        help="where the bot's debrief files live "
                             "(default: atc/debrief)")
    parser.add_argument("--base-map", default=None,
                        help="base map layer: 'dcs' or 'osm' "
                             "(default: airspace.json map.base)")
    parser.add_argument("--auth-file", default=None,
                        help="JSON credentials file "
                             "(default: atc/.viewer-auth.json); format: "
                             '{"users": {"name": "password"}} — multiple '
                             "accounts, both user and password required")
    parser.add_argument("--username", default=None,
                        help="single-account fallback when no --auth-file")
    parser.add_argument("--password", default=None,
                        help="single-account fallback when no --auth-file")
    parser.add_argument("--tls", dest="tls", action="store_true", default=True,
                        help="serve HTTPS (default) with .viewer-cert.pem and "
                             ".viewer-key.pem (scripts/viewer-cert.sh gets a "
                             "real one); a self-signed certificate is "
                             "generated on first start")
    parser.add_argument("--no-tls", dest="tls", action="store_false",
                        help="serve plain HTTP (the password crosses the "
                             "network in the clear; LAN/testing only)")
    parser.add_argument("--tls-hostname", default=None,
                        help="public hostname for the self-signed "
                             "certificate's CN (your DNS name); the bind "
                             "host is added as a SAN too")
    parser.add_argument("--bot-url", default="http://127.0.0.1:"
                        + os.environ.get("ATC_MAP_PORT", "8090"),
                        help="the bot's own map server, for the live debug page "
                             "(only that page is passed on; '' for none)")
    args = parser.parse_args()

    auth_path = (Path(args.auth_file) if args.auth_file
                 else Path(__file__).with_name(".viewer-auth.json"))
    if auth_path.is_file():
        credentials = _load_auth_file(auth_path)
        print(f"[*] Credentials: {auth_path} "
              f"({len(credentials)} account(s))")
    elif args.username and args.password:
        credentials = {args.username: args.password}
        print("[*] Credentials: single account from --username/--password")
    else:
        parser.error(
            "no credentials: create .viewer-auth.json next to viewer.py "
            '(format: {"users": {"name": "password"}}) or pass '
            "--username/--password")

    airspace = Airspace.load(args.airspace) if args.airspace else Airspace.load()
    airfield = airspace.get(args.airfield)
    if airfield is None:
        raise SystemExit(f"airfield {args.airfield!r} not found in airspace.json")

    server = start_viewer(airfield, args.port, args.host,
                          debrief_dir=args.debrief_dir,
                          basemap=args.base_map,
                          credentials=credentials,
                          tls=args.tls,
                          tls_hostname=args.tls_hostname,
                          bot_url=args.bot_url)
    if server is None:
        raise SystemExit("viewer could not start")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
