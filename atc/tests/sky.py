"""A simulated sky for the radar monitor: aircraft that move, pilots that talk.

`Sky` runs the real `Monitor` and `AtcBrain` on a fake clock, state client and
radio. Each pilot is a generator that flies and talks; one `yield` is one
2-second tick:

    def flight(p):
        yield from p.go(p.runway(-3), alt=1500, kt=250)
        p.say("Tower, Colt 1, on final", T)

    sky.run(flight(colt), other_flight(ford))
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from types import SimpleNamespace

import brain as brain_module
import monitor as monitor_module
from airspace import bearing_distance
from brain import Controller
from ctr import CtrTracker
from monitor import TICK_S, Monitor
from scenario import Scenario, _bearing_range_point, _runway_point
from state_client import Aircraft
from test_main_flow import _new_flight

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


class FakeState:
    """The DCS bridge: serves live positions, can be down."""

    def __init__(self, sky):
        self.sky, self.down, self.messages = sky, False, []
        self.ai: list[Aircraft] = []

    def aircraft(self):
        if self.down:
            raise OSError("bridge down")
        return [pilot.unit() for pilot in self.sky.pilots if pilot.online]

    def all_units(self):
        return self.aircraft() + self.ai

    def message(self, text, player="", duration=8.0, mission=False):
        self.messages.append((player, text))
        return True


class Pilot(Scenario):
    """One aircraft and the voice of its pilot."""

    def __init__(self, sky, callsign, player, unit_name):
        super().__init__(sky.airfield, sky.brain, callsign=callsign,
                         speaker=player, traffic=sky.traffic)
        self.sky, self.unit_name, self.online = sky, unit_name, True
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
        last = next((h.text for h in reversed(self.sky.heard)
                     if h.callsign == self.callsign), "")
        return words in last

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
        raise AssertionError(f"{self.callsign} waited too long")

    def go(self, point, kt, alt=None, until=None):
        """Straight to `point`, climbing or descending 6000 ft a minute.

        Without `alt`, flies the altitude Control last cleared; "when clear of
        high terrain" is flown as a pilot would, never within 500 ft of it.
        """
        self.speed = kt
        while True:
            heading, left = bearing_distance(self.lat, self.lon, *point)
            step = kt * TICK_S / 3600
            if left > 0.001:
                self.heading = heading
            if left <= step:
                self.lat, self.lon = point
            else:
                self.lat, self.lon = _bearing_range_point(
                    self.lat, self.lon, heading, step)
            target = self.cleared if alt is None else alt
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


class Sky:
    def __init__(self, airfield, monkeypatch, runway="25", names=("Colt 1",)):
        first = _new_flight(airfield, runway)
        self.airfield, self.brain = first.airfield, first.brain
        self.now, self.ticks = 1000.0, 0
        clock = SimpleNamespace(monotonic=lambda: self.now,
                                time=lambda: self.now)
        monkeypatch.setattr(brain_module, "time", clock)
        monkeypatch.setattr(monitor_module, "time", clock)
        self.traffic: list = []
        self.heard: list[Heard] = []
        self.log: list[str] = []
        self.private: list[tuple[str, str]] = []
        self.pilots: list[Pilot] = []
        self.state = FakeState(self)
        self.monitor = Monitor(
            brain=self.brain, lock=threading.RLock(), state=self.state,
            airfield=self.airfield, tracker=CtrTracker(self.airfield),
            log=self.log.append, speak=self.speak,
            speak_to_pilot=self.speak_to_pilot, freq_for=lambda role: role,
            working_controller=self.brain.working_controller,
            play_wav=None,
            trainer_info_to_player=lambda *a: self.private.append(a),
            radio_setup_lines=lambda: ["radio setup"])
        for name in names:
            player = "Pilot" if name == "Colt 1" else name
            self.pilots.append(Pilot(self, f"{name}-1", player,
                                     name.replace(" ", "") + "1"))

    # ---- what atc_bot hands to the monitor ----

    def speak(self, text, freq=Controller.TOWER, controller=None, callsign="",
              radio_policy="normal", radio_wait=2.0):
        assert freq == controller, f"{controller} on the wrong frequency"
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
        self.now += TICK_S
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
