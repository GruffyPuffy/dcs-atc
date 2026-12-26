"""Which flight a transponder code belongs to, by the MA lineup kneeboard.

DCS does not tell the code of a pilot, but SRS does: see
`SrsClient.transponders`. `squawk_names.py` makes it the callsign of the pilot,
and it is on the debug page and in the debrief.
"""

from __future__ import annotations

from state_client import canonical_callsign

# The first code of each flight; the next three are its other aircraft. From
# "Lineup_Training_Kneeboard" in the MA training mission.
FIRST_CODE = {
    "Frodo 4": "0040", "Gandalf 5": "0050", "Pontiac 6": "0100",
    "Uzi 8": "0104", "Springfield 7": "0110", "Savage 1": "0120",
    "Scary 2": "0130", "Whitehorse 6": "0140", "Nomad 4": "0150",
    "Heavy 1": "0160", "Chevy 1": "0200", "Colt 2": "0204",
    "Dodge 3": "0210", "Adder 1": "0300", "Beaver 2": "0304",
    "Camel 3": "0310", "Husky 7": "0330", "Ironside 8": "0340",
    "Unicorn 5": "0350", "Ugly 1": "0354", "Epic 4": "0360",
    "Vader 2": "0364", "Enfield 4": "0400", "Ford 5": "0404",
    "Devil 4": "0410", "Nemo 3": "0414", "Pinball 8": "0424",
    "Quarterback 1": "0434", "Rattler 2": "0444", "Rocky 2": "0454",
    "Shark 3": "0464", "Turtle 4": "0474", "Cheetah 4": "0500",
    "Gypsy 6": "0504", "Vodka 6": "0514", "Wedge 7": "0524",
    "XRay 8": "0534", "Yvette 6": "0544", "Echo 2": "0550",
    "Empress 3": "0560", "Zeppelin 2": "0564", "Zodiac 5": "0574",
    "Scorpion 3": "0610", "Zoom 7": "0614", "Filthy 1": "0620",
    "Zooty 8": "0624", "Grumpy 2": "0630", "Zulu 9": "0634",
    "Jumbo 9": "0640", "Kingfisher 1": "0650", "Leshy 2": "0660",
    "Monster 9": "0670", "Nugget 1": "0770", "Nugget 2": "0774",
}

_CALLSIGNS = {
    f"{int(first) + ship:04d}": canonical_callsign(*flight.split(), str(ship + 1))
    for flight, first in FIRST_CODE.items() for ship in range(4)}


_CODES = {callsign: code for code, callsign in _CALLSIGNS.items()}


def listed_callsign(code: str) -> str:
    """"Adder 1-2" for "0301", or "" for a code that is not in the list."""
    return _CALLSIGNS.get(code, "")


def code_of(callsign: str) -> str:
    """"0301" for "Adder 1-2", or "" for a callsign that is not in the list."""
    return _CODES.get(callsign, "")


def of_crew(crew: list[str], squawks: dict[str, dict]) -> dict | None:
    """The transponder of an aircraft: from the first seat that has a code."""
    known = [squawks[name] for name in crew if name in squawks]
    return next((one for one in known if one["code"]),
                known[0] if known else None)


def described(squawk: dict) -> str:
    """One text for the logs: "0301 = Adder 1-2", "0301 off", "no code"."""
    code = squawk["code"]
    if not code:
        return "no code"
    listed = listed_callsign(code)
    return (code + (f" = {listed}" if listed else " (not in the list)")
            + ("" if squawk["status"] == "on" else f", {squawk['status']}"))
