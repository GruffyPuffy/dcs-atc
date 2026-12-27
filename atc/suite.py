"""The test suite: fly everything at full speed and check every word ATC says.

    uv run suite.py                    # every scenario, both runways
    uv run suite.py sop wrong_exit     # only these
    uv run suite.py --random 200       # and 200 flights of random traffic
    uv run suite.py --seed 17 --show   # one of those again, with its radio log
    uv run suite.py --accept sop       # store what is said now, after reading it

It checks three things:

* the *transcript*: runway 25 is said word for word as last accepted;
* the *safety rules* below, which hold in every flight, whoever flies it;
* the *clean* flights: a pilot who does all by the MA SOP hears no "say
  again", no correction and no question, and ends parked.

It uses all processor cores and shares nothing with a running bot.
"""

from __future__ import annotations

import argparse
import contextlib
import difflib
import multiprocessing
import os
import random
import re
import sys
import tempfile
import time
from collections import Counter, defaultdict
from pathlib import Path

import flights
import simulator
from airspace import Airspace, bearing_distance
from airtime import Call, on_the_air
from brain import Controller, Phase
from monitor import TICK_S

RUNWAYS = ("25", "07")
SHOW = False  # print where everyone is when a rule is broken
_CLEARANCE = re.compile(
    r"(?<!already )\bcleared (?:to land|for takeoff)|\bline up and wait"
    r"|\bcleared touch and go")
_ENDS_CLEARANCE = re.compile(
    r"\bgo around|\brejoin\b|contact (?:\w+ )?(?:Ground|Control)|hold short"
    r"|cancelled|state reset")
_NOT_CLEAN = re.compile(
    r"say again|negative|confirm your position|read back|go around|unable"
    r"|warning|without clearance|did not|state your|further readback", re.I)
SHORT_FINAL_NM = 1.5
URGENT_LATE_S = 8.0  # the longest a warning may wait for a free channel
# Three or four of a split flight can be sent around in the same moment, each
# with a call of their own. It is still before the runway, a mile out.
URGENT_LATE_FORMATIONS_S = 14.0
SAFE_FT = 300  # the least height above the ground on a cleared altitude


class Rules:
    """Watches one simulation, and notes every rule that ATC breaks.

    It judges by what was said and where the aircraft are, never by what the
    bot believes, so that a wrong belief shows.
    """

    def __init__(self, sim, clean=False, show=False):
        self.sim, self.clean, self.show = sim, clean, show
        self.broken: list[str] = []
        self.cleared: dict[str, tuple[str, float]] = {}
        self.rolled: set[str] = set()  # used the runway they were given
        self.on_final: set[str] = set()  # came down the final for it
        self.sent_around: dict[str, float] = {}
        self.said: dict[tuple, list[float]] = defaultdict(list)
        self.warned: dict[str, float] = {}  # of terrain
        self.by_radar: dict[str, tuple[int, Controller]] = {}
        self.calls: list[Call] = []  # everything said, for the airtime
        sim.on_heard, sim.on_tick = self.heard, self.tick
        sim.on_said = lambda pilot, text, controller: self.calls.append(Call(
            sim.clock.now, controller.value, text, pilot=pilot.callsign))

    def fail(self, rule) -> None:
        self.broken.append(f"{self.sim.transcript[-1][:5]} {rule}")
        if self.show:
            print("RULE", self.broken[-1])
            for pilot in self.sim.pilots:
                print("    ", pilot.describe())

    # ---- where the others are ----

    def _others(self, callsign):
        same = self.sim.brain._same_flight
        return [p for p in self.sim.pilots if p.online
                and p.callsign != callsign and not same(p.callsign, callsign)]

    def _on_runway(self, p) -> bool:
        field = self.sim.airfield
        return field.runway_occupied([p.unit()], exclude=None,
                                     max_alt_ft_agl=100.0)

    def _short_final(self, p) -> bool:
        field = self.sim.airfield
        miles = bearing_distance(p.lat, p.lon, *p.runway(0))[1]
        above = p.alt - field.elevation_ft
        return (100 < above < 500 * miles + 300 and miles < SHORT_FINAL_NM
                and field.is_established_final(p.lat, p.lon, p.heading,
                                               self.sim.brain.runway))

    def _flew_over(self, p) -> bool:
        """Past the middle of the runway and in the air: that was it."""
        return (p.alt - self.sim.airfield.elevation_ft > 200
                and flights._along(p) > 0.7)

    # ---- the rules ----

    def heard(self, heard) -> None:
        now, text = self.sim.clock.now, heard.text
        who = heard.callsign
        self.calls.append(Call(
            now, heard.agency.value, text, to=who, answer=heard.tick is None,
            emergency=heard.policy == "emergency", gap=heard.wait))
        pilot = next((p for p in self.sim.pilots if p.callsign == who), None)
        if pilot is None:
            return
        short = who.rsplit("-", 1)[0]
        if short.lower() not in text.lower():
            self.fail(f"{who} got a call without their callsign: {text!r}")
        if _ENDS_CLEARANCE.search(text):
            self.cleared.pop(who, None)
        if "terrain ahead" in text:
            self.warned[who] = now
        if "rejoin" in text:  # they said so themselves
            self.sent_around[next((p.callsign for p in self.sim.pilots
                                   if text.startswith(p.callsign)), who)] = now
        if "go around" in text:
            self.sent_around[who] = now
            if "-ship " in text:  # and those on the wing go with the lead
                for p in self.sim.pilots:
                    if (self.sim.brain._same_flight(p.callsign, who)
                            and bearing_distance(p.lat, p.lon, pilot.lat,
                                                 pilot.lon)[1] < 0.5):
                        self.sent_around[p.callsign] = now
        clearance = _CLEARANCE.search(text)
        if clearance:
            self._runway_is_theirs(pilot, clearance[0])
            self.cleared[who] = clearance[0], now
            self.rolled.discard(who)
            self.on_final.discard(who)
        # Nobody is asked to be on two frequencies.
        if heard.tick is not None:
            tick, agency = self.by_radar.get(who, (None, None))
            if tick == heard.tick and agency != heard.agency:
                self.fail(f"{agency.value} and {heard.agency.value} call "
                          f"{who} at the same moment")
            self.by_radar[who] = heard.tick, heard.agency
        # Nor told the same thing over and over.
        times = self.said[who, text]
        times.append(now)
        if heard.tick is not None and len(
                [t for t in times if now - t < 180]) == 4:
            self.fail(f"{who} hears 4 times in 3 minutes: {text!r}")
        if self.clean and _NOT_CLEAN.search(text):
            self.fail(f"not clean: {text!r}")

    def _runway_is_theirs(self, pilot, clearance) -> None:
        self._expire_clearances()
        for other in self._others(pilot.callsign):
            name = other.callsign
            what = f"{pilot.callsign} {clearance!r} while {name}"
            if self._on_runway(other):
                self.fail(f"{what} is on the runway")
            elif name in self.cleared:
                self.fail(f"{what} was told {self.cleared[name][0]!r}")
            elif (not re.search("land|touch", clearance)
                  and self._short_final(other)
                  and self.sim.clock.now - self.sent_around.get(name, 0) > 60):
                self.fail(f"{what} is on short final")

    def _expire_clearances(self) -> None:
        flying = {p.callsign: p for p in self.sim.pilots if p.online}
        for who, (clearance, since) in list(self.cleared.items()):
            pilot = flying.get(who)
            on_runway = pilot is not None and self._on_runway(pilot)
            if on_runway:
                self.rolled.add(who)
            if pilot is not None and self._short_final(pilot):
                self.on_final.add(who)
            if (pilot is None or who in self.rolled and not on_runway
                    or who in self.on_final and self._flew_over(pilot)
                    or self.sim.clock.now - since > 600):
                del self.cleared[who]

    def tick(self) -> None:
        self._expire_clearances()
        for pilot in self.sim.pilots:
            # `closest` counts only while the pilot flies what ATC cleared.
            if (pilot.closest < SAFE_FT and self.sim.clock.now
                    - self.warned.get(pilot.callsign, 0) > 60):
                self.fail(f"{pilot.callsign} is {pilot.closest:.0f} ft above "
                          "the ground on the altitude ATC cleared")
                self.warned[pilot.callsign] = self.sim.clock.now
            pilot.closest = 99999.0

    def _airtime(self) -> None:
        """With everyone taking turns on the radio: is a warning in time, and
        does no older clearance follow it?"""
        atc = [call for call in on_the_air(self.calls) if not call.pilot]
        latest = (URGENT_LATE_FORMATIONS_S
                  if getattr(self.sim, "scenario", "") in (
                      "random_formations", "random_circuits")
                  else URGENT_LATE_S)
        for urgent in (call for call in atc if call.emergency):
            minutes, seconds = divmod(
                int(urgent.at - self.sim._started), 60)
            when = f"{minutes:02}:{seconds:02}"
            if urgent.late > latest:
                self.broken.append(f"{when} {urgent.late:.0f} s late on the "
                                   f"air: {urgent.text!r}")
            self.broken += [
                f"{when} on the air after {urgent.text!r}: {old.text!r}"
                for old in atc if old.to == urgent.to
                and old.at < urgent.at and old.started > urgent.started
                and _CLEARANCE.search(old.text)]

    def end(self) -> list[str]:
        self._airtime()
        self.broken += [f"PROBLEM {p}" for p in self.sim.problems]
        for pilot in self.sim.pilots:
            state = self.sim.brain.pilots.get(pilot.callsign)
            if pilot.stopped and state and state.phase in (
                    Phase.INBOUND, Phase.LANDING):
                self.broken.append(f"{pilot.callsign} landed, and Tower does "
                                   "not know it")
        if self.clean:
            for pilot in self.sim.pilots:
                ramp = self.sim.airfield.nearest_parking_area(
                    pilot.lat, pilot.lon, max_distance_nm=0.3)
                if not ramp:
                    self.broken.append(f"{pilot.callsign} did not get home")
        return self.broken


# ---- flying them ----

def _airfield():
    return Airspace.load().get("Kutaisi")


def fly(job):
    """One flight of the suite: (name, runway, seed) -> what came of it."""
    name, runway, seed = job
    began = time.perf_counter()
    with tempfile.TemporaryDirectory() as debriefs:
        sim, rules = _prepare(name, runway, seed, Path(debriefs))
        sim.fly_scenario(name)
        broken = rules.end()
        simulated = sim.clock.now - sim._started
    said = "\n".join(sim.transcript[1:]) + "\n"
    if runway == "25" and seed is None and name in simulator.FIXED:
        accepted = simulator.accepted(name)[1]
        if said != accepted:
            broken = [*broken, "says something else than accepted"]
    return (job, broken, said, simulated, len(sim.heard),
            time.perf_counter() - began)


def _prepare(name, runway, seed, debriefs):
    sim = simulator.repeatable(_airfield(), runway, debriefs,
                               1 if seed is None else seed)
    return sim, Rules(sim, name in simulator.CLEAN, SHOW)


def run(jobs, cores=None):
    """Fly many at once, each in a process of its own."""
    cores = cores or max(1, (os.cpu_count() or 2) - 2)
    if len(jobs) == 1 or cores == 1:
        yield from map(fly, jobs)
        return
    with multiprocessing.get_context("spawn").Pool(
            min(cores, len(jobs))) as pool:
        yield from pool.imap(fly, jobs)


def jobs_for(names, runways=RUNWAYS):
    # A recorded flight belongs to the runway of its day.
    return [(name, runway, None) for name in names for runway in runways
            if not (name.startswith("real_") and runway != runways[0])]


def random_jobs(seeds, runway=None):
    """Random traffic; every third with bad radios, every third in a fight.
    And for every fourth seed one more flight, with formations in it,
    for another fourth with callsigns by squawk, and for another with
    touch-and-goes and go-arounds."""
    kinds = ("random_mumbled", "random_traffic", "random_combat")
    return [(kinds[seed % 3],
             runway or RUNWAYS[seed % 2], seed) for seed in seeds] + [
        ("random_formations", runway or RUNWAYS[seed // 4 % 2], seed)
        for seed in seeds if seed % 4 == 0] + [
        ("random_squawks", runway or RUNWAYS[seed // 4 % 2], seed)
        for seed in seeds if seed % 4 == 1] + [
        ("random_circuits", runway or RUNWAYS[seed // 4 % 2], seed)
        for seed in seeds if seed % 4 == 2]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("names", nargs="*", metavar="SCENARIO")
    parser.add_argument("--random", type=int, default=0, metavar="N",
                        help="also fly N times random traffic")
    parser.add_argument("--seed", type=int,
                        help="fly only this one of the random flights; with\n"
                             "--random N: these N, from this one on")
    parser.add_argument("--runway", choices=RUNWAYS)
    parser.add_argument("--accept", action="store_true")
    parser.add_argument("--show", action="store_true",
                        help="print the radio log of every flight")
    args = parser.parse_args(argv)
    global SHOW
    SHOW = args.show
    unknown = set(args.names) - set(simulator.FIXED)
    if unknown:
        parser.error(f"no scenario {', '.join(sorted(unknown))}; there are "
                     + ", ".join(simulator.FIXED))
    if args.accept:
        for name in args.names or simulator.FIXED:
            simulator.accept(name, _airfield())
        return 0
    runways = (args.runway,) if args.runway else RUNWAYS
    jobs = [] if args.seed is not None else jobs_for(
        args.names or simulator.FIXED,
        runways)
    first = 1 if args.seed is None else args.seed
    count = max(args.random, args.seed is not None)
    jobs += random_jobs(range(first, first + count), args.runway)
    began, bad, minutes, calls = time.perf_counter(), 0, 0.0, 0
    kinds: Counter = Counter()
    for (name, runway, seed), broken, said, simulated, count, _ in run(jobs):
        minutes, calls = minutes + simulated / 60, calls + count
        title = f"{name} {runway}" + (f" --seed {seed}" if seed else "")
        if broken or seed is None:
            print(f"{'FAIL' if broken else 'ok  '} {title}")
        bad += bool(broken)
        for line in broken:
            print(f"       {line}")
            kinds[re.sub(r"\b[A-Z][a-z]+ \d-\d\b|^\d+:\d+ ", "·", line)] += 1
        if any("accepted" in line for line in broken):
            print("".join("       " + line for line in difflib.unified_diff(
                simulator.accepted(name)[1].splitlines(True),
                said.splitlines(True), "accepted", "now", n=0)))
        if args.show:
            print(said)
    if len(kinds) > 5:
        print("\nMost common:")
        for kind, count in kinds.most_common(12):
            print(f"  {count:4} {kind[:150]}")
    print(f"\n{len(jobs) - bad} of {len(jobs)} flights good. "
          f"{minutes / 60:.1f} hours flown and {calls} ATC calls checked in "
          f"{time.perf_counter() - began:.1f} s.")
    return int(bool(bad))


if __name__ == "__main__":
    with contextlib.suppress(BrokenPipeError):
        sys.exit(main())
