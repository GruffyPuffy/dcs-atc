"""What Stingray can do for a flight on the tactical leg.

The SOP is a script on the way out and on the way home. In between, Stingray is
a service: the pilot asks for what they need, in any order, and nothing here
depends on an earlier call. This module holds the parts that need no pilot
state: what the pilot asked for (`parse_request`) and what the live units show
(`hostile_groups`, `nearest_tanker`, `declare`). `brain.py` speaks the answers.

Stingray sees every live aircraft; there is no radar horizon or terrain masking.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from airspace import bearing_distance

GROUP_RADIUS_NM = 5.0       # aircraft this close together are one group
DECLARE_RADIUS_NM = 5.0     # how far a declared position may be off
MAX_PICTURE_GROUPS = 3      # more than this is unusable on the radio
MIN_AIRPLANE_KT = 80.0      # slower airplanes are parked or taxiing
MIN_HELICOPTER_KT = 20.0
AIRPLANE, HELICOPTER = 0, 1  # DCS group categories
NEUTRAL = 0                  # DCS coalition

_TANKER_TYPE_RE = re.compile(r"\bkc[-_ ]?\d|tanker|\bil-?78", re.IGNORECASE)

# "Give me something", as opposed to a report that mentions the same words.
_ASK = (r"(?:request\w*|vectors?|steer|snap|say|where(?:'s|s)?|how far|"
        r"bearing|distance|range|need|want|like|give|what(?:'s|s)?|"
        r"nearest|closest|looking for|any)")
_HOSTILE = (r"(?:bandits?|bog(?:e?y|ie)s?|hostiles?|enem(?:y|ies)|targets?|"
            r"threats?)")
_BULLS = r"(?:bull'?s?eye|bulls?)"
_MOVING = (r"(?:heading|proceeding|moving|going|flying|turning|routing|"
           r"en route|enroute|on (?:my|our) way)")

_PICTURE_RE = re.compile(
    r"\bpicture\b|\b(?:any|other)\s+(?:\w+\s+)?"
    rf"(?:{_HOSTILE}|traffic|contacts?)\b|\bbad guys\b|"
    r"\btraffic (?:information|info|advisory|update|check|report)\b|"
    r"\b(?:say|any|request\w*) (?:status|threats?|words)\b|^(?:status|words)$")
_BOGEY_DOPE_RE = re.compile(
    rf"\bbog(?:e?y|ie)s?\s+(?:dope|dough|dop)\b|\bsnap\b|\bbraa?\b|"
    rf"\b(?:vectors?|steer|bearing|distance|range|where|how far|nearest|"
    rf"closest)\b.*\b{_HOSTILE}\b")
_TANKER_RE = re.compile(r"\b(?:tanker|texaco)\b")
_HOME_RE = re.compile(
    r"\b(?:home|homeplate|base|mother|kutaisi|kutasi|field|airfield)\b")
_FIELD_BUSINESS_RE = re.compile(
    r"\b(?:control|tower|ground|approach|land\w*|inbound|channel|frequency|"
    r"entry|exit|gate|taxi|clearance|runway|weather|wind|marking|bull\S*)\b")
_WINGMAN_RE = re.compile(
    r"\b(?:where(?:'s|s| is| are)?|vectors? to|steer to|bearing to|"
    r"distance to|range to|how far (?:is|to)|position (?:of|on|for))\s+"
    r"(.+)$")
_MATE_RE = re.compile(
    r"\b(?:(?:my |our )?(?:wingman|wing man|wingmen|lead|flight lead|flight)|"
    r"(?:number |dash )?(?:two|three|four|2|3|4))\b")
_MATE_NUMBER = {"two": "2", "2": "2", "three": "3", "3": "3",
                "four": "4", "4": "4"}
_RESUME_RE = re.compile(
    r"\b(?:cancel|disregard|negative|belay|scratch|delay)\s+"
    r"(?:(?:the|my|our|that)\s+)?(?:rtb|return\w*)\b|"
    r"\bcontinu(?:e|ing)\s+(?:the\s+|my\s+|our\s+|with the\s+)?mission\b|"
    r"\b(?:back|staying|remaining|resuming)\s+on\s+(?:station|task)\b")
_MISSION_RE = re.compile(
    r"\b(?:request\w*|ready|available|looking|need|want|like|give me)\b.*"
    r"\b(cap|combat air patrol|cas|close air support|sead|dead|strike|"
    r"intercept|escort|recon\w*|survey|bfm|dogfight)\b")
_MISSION_NAMES = {"combat air patrol": "CAP", "close air support": "CAS",
                  "dogfight": "BFM"}
# Acknowledged, because the pilot told Stingray something it would note down.
_REPORT_RE = re.compile(
    r"\b(?:on|off)\s+station\b|\b(?:fuel|playtime)\b|\bstate\s+\d|"
    r"\bsplash(?:ed)?\b")
# Not answered: fast talk within the flight, where a reply only steps on them.
_CHATTER_RE = re.compile(
    r"\b(?:tally|no joy|visual|blind|engag(?:ed|ing)|defending|notch(?:ing)?|"
    r"commit(?:ted|ting)?|off (?:target|hot|cold|safe|dry)|in hot|nails|"
    r"spiked?|naked|pitbull|husky|cranking|pressing|shack|bombs? away|guns)\b")
_INTENT_RE = re.compile(
    rf"\b{_MOVING}\s+(?:back\s+)?(?:to|towards?|for)\s+(?:the\s+|our\s+|my\s+)?"
    rf"(?:{_BULLS}|tanker|target|area|working area|training area|station|ao|"
    r"range|waypoint|cap|north|south|east|west)\b")
_POSITION_FIGURES_RE = re.compile(
    r"(?<!\d)(\d{2,3})\s*,?\s*(?:for|at|,)\s*(\d{1,3})\b")


@dataclass
class Request:
    """What the pilot wants. `detail` depends on `kind`."""

    kind: str
    detail: str = ""


def parse_request(text: str) -> Request | None:
    """The service a normalised call asks for, or None if it is not one.

    `text` has the caller's own callsign removed. None means that the ordinary
    Stingray handling decides (check-in, position call, tasking, RTB, handoff).
    """
    low = re.sub(r"\s+", " ", text.replace("’", "'")).strip(" ,.;:!?")
    asks = bool(re.search(rf"\b{_ASK}\b", low))
    position_call = bool(re.search(rf"\b(?:{_BULLS}|marking)\b", low))

    if _RESUME_RE.search(low):
        return Request("resume")
    if re.search(r"\bdeclare\b", low):
        return Request("declare")
    if _BOGEY_DOPE_RE.search(low):
        return Request("bogey_dope")
    if _PICTURE_RE.search(low) and not position_call:
        return Request("picture")
    moving = bool(_INTENT_RE.search(low))
    if _TANKER_RE.search(low) and asks and not moving:
        return Request("tanker")
    mission = _MISSION_RE.search(low)
    if mission:
        name = mission.group(1)
        return Request("mission", _MISSION_NAMES.get(name, name.upper()
                                                     if len(name) <= 4
                                                     else name))
    if re.search(r"\bwhere (?:am i|are we)\b|^(?:say |request )?posit$", low):
        return Request("own_position")
    # The field's own business (runway, entry, Control...) is not a service.
    if (asks and not moving and _HOME_RE.search(low)
            and not _FIELD_BUSINESS_RE.search(low)
            and not re.search(r"\b(?:my|our) position\b", low)):
        return Request("home")
    if (re.search(rf"\b(?:vectors?|steer|heading)\s+(?:to|for)\s+(?:the\s+)?"
                  rf"{_BULLS}\b", low)
            and asks and not _POSITION_FIGURES_RE.search(low)):
        return Request("bullseye")
    wingman = _WINGMAN_RE.search(low)
    if wingman and not _FIELD_BUSINESS_RE.search(wingman.group(1)):
        return Request("friendly", wingman.group(1))
    if moving:
        return Request("intent")
    if position_call or asks:
        return None
    if _REPORT_RE.search(low):
        return Request("report")
    if _CHATTER_RE.search(low):
        return Request("chatter")
    return None


def asks_where(text: str) -> str:
    """What follows "where is" / "vector to" in a call, or ""."""
    match = _WINGMAN_RE.search(text)
    return match.group(1).strip() if match else ""


def mate_number(text: str) -> str | None:
    """Which member of the pilot's own flight: "2".."4", "1", "" for any."""
    match = _MATE_RE.search(text)
    if not match:
        return None
    words = match.group(0).split()
    if words[-1] in _MATE_NUMBER:
        return _MATE_NUMBER[words[-1]]
    return "1" if words[-1] == "lead" else ""


def declared_position(text: str) -> tuple[bool, float, float] | None:
    """(from bullseye, bearing, range) in a declare call, or None."""
    match = _POSITION_FIGURES_RE.search(text)
    if not match or not int(match.group(1)) <= 360:
        return None
    return (bool(re.search(rf"\b{_BULLS}\b", text)),
            float(match.group(1)), float(match.group(2)))


# ---------- live units ----------

def is_flying(unit) -> bool:
    category = getattr(unit, "category", AIRPLANE)
    speed = getattr(unit, "speed_kt", 0.0)
    return ((category == AIRPLANE and speed >= MIN_AIRPLANE_KT)
            or (category == HELICOPTER and speed >= MIN_HELICOPTER_KT))


def own_unit(units, track, speaker: str = ""):
    """The pilot's own unit among the live units, or None."""
    for unit in units:
        if track is not None and unit.callsign == track.callsign:
            return unit
    for unit in units:
        if speaker and getattr(unit, "player", "") == speaker:
            return unit
    return None


@dataclass
class Group:
    """Aircraft flying together. The first one is nearest to the pilot."""

    units: list = field(default_factory=list)

    @property
    def lead(self):
        return self.units[0]


def hostile_groups(units, side: int, origin: tuple[float, float]) -> list[Group]:
    """Enemy aircraft in the air, grouped, nearest to `origin` first."""
    left = sorted(
        (u for u in units if is_flying(u)
         and getattr(u, "coalition", side) not in (side, NEUTRAL)),
        key=lambda u: bearing_distance(*origin, u.lat, u.lon)[1])
    groups = []
    while left:
        group = Group([left.pop(0)])
        for member in group.units:  # grows while we walk it
            near = [u for u in left if bearing_distance(
                member.lat, member.lon, u.lat, u.lon)[1] <= GROUP_RADIUS_NM]
            group.units.extend(near)
            left = [u for u in left if u not in near]
        groups.append(group)
    return groups


def nearest_tanker(units, side: int, origin: tuple[float, float]):
    tankers = [u for u in units if is_flying(u)
               and getattr(u, "coalition", None) == side
               and _TANKER_TYPE_RE.search(getattr(u, "type", "") or "")]
    return min(tankers, default=None,
               key=lambda u: bearing_distance(*origin, u.lat, u.lon)[1])


def declare(units, side: int, point: tuple[float, float], own=None) -> str:
    """Who is at a position: hostile, friendly, neutral, furball or clean."""
    sides = {getattr(u, "coalition", side) for u in units
             if u is not own and is_flying(u) and bearing_distance(
                 *point, u.lat, u.lon)[1] <= DECLARE_RADIUS_NM}
    if not sides:
        return "clean"
    hostile = any(s not in (side, NEUTRAL) for s in sides)
    if hostile:
        return "furball" if side in sides else "hostile"
    return "friendly" if side in sides else "neutral"


def aspect(unit, origin: tuple[float, float]) -> str:
    """Hot, flanking, beaming or cold, as seen from the pilot."""
    to_pilot = bearing_distance(unit.lat, unit.lon, *origin)[0]
    off = abs((getattr(unit, "heading", 0.0) - to_pilot + 180) % 360 - 180)
    return ("hot" if off <= 30 else "flanking" if off <= 60
            else "beaming" if off <= 120 else "cold")
