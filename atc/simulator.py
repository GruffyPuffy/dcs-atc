"""Fly test flights against the real ATC, without DCS and without SRS.

The simulator runs the bot's own brain, radar monitor, radio workers and map.
Only the ends are replaced: positions come from simulated aircraft, pilots talk
in text, and ATC answers in text. Nothing is transmitted, and it shares no port
and no file with a running bot, so it is safe beside a server in use.

    uv run simulator.py --scenario sop --speed 10     # watch on port 8091
    uv run simulator.py --scenario all --exit         # no waiting, just the log
    uv run simulator.py                               # wait for commands

A running simulator can be flown by hand, by one person playing many pilots:

    uv run simulator.py send "add Colt 1-1 at field 90 35" "speed 10"
    uv run simulator.py send "Colt 1-1 > control: inbound 35 miles east" "go 60"

Send `help` for all commands. Debriefs are saved in `debrief/simulated/`, marked
"injected test flight".
"""

from __future__ import annotations

import argparse
import contextlib
import difflib
import itertools
import json
import math
import os
import random
import re
import signal
import sys
import threading
import time
import traceback
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import flights
import debug_page
import map_server
import recorded
import session_log
import transponder
from airspace import Airspace
from airtime import THINKING_S, WORDS_PER_S
from brain import Controller
from flying import Clock, Heard, Pilot, Sky, new_brain
from llm.core import Interpretation
from monitor import TICK_S
from state_client import Aircraft, LastKnownTraffic
from workers import ControllerWorker, SharedState

DEBRIEFS = Path(__file__).with_name("debrief") / "simulated"
PORT = 8091
SPEEDS = (1, 2, 3, 5, 10, 20, 50)

HELP = """\
scenario NAME                    start one: {scenarios}
add COLT 1-1 at PLACE            a new aircraft that you fly by hand
COLT 1-1 > tower: WORDS          talk (ground, tower, control, stingray)
COLT 1-1 fly PLACE, PLACE        fly there; circles, or stands, when there
COLT 1-1 do PART                 fly and talk by the book: {parts}
COLT 1-1 stop | leave            stop the script or legs | leave the server
go SECONDS                       let time run; stops when ATC calls one of your
                                 own aircraft, or when it arrives
go SECONDS through               the same, without stopping
wait SECONDS                     the same as go, but time never stops: for a
                                 live show on the map (start it with run)
run | pause | speed N            let time run freely | stop it | N times faster
status | radio [N]               where everyone is | the last N transmissions
PLACE: ramp South | hold | runway ALONG [ACROSS] | final MILES | gate East |
       field BEARING MILES, then optionally: 350 kt, 12000 ft or ground"""

PARTS = ("taxi_out", "line_up", "take_off", "leave", "mission", "come_home",
         "pattern", "circuit", "land", "vacate", "arrival", "whole_flight")


class SimPilot(Pilot):
    """A pilot whose calls go through the bot's radio workers."""

    turn_deg = 12.0  # a mile of radius at 350 knots
    reports_turns = True

    def __init__(self, sky, callsign, player, unit_name):
        super().__init__(sky, callsign, player, unit_name)
        self.flight = None  # the script or legs being flown
        self.by_hand = True
        self.level = None  # the altitude to reach, also after the last leg

    def say(self, text, controller):
        reply = self.sky.transmit(self, text, controller)
        self.log.append((text, reply))
        return reply

    def drift(self):
        """Nothing to do: stand on the ground, or circle in the air."""
        if self.alt > self.airfield.elevation_ft + 50 and self.speed > 60:
            self.heading = (self.heading + 3 * TICK_S) % 360
            self.lat, self.lon = flights.ahead(self, self.speed * TICK_S / 3600)
            if self.level is not None:
                self.alt += max(-200.0, min(200.0, self.level - self.alt))
        else:
            self.speed = 0.0

    def legs(self, legs):
        for point, kt, alt in legs:
            self.level = alt
            yield from self.go(point, kt, alt)
        if self.airfield.runway_occupied([self.unit()], exclude=None,
                                         on_runway=True, max_alt_ft_agl=50.0):
            self.heading = self.airfield.runway_heading()  # lined up

    def describe(self) -> str:
        pilot = self.brain.pilots.get(self.callsign)
        above = self.alt - self.airfield.elevation_ft
        place = "on the ground" if above < 50 else f"{self.alt:.0f} ft"
        return (f"{self.callsign}: {pilot.phase.value if pilot else '-'}, "
                f"{flights.where(self).split(' at ')[0]} of the field, {place}, "
                f"heading {self.heading:03.0f}, {self.speed:.0f} kt, "
                f"last talked to {pilot.last_controller or '-' if pilot else '-'}"
                + ("" if self.by_hand else " (scripted)"))


class Simulation(Sky):
    def __init__(self, airfield, runway="25", *, port=None, host="127.0.0.1",
                 debrief_dir=DEBRIEFS, speed=1.0, log=lambda line: None):
        clock = Clock(time.time())
        clock.run()
        # All that is said in one tick happens at once. For the logs, talking
        # takes time and one voice at a time is on a frequency.
        self._said_at: float | None = None
        self._quiet_from: dict[object, float] = {}  # by frequency and pilot
        # The map needs simulated time for what it stores, but real time to
        # decide how often to write its files.
        for module in (map_server, session_log, debug_page):
            module.time = SimpleNamespace(
                time=lambda: self._said_at or clock.now,
                monotonic=time.monotonic, sleep=time.sleep,
                localtime=clock.localtime, strftime=clock.strftime)
        brain = new_brain(airfield, runway)
        lock = threading.RLock()
        airfield = brain.airfield
        self.frequencies = {
            Controller.GROUND: airfield.ground_frequency_mhz,
            Controller.TOWER: airfield.frequency_mhz,
            Controller.CONTROL: airfield.control_frequency_mhz,
            Controller.STINGRAY: airfield.stingray_frequency_mhz}
        self.service = map_server.MapService(
            airfield, brain, None, lock, log=log, debrief_dir=debrief_dir)
        super().__init__(brain, clock, lock=lock, map_service=self.service,
                         freq_for=self.frequencies.get)
        self.report = log
        self.service.state = self.state
        self.service.simulation = self
        self.service.srs_transponders = lambda: {
            pilot.speaker: squawk for pilot in list(self.pilots)
            if (squawk := self.state.names.squawk_of(pilot.speaker))}
        self.service.about = {"simulation": "injected test flight"}
        brain.set_mission_time(10 * 3600)
        brain.set_weather("CAVOK")
        self._home = (runway, 29.92, (0, 0), brain.bullseye)
        # The exits to assign, by callsign, where chance must not decide.
        self.exits: dict[str, str] = {}
        self.targets: list = []  # the same for Stingray's training tasks
        self.llm_answers: dict[str, list] = {}  # and for the LLM
        self.wind_runway = ""  # the runway a new wind asks for
        self._talking = None
        any_target = airfield.random_stingray_training_target
        airfield.random_stingray_training_target = lambda: (
            tuple(self.targets.pop(0)) if self.targets else any_target())
        by_chance = brain._pick_exit_gate
        brain._pick_exit_gate = lambda traffic=None: (
            self.exits.get(self._talking) or by_chance(traffic))
        self._shared = shared = SharedState(
            brain=brain, lock=lock, track_for=self._track_for,
            transcribe=self._heard_by_atc, speak=self._answer,
            log=self.log.append, traffic=LastKnownTraffic(self.state, clock),
            record_situation=self.service.record_situation,
            understood=lambda _, *call: self.service.understood(*call),
            problem=self.problem)
        self.workers = {role: ControllerWorker(role, mhz * 1e6, shared)
                        for role, mhz in self.frequencies.items() if mhz}
        self.radio: list[str] = []
        self.transcript: list[str] = []  # the same, timed from the start
        self._started = clock.now
        self.problems: list[str] = []
        self.on_heard = lambda heard: None  # for whoever checks the calls
        self.on_said = lambda pilot, text, controller: None
        self.on_tick = lambda: None
        self.speed, self.paused, self.scenario = speed, True, ""
        self._stop_at, self._stop_on_call = None, False
        self._joined = 0
        # Held for every tick and command; tells who waits that time stopped.
        self._turn = threading.Condition(threading.RLock())
        self.server = None
        if port is not None:
            self.server = map_server.serve(self.service, host, port)

    # ---- the radio ----

    def _track_for(self, player):
        return next((p._track() for p in self.pilots if p.speaker == player),
                    None)

    def _stamp(self) -> str:
        return self.clock.strftime("%H:%M:%S", self.clock.localtime(
            self._said_at or self.clock.now))

    @contextlib.contextmanager
    def _on_frequency(self, controller, callsign, text, pause):
        """Log what happens in here at the time these words are heard."""
        busy = (controller, callsign)
        start = max(self.clock.now,
                    *(self._quiet_from.get(who, 0) + pause for who in busy))
        for who in busy:
            self._quiet_from[who] = start + len(text.split()) / WORDS_PER_S
        before, self._said_at = self._said_at, start
        try:
            yield
        finally:
            self._said_at = before

    def _note(self, line: str) -> None:
        self.radio.append(f"{self._stamp()} {line}")
        seconds = int(self.clock.now - self._started)
        self.transcript.append(f"{seconds // 60:02}:{seconds % 60:02} {line}")
        self.report(self.radio[-1])

    def problem(self, line: str) -> None:
        self.problems.append(line)
        self.service.session_note("problem", text=line)
        self._note(f"PROBLEM: {line}")

    def _heard_by_atc(self, pcm, who, duration, controller, _recording=None):
        text = pcm.decode()
        self.service.log_chatter("rx", self.frequencies[controller], who, text,
                                 controller.value)
        return text

    def transmit(self, pilot, text, controller):
        """One pilot call, through the same worker as on the real radio."""
        with self._on_frequency(controller, pilot.callsign, text, 1.0):
            return self._transmit(pilot, text, controller)

    def _transmit(self, pilot, text, controller):
        self._note(f"{pilot.callsign} > {controller.value}: {text}")
        self.on_said(pilot, text, controller)
        before, self._talking = len(self.heard), pilot.callsign
        try:
            self.workers[controller]._handle(
                pilot.speaker, text.encode(), len(text.split()) / WORDS_PER_S)
        except Exception as error:  # noqa: BLE001 - a bug found; fly on
            self.problem(f"{type(error).__name__}: {error}\n"
                         f"{traceback.format_exc()}")
        answers = self.heard[before:]
        return answers[-1].text if answers else ""

    def _answer(self, text, freq, voice, controller, callsign="", **policy):
        self._on_air(Heard(None, callsign or self._talking, controller, text,
                           policy.get("radio_policy", "answer"),
                           policy.get("radio_wait", 5.0)))

    def speak(self, text, freq=None, controller=None, callsign="",
              radio_policy="normal", radio_wait=2.0):
        """A call ATC makes by itself."""
        self._on_air(Heard(self.ticks, callsign, controller, text,
                           radio_policy, radio_wait))

    def _on_air(self, heard):
        self.heard.append(heard)
        with self._on_frequency(heard.agency, heard.callsign, heard.text,
                                THINKING_S):
            self._note(f"{'*' if heard.tick is not None else ' '} "
                       f"{heard.agency.value.upper()}: {heard.text}")
            if heard.callsign:
                self.on_air(heard.callsign, heard.text)
            self.service.log_chatter(
                "tx", self.frequencies[heard.agency], heard.agency.value,
                heard.text, heard.agency.value)
        self.on_heard(heard)

    # ---- aircraft ----

    def add(self, callsign, point, alt=None, kt=0.0, heading=0.0, unit=""):
        if any(p.callsign == callsign for p in self.pilots):
            raise ValueError(f"{callsign} is already flying")
        self._joined += 1
        pilot = SimPilot(self, callsign, f"Sim {self._joined}",
                         unit or re.sub(r"[ -]", "", callsign))
        pilot.lat, pilot.lon = point
        pilot.alt = pilot.airfield.elevation_ft if alt is None else alt
        pilot.speed, pilot.heading = kt, heading
        self.pilots.append(pilot)
        return pilot

    def remove(self, pilots) -> None:
        for pilot in pilots:
            pilot.online = False
        self.monitor.tick()  # the bot sees them leave and saves their debriefs
        self.pilots[:] = [p for p in self.pilots if p.online]

    def start(self, name) -> None:
        """Start a scenario with an empty sky."""
        if name not in SCENARIOS:
            raise ValueError(f"no scenario {name!r}; there are "
                             + ", ".join(SCENARIOS))
        self.remove(list(self.pilots))
        self.set_conditions(*self._home)
        self.state.ai = []
        self.exits, self.targets, self.llm_answers = {}, [], {}
        self._shared.llm_assist = None
        self.scenario, self._started = name, self.clock.now
        self._quiet_from = {}
        self.service.about["simulation"] = f"injected test flight: {name}"
        self.wind_runway = ""
        self.transcript = []
        self._note(f"--- scenario {name}: {SCENARIOS[name].__doc__}")
        for pilot, flight in SCENARIOS[name](self):
            pilot.flight, pilot.by_hand = flight, False
        if self.llm_answers:
            self._shared.llm_assist = self._recorded_llm

    def _recorded_llm(self, request):
        answer = self.llm_answers.get(request.transcript)
        if answer is None:
            raise TimeoutError("not asked on the day")
        choice, confidence, unclear = answer
        return Interpretation(choice, confidence, unclear, (), "")

    def set_conditions(self, runway, qnh, wind, bullseye) -> None:
        """`wind` is (from degrees, knots)."""
        with self.lock:
            self.brain.set_runway(runway)
            self.airfield.set_active_runway(runway)
            self.brain.set_qnh(qnh)
            self.brain.set_wind(wind[0], wind[1] / map_server.KT_PER_MS)
            if bullseye:
                self.brain.set_bullseye(*bullseye)

    def wind_shift(self, runway) -> None:
        """The wind turns to another runway; the bot looks every minute."""
        self.wind_runway = runway
        with self.lock:
            self.brain.set_wind(70 if runway == "07" else 250, 4.6)

    def _weather(self) -> None:
        with self.lock:
            before = self.brain.runway
            runway = self.brain.change_runway(self.wind_runway)
            self.airfield.set_active_runway(runway)
        if runway != before:
            self._note(f"--- runway {runway} in use")

    # ---- time ----

    def step(self) -> None:
        """One tick: every pilot flies and talks, then the radar looks."""
        with self._turn:
            self._step()

    def _step(self) -> None:
        for pilot in self.pilots:
            if pilot.flight is None:
                pilot.drift()
                continue
            try:
                next(pilot.flight)
            except StopIteration:
                pilot.flight = None
                if not self.scenario:
                    pilot.by_hand = True
                    self._note(f"{pilot.callsign} is there")
                    self._stop_at = (self.clock.now if self._stop_on_call
                                     else self._stop_at)
            except Exception as error:  # noqa: BLE001 - a script that is stuck
                pilot.flight, pilot.by_hand = None, True
                self.problem(f"{pilot.callsign}: {type(error).__name__}: "
                             f"{error}")
        before = len(self.heard)
        if self.wind_runway and self.ticks % 30 == 0:
            self._weather()
        try:
            self.tick()
        except Exception as error:  # noqa: BLE001 - as the bot does
            self.problem(f"radar monitor: {type(error).__name__}: {error}\n"
                         f"{traceback.format_exc()}")
        self.on_tick()
        if self._stop_on_call and self._called_by_hand(before):
            self._stop_at = self.clock.now
        self._turn.notify_all()

    def _called_by_hand(self, since: int) -> bool:
        """Has ATC called a pilot without a script since that transmission?"""
        by_hand = {p.callsign for p in self.pilots if p.by_hand}
        return any(h.callsign in by_hand for h in self.heard[since:])

    def finished(self) -> bool:
        """True when a scenario has been flown to its end."""
        return bool(self.scenario) and not any(p.flight for p in self.pilots)

    def fly_scenario(self, name, limit_s=3 * 3600) -> None:
        """Fly a whole scenario at once, as fast as the computer can."""
        self.start(name)
        end = self.clock.now + limit_s
        while not self.finished():
            self.step()
            if self.clock.now > end:
                self.problem(f"{name} did not end within {limit_s / 3600:g} h")
                break
        self.service.save_tracks()

    def run_forever(self) -> None:
        """Let time pass, at the chosen speed, whenever it is not paused."""
        due = time.monotonic()
        while True:
            with self._turn:
                if self.paused:
                    self._turn.wait()
                    due = time.monotonic()
                    continue
                self.step()
                if self.finished() and not any(p.by_hand
                                               for p in self.pilots):
                    self._note("--- end of the scenario")
                    self.scenario, self._stop_at = "", self.clock.now
                if (self._stop_at is not None
                        and self.clock.now >= self._stop_at):
                    self._pause()
                due = max(due + TICK_S / self.speed, time.monotonic() - 0.5)
            time.sleep(max(0.0, due - time.monotonic()))

    def _pause(self) -> None:
        self.paused, self._stop_at, self._stop_on_call = True, None, False
        self.service.save_tracks()
        self._turn.notify_all()

    # ---- commands ----

    def payload(self) -> dict:
        """What the map page shows in its banner."""
        return {"time": self._stamp(), "speed": self.speed,
                "paused": self.paused, "scenario": self.scenario,
                "speeds": sorted({*SPEEDS, self.speed}),
                "scenarios": list(SCENARIOS)}

    def commands(self, lines) -> list[str]:
        """Carry out commands; returns all that was said, and the answers."""
        output = []
        for line in lines:
            with self._turn:
                before = len(self.radio)
                try:
                    answer = self.command(line.strip())
                except (ValueError, LookupError, TypeError) as error:
                    answer = [f"? {line}: {error}"]
                output += self.radio[before:] + (answer or [])
                if answer and answer[0].startswith("?"):
                    break  # the rest was meant for another situation
        return output

    def command(self, line) -> list[str] | None:
        verb, _, rest = line.partition(" ")
        verb, rest = verb.lower(), rest.strip()
        if verb == "help":
            return HELP.format(scenarios=", ".join(SCENARIOS),
                               parts=", ".join(PARTS)).splitlines()
        if verb == "status":
            return [f"{self._stamp()}, {self.speed:g} times real speed, "
                    + ("paused" if self.paused else "running")
                    ] + [p.describe() for p in self.pilots]
        if verb == "radio":
            return self.radio[-int(rest or 20):]
        if verb == "scenario":
            self.start(rest)
            return self._run(None)
        if verb == "speed":
            speed = float(rest)
            if not 0.1 <= speed <= 1000:
                raise ValueError("from 0.1 to 1000")
            self.speed = int(speed) if speed == int(speed) else speed
            return None
        if verb == "run":
            return self._run(None)
        if verb == "pause":
            return self._pause()
        if verb == "go":
            seconds, _, how = rest.partition(" ")
            self._run(float(seconds), stop_on_call=how != "through")
            self._turn.wait_for(lambda: self.paused)
            return None
        if verb == "wait":
            if self.paused:
                self._run(None)
            calls, end = len(self.heard), self.clock.now + float(rest)
            self._turn.wait_for(
                lambda: self.paused or self.clock.now >= end
                or self._called_by_hand(calls))
            return None
        if verb == "add":
            who, _, place = rest.partition(" at ")
            point, kt, alt = self._place(place)
            in_air = alt is not None or re.match(r"(?:final|field|gate)",
                                                 place.strip())
            if in_air:
                ctr = self.airfield.ctr
                home, _ = flights.bearing_distance(
                    *point, ctr.center_lat, ctr.center_lon)
                self.add(self._callsign(who), point, alt or 12000,
                         kt or 350, home)
            else:
                self.add(self._callsign(who), point)
            return None
        return self._pilot_command(line)

    def _run(self, seconds, stop_on_call=False) -> None:
        self._stop_at = None if seconds is None else self.clock.now + seconds
        self._stop_on_call, self.paused = stop_on_call, False
        self._turn.notify_all()

    @staticmethod
    def _callsign(text) -> str:
        found = re.fullmatch(r"([a-z]+) ?(\d)(?:-?(\d))?", text.strip(), re.I)
        if not found:
            raise ValueError(f"{text.strip()!r} is not a callsign or a command")
        return f"{found[1].capitalize()} {found[2]}-{found[3] or 1}"

    def _pilot_command(self, line) -> list[str] | None:
        found = re.match(r"([a-z]+ ?\d(?:-?\d)?)\s*(>|\w+)\s*(.*)", line,
                         re.I | re.S)
        if not found:
            raise ValueError("no such command; try help")
        callsign, verb = self._callsign(found[1]), found[2].lower()
        pilot = next((p for p in self.pilots if p.callsign == callsign), None)
        if pilot is None:
            raise ValueError(f"{callsign} is not flying")
        if verb == ">":
            agency, colon, text = found[3].partition(":")
            if not colon or not text.strip():
                raise ValueError("say it as: Colt 1-1 > tower: words")
            pilot.say(text.strip(), Controller(agency.strip().lower()))
        elif verb == "fly":
            legs = []
            for place in found[3].split(","):
                point, kt, alt = self._place(place)
                legs.append((point, kt or pilot.speed or 20,
                             pilot.alt if alt is None else alt))
            pilot.flight, pilot.by_hand = pilot.legs(legs), True
        elif verb == "do":
            if found[3] not in PARTS:
                raise ValueError("parts: " + ", ".join(PARTS))
            pilot.flight = getattr(flights, found[3])(pilot)
            pilot.level = None
            pilot.by_hand = False
        elif verb == "stop":
            pilot.flight, pilot.by_hand = None, True
        elif verb == "leave":
            self.remove([pilot])
        else:
            raise ValueError(f"{callsign} can: > fly do stop leave")
        return None

    def _place(self, text):
        """(point, knots or None, feet or None) of a place in words."""
        words = text.lower().split()
        kt = alt = None
        for unit in ("kt", "ft"):
            if unit in words:
                at = words.index(unit)
                value = float(words[at - 1])
                del words[at - 1:at + 1]
                kt, alt = (value, alt) if unit == "kt" else (kt, value)
        if "ground" in words:
            words.remove("ground")
            alt = self.airfield.elevation_ft
        kind, *rest = words or [""]
        runway = self.brain.runway

        def on_runway(along, across=0.0):
            return flights.runway_point(self.airfield, runway, along, across)
        if kind == "ramp":
            point = self.airfield.parking_areas[
                f"Ramp {' '.join(rest).capitalize()}"]
        elif kind == "gate":
            point = self.airfield.gates[rest[0].capitalize()]
        elif kind == "hold":
            point = on_runway(-0.05, 0.06 * (-1 if runway == "25" else 1))
        elif kind == "runway":
            point = on_runway(*map(float, rest))
        elif kind == "final":
            point = on_runway(-float(rest[0]))
        elif kind == "field":
            ctr = self.airfield.ctr
            point = flights.bearing_range_point(
                ctr.center_lat, ctr.center_lon, float(rest[0]), float(rest[1]))
        else:
            raise ValueError(f"unknown place {text.strip()!r}; try help")
        if not all(map(math.isfinite, point)):
            raise ValueError(f"unknown place {text.strip()!r}")
        return point, kt, alt


# ---- scenarios: each returns (pilot, flight) pairs ----

def _inbound(sim, callsign, bearing, miles, alt=12000):
    ctr = sim.airfield.ctr
    return sim.add(callsign, flights.bearing_range_point(
        ctr.center_lat, ctr.center_lon, bearing, miles), alt, 350,
        (bearing + 180) % 360)


def _parked(sim, callsign, ramp="Ramp South"):
    return sim.add(callsign, sim.airfield.parking_areas[ramp])


def _side(sim):
    """The side the arrivals come from: against the landing direction."""
    return 90 if sim.brain.runway == "25" else 270


def sop(sim):
    """One MA SOP flight, from the ramp and back to parking."""
    colt = _parked(sim, "Colt 1-1")
    return [(colt, flights.whole_flight(colt))]


def bad_radio(sim):
    """The MA SOP flight, with something misheard in every single call."""
    colt = _parked(sim, "Colt 1-1")
    flights.every_call_misheard(colt)
    return [(colt, flights.whole_flight(colt))]


def sop_north(sim):
    """The MA SOP flight, out and home over the north."""
    return _over(sim, "North", 0)


def sop_south(sim):
    """The MA SOP flight, out and home over the south."""
    return _over(sim, "South", 180)


def sop_behind(sim):
    """The MA SOP flight, home from behind the landing direction."""
    return _over(sim, None, _side(sim) + 180)


def _over(sim, gate, bearing):
    colt = _parked(sim, "Colt 1-1")
    if gate:
        sim.exits = {"Colt 1-1": gate}
    return [(colt, flights.whole_flight(colt, bearing % 360))]


def three_inbound(sim):
    """Three jets come home together, three miles apart."""
    pilots = [_inbound(sim, name, _side(sim), miles) for name, miles in
              (("Colt 1-1", 36), ("Ford 2-1", 39), ("Uzi 3-1", 42))]
    return [(p, flights.arrival(p)) for p in pilots]


def departure_and_arrival(sim):
    """One reports ready for departure while another is on final."""
    colt = _inbound(sim, "Colt 1-1", _side(sim), 30)
    ford = _parked(sim, "Ford 2-1")
    return [(colt, flights.arrival(colt)),
            (ford, flights.departure_when(
                ford, lambda: flights.on_final(colt, 2) and colt.alt < 1100))]


def go_around(sim):
    """A jet strays onto the runway while another is on short final."""
    colt = _inbound(sim, "Colt 1-1", _side(sim), 30)
    ford = _parked(sim, "Ford 2-1")
    return [(colt, flights.arrival(colt)),
            (ford, flights.stray_onto_runway(
                ford, lambda: flights.on_final(colt, 2) and colt.alt < 1100))]


def slow_to_vacate(sim):
    """The first to land stops on the runway with another one behind it."""
    colt = _inbound(sim, "Colt 1-1", _side(sim), 30)
    ford = _inbound(sim, "Ford 2-1", _side(sim), 35)
    return [(colt, flights.arrival(colt, stops_for=60)),
            (ford, flights.arrival(ford))]


def _departure(sim, flight, **how):
    """One departure whose assigned exit is the straight-out one."""
    sim.exits = {"Colt 1-1": sim.airfield.departure_gates(sim.brain.runway)[0]}
    colt = _parked(sim, "Colt 1-1")
    return [(colt, flight(colt, **how))]


def _arrival(sim, flight, bearing=None, miles=30, **how):
    colt = _inbound(sim, "Colt 1-1", _side(sim) if bearing is None else bearing,
                    miles)
    return [(colt, flight(colt, **how))]


def wrong_exit(sim):
    """Assigned the straight-out exit, but leaves over the south."""
    return _departure(sim, flights.departs, gate="South")


def climbs_too_early(sim):
    """Climbs to 5000 ft inside the zone, while still with Tower."""
    return _departure(sim, flights.departs, alt=5000)


def never_climbs(sim):
    """Reads back the climb to angels, and stays at 1400 ft."""
    return _departure(sim, flights.departs, miles=25)


def no_takeoff_clearance(sim):
    """Taxies onto the runway and takes off without asking Tower."""
    return _departure(sim, flights.departs_without_clearance)


def wrong_entry(sim):
    """Joins over the north, not the assigned entry."""
    return _arrival(sim, flights.arrives, gate="North")


def too_high(sim):
    """Reads back every descent, and arrives over the field at 12000 ft."""
    return _arrival(sim, flights.arrives, alt=12000, pattern_alt=6000)


def too_fast(sim):
    """550 knots all the way through the overhead."""
    return _arrival(sim, flights.arrives, kt=550, pattern_kt=550)


def too_low_over_mountains(sim):
    """From the north, straight down to 3000 ft over the high terrain."""
    return _arrival(sim, flights.arrives, bearing=0, miles=40, alt=3000)


def silent_arrival(sim):
    """Flies in and lands without a single call."""
    return _arrival(sim, flights.arrives_silent)


def lands_after_go_around(sim):
    """Told to go around for traffic on the runway, and lands anyway."""
    colt = _inbound(sim, "Colt 1-1", _side(sim), 30)
    ford = _parked(sim, "Ford 2-1")
    return [(colt, flights.ignores_go_around(colt)),
            (ford, flights.stray_onto_runway(
                ford, lambda: flights.on_final(colt, 2) and colt.alt < 1100))]


def _others(sim, ford_alt=20000):
    """Two enemy groups and a friendly in the area, none of them pilots."""
    ctr = sim.airfield.ctr

    def unit(name, kind, bearing, miles, alt, side, heading):
        point = flights.bearing_range_point(ctr.center_lat, ctr.center_lon,
                                            bearing, miles)
        return Aircraft(name, "", kind, *point, alt, heading, side, 0, 400)
    sim.state.ai = [unit("Bandit 1", "MiG-29S", 20, 70, 22000, 1, 200),
                    unit("Bandit 2", "MiG-29S", 20.5, 70, 22000, 1, 200),
                    unit("Bandit 3", "Su-27", 330, 95, 28000, 1, 90),
                    unit("Ford21", "F-16C_50", 100, 45, ford_alt, 2, 270),
                    unit("ARCO1 101Y (USN)", "KC135MPRS", 240, 40, 20000, 2,
                         90)]


def stingray_tasking(sim):
    """Every Stingray service in the air, and a training task flown."""
    _others(sim)
    return _departure(sim, flights.tasking)


def forgetful(sim):
    """A pilot who forgets everything and asks at every step."""
    return _departure(sim, flights.forgetful)


def slow_to_answer(sim):
    """Reads back everything half a minute late."""
    return _arrival(sim, flights.slow_to_answer, miles=36)


def rush_hour(sim):
    """Four want to leave and three come home, all at the same time."""
    leaving = [_parked(sim, name) for name in
               ("Dodge 4-1", "Enfield 5-1", "Pontiac 6-1", "Springfield 7-1")]
    return three_inbound(sim) + [
        (p, flights.later(p, 40 + 20 * i,
                          flights.departure_when(p, lambda: True)))
        for i, p in enumerate(leaving)]


def two_ship(sim):
    """A lead and a silent wingman fly together; another flight waits."""
    lead, second = _parked(sim, "Colt 1-1"), _parked(sim, "Colt 1-2")
    lead.wing = second
    ford = _inbound(sim, "Ford 2-1", _side(sim), 48)
    return [(lead, flights.whole_flight(lead)),
            (second, flights.wingman(second, lead)),
            (ford, flights.arrival(ford))]


def _formation(sim, name, ships, rolls, gap, talks=False, flight=None,
               start=None):
    """A flight of `ships`: see `flights.in_formation` for the gaps, in ticks
    of two seconds. `start(callsign)` puts each of them somewhere."""
    start = start or (lambda callsign: _parked(sim, callsign))
    lead, *wings = [start(f"{name}-{i + 1}") for i in range(ships)]
    lead.wing, lead.wings = wings[0], wings
    return [(lead, (flight or flights.lead_flight)(lead))] + [
        (wing, flights.in_formation(wing, lead, place, rolls, gap, talks))
        for place, wing in enumerate(wings, 1)]


def formation(sim):
    """Two take off, fly and land in close formation, all at the same time."""
    return _formation(sim, "Colt 1", 2, rolls=0, gap=0)


def three_ship(sim):
    """Three line up together, take off 10 seconds apart, and break 5 seconds
    apart; another flight wants to leave when they land."""
    ford = _parked(sim, "Ford 2-1")
    traffic = _formation(sim, "Colt 1", 3, rolls=5, gap=3)
    lead = traffic[0][0]
    return [*traffic, (ford, flights.departure_when(
        ford, lambda: lead.breaks > 0))]


def _ripple(sim, name, ships, ramp, sleeps=0):
    lead, *wings = [_parked(sim, f"{name}-{i + 1}", ramp)
                    for i in range(ships)]
    if ramp == "Ramp North":
        for pilot in (lead, *wings):
            pilot.from_side = -flights.south(pilot)
    for wing in wings:
        wing.queued = False
    if wings:
        lead.wing, lead.wings = wings[0], wings
    return [(lead, flights.leaves_with(lead, ramp, lambda: all(
        wing.queued for wing in wings)))] + [
        (wing, flights.ripple_takeoff(wing, lead, place,
                                      sleeps=place + 1 == sleeps))
        for place, wing in enumerate(wings, 1)]


def both_sides(sim):
    """Four from the north and two from the south at the same time. Two line up
    and the others wait on the taxiway, so nobody may go in between."""
    return (_ripple(sim, "Colt 1", 4, "Ramp North")
            + _ripple(sim, "Ford 2", 2, "Ramp South"))


def three_ship_talks(sim):
    """Three break 10 seconds apart and each reports the break and final;
    another flight comes home behind them."""
    colts = _formation(sim, "Colt 1", 3, 5, 5, talks=True,
                       flight=flights.arrival,
                       start=lambda name: _inbound(sim, name, _side(sim), 32))
    ford = _inbound(sim, "Ford 2-1", _side(sim), 40)
    colts[0][0].reports_turns = True
    return [*colts, (ford, flights.arrival(ford))]


def touch_and_go(sim):
    """A touch-and-go and then a full stop, with another one behind."""
    colt = _inbound(sim, "Colt 1-1", _side(sim), 30)
    ford = _inbound(sim, "Ford 2-1", _side(sim), 34)
    return [(colt, flights.touch_and_go(colt)), (ford, flights.arrival(ford))]


def mayday(sim):
    """An emergency on the way in, while another wants to leave."""
    colt = _inbound(sim, "Colt 1-1", _side(sim), 30)
    ford = _parked(sim, "Ford 2-1")
    return [(colt, flights.mayday(colt)),
            (ford, flights.departure_when(ford, lambda: True))]


def wind_shift(sim):
    """The runway in use changes with one on final, one ready, one inbound."""
    colt = _inbound(sim, "Colt 1-1", _side(sim), 30)
    ford = _parked(sim, "Ford 2-1")
    uzi = _inbound(sim, "Uzi 3-1", _side(sim), 60)
    other = "07" if sim.brain.runway == "25" else "25"

    def shift():
        for tick in flights.arrival(colt):
            yield
            if (not sim.wind_runway and flights.on_final(colt, 1.5)
                    and colt.alt < 1100):
                sim.wind_shift(other)
    return [(colt, shift()), (uzi, flights.arrival(uzi)),
            (ford, flights.departure_when(
                ford, lambda: flights.on_final(colt, 2) and colt.alt < 1100))]


def radar_lost(sim):
    """No positions from DCS for two minutes, with everyone in the air."""
    traffic = three_inbound(sim)
    ford = _parked(sim, "Dodge 4-1")

    def lost():
        for tick, _ in enumerate(flights.whole_flight(ford)):
            sim.state.down = 90 < tick < 150
            yield
        sim.state.down = False
    return [*traffic, (ford, lost())]


def quits_on_final(sim):
    """One leaves the server on short final, one lined up; others wait."""
    colt = _inbound(sim, "Colt 1-1", _side(sim), 30)
    ford, uzi = _parked(sim, "Ford 2-1"), _parked(sim, "Uzi 3-1")
    dodge = _inbound(sim, "Dodge 4-1", _side(sim), 40)
    return [(colt, flights.quits(colt, flights.arrival(colt),
                                 lambda: flights.on_final(colt, 1))),
            (ford, flights.quits(
                ford, flights.departure_when(ford, lambda: not colt.online),
                lambda: ford.told("line up"))),
            (uzi, flights.departure_when(uzi, lambda: not ford.online)),
            (dodge, flights.arrival(dodge))]


def _bandits(sim, bearing, miles):
    """Two enemy fighters in the air, flying towards the field."""
    ctr = sim.airfield.ctr
    sim.state.ai = [Aircraft(
        f"Bandit {i + 1}", "", "MiG-29S",
        *flights.bearing_range_point(ctr.center_lat, ctr.center_lon,
                                     bearing + i, miles),
        22000, (bearing + 180) % 360, 1, 0, 480) for i in range(2)]


def dogfight(sim):
    """An air fight on Stingray's frequency, with everything pilots shout."""
    _bandits(sim, 20, 115)
    colt = _inbound(sim, "Colt 1-1", 20, 35, 20000)
    return [(colt, flights.closing(colt, flights.dogfight(colt)))]


def strike(sim):
    """A ground attack under fire; the pilot is hit and comes home."""
    colt = _inbound(sim, "Colt 1-1", 340, 40, 20000)
    return [(colt, flights.strike(colt))]


def wrong_radio(sim):
    """Combat talk on Tower and Control, by a pilot with the wrong radio."""
    return _departure(sim, flights.wrong_radio)


# Names of aircraft that nobody flies under; the last ones as in dynamic slots.
SLOTS = ("Adder11", "Adder12", "Adder13", "Beaver21", "Dodge31", "Empress31",
         "Uzi31", "Kutaisi_F/A-18C Lot 20_2- 1", "Kutaisi_F-16CM bl.50_4- 1",
         "Kutaisi_F-14B_1- 1")


def random_combat(sim):
    """Random traffic that shouts combat talk at any moment, some mumbled."""
    traffic = random_traffic(sim)
    _bandits(sim, random.uniform(0, 360), random.uniform(60, 100))
    hunted = random.choice(traffic)[0]
    return [(pilot, flights.excited(pilot, flights.closing(pilot, flight)
                                    if pilot is hunted else flight))
            for pilot, flight in traffic]


def random_mumbled(sim):
    """Random traffic with bad radios: words are lost or misheard."""
    traffic = random_traffic(sim)
    for pilot, _ in traffic:
        flights.mumbled(pilot)
    return traffic


def random_formations(sim):
    """Random traffic with one or two flights of two to four ships, with any
    gap between their takeoffs and breaks."""
    pick = random.choice
    traffic = []
    for name in random.sample(("Hawg 8", "Viper 9"), random.randint(1, 2)):
        ships, rolls = random.randint(2, 4), random.randint(0, 6)
        gap, talks = pick((0, 2, 3, 4, 5, 8)), random.random() < 0.3
        if random.random() < 0.5:
            bearing, miles = random.uniform(60, 120), random.uniform(30, 45)
            flight = _formation(
                sim, name, ships, rolls, gap, talks, flights.arrival,
                lambda callsign: _inbound(sim, callsign, bearing, miles))
        else:
            wait = random.uniform(0, 300)
            flight = _formation(
                sim, name, ships, rolls, gap, talks,
                lambda lead: flights.later(lead, wait,
                                           flights.lead_flight(lead)))
        flight[0][0].reports_turns = talks
        traffic += flight
    return traffic + random_traffic(sim)


def _by_squawk(sim, traffic, slots=SLOTS):
    """They sit in slots with other names, and squawk who they are."""
    slots = iter(slots)
    for pilot, _ in traffic:
        pilot.unit_name = next(slots)
        pilot.squawk = transponder.code_of(pilot.callsign)
    return [(pilot, flights.later(pilot, 20, flight))
            for pilot, flight in traffic]


def squawks(sim):
    """Two in slots of Adder fly as Colt 2 by their squawk. The lead touches it
    in flight, and stays who they are; another one flies with no code."""
    ford = _parked(sim, "Ford 5-1", "Ramp North")
    colt = _by_squawk(sim, _formation(sim, "Colt 2", 2, rolls=3, gap=3))
    lead = colt[0][0]
    return [(lead, flights.touches_squawk(lead, colt[0][1], 0.02)), colt[1],
            (ford, flights.later(ford, 300, flights.whole_flight(ford)))]


def random_squawks(sim):
    """Flights and single ships in any slot, also dynamic ones, with their name
    from their squawk; some change it when it does not count any more."""
    pick, chance = random.choice, random.random
    traffic = []
    names = random.sample(("Colt 2", "Echo 2", "Savage 1", "Cheetah 4",
                           "Ford 5"), random.randint(2, 4))
    for name in names[1:]:
        if chance() < 0.4:
            pilot = _inbound(sim, f"{name}-1", random.uniform(60, 120),
                             random.uniform(30, 45))
            traffic.append((pilot, flights.arrival(pilot)))
        else:
            pilot = _parked(sim, f"{name}-1", pick(("Ramp South", "Ramp North")))
            traffic.append((pilot, flights.later(
                pilot, random.uniform(0, 300), flights.whole_flight(pilot))))
    traffic += _formation(sim, names[0], random.randint(2, 4),
                          random.randint(0, 6), pick((0, 2, 3, 5)))
    slots = random.sample(SLOTS, len(SLOTS))
    return [(pilot, flights.touches_squawk(pilot, flight, 0.01)
             if chance() < 0.3 else flight)
            for pilot, flight in _by_squawk(sim, traffic, slots)]


def random_circuits(sim):
    """One or two flights of one to three ships who touch and go, go around
    and land, with and without words, and others who come and go."""
    pick, traffic = random.choice, []
    for name in random.sample(("Hawg 8", "Viper 9"), random.randint(1, 2)):
        miles = random.uniform(28, 48)
        lead, *wings = [_inbound(sim, f"{name}-{n}", _side(sim), miles)
                        for n in range(1, random.randint(1, 3) + 1)]
        if wings:
            lead.wing, lead.wings = wings[0], wings
        endings = [pick((flights.TOUCH, flights.OVER))
                   for _ in range(random.randint(1, 3))]
        traffic.append((lead, flights.circuits(lead, endings,
                                               pick((0, 0.5, 1)))))
        gap = pick((1, 3, 5, 8))
        traffic += [(wing, flights.tags_along(
            wing, lead, gap * n, random.random() < 0.6))
            for n, wing in enumerate(wings, 1)]
    for name in random.sample(("Dodge 4-1", "Ford 5-1", "Pontiac 6-1"),
                              random.randint(0, 2)):
        if random.random() < 0.5:
            p = _inbound(sim, name, _side(sim), random.uniform(30, 60))
            traffic.append((p, flights.arrival(p)))
        else:
            p = _parked(sim, name)
            traffic.append((p, flights.later(
                p, random.uniform(0, 500),
                flights.departure_when(p, lambda: True))))
    return traffic


def random_traffic(sim):
    """Three to six flights of any kind at any time, some of them careless."""
    pick, chance = random.choice, random.random
    names = random.sample(("Colt 1-1", "Ford 2-1", "Uzi 3-1", "Dodge 4-1",
                           "Enfield 5-1", "Pontiac 6-1", "Springfield 7-1"),
                          random.randint(3, 6))
    traffic = []
    for name in names:
        wait = random.uniform(0, 400)
        if chance() < 0.5:
            pilot = _inbound(sim, name, random.uniform(0, 360),
                             random.uniform(24, 45),
                             1000 * random.randint(9, 20))
            ground = sim.brain.terrain.highest(pilot.lat, pilot.lon, 10) or 0
            pilot.alt = max(pilot.alt, ground + 2000)
            flight = (flights.arrival(pilot, stops_for=pick((0, 0, 0, 30)))
                      if chance() < 0.8 else
                      flights.arrives(pilot, alt=pick((None, 1500, 4000)),
                                      kt=pick((300, 400, 480)),
                                      gate=pick((None, "North", "South"))))
            # They all start in the air, so only the ones close by wait less.
            wait = 0
        else:
            pilot = _parked(sim, name, pick(("Ramp South", "Ramp North")))
            flight = pick((
                lambda: flights.whole_flight(pilot, random.uniform(0, 360)),
                lambda: flights.departure_when(pilot, lambda: True),
                lambda: flights.departs(pilot, gate=pick((None, "North"))),
                lambda: flights.stray_onto_runway(pilot, lambda: True)))()
        if chance() < 0.5:
            flight = flights.curious(pilot, flight)
        traffic.append((pilot, flights.later(pilot, wait, flight)))
    return traffic


SCENARIOS = {scenario.__name__: scenario for scenario in
             (sop, sop_north, sop_south, sop_behind, three_inbound, departure_and_arrival, go_around,
              slow_to_vacate, wrong_exit, climbs_too_early, never_climbs,
              no_takeoff_clearance, wrong_entry, too_high, too_fast,
              too_low_over_mountains, silent_arrival, lands_after_go_around,
              stingray_tasking, forgetful, slow_to_answer,
              rush_hour, two_ship, formation, three_ship, three_ship_talks, both_sides, touch_and_go, mayday, wind_shift, radar_lost,
              quits_on_final, dogfight, strike, wrong_radio, bad_radio,
              squawks, random_squawks, random_traffic,
              random_mumbled, random_combat, random_formations,
              random_circuits)}
SCENARIOS |= {path.stem: recorded.scenario(path)
              for path in sorted(recorded.FLIGHTS.glob("*.json"))}

# All but the random one say the same every time.
FIXED = tuple(name for name in SCENARIOS if not name.startswith("random_"))
# Flown by the MA SOP in every detail: here ATC may not correct anything.
CLEAN = ("sop", "sop_north", "sop_south", "sop_behind")


# ---- fixed transcripts: what was said, as last accepted ----

TRANSCRIPTS = recorded.FLIGHTS / "transcripts"


def repeatable(airfield, runway="25", debrief_dir=DEBRIEFS, seed=1):
    """A simulation in which chance decides the same every time."""
    random.seed(seed)
    sim = Simulation(airfield, runway, debrief_dir=debrief_dir)
    by_chance = sim.brain._pick_exit_gate
    exits = itertools.cycle((airfield.departure_gates(runway)[0],
                             "North", "South"))
    sim.brain._pick_exit_gate = lambda traffic=None: (
        sim.exits.get(sim._talking) and by_chance(traffic)) or next(exits)
    return sim


def transcript(name, airfield, debrief_dir=DEBRIEFS) -> tuple[str, list[str]]:
    """All that is said in a scenario on runway 25; and problems."""
    sim = repeatable(airfield, debrief_dir=debrief_dir)
    sim.fly_scenario(name)
    return "\n".join(sim.transcript[1:]) + "\n", sim.problems


def accepted(name) -> tuple[str, str]:
    """(notes, transcript) as accepted. Notes are the leading # lines."""
    path = TRANSCRIPTS / f"{name}.txt"
    lines = (path.read_text().splitlines(keepends=True) if path.exists()
             else [])
    notes = [line for line in lines if line.startswith("#")]
    return "".join(notes), "".join(lines[len(notes):])


def accept(name, airfield) -> None:
    """Store what is said now; prints what changed."""
    notes, before = accepted(name)
    now, problems = transcript(name, airfield)
    print(f"{name}: " + ("no change" if now == before else "changed"))
    print("".join(difflib.unified_diff(
        before.splitlines(True), now.splitlines(True), n=0)) if before else "")
    for problem in problems:
        print("PROBLEM", problem)
    TRANSCRIPTS.mkdir(parents=True, exist_ok=True)
    (TRANSCRIPTS / f"{name}.txt").write_text(notes + now)


# ---- the command line ----

def send(lines, url) -> int:
    """Give commands to a running simulator and print what it answers."""
    request = urllib.request.Request(
        f"{url}/api/simulation", json.dumps({"commands": lines}).encode(),
        {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request) as answer:
            output = json.load(answer)["output"]
    except OSError as error:
        print(f"no simulator at {url}: {error}", file=sys.stderr)
        return 1
    print("\n".join(output))
    return int(bool(output) and output[-1].startswith("?"))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("send", nargs="*", metavar="send COMMAND",
                        help="give commands to a running simulator")
    parser.add_argument("--scenario", choices=[*SCENARIOS, "all"])
    parser.add_argument("--exit", action="store_true",
                        help="fly at full speed without a map, then exit")
    parser.add_argument("--accept", action="store_true",
                        help="store the transcript of --scenario for the "
                             "tests, after you read what changed")
    parser.add_argument("--speed", type=float, default=1.0)
    parser.add_argument("--airfield", default="Kutaisi")
    parser.add_argument("--runway", default="25")
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--host", default="0.0.0.0",
                        help="LAN or VPN only, as for the bot's own map")
    parser.add_argument("--seed", type=int,
                        help="repeat the same random choices (exits, tasks)")
    args = parser.parse_args(argv)
    if args.send:
        if args.send[0] != "send" or len(args.send) < 2:
            parser.error("only `send COMMAND ...` can follow")
        return send(args.send[1:], f"http://127.0.0.1:{args.port}")
    if (args.exit or args.accept) and not args.scenario:
        parser.error("--exit and --accept need a --scenario")
    if args.scenario == "all" and not (args.exit or args.accept):
        parser.error("--scenario all needs --exit or --accept")
    if not 0.1 <= args.speed <= 1000:
        parser.error("--speed goes from 0.1 to 1000")
    if args.seed is not None:
        random.seed(args.seed)
    airfield = Airspace.load().get(args.airfield)
    if airfield is None or args.runway not in airfield.runways:
        parser.error(f"no runway {args.runway} at {args.airfield}")

    names = (list(FIXED) if args.scenario == "all" else [args.scenario])
    if args.accept:
        for name in names:
            accept(name, airfield)
        return 0

    def show(line):
        print(line, flush=True)
    os.environ.setdefault("ATC_VERSION", "simulator")
    sim = Simulation(airfield, args.runway, log=show, speed=args.speed,
                     port=None if args.exit else args.port, host=args.host)
    if args.exit:
        for name in names:
            sim.fly_scenario(name)
        sim.remove(list(sim.pilots))
        return int(bool(sim.problems))
    print(f"Simulation: http://{args.host}:{args.port}/  (send commands with: "
          "uv run simulator.py send help)", flush=True)
    # Being stopped also saves the debriefs.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    if args.scenario:
        sim.commands([f"scenario {args.scenario}"])
    try:
        sim.run_forever()
    except KeyboardInterrupt:
        sim.remove(list(sim.pilots))
    return 0


if __name__ == "__main__":
    sys.exit(main())
