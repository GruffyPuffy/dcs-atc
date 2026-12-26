"""Data for the kneeboard debug page (`/debug` on the map server).

The page is for a developer in the cockpit: OpenKneeboard shows it as a "Web
Dashboard" tab, without mouse or zoom, so it is turned like a book. Page 1 (AUTO)
is the flight that last called, page 2 is everyone, and then follows one page per
live flight: a single ship, a two-seater or a four-ship.

This only reads what the bot already knows. The flights are those of the brain,
and the state line comes from its own `trainer, info` report.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

import tactical
import transponder
from airspace import bearing_distance
from brain import BLUE_COALITION, AtcBrain, PilotState
from callsigns import flight_name
from formation import element
from state_client import norm_identity

FLIGHTS = 9  # pages; more flights than this wait for a free one
GONE_S = 60.0  # how long the page of a flight stays when all have left
CALLS = 6  # the latest radio calls shown for each flight
AGENCY_CALLS = 8  # and for each agency
AGENCIES = ("ground", "tower", "control", "stingray")
UNITS_S = 2.0  # how often to ask DCS for the AI traffic
TRAIL_POINTS = 300
# On the field: also at speed on the runway, unlike what `flying` means elsewhere.
GROUND_FT = 100.0
GROUND_NM = 3.0
ANSWER_S = 20.0  # a wingman's number this soon belongs to the call before it
FRESH_S = 5.0  # use the positions of the radar monitor when this recent


_NUMBER_RE = re.compile(r"\W*(?:([2-4])|(two|to|too)|(three|tree)|(four|for))\W*",
                        re.I)


def with_answers(calls: list[dict]) -> list[dict]:
    """The calls, with the wingmen's "2", "3" put in `answers` of the call that
    they answer. So a check-in is one line, and shows who followed."""
    lines: list[dict] = []
    for entry in calls:
        number = _NUMBER_RE.fullmatch(entry["text"]) if entry["kind"] == "rx" else None
        before = lines[-1] if lines else None
        if (number and before and before["kind"] == "rx"
                and before["who"] != entry["who"]
                and before["controller"] == entry["controller"]
                and entry["ts"] - before["ts"] <= ANSWER_S):
            digit = number.group(1) or str(number.lastindex)
            before["answers"].append(digit)
            before["ts"] = entry["ts"]
        else:
            lines.append({**entry, "answers": []})
    return lines


def waiting_for(brain: AtcBrain, pilot: PilotState | None,
                channels: dict[str, str], answered: bool = False) -> str:
    """What ATC needs before it goes on with this pilot, or "".

    `answered`: the latest call was the pilot's.
    """
    if pilot is None:
        return "first call"
    if pilot.pending_handoff_to:
        agency = pilot.pending_handoff_to
        channel = channels.get(agency)
        return (f"check-in with {agency.capitalize()}"
                + (f" on channel {channel}" if channel else ""))
    if pilot.ground_info_readback_required:
        return "readback of runway and QNH"
    if brain._join_readback_owed(pilot):
        return "readback of the join"
    # Control and Tower say nothing to a good readback and leave the flag set; to
    # a wrong one they answer, and then the latest call is not the pilot's.
    if pilot.readback_pending and not (
            answered and pilot.last_controller in ("control", "tower")):
        return "readback"
    if pilot.awaiting_takeoff:
        return "runway free for takeoff"
    if pilot.awaiting_landing:
        return "runway free for landing"
    return ""


def state_details(brain: AtcBrain, callsign: str,
                  pilot: PilotState | None) -> tuple[str, list[str]]:
    """The sub-state and the details of the brain's own state report."""
    if pilot is None:
        return "", []
    match = re.search(r"\[(.*)\]\* : (.*)$",
                      brain._trainer_info(callsign, pilot), re.S)
    if match is None:
        return "", []
    # The phase and the readback have their own place on the page.
    state = ", ".join(part for part in match.group(1).split(", ")[1:]
                      if part != "readback pending")
    details = re.sub(r'clearance="[^"]*"(; )?', "", match.group(2))
    return ("" if state == pilot.phase.value else state,
            [part for part in details.split("; ") if part and part != "—"])


def agency_note(pilot: PilotState, agency: str) -> str:
    """What this agency has given the pilot, or is about to: one short line."""
    given = pilot.last_clearance or ""
    notes: list[str] = []
    if agency == "ground":
        route = re.search(r"\btaxi (?:to .+? via |via )?(.+?)"
                          r"(?: and hold short|[.,]|$)", given)
        if route and pilot.phase.value == "Taxi":
            notes.append(f"via {route.group(1)}")
        if pilot.exit_gate:
            notes.append(f"Exit {pilot.exit_gate.removeprefix('Exit ')}")
        if pilot.parking_cleared:
            notes.append("to parking")
    elif agency == "tower":
        notes += [text for text, true in (
            ("line up and wait", pilot.phase.value == "Lineup"),
            ("cleared to land", pilot.cleared_landing),
            ("break approved", pilot.break_cleared and not pilot.cleared_landing),
            ("touch and go", pilot.touch_and_go_pending),
            ("going around", pilot.go_around_issued)) if true]
    elif agency == "control":
        if pilot.phase.value == "Inbound":
            notes.append(pilot.entry_gate)
            if pilot.arrival_join_heading:
                notes.append(f"heading {pilot.arrival_join_heading}")
            if pilot.descend_issued:
                notes.append("down to 1500 ft")
            elif pilot.descend_step_ft:
                notes.append(f"down to {pilot.descend_step_ft} ft")
        else:
            if pilot.exit_gate:
                notes.append(f"Exit {pilot.exit_gate.removeprefix('Exit ')}")
            if pilot.climb_issued and pilot.departure_climb_angels:
                notes.append(f"up to Angels {pilot.departure_climb_angels}")
    elif agency == "stingray":
        notes.append("radar contact" if pilot.stingray_radar_contact_confirmed
                     else "no radar contact yet")
        task = open_task(pilot)
        if task:
            notes.append(f"task Bulls {task.get('bearing', '?')} for "
                         f"{task.get('range', '?')}, Angels {task.get('angels', '?')}")
        if pilot.rtb_requested:
            notes.append("RTB")
    return " · ".join(note for note in notes if note)


def open_task(pilot: PilotState) -> dict | None:
    """The training task from Stingray that is not done yet."""
    task = (pilot.stingray_training_tasks or [None])[-1]
    return (None if not task or task.get("completed") or task.get("abandoned")
            else task)


def name_of_flight(callsigns: list[str]) -> str:
    """"Colt 1" for Colt 1-1 and Colt 1-2, and "Adder" for Adder 1 and 2."""
    if len(callsigns) == 1:
        return callsigns[0]
    numbered = {re.sub(r"-\d+$", "", callsign) for callsign in callsigns}
    return (numbered.pop() if len(numbered) == 1
            else flight_name(callsigns[0]) or callsigns[0])


@dataclass
class Flight:
    """One page. It keeps its id, so also its page, while anyone is left."""

    id: int
    players: list[str]  # DCS player names
    seen_at: float
    last: dict = field(default_factory=dict)  # the page while they were here


class DebugPage:
    """Builds the JSON of the debug page from a `MapService`."""

    def __init__(self, service):
        self.service = service
        self._flights: list[Flight] = []  # in page order
        self._last_id = 0
        self._waiting: dict[str, tuple[str, float]] = {}  # and since when
        self._units: tuple[float, list] = (float("-inf"), [])  # and AI
        self._squawks: dict[str, dict] = {}

    def _players(self) -> tuple[list, float, str]:
        """The live players, how old their positions are, and any error."""
        seen_at, players = self.service.live_players
        age = time.monotonic() - seen_at
        if age <= FRESH_S or self.service.state is None:
            return players, age, ""
        try:
            return self.service.state.aircraft(), 0.0, ""
        except (OSError, RuntimeError) as error:
            return players, age, f"DCS does not answer: {error}"

    def _traffic(self, players: list) -> list:
        """The players and the AI. Without an answer only the players."""
        state, (asked_at, units) = self.service.state, self._units
        if state is not None and time.monotonic() - asked_at > UNITS_S:
            try:
                units = [unit for unit in state.all_units()
                         if not unit.player and unit.category in (0, 1)]
            except (OSError, RuntimeError):
                units = []
            self._units = (time.monotonic(), units)
        return [*(unit for unit in players if unit.player), *units]

    def _runway(self, traffic: list) -> dict:
        """Who is on the runway, who lands and who waits for it, by the rules
        the bot itself uses. Call with the lock held."""
        brain, airfield = self.service.brain, self.service.airfield
        on_it, landing, waiting = [], [], []
        for unit in traffic:
            pilot = brain._pilot_of(unit)
            name = brain._unit_callsign(unit) or unit.player or unit.callsign
            miles = brain._miles_to_threshold(unit)
            if airfield.runway_occupied([unit]):
                on_it.append(name)
            elif brain._lands_next(unit, pilot, miles):
                landing.append((miles, name))
            elif pilot and (pilot.awaiting_takeoff
                            or pilot.phase.value == "Lineup"):
                waiting.append((pilot.phase.value != "Lineup",
                                pilot.holding_since, name))
        return {"on_it": sorted(on_it),
                "landing": [f"{name} {miles:.1f} NM"
                            for miles, name in sorted(landing)],
                "waiting": [name for _, _, name in sorted(waiting)]}

    def _picture(self, traffic: list, side: int) -> dict:
        """The hostile groups and the tankers, as Stingray sees them."""
        brain, airfield = self.service.brain, self.service.airfield
        middle = brain.bullseye or (airfield.ctr.center_lat,
                                    airfield.ctr.center_lon)
        hostile = []
        for group in tactical.hostile_groups(traffic, side, middle):
            lead = group.lead
            bearing, miles = bearing_distance(*middle, lead.lat, lead.lon)
            hostile.append({
                "lat": lead.lat, "lon": lead.lon, "heading": round(lead.heading),
                "size": len(group.units), "type": lead.type,
                "place": f"{brain._format_cockpit_bearing(bearing)} for {miles:.0f}",
                "angels": round(lead.alt_ft / 1000)})
        return {"hostile": hostile, "tankers": [
            {"lat": unit.lat, "lon": unit.lon,
             "name": tactical.tanker_name(unit.callsign) or "Tanker"}
            for unit in traffic if unit.coalition == side
            and tactical.is_flying(unit)
            and tactical._TANKER_TYPE_RE.search(unit.type or "")]}

    def _groups(self, aircraft: list) -> list[list[str]]:
        """The players who are one flight for the brain."""
        brain = self.service.brain
        groups: list[list[tuple]] = []
        for ac in sorted(aircraft, key=lambda ac: ac.player):
            # A silent wingman without a callsign has only the player name.
            callsign = brain._unit_callsign(ac)
            mine = [group for group in groups if callsign and any(
                other and coalition == ac.coalition
                and brain._same_flight(callsign, other)
                for _, other, coalition in group)]
            groups = [group for group in groups if group not in mine]
            groups.append([*(entry for group in mine for entry in group),
                           (ac.player, callsign, ac.coalition)])
        return [[player for player, _, _ in group] for group in groups]

    def _update_flights(self, aircraft: list, now: float) -> None:
        groups = self._groups(aircraft)
        for flight in self._flights:
            # Whoever flew here last keeps the page, also as they get company.
            group = max(groups, default=[],
                        key=lambda group: len({*group} & {*flight.players}))
            if {*group} & {*flight.players}:
                groups.remove(group)
                flight.players, flight.seen_at = group, now
        flying = {player for flight in self._flights
                  if flight.seen_at == now for player in flight.players}
        self._flights = [
            flight for flight in self._flights
            if flight.seen_at == now or (now - flight.seen_at < GONE_S
                                         and not flying & {*flight.players})]
        for group in sorted(groups):
            self._last_id += 1
            self._flights.append(Flight(self._last_id, group, now))

    def payload(self) -> dict:
        service, brain = self.service, self.service.brain
        players, age, error = self._players()
        chatter = [entry for entry in service.chatter()
                   if entry["kind"] in ("rx", "tx")]
        tuned, seats = service.srs_clients(), service.srs_seats()
        self._squawks = service.srs_transponders()
        with service.lock:
            by_name = {ac.player: ac for ac in players if ac.player}
            self._update_flights(list(by_name.values()), time.monotonic())
            for name in self._waiting.keys() - by_name.keys():
                del self._waiting[name]
            flights = [self._flight(flight, by_name, chatter, tuned, seats)
                       for flight in self._flights]
            traffic = self._traffic(players) if not error else players
            side = next((unit.coalition for unit in players), BLUE_COALITION)
            runway, picture = self._runway(traffic), self._picture(traffic, side)
        online = [flight for flight in flights if flight["online"]]
        auto = max(online, key=lambda flight: flight["last_rx"], default=None)
        return {
            "airfield": service.airfield.name,
            "on_srs": sorted(tuned),  # for `share.py`, that does not pass it on
            "runway": brain.runway, "wind": brain.wind, "qnh": brain.qnh,
            "age_s": round(age, 1) if players else None,
            "error": error, "pages": FLIGHTS,
            "auto": auto["id"] if auto else None, "flights": flights,
            "taken": runway, "picture": picture,
            "agencies": {agency: self._calls(
                [entry for entry in chatter if entry["controller"] == agency],
                AGENCY_CALLS) for agency in AGENCIES},
            "bullseye": list(brain.bullseye) if brain.bullseye else None,
            "ai": [{"type": unit.type, "lat": unit.lat, "lon": unit.lon,
                    "heading": round(unit.heading),
                    "hostile": unit.coalition not in (
                        side, tactical.NEUTRAL)}
                   for unit in traffic if not unit.player],
        }

    def _flight(self, flight: Flight, by_name: dict, chatter: list[dict],
                tuned: dict, seats: dict) -> dict:
        """One flight, its lead first. Call with the lock held."""
        if flight.last and not by_name.keys() & {*flight.players}:
            # The bot forgets who they were; the page does not.
            return {**flight.last, "online": False, "ships": [
                {**ship, "online": False, "waiting": ""}
                for ship in flight.last["ships"]]}
        ships = [self._ship(player, by_name.get(player), chatter, tuned, seats)
                 for player in flight.players]
        ships.sort(key=lambda ship: (element(ship["callsign"]) or 99,
                                     bool(ship["lead"]), ship["callsign"],
                                     ship["player"]))
        callsigns = [ship["callsign"] for ship in ships if ship["callsign"]]
        name = name_of_flight(callsigns or [ships[0]["player"]])
        names = {name, *callsigns, *flight.players}
        crew = {who["name"] for ship in ships for who in ship["crew"]}
        calls = [entry for entry in chatter if entry["callsign"] in names
                 or (entry["kind"] == "rx" and entry["who"] in crew)]
        flight.last = {
            "id": flight.id, "name": name, "ships": ships,
            "online": any(ship["online"] for ship in ships),
            "calls": self._calls(calls, CALLS),
            "last_rx": max((entry["ts"] for entry in calls
                            if entry["kind"] == "rx"), default=0),
        }
        return flight.last

    @staticmethod
    def _calls(calls: list[dict], number: int) -> list[dict]:
        """The latest of these calls, the last one last."""
        now = time.time()
        return [{"kind": entry["kind"],
                 "text": entry.get("understood") or entry["text"],
                 "who": entry["who"], "agency": entry["controller"],
                 "callsign": entry["callsign"], "answers": entry["answers"],
                 "age_s": max(0, round(now - entry["ts"]))}
                for entry in with_answers(calls)[-number:]]

    def _crew(self, player: str, tuned: dict,
              seats: dict[str, tuple[int, int]]) -> list[str]:
        """The names on SRS in this aircraft, by seat; the DCS player if none."""
        crew = set(self.service._speakers(player)[1:]) | {
            name for name in tuned
            if norm_identity(name) == norm_identity(player)}
        units = {seats[name][0] for name in crew if name in seats}
        crew |= {name for name, (unit, _) in seats.items() if unit in units}
        return sorted(crew or {player}, key=lambda name: (
            seats.get(name, (0, 0))[1], name))

    def _ship(self, player: str, ac, chatter: list[dict],
              tuned: dict[str, list[float]], seats: dict) -> dict:
        """One aircraft. Call with the lock held."""
        service, brain = self.service, self.service.brain
        callsign = (brain._unit_callsign(ac) if ac else "") or (
            brain.callsign_for_speaker(player))
        pilot = brain.pilots.get(callsign)
        radio = brain.on_the_radio_for(callsign)
        crew = self._crew(player, tuned, seats)
        calls = [entry for entry in chatter if entry["callsign"] == callsign
                 or (entry["kind"] == "rx" and entry["who"] in crew)]

        lead = radio.callsign if radio and radio.callsign != callsign else ""
        waiting = "" if lead else waiting_for(
            brain, pilot, service.airfield.channels,
            answered=bool(calls) and calls[-1]["kind"] == "rx")
        text, since = self._waiting.get(player, ("", 0.0))
        if text != waiting:
            since = time.monotonic()
            self._waiting[player] = (waiting, since)
        state, details = state_details(brain, callsign, pilot)

        agency = ((radio.pending_handoff_to or radio.checked_in_at
                   or radio.last_controller) if radio else "")
        mhz, channel = self._frequency(agency)
        tanker = pilot.with_tanker if pilot else ""
        if tanker:  # they left our frequency, so no radio is set wrong
            known = getattr(service.airfield, "tankers", None) or {}
            mhz, channel = None, known.get(tanker, {}).get("channel", "")
        airfield = service.airfield
        miles = airfield.ctr.distance_nm(ac.lat, ac.lon) if ac else None
        return {
            "player": player,
            "callsign": "" if callsign == player else callsign,
            "online": ac is not None,
            "type": ac.type if ac else "",
            "lat": ac.lat if ac else None, "lon": ac.lon if ac else None,
            "alt_ft": round(ac.alt_ft) if ac else None,
            "heading": round(ac.heading) if ac else None,
            "speed_kt": round(ac.speed_kt) if ac else None,
            "on_ground": bool(ac and miles < GROUND_NM and ac.alt_ft
                              - airfield.elevation_ft < GROUND_FT),
            "distance_nm": round(miles, 1) if ac else None,
            "phase": pilot.phase.value if pilot else "Unknown",
            "agency": agency, "tanker": tanker, "lead": lead, "mhz": mhz, "channel": channel,
            # `tuned`: is the frequency of the agency set in one of their
            # radios? None when that cannot be told. `on`: if not, what is.
            "crew": [self._radio(name, mhz, tuned) for name in crew],
            "squawk": self._squawk(crew, callsign),
            "waiting": waiting,
            "waiting_s": round(time.monotonic() - since) if waiting else None,
            "clearance": (pilot.last_clearance
                          if pilot and waiting.startswith("readback") else ""),
            "state": state, "details": details,
            "note": agency_note(pilot, agency) if pilot and not lead else "",
            "contact": bool(pilot and pilot.stingray_radar_contact_confirmed),
            "tasks": [{"at": [task["target_lat"], task["target_lon"]],
                       "radius_nm": task.get("radius_nm", 0),
                       "open": task is open_task(pilot),
                       "completed": bool(task.get("completed")),
                       "text": f"{task.get('bearing', '?')} for "
                               f"{task.get('range', '?')} · A{task.get('angels', '?')}"}
                      for task in (pilot.stingray_training_tasks if pilot else [])
                      if not task.get("abandoned")],
            "entry_gate": pilot.entry_gate if pilot else "",
            "exit_gate": pilot.exit_gate if pilot else "",
            "trail": [[point[0], point[1]] for point in
                      service.tracks.path(callsign)[-TRAIL_POINTS:]],
        }

    def _squawk(self, crew: list[str], callsign: str) -> dict | None:
        """The transponder, from the first seat that has a code, and whose code
        it is. None when SRS tells nothing about this aircraft."""
        squawk = transponder.of_crew(crew, self._squawks)
        if squawk is None:
            return None
        listed = transponder.listed_callsign(squawk["code"])
        return {**squawk, "listed": listed, "same": listed == callsign}

    def _radio(self, name: str, mhz: float, tuned: dict) -> dict:
        freqs = tuned.get(name)
        right = (any(abs(freq - mhz) < 0.005 for freq in freqs)
                 if mhz and freqs is not None else None)
        return {"name": name, "on_srs": freqs is not None or not tuned,
                "tuned": right,
                "on": self._listens_to(freqs) if right is False else ""}

    def _listens_to(self, freqs: list[float]) -> str:
        """The agencies on these radios, or else the first frequency."""
        names = [agency.capitalize() for agency in AGENCIES
                 if any(abs(freq - self._frequency(agency)[0]) < 0.005
                        for freq in freqs)]
        return "/".join(names) or (f"{freqs[0]:.3f}".rstrip("0").rstrip(".")
                                   if freqs else "no frequency")

    def _frequency(self, agency: str) -> tuple[float, str]:
        airfield = self.service.airfield
        mhz = {"ground": airfield.ground_frequency_mhz,
               "tower": airfield.frequency_mhz,
               "control": airfield.control_frequency_mhz,
               "stingray": airfield.stingray_frequency_mhz}.get(agency, 0.0)
        return mhz, airfield.channels.get(agency, "")
