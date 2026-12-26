"""The squawk of a parked pilot is their callsign, whatever slot they took.

DCS tells the name of the slot ("Adder11"). When the pilot squawks the code of
another callsign in the MA lineup (`transponder.py`), `SquawkNames` lets the bot
see that name instead ("Colt21"). It is one place, in front of everything that
reads the aircraft, and for the bot it is as if the pilot took the other slot.

The callsign is free until the taxi clearance and fixed after it. No code, or
one that is not in the list, changes nothing.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

import transponder
from state_client import slot_callsign

STEADY_S = 5.0  # dials pass the codes of others
# SRS still tells the code of the last aircraft for a moment in the next one.
JOINED_S = 10.0
PARKED_KT = 3.0


@dataclass
class _Watch:
    """One player in one aircraft."""

    slot: str  # what DCS calls the aircraft
    joined: float
    listed: str = ""  # the callsign of their code
    code: str = ""
    since: float = 0.0
    told: bool = False  # that this code does not count
    parked: bool = False  # ever seen on the ground
    given: str = ""  # the callsign they have by their code
    taken: bool = False  # somebody had the name of this slot already


@dataclass
class Notice:
    """Something to tell a pilot. `kind`: "new", "locked" or "in use"."""

    kind: str
    player: str
    old: str
    new: str
    code: str = ""
    on_radio: bool = False  # parked, and Ground knows them already

    def text(self) -> str:
        """For the screen of the pilot."""
        own = transponder.code_of(self.old)
        back = f"Set {own}" if own else "Set your own code"
        if self.kind == "locked":
            return (f"Your squawk is {self.code} ({self.new}). You can't change "
                    f"callsign after taxi.\nYou are still {self.old}. {back} again.")
        if self.kind == "in use":
            return (f"{self.new} is in use by another aircraft.\n" + (
                f"You are still {self.old}. {back}." if self.old else
                "Set your own squawk, or tell Ground your callsign."))
        return f"NEW CALLSIGN: {self.new} (squawk {self.code})" + (
            f"\nYou were {self.old}. Not right? {back} before taxi."
            if self.old else "")


class SquawkNames:
    def __init__(self):
        # The transponder of a player: {"code", "status"}, or None if unknown.
        self.squawk_of = lambda player: None
        self._watched: dict[str, _Watch] = {}

    def renamed(self, units: list) -> list:
        """The aircraft with the names the bot must see."""
        return [self._renamed(unit) if unit.player else unit for unit in units]

    def _renamed(self, unit):
        watch = self._watched.get(unit.player)
        if watch is None or watch.slot != unit.callsign:
            return unit
        if watch.given:
            return replace(unit, callsign=_as_slot(watch.given))
        if watch.taken:  # no callsign can be read from this
            return replace(unit, callsign=f"{unit.callsign} (in use)")
        return unit

    def update(self, units: list, brain, now: float) -> list[Notice]:
        """Look at the codes; `units` are those of DCS, with the slot names.

        What changed is in the next `renamed`. Call with the lock of the brain.
        """
        players = {unit.player: unit for unit in units if unit.player}
        for player in self._watched.keys() - players.keys():
            del self._watched[player]
        notices = []
        for player, unit in players.items():
            watch = self._watched.get(player)
            if watch is None or watch.slot != unit.callsign:
                watch = self._watched[player] = _Watch(unit.callsign, now)
                name = slot_callsign(unit.callsign)
                if name and any(other.given == name for one, other
                                in self._watched.items() if one != player):
                    watch.taken = True
                    notices.append(Notice("in use", player, "", name))
            watch.parked = watch.parked or unit.speed_kt < PARKED_KT
            squawk = self.squawk_of(player) or {}
            code = squawk.get("code", "") if squawk.get("status") != "off" else ""
            if code != watch.code:
                watch.code, watch.since, watch.told = code, now, False
                watch.listed = transponder.listed_callsign(code)

        names = {player: brain._unit_callsign(self._renamed(unit))
                 for player, unit in players.items()}
        wanting = {
            player: watch for player, watch in self._watched.items()
            if watch.listed and watch.listed != names[player]
            and now - max(watch.since, watch.joined + JOINED_S - STEADY_S)
            >= STEADY_S}
        moving = {player: watch for player, watch in wanting.items()
                  if self._may_change(brain, players[player], watch,
                                      names[player])}
        # Two who swap both move; a name that somebody keeps is not free.
        while blocked := [
                player for player, watch in moving.items() if any(
                    other != player and (
                        name == watch.listed and other not in moving
                        or other in moving and moving[other].listed == watch.listed
                        and (moving[other].since, other) < (watch.since, player))
                    for other, name in names.items())]:
            for player in blocked:
                del moving[player]
        for player, watch in wanting.items():
            old, on_radio = names[player], self._known_to_ground(
                brain, players[player], names[player])
            if player in moving:
                notices.append(Notice("new", player, old, watch.listed,
                                      watch.code, on_radio))
            elif not watch.told:
                watch.told = True
                may = self._may_change(brain, players[player], watch, old)
                notices.append(Notice("in use" if may else "locked", player, old,
                                      watch.listed, watch.code, may and on_radio))
        for watch in moving.values():
            own = slot_callsign(watch.slot) == watch.listed and not watch.taken
            watch.given = "" if own else watch.listed
        return notices

    @staticmethod
    def _may_change(brain, unit, watch: _Watch, name: str) -> bool:
        pilot = brain.on_the_radio_for(name) if name else None
        if not name:
            return True
        if not watch.parked:  # started in the air, or the bot was restarted
            return pilot is None or not pilot.last_controller
        if unit.speed_kt >= PARKED_KT:
            return False
        return (pilot is None or pilot.phase.value in ("Idle", "Clearance")
                or pilot.parking_cleared)

    @staticmethod
    def _known_to_ground(brain, unit, name: str) -> bool:
        pilot = brain.on_the_radio_for(name) if name else None
        return bool(pilot and pilot.last_controller
                    and unit.speed_kt < PARKED_KT)


def _as_slot(callsign: str) -> str:
    """"Colt21" for Colt 2-1, as the slots of the mission are named."""
    return callsign.replace(" ", "").replace("-", "")
