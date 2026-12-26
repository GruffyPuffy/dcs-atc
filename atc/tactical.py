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
_TANKER_NAME = r"(?:texaco|arco|arko|shell)"
_TANKER_RE = re.compile(rf"\b(?:tanker|texaco|{_TANKER_NAME}[\s-]*(?:\d|one|two|"
                        r"three|four|five))\b")
_NAMED_TANKER_RE = re.compile(
    rf"\b({_TANKER_NAME})[\s_-]*(\d|one|two|three|four|five)", re.IGNORECASE)
_TANKER_NUMBER = {"one": "1", "two": "2", "three": "3", "four": "4",
                  "five": "5"}
_TACAN_RE = re.compile(r"\b(\d{1,3})([XY])\b")
# How an aircraft refuels, by the start of its DCS type. Other types are
# unknown: their pilot is told what the tanker has.
_BOOM_TYPES = ("F-16", "F-15", "F-4E", "A-10")
_BASKET_TYPES = ("FA-18", "F-14", "AV8B", "M-2000", "Mirage-F1EE", "JF-17",
                 "F-100")
_SLOW_TYPES = ("A-10",)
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
    rf"(?:{_BULLS}|tanker|{_TANKER_NAME}|target|area|working area|training area|station|ao|"
    r"range|waypoint|cap|north|south|east|west)\b")
_GOING_HOME_RE = re.compile(
    r"\b(?:rtb|bingo|joker|home|base|return\w*|kutaisi|land\w*)\b")
# "Aborting": the attack, not a clearance. Only as the whole call.
_ABORT_RE = re.compile(
    r"(?:(?:we're|we are|i'm|i am)\s+)?abort(?:ing|ed)?"
    r"(?:\s+(?:(?:the|our|my|this)\s+)?(?:mission|attack|run|bombing run|pass|"
    r"strike|target))?")
_WHERE_BULLS_RE = re.compile(
    rf"\b(?:where(?:'s|s| is)?|how far (?:is|to)|bearing (?:to|for)|"
    rf"distance to|request\w*|say)\s+(?:the\s+)?{_BULLS}$")
_GROUND_THING = (
    r"(?:ground (?:targets?|units?|forces|troops|vehicles?)|convoys?|tanks?|"
    r"trucks?|vehicles?|armou?r|infantry|troops|artillery|sam sites?|"
    r"enemy (?:ships?|boats?|positions?))")
_FUEL_REQUEST_RE = re.compile(
    r"\b(?:need|request\w*|want|like|looking for)\s+(?:\w+\s+){0,2}?"
    r"(?:gas|refuel\w*|fuel|tanking)\b(?!\s+(?:check|state|status))|"
    r"\b(?:vectors?|steer)\s+(?:to|for)\s+(?:the\s+|some\s+)?"
    r"(?:gas|refuel\w*|fuel)\b")

# Reports that only count when nothing else understood the call.
_LATE_HOME_RE = re.compile(
    r"^(?:(?:we're|we are|i'm|i am|we|think)\s+)*(?:completely\s+)?lost$|"
    r"\b(?:hydraulics?|electrical|radar|engine|instruments?|nav\w*|gear|"
    r"flight controls?|tacan|ins|hud|radio)\b.*\b(?:fail\w*|problems?|out|"
    r"inop\w*|down|broken|dead|malfunction\w*)\b|"
    r"\b(?:have|got|having)\s+(?:\w+\s+){0,2}?(?:problems?|malfunctions?|"
    r"failures?)\b|\bdivert\w*\b")
_LATE_APPROVED_RE = re.compile(
    r"\brequest\w*\s+(?:to\s+)?(?:(?:a|an)\s+)?(?:angels\s+\d+|higher|lower|"
    r"climb|descen[dt]\w*|altitude change|"
    r"(?:one more|another|(?:a )?second|new)\s+(?:pass|run|attack))\b")
_LATE_ROGER_RE = re.compile(
    r"\bingress\w*\b|\b(?:at|over|overhead|passing) (?:the )?ip\b|"
    r"\b(?:on|over|above|at) (?:the |our )?target\b|"
    r"\b(?:commenc|start|begin)\w*\s+(?:\w+\s+){0,3}?(?:run|attack|pass)\b|"
    r"\b(?:bombs?|weapons?|ordnance|effects)\s+(?:is |are )?"
    r"(?:on|gone|released|dropped)\b|"
    r"\b(?:run|bombing|attack|work|mission|strike|training|tanking|"
    r"refuel\w*)\s+(?:is\s+)?(?:completed?|done|finished|over)\b|"
    r"\b(?:one more|another|second|next|last|final)\s+(?:pass|run|attack)\b|"
    r"\b(?:entering|exiting|leaving|clear of)\s+(?:the\s+)?"
    r"(?:\w+\s+)?(?:range|area)\b|"
    r"\brange\s+(?:is\s+)?(?:hot|cold|clear|open|closed)\b|"
    r"\b(?:joining|behind|with|off|leaving)\s+(?:the\s+)?(?:tanker|texaco|arco|shell)\b|"
    r"\b(?:on|off) the boom\b|\bin the basket\b|\brefuell?ing\b|\bgoing to refuel\b|^monitoring$|"
    r"\b(?:ops|operations)\s+(?:is\s+|are\s+)?normal\b|"
    r"\ball (?:good|ok|okay|well)\b|"
    r"\b(?:bombs?|missiles?|rockets?|pounds|minutes|weapons?)\s+"
    r"(?:remain\w*|left)\b|"
    r"\b(?:holding|orbiting|loitering|circling)\b|"
    r"\bat (?:waypoint|steerpoint)\b|\bin (?:the |our )?cap\b|"
    r"\bfencing\b|\bjoined up\b|\b(?:is|are) with me\b|\blost sight of\b|"
    rf"\b{_GROUND_THING}\b.*\b(?:spotted|sighted|in sight|at|near|"
    r"destroyed|killed)\b|\b(?:spotted|sighted|see|seeing|eyes on)\b.*\b"
    rf"(?:{_GROUND_THING}|target)\b|"
    r"\btaking (?:\w+ )?fire\b|\bbda\b|\bdamage assessment\b|"
    r"\bgoing low\b|\bturning (?:back|north|south|east|west|around)\b|"
    r"^angels \d+$|\bchanging altitude\b|"
    r"\b(?:going|going to go) off (?:the )?frequency\b|"
    r"\bback on (?:the )?frequency\b|\bchecking back in\b|"
    r"\bwe(?:'re| are) done\b")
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
    if _ABORT_RE.fullmatch(_without_agency(low)):
        return Request("abort")
    if _WHERE_BULLS_RE.search(low):
        return Request("bullseye")
    if (re.search(r"\balpha check\b", low)
            and not _POSITION_FIGURES_RE.search(low)):
        return Request("own_position")
    if re.search(r"\bdeclare\b", low):
        return Request("declare")
    if _BOGEY_DOPE_RE.search(low):
        return Request("bogey_dope")
    # "Convoy at Bulls 090 for 30" is where the convoy is, not the pilot.
    if (re.search(rf"\b{_GROUND_THING}\b.*\b{_BULLS}\b", low)
            and not re.search(r"\bmarking\b", low)):
        return Request("report")
    if _PICTURE_RE.search(low) and not position_call:
        return Request("picture")
    moving = bool(_INTENT_RE.search(low))
    if _TANKER_RE.search(low) and asks and not moving:
        return Request("tanker", tanker_name(low))
    if _FUEL_REQUEST_RE.search(low) and not _GOING_HOME_RE.search(low):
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


def _without_agency(low: str) -> str:
    """The call without "Stingray" in front or behind."""
    return re.sub(r"^(?:stingray|awacs)\b\W*|\W*\b(?:stingray|awacs)$", "",
                  low).strip(" ,.;:!?")


def parse_report(text: str) -> str:
    """A report or wish that nothing else understood, or "".

    "home" wants the way to the field, "approved" a yes, "roger" only to be
    heard. Used last, so it can never change a call that is already understood.
    """
    low = _without_agency(
        re.sub(r"\s+", " ", text.replace("’", "'")).strip(" ,.;:!?"))
    if _LATE_HOME_RE.search(low):
        return "home"
    if _LATE_APPROVED_RE.search(low):
        return "approved"
    return "roger" if _LATE_ROGER_RE.search(low) else ""


_PUSH_WORD = (r"(?:push(?:ing)?|switch(?:ing)?|chang(?:e|ing)(?: over)? to|"
              r"dial(?:l?ing)?|hand ?off)")
_PUSH_TO_TANKER_RE = re.compile(
    rf"\b{_PUSH_WORD}\b.*\b(?:tanker|{_TANKER_NAME})\b|"
    rf"\b(?:tanker|{_TANKER_NAME})\b.*\b{_PUSH_WORD}\b|"
    rf"\bcontact(?:ing)? (?:the |our )?(?:tanker|{_TANKER_NAME})\b|"
    rf"\b(?:off to|leaving for) (?:the |our )?(?:tanker|{_TANKER_NAME})\b|"
    r"\b(?:going to|moving to|on|request\w*|like|want|need)\b.*"
    rf"\b(?:tanker|{_TANKER_NAME})\b.*\b(?:channel|frequency|freq)\b")
_ASKS_TO_PUSH_RE = re.compile(
    r"\b(?:request\w*|like|want|need|can|may|permission|ask\w*)\b")
_CHANNEL_RE = re.compile(r"\b(?:channel|button|preset|push(?:ing)?(?: to)?|"
                         r"switch(?:ing)?(?: to)?)\s*(?!channel|button|preset)"
                         r"(\d+|[a-z]+)"
                         r"(?:[\s-]+([a-z]+))?")
_CHANNEL_WORDS = {"eleven": "11", "one one": "11", "twelve": "12",
                  "one two": "12", "fourteen": "14", "one four": "14",
                  "nineteen": "19", "one nine": "19", "one niner": "19",
                  "twenty": "20", "two zero": "20"}


@dataclass
class Push:
    """A flight that leaves Stingray for a tanker."""

    name: str  # "Texaco 2", or "" when they did not say which
    asks: bool  # "request channel 20", as opposed to "channel 20, push"


_ENDS_PUSH_RE = re.compile(
    r"(?:(?:roger|copy|wilco|approved|to|on|the|for|now|and|tanker|channel|"
    rf"push(?:ing)?|switch(?:ing)?|\d{{1,2}}|twenty|zero|{_TANKER_NAME}|"
    r"one|two|three|four|five|nine|eleven|twelve|fourteen|nineteen)\b\s*)+")


def _said_channel(low: str) -> str:
    """The number of the channel that a call names, or ""."""
    said = _CHANNEL_RE.search(low)
    if not said:
        return ""
    first, second = said.groups()
    return (first if first.isdigit() else _CHANNEL_WORDS.get(f"{first} {second}")
            or _CHANNEL_WORDS.get(first, ""))


def _tanker_on(number: str, known: dict) -> str:
    return next((name for name, tanker in known.items()
                 if number and tanker.get("channel") == number), "")


def ends_push(text: str, known: dict) -> bool:
    """Only confirms the push to a tanker: "approved, channel 20", "roger"."""
    low = _without_agency(re.sub(r"[\s,.]+", " ", text).strip())
    number = _said_channel(low)
    return (bool(_ENDS_PUSH_RE.fullmatch(low))
            and (not number or bool(_tanker_on(number, known))))


def push_to_tanker(text: str, known: dict) -> Push | None:
    """Goes to the frequency of a tanker, or asks for that; None if neither.

    `text` has the caller's callsign removed, `known` has the channel of every
    tanker. Reading back where the tanker is, or seeing it, is no push.
    """
    low = _without_agency(re.sub(r"[\s,.]+", " ", text).strip())
    if re.search(r"\b(?:heading|tacan|miles?|angels|vectors?|what|which|where|say|"
                 r"not|negative|unable|copy|roger|nose|sight|visual|tally|"
                 r"radar|o'?clock)\b", low):
        return None
    asks = bool(_ASKS_TO_PUSH_RE.search(low))
    number = _said_channel(low)
    if number:  # "push channel 8" is not to a tanker
        name = _tanker_on(number, known)
        moves = asks or re.search(
            rf"\b{_PUSH_WORD}\b|\b(?:going|moving|leaving|off|contact\w*)\b", low)
        return Push(name, asks) if name and moves else None
    if _PUSH_TO_TANKER_RE.search(low):
        return Push(tanker_name(low), asks)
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


def tanker_name(text: str) -> str:
    """"Texaco 2" from a call or from "TEXACO2 102Y (USAF) @IFF:6102", or ""."""
    match = _NAMED_TANKER_RE.search(text.replace("_", " "))
    if not match:
        return ""
    number = match.group(2).lower()
    name = match.group(1).lower().replace("arko", "arco")
    return f"{name.capitalize()} {_TANKER_NUMBER.get(number, number)}"


def tanker_tacan(unit) -> str:
    """"102 Yankee" from the unit name, or ""."""
    match = _TACAN_RE.search(unit.callsign)
    if not match:
        return ""
    band = {"X": "X-ray", "Y": "Yankee"}[match.group(2)]
    return f"{match.group(1)} {band}"


def tanker_system(unit) -> str:
    """"boom" or "basket": what a tanker offers."""
    kind = (getattr(unit, "type", "") or "").upper()
    return "boom" if re.fullmatch(r"KC[-_ ]?(?:135|10|46)\w?", kind) else "basket"


def refuels_with(kind: str) -> str:
    """"boom" or "basket" for a DCS aircraft type, or "" if not known."""
    if kind.startswith(_BOOM_TYPES):
        return "boom"
    return "basket" if kind.startswith(_BASKET_TYPES) else ""


def find_tanker(units, side: int, origin: tuple[float, float], own_type: str,
                wanted: str, known: dict[str, dict]):
    """The tanker for this aircraft, or the one asked for by name, or None.

    `known` is the `tankers` table of airspace.json.
    """
    tankers = [u for u in units if is_flying(u)
               and getattr(u, "coalition", None) == side
               and _TANKER_TYPE_RE.search(getattr(u, "type", "") or "")]

    def about(unit) -> dict:
        return known.get(tanker_name(unit.callsign), {})

    if wanted:
        tankers = [u for u in tankers if tanker_name(u.callsign) == wanted]
    else:
        system = refuels_with(own_type)
        tankers = [u for u in tankers if not about(u).get("by_name_only")
                   and system in ("", tanker_system(u))]
        slow = own_type.startswith(_SLOW_TYPES)
        # The right speed if there is one, otherwise the other one will do.
        tankers = [u for u in tankers
                   if bool(about(u).get("slow")) == slow] or tankers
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
