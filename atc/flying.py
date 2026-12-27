"""Simulated aircraft that fly and talk, for the tests and the simulator.

`Sky` runs the real `Monitor` and `AtcBrain` on a simulated clock, with fake
positions in place of the DCS bridge and a list in place of the radio. Each
pilot is a generator that flies and talks; one `yield` is one 2-second tick:

    def flight(p):
        yield from p.go(p.runway(-3), alt=1500, kt=250)
        p.say("Tower, Colt 1, on final", T)

    sky.run(flight(colt), other_flight(ford))

Whole flights are in `flights.py`.
"""

from __future__ import annotations

import copy
import re
import threading
import time as real_time
from dataclasses import dataclass

import brain as brain_module
import monitor as monitor_module
from airspace import bearing_distance
from brain import AtcBrain, Controller, Phraseology
from callsigns import CallsignRegistry
from ctr import CtrTracker
from monitor import TICK_S, Monitor
from scenario import Scenario, _bearing_range_point, _runway_point
from squawk_names import SquawkNames
from state_client import Aircraft, each_once

SPOKEN_S = 4.0  # how long every transmission takes


@dataclass
class Heard:
    """One transmission. `tick` is None for the answer to a pilot's call."""

    tick: int | None
    callsign: str
    agency: Controller
    text: str
    policy: str = ""
    wait: float = 0.0
    aside: bool = False  # the answer to a question, not an instruction


class Clock:
    """Simulated time. Stands in for the `time` module in the bot's modules."""

    def __init__(self, now: float = 1000.0):
        self.now = now

    def time(self) -> float:
        return self.now

    monotonic = time

    def localtime(self, when=None):
        return real_time.localtime(self.now if when is None else when)

    def strftime(self, form, when=None) -> str:
        return real_time.strftime(form, when or self.localtime())

    def run(self, setattr=setattr) -> None:
        """Let the brain and the radar monitor live in this time."""
        for module in (brain_module, monitor_module):
            setattr(module, "time", self)


class FakeState:
    """The DCS bridge: serves live positions, can be down."""

    def __init__(self, sky):
        self.sky, self.down, self.messages = sky, False, []
        self.ai: list[Aircraft] = []
        self.names = SquawkNames()
        self.names.squawk_of = lambda player: next(
            ({"code": pilot.squawk, "status": "on" if pilot.squawk else "off"}
             for pilot in sky.pilots if pilot.speaker == player
             and pilot.squawk is not None), None)

    def aircraft(self, slots=False):
        if self.down:
            raise OSError("bridge down")
        units = [pilot.unit() for pilot in self.sky.pilots if pilot.online]
        units = each_once(units + units)  # as DCS does for players in one group
        return units if slots else self.names.renamed(units)

    def all_units(self):
        return self.aircraft() + self.ai

    def message(self, text, player="", duration=8.0, mission=False):
        self.messages.append((player, text))
        return True


class Pilot(Scenario):
    """One aircraft and the voice of its pilot."""

    turn_deg = 180.0  # how far it turns in one tick in the air, at most
    # "In the break", "turning final": without them, radar gives the landing
    # clearance.
    reports_turns = False

    def __init__(self, sky, callsign, player, unit_name):
        super().__init__(sky.airfield, sky.brain, callsign=callsign,
                         speaker=player, traffic=sky.traffic)
        self.sky, self.unit_name, self.online = sky, unit_name, True
        self.squawk: str | None = None  # the code they set; None: not on SRS
        self.wing = None  # the wingman, for the lead of a flight
        self.wings = []  # all of them, in a flight of `simulator._formation`
        self.breaks = 0  # overhead breaks flown
        self.queued = True  # a wingman: at the runway behind the lead
        self.from_side = 0  # which side of the runway to wait; 0: the usual
        self.landing_read_back = False
        self.stopped = False  # landed for good, in `flights.rounds`
        self.cleared, self.when_clear = 0.0, False
        self.closest = 99999.0  # least height above the ground, while obeying
        self.park("Ramp South").set_alt(sky.airfield.elevation_ft)

    def unit(self) -> Aircraft:
        return Aircraft(callsign=self.unit_name, player=self.speaker,
                        type="FA-18C_hornet", lat=self.lat, lon=self.lon,
                        alt_ft=self.alt, heading=self.heading, coalition=2,
                        category=0, speed_kt=self.speed)

    # ---- the radio ----

    def say(self, text, controller):
        self.sky.refresh_traffic()
        reply = super().say(text, controller)
        if reply:
            self.sky.heard.append(Heard(None, self.callsign, controller, reply))
            self.sky.on_air(self.callsign, reply)
        return reply

    def hear(self, text):
        """Note the altitude Control gave, for `go(alt=None)`."""
        told = re.search(r"(?:maintain|descend to) (\d+) feet", text)
        if told:
            self.cleared = float(told[1])
            self.when_clear = "when clear" in text

    def heard(self):
        """The unprompted calls this pilot got, in order."""
        return [(h.agency, h.text) for h in self.sky.heard
                if h.tick is not None and h.callsign == self.callsign]

    def told(self, words):
        """True if the last call this pilot heard contains `words`."""
        return words in self.last_heard()

    def last_heard(self):
        return next((h.text for h in reversed(self.sky.heard)
                     if h.callsign == self.callsign and not h.aside), "")

    # ---- flying: every yield is one tick ----

    def runway(self, along, across=0.0):
        return _runway_point(self.airfield, self.brain.runway, along, across)

    def gate(self, name):
        return self.airfield.gates[name.split()[-1]]

    def from_field(self, bearing, miles):
        ctr = self.airfield.ctr
        return _bearing_range_point(ctr.center_lat, ctr.center_lon, bearing,
                                    miles)

    def to_gate(self, name):
        """Bearing and distance of a gate from the field."""
        ctr = self.airfield.ctr
        return bearing_distance(ctr.center_lat, ctr.center_lon,
                                *self.gate(name))

    def climb(self):
        return self.brain._pilot(self.callsign).climb_issued

    def angels(self):
        """The climb level Control assigned."""
        return self.brain._pilot(self.callsign).departure_climb_angels

    def wait(self, ticks=1):
        for _ in range(ticks):
            yield

    def until(self, condition, limit=60):
        for _ in range(limit):
            if condition():
                return
            yield
        raise AssertionError(f"{self.callsign} waited too long; last heard: "
                             f"{self.last_heard()!r}")

    def go(self, point, kt, alt=None, until=None):
        """Straight to `point`, climbing or descending 6000 ft a minute.

        Without `alt`, flies the altitude Control last cleared; "when clear of
        high terrain" is flown as a pilot would, never within 500 ft of it.
        """
        self.speed = kt
        while True:
            heading, left = bearing_distance(self.lat, self.lon, *point)
            step = kt * TICK_S / 3600
            if self.alt > self.airfield.elevation_ft + 300 and left > step:
                turn = (heading - self.heading + 180) % 360 - 180
                if abs(turn) > 90 and left < 115 / self.turn_deg * step:
                    return  # flown past it; it cannot be hit any more
                heading = (self.heading
                           + max(-self.turn_deg, min(self.turn_deg, turn))) % 360
            if left > 0.001:
                self.heading = heading
            if left <= step:
                self.lat, self.lon = point
            else:
                self.lat, self.lon = _bearing_range_point(
                    self.lat, self.lon, heading, step)
            # Not told an altitude: stay where you are.
            target = (self.cleared or self.alt) if alt is None else alt
            rate = 200.0
            self.alt += max(-rate, min(rate, target - self.alt))
            if alt is None:
                ground = self.brain.terrain.highest(self.lat, self.lon, 0.3)
                if self.when_clear:
                    self.alt = max(self.alt, ground + 500)
                self.closest = min(self.closest, self.alt - ground)
            yield
            if left <= step or (until is not None and until()):
                return


def new_brain(airfield, runway="25", callsigns=None):
    """A brain as the bot builds it, with its own copy of the airfield."""
    airfield = copy.copy(airfield)
    airfield.set_active_runway(runway)
    brain = AtcBrain(
        tower=airfield.tower, runway=runway, phraseology=Phraseology.load(),
        callsigns=callsigns or CallsignRegistry(), ground=airfield.ground,
        control=airfield.control, stingray=airfield.stingray,
        gates=list(airfield.gates), gate_locator=airfield.nearest_gate,
        airfield=airfield)
    brain.set_bullseye(42.05, 42.40)
    return brain


class Sky:
    """The bot's brain and radar, and the pilots they talk to.

    The clock must already be running (`Clock.run`).
    """

    def __init__(self, brain, clock, *, lock=None, map_service=None,
                 freq_for=lambda role: role):
        self.brain, self.airfield = brain, brain.airfield
        self.clock, self.ticks = clock, 0
        self.lock = lock or threading.RLock()
        self.traffic: list = []
        self.heard: list[Heard] = []
        self.log: list[str] = []
        self.private: list[tuple[str, str]] = []
        self.pilots: list[Pilot] = []
        self.state = FakeState(self)
        self.monitor = Monitor(
            brain=self.brain, lock=self.lock, state=self.state,
            airfield=self.airfield, tracker=CtrTracker(self.airfield),
            log=self.log.append, speak=self.speak,
            speak_to_pilot=self.speak_to_pilot, freq_for=freq_for,
            working_controller=self.brain.working_controller,
            play_wav=None,
            trainer_info_to_player=lambda *a: self.private.append(a),
            radio_setup_lines=lambda: ["radio setup"],
            map_service=map_service)

    # ---- what atc_bot hands to the monitor ----

    def bulls(self, unit) -> str:
        """A bullseye position as the pilot reads it off the instruments."""
        bearing, miles = bearing_distance(*self.brain.bullseye, unit.lat,
                                          unit.lon)
        bearing = round(bearing + self.brain.cockpit_bearing_offset_deg) % 360
        return f"{bearing:03} for {miles:.0f}"

    def speak(self, text, freq=None, controller=None, callsign="",
              radio_policy="normal", radio_wait=2.0):
        freq_for = self.monitor.freq_for
        assert (freq or freq_for(Controller.TOWER)) == freq_for(controller), (
            f"{controller} on the wrong frequency")
        self.heard.append(Heard(self.ticks, callsign, controller, text,
                                radio_policy, radio_wait))
        self.on_air(callsign, text)

    def speak_to_pilot(self, callsign, text, radio_policy="normal",
                       radio_wait=2.0):
        role = self.brain.working_controller(callsign)
        self.speak(text, freq=role, controller=role, callsign=callsign,
                   radio_policy=radio_policy, radio_wait=radio_wait)

    def on_air(self, callsign, text):
        self.brain.remember_transmission(callsign, text)
        self.brain.mark_transmission_spoken(callsign, text, SPOKEN_S)
        for pilot in self.pilots:
            if pilot.callsign == callsign:
                pilot.hear(text)

    # ---- time ----

    def refresh_traffic(self):
        self.traffic[:] = [] if self.state.down else self.state.all_units()

    def tick(self):
        self.clock.now += TICK_S
        self.ticks += 1
        self.monitor.tick()

    def run(self, *flights):
        """Fly all pilots side by side until every script has ended."""
        flights = list(flights)
        while flights:
            for flight in list(flights):
                try:
                    next(flight)
                except StopIteration:
                    flights.remove(flight)
            if flights:
                self.tick()
