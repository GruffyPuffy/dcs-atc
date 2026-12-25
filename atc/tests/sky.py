"""The simulated sky of `flying.py`, set up for one test."""

from __future__ import annotations

from callsigns import CallsignRegistry
from flying import Clock, Pilot, new_brain
from flying import Sky as _Sky


class Sky(_Sky):
    def __init__(self, airfield, monkeypatch, runway="25", names=("Colt 1",)):
        clock = Clock()
        clock.run(monkeypatch.setattr)
        brain = new_brain(airfield, runway, CallsignRegistry(["Colt", "Ford"]))
        brain.remember_speaker("Pilot", "Colt 1-1")
        super().__init__(brain, clock)
        for name in names:
            player = "Pilot" if name == "Colt 1" else name
            self.pilots.append(Pilot(self, f"{name}-1", player,
                                     name.replace(" ", "") + "1"))
