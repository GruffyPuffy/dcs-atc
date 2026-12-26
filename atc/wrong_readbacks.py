"""Readbacks that say something else than what was cleared.

The ordinary readback check asks whether everything was read back. This one
asks the opposite: does the pilot plainly state a *different* value, or claim a
clearance they do not have? Something left out, or garbled by the speech
recognition, is never a conflict here.

`find` returns what the controller must repeat ("descend to 5000 feet"), or "".
"""

from __future__ import annotations

import re

# Asks, reports or plans something: not the readback of an instruction.
_NOT_A_READBACK = re.compile(
    r"\b(request(?:ing)?|ready|say again|repeat|confirm|unable|when|if|can|"
    r"may|could|would|waiting|expect(?:ing)?|negative|not|instead|correction|"
    r"am i|are we|passing|through|currently|go(?:ing)? around|before)\b")
# Part of the clearance itself, so not a report or a plan.
_WHEN_CLEAR = re.compile(r"\bwhen clear (?:of|off)\b")
_TAKEOFF = re.compile(r"\bclear(?:ed)? (?:for )?(?:the )?take ?off\b")
_LINE_UP = re.compile(r"\bline up\b|\blining up\b")
_HOLD = re.compile(r"\bhold(?:ing)? short\b")
_LAND = re.compile(r"\bclear(?:ed)? (?:to|for) land(?:ing)?\b")
_TURNOUT = re.compile(r"\b(left|right) turn ?out\b")
_DOWN = re.compile(r"\b(?:descen\w+|down|maintain\w*|level\w*)\b")


def find(brain, pilot, low: str, controller: str, on_ground: bool) -> str:
    text = _WHEN_CLEAR.sub("clear of", brain.callsigns.strip(low))
    if _NOT_A_READBACK.search(text):
        return ""
    phase = pilot.phase.value
    if controller == "ground":
        if phase == "Taxi" and re.search(r"\bcross\b.*\brunway\b", text):
            return f"hold short runway {brain.runway}"
        return ""
    if controller == "tower":
        return _tower(brain, pilot, text, phase, on_ground)
    if controller == "control" and phase == "Inbound":
        return _descent(brain, pilot, text)
    return ""


def _tower(brain, pilot, text, phase, on_ground):
    runway = f"runway {brain.runway}"
    if phase == "Holding" and pilot.awaiting_takeoff:
        if _TAKEOFF.search(text) or _LINE_UP.search(text):
            return f"hold short {runway}"
    elif phase == "Lineup":
        if (_TAKEOFF.search(text) or _HOLD.search(text)
                or _LINE_UP.search(text) and _other_runway(brain, text)):
            return f"line up and wait {runway}"
    elif phase == "Takeoff" and on_ground:
        if _other_runway(brain, text):
            return f"cleared for takeoff {runway}"
        turn = _TURNOUT.search(text)
        if turn and pilot.exit_gate:
            assigned = brain._takeoff_turnout(pilot)
            if turn[1] != assigned:
                return ("fly runway heading" if assigned == "straight"
                        else f"{assigned} turnout")
    elif phase in ("Inbound", "Landing"):
        if _LAND.search(text):
            if pilot.awaiting_landing and not pilot.cleared_landing:
                return "continue approach, no landing clearance yet"
            if pilot.cleared_landing and _other_runway(brain, text):
                return f"cleared to land {runway}"
    return ""


def _other_runway(brain, text) -> bool:
    """Names the other end of the runway, and not the one in use."""
    spoken = brain._number_candidates(text, spoken=True)
    return (not brain._number_matches(brain.runway, spoken)
            and any(brain._number_matches(other, spoken)
                    for other in brain.airfield.runways
                    if other != brain.runway))


def _descent(brain, pilot, text):
    cleared = 1500 if pilot.descend_issued else pilot.descend_step_ft
    # A new join replaces the altitude; "descend" must be what they read back.
    if not cleared or not _DOWN.search(text) or (
            pilot.arrival_join_issued
            and not pilot.arrival_join_readback_complete):
        return ""
    spoken = (brain._number_candidates(text, spoken=True)
              | brain._number_candidates(text))
    angels = {int(n) * 1000 for n in re.findall(
        r"\bangels (\d{1,2})\b", " ".join(text.replace(",", " ").split()))}
    heights = {int(n) for n in spoken if n.isdigit() and len(n) < 6} | angels
    heights = {h for h in heights if h >= 1000 and h % 100 == 0}
    if not heights or cleared in heights or any(
            str(h).endswith(str(cleared)) for h in heights):
        return ""
    return f"descend to {cleared} feet"
