"""Combat talk: what a flight says while it fights, and what AWACS does with it.

Most of these calls are for the rest of the flight ("fox three", "defending",
"going hot"). AWACS hears them and stays quiet, because a pilot who fights
must not be talked to for nothing. A few are really for AWACS: a contact to
identify, a spike, a kill, an aircraft that is hit.

The words are the Master Arms brevity list (wiki.masterarms.se, "Brevity" and
"Air-To-Air Glossary"). `parse` needs no pilot state; `brain.py` answers.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from tactical import DECLARE_RADIUS_NM, Group, hostile_groups, is_flying
from airspace import bearing_distance

ENGAGED_S = 90.0        # how long after such a call the pilot counts as fighting
THREAT_NM = 35.0        # an enemy group this close and hot is called out
THREAT_ANY_NM = 15.0    # ... and this close whatever its heading
THREAT_CLEAR_NM = 45.0  # far enough away to be called out again later
SPIKE_NM = 80.0         # how far away a radar that locks the pilot can be
SPIKE_SECTOR_DEG = 20.0
VISUAL_NM = 15.0        # "bogey, 2 o'clock": as far as a pilot can see one
VISUAL_SECTOR_DEG = 30.0

_NUM = (r"(?:\d+|a|one|two|three|four|five|six|seven|eight|nine|ten|"
        r"single|multiple|both|all)")
_ENEMY = (r"(?:bandits?|bog(?:e?y|ie)s?|hostiles?|enem(?:y|ies)|migs?|"
          r"flankers?|fulcrums?|su[\s-]?\d+|mig[\s-]?\d+)")
_WAY = r"(?:north|south|east|west|left|right|\d{3})\w*"
_MISSILE = (r"(?:missiles?|sams?|amraams?|sidewinders?|sparrows?|phoenix(?:es)?|"
            r"mavericks?|harms?|harpoons?|hellfires?|rockets?|bombs?|"
            r"torpedo(?:es)?|weapons?|gbus?|jdams?|jsows?|fox(?:es)?|"
            r"rifles?)")
# Heard for "fox": Whisper writes a short shouted word in many ways. "Foxtrot
# two" is only a missile on the tactical frequency; at a field it is a taxiway.
_FOX = r"(?:fox(?:trot)?|foxes|box|folks|fuchs|vox)"
_SHOT_ANYWHERE = r"\bfox[\s,-]*(?:one|two|three|1|2|3)\b"

# Said by nobody but a fighting pilot. Understood on every frequency.
_SHOT = (
    rf"\b{_FOX}[\s,-]*(?:one|two|three|tree|to|too|1|2|3)\b|"
    rf"^{_FOX}$|\bhusky\b|\bbruiser\b|\bpickl(?:e|ed|ing)\b|\bpaveway\b")
_WEAPON = (
    r"\bmad\s?dog\b|\brifles?\b|\bmagnum\b|\bbombs? (?:away|gone)\b|"
    rf"\b{_NUM}(?:[\s-]+{_MISSILE})? away\b|\b{_MISSILE} (?:away|off the rail)\b|"
    r"\bguns[\s,!]+guns\b|\bpit\s?bull\b")
_DEFENCE = (
    r"\bdefend(?:ing)?\b|\b(?:engaged |going )?defensive\b|"
    r"\bnotch(?:ing)?\b|\bmusic (?:on|off)\b|\bflares\b|\bchaff\b|"
    rf"\b(?:missiles?|sams?)\s+(?:launch\w*|inbound|incoming|in the air|"
    rf"(?:is |are )?(?:after|on|behind|tracking|chasing)|airborne|from|{_WAY})\b|"
    r"\b(?:missiles?|sams?)[\s,!]+(?:missiles?|sams?)\b|^(?:a )?missiles?$|"
    r"\bincoming (?:missiles?|sams?)\b|\blaunch(?:es)? (?:detected|warning)\b|"
    r"\b(?:got|have|there'?s|i see) (?:a |two |multiple )?(?:missiles?|sams?)\b|"
    r"\bsinger\b|\bmud(?:\s+(?:spike\w*|\d+|sa\W*\d+)\b|$)|\btriple a\b|"
    r"\bsa[\s-]*\d{1,2}\b|\btrashed\b|\b(?:dodged|defeated) (?:it|the missile)\b")
_BREAK = rf"\bbreak(?:ing)?[\s,]+(?:hard\s+)?{_WAY}\b"
_SPIKE = (r"\bspik(?:e|es|ed)\b|\b(?:he|they|(?:some|any)(?:one|body))"
          r"(?:'s| is| are|'re)? (?:has )?lock(?:ed|ing)?\b")
_KILL = (r"\bsplash(?:ed|es)?\b|\bgrand\s?slam\b|\bgood (?:kill|hit|effects?)\b|"
         rf"\b(?:shot|got) (?:him|{_ENEMY})\s*(?:down)?$|"
         rf"\b{_ENEMY} (?:is |are )?(?:down|destroyed|dead)\b|"
         r"\btargets? (?:destroyed|down|hit)\b")
_CHASED = (
    rf"\b(?:{_ENEMY}|someone|somebody|he'?s|he is|one|guy)\b.*\bon "
    r"(?:my|our) (?:six|6|tail)\b|\bbeing (?:chased|shot at|engaged)\b|"
    r"\b(?:chasing|shooting at|firing (?:at|on)|attacking) (?:me|us)\b|"
    r"\b(?:need|request\w*) (?:support|backup|cover)\b|"
    r"\bunder (?:attack|fire)\b")
_EJECT = r"\beject(?:ing|ed)?\b|\b(?:punch|bail)(?:ing|ed) out\b"
# At a field "is down" is a landing and a chute is a brake.
_DOWN = (r"\bchutes?\b|\b(?:going|gone) down$|"
         r"(?:\b(?:is|am|are|man|pilot)|'m|'re) down\b")
_HIT = (r"\b(?:i'?m|i am|we'?re|we are|i'?ve been|i have been|we'?ve been|been|"
        r"got|taken a|took a) hit\b|\b(?:battle )?damage\w*\b|"
        r"\bengine (?:is )?(?:out|fire|failure)\b|\bon fire\b|\bdeadstick\b")

# "Battle damage, two tanks destroyed": what they did, not what they took.
_DAMAGE_DONE = (r"\b(?:battle )?damage\b.*\b(?:destroyed|killed)\b|"
                r"\bbda\b|\bdamage assessment\b")

# Ordinary words that mean combat only on the tactical frequency: on Tower and
# Control "visual", "contact", "off" and "in" belong to the field.
_MANOEUVRE = (
    r"\btally\b|\bno joy\b|\bvisual\b|\bblind\b|\bengag(?:e|ed|ing)\b|"
    r"\bcommit(?:s|ted|ting)?\b|\bnaked\b|\bnails\b|\bcrank(?:ing|ed)?\b|"
    r"\bpump(?:ing|ed)?\b|\bmerged?\b|\bmerging\b|\bfurball\b|\bextend(?:ing)?\b|"
    r"\bpress(?:ing)?\b|\b(?:short )?skate\b|\bskating\b|\bbanzai\b|"
    r"\bbracket(?:ing)?\b|\bblow(?:ing)? through\b|\bsort(?:ed|ing)?\b|"
    r"\btarget(?:ed|ing)\b|\block(?:ed|ing)?\b|\blost (?:lock|contact|tally|"
    r"visual)\b|\bbroke lock\b|\bjudy\b|\bdrag(?:ging)?\b|\bbeam(?:ing)?\b|"
    r"\bflank(?:ing)?\b|\bpadlocked\b|\bbuddy (?:spike|lock)\b|\bshack\b|"
    r"\bguns\b|\bskosh\b|\bfence[ds]?(?: (?:in|out))?\b|"
    r"\bfeet (?:wet|dry)\b|\bpopeye\b|\blas(?:er|ing)\b|\bspot\b|\bsparkle\b|"
    r"\bcaptured\b|\bcheck(?:ing)? (?:your|my) six\b|\btumbleweed\b|"
    r"\bpure\b|\bsaddled\b|\bcover(?:ing)?\b|\bshooter\b|\bsupporting\b|"
    r"\bsplit(?:ting)?\b|\b(?:re)?joining\b|\bfade[ds]?\b|\bdakota\b|"
    r"\bbroken lock\b|\bretrograd\w+\b|\bscram\b|\banchor(?:ed|ing)?\b|\bresuming\b|"
    r"\b(?:continue )?dry\b|\btiger\b|\bpicture (?:is )?clean\b|^clean$|"
    r"\b(?:going|turning|turn|coming|am|i'm|we're|flying)(?: back)? "
    r"(?:hot|cold)\b|^(?:hot|cold)$|\bin hot\b|\boff (?:hot|cold|safe|dry)\b|"
    r"\b(?:cease fire|hold fire|terminate|time on target|tot)\b|"
    rf"^(?:in|off|out)(?: (?:from|to|the))*(?: target)?[\s,]*(?:{_WAY})?(?:[\s,]"
    r"+(?:going )?(?:hot|cold|safe|dry))?$|^off target\b|"
    rf"\bbug(?:\s?|ging )out[\s,]+(?:to the )?{_WAY}\b|\begress\w*\b|"
    rf"^(?:pushing|push)(?: (?:hot|cold|{_WAY}))?$")
_CONTACT = (rf"\b(?:contacts?|groups?|leakers?|pop\s?up|tally|visual on|"
            rf"traffic|{_ENEMY})\b")
_IDENTIFY = (r"\b(?:identify|identity|id|is that|who is|who's|what is|"
             r"what's)\b")
_RULES = (r"\b(?:clear(?:ed)?|permission|request\w*|authori[sz]\w+|am i|are we|"
          r"can i|can we|may i)\b.*\b(?:engage|fire|shoot|attack|hot)\b|"
          r"\bweapons? (?:free|tight|hold|status)\b|\brules of engagement\b|"
          r"\broe\b")
# "Winchester fox three": out of one weapon, not out of the fight.
_ONE_WEAPON = rf"\bwinchester\b.*\b{_MISSILE}|\bwinchester\b.*\bguns?\b"
_HOMEWARD = (r"\b(?:rtb|r2b|miller time|return\w*|home|bingo|joker|base|"
             r"land(?:ing)?|recover\w*|winchester)\b")
# These belong to the ordinary Stingray flow whatever else is in the call.
_SOP = (r"\bas\s*(?:frag|flag)\w*|\bmarking\b|\brequest\w*\b.*\b(?:task\w*|train\w*)|"
        r"\bdeclare\b|\bpicture\b|\bbog(?:e?y|ie)s?[\s,]+(?:dope|dough|dop)\b|"
        r"\bsnap\b|\bvectors?\b|\btanker\b|\bsay again\b|\bproceed\w*|"
        r"\bcheck(?:ing)? (?:in|out)\b|\bchannel\b|\bmission\b|\bwhere\b|"
        r"\bhow far\b|\bbraa?\b")
_BULLS = r"\bbull'?s?eye\b|\bbulls?\b"
_POSITION = re.compile(
    r"(?<!\d)(\d{3})\s*,?\s*(?:degrees|at|for|,)?\s*,?\s*(\d{1,3})\b(?!\s*thousand)")
_BEARING = re.compile(r"(?<!\d)(\d{3})\b")
_CLOCK = re.compile(r"\b(1[0-2]|[1-9]|" + "|".join(
    ("one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
     "ten", "eleven", "twelve")) + r")\s*(?:o'?\s?clock)\b")
_HOURS = {word: hour for hour, word in enumerate(
    ("one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
     "ten", "eleven", "twelve"), 1)}
_MILES = re.compile(r"\b(\d{1,3})\s*(?:nautical\s+)?(?:miles?|nm)\b")


@dataclass
class Call:
    """One call from a fight.

    `kind` is what AWACS does: "quiet" (nothing), "kill", "ack", "identify",
    "spike", "chased", "help", "hit", "down" or "rules". "help" only counts
    from a pilot who is fighting: any other pilot wants a hint from the trainer.
    """

    kind: str
    fighting: bool = True   # the pilot has their hands full right now
    from_bulls: bool = False
    bearing: float | None = None   # as spoken: a cockpit bearing
    clock: int | None = None
    miles: float | None = None

    @property
    def has_place(self) -> bool:
        return self.bearing is not None or self.clock is not None


def _has(pattern: str, text: str) -> bool:
    return re.search(pattern, text) is not None


def _with_place(call: Call, text: str) -> Call:
    """Add where it is: Bulls, bearing and range, or a clock position."""
    call.from_bulls = _has(_BULLS, text)
    clock = _CLOCK.search(text)
    miles = _MILES.search(text)
    if clock:
        call.clock = _HOURS.get(clock.group(1)) or int(clock.group(1))
        call.miles = float(miles.group(1)) if miles else None
        return call
    # "Angels 20" and "SA-10" are not places.
    text = re.sub(r"\bangels?\s+\d+|\b(?:sa|su|mig|f)[\s-]*\d+|"
                  r"\b\d+\s*(?:thousand|k)\b", " ", text)
    place = _POSITION.search(text)
    if place and int(place.group(1)) <= 360:
        call.bearing = float(place.group(1))
        call.miles = float(place.group(2))
        return call
    bearing = _BEARING.search(text)
    if bearing and int(bearing.group(1)) <= 360:
        call.bearing = float(bearing.group(1))
        call.miles = float(miles.group(1)) if miles else None
    return call


def parse(text: str, tactical: bool) -> Call | None:
    """What a call from a fight means, or None if it is something else.

    `text` is lower case, without the caller's own callsign, numbers as
    figures. `tactical` is True on Stingray's frequency. On the field's own
    frequencies only words that nobody uses there are taken.
    """
    low = re.sub(r"\s+", " ", text.replace("’", "'")).strip(" ,.;:!?-")
    if not low:
        return None
    if (tactical and _has(_ONE_WEAPON, low)
            and not _has(r"\brtb\b|\bhome\b|\bbase\b", low)):
        return Call("ack")
    if _has(_HOMEWARD, low):
        return None         # going home is always heard first
    if _has(_EJECT, low) or tactical and _has(_DOWN, low):
        return Call("down")
    if _has(_HIT, low) and not _has(_DAMAGE_DONE, low):
        return Call("hit")
    if (_has(_SHOT_ANYWHERE, low) or _has(_WEAPON, low) or _has(_DEFENCE, low)
            or tactical and _has(_SHOT, low)):
        return Call("quiet")
    if _has(_KILL, low) and not _has(r"\b(?:ground|water)\b", low):
        return Call("kill")
    if _has(_BREAK, low) and not _has(r"\boverhead\b|\brunway\b|\bclear\w*\b|"
                                      r"\brequest\w*\b", low):
        # "Break left" to a wingman. On Tower the break is a landing pattern.
        if tactical or _has(_ENEMY, low):
            return Call("quiet")
    if not tactical:
        if _has(_SPIKE, low) or _has(rf"\btally\b.*{_ENEMY}|\bknock it off\b",
                                     low):
            return Call("quiet")
        if _has(_ENEMY, low) and not _has(_SOP, low) and (
                _has(_CHASED, low) or _has(_BULLS, low) or _CLOCK.search(low)):
            return Call("quiet")
        return None

    if _has(_SOP, low) and not _has(r"\bpicture (?:is )?clean\b", low):
        return None
    if _has(_CHASED, low):
        return Call("chased")
    if _has(r"\b(?:need|request\w*) (?:help|assistance)\b|^help(?: me)?$", low):
        return Call("help")
    if _has(r"\bbuddy (?:spike|lock)|\bwhat state\b", low):
        return Call("quiet")
    if _has(_SPIKE, low):
        return _with_place(Call("spike"), low)
    if _has(r"\braygun\b", low):
        return _with_place(Call("identify"), low)
    if _has(_RULES, low):
        return Call("rules", fighting=False)
    if _has(r"\bknock it off\b|\bcease fire\b|\bhold fire\b|\bterminate\b|"
            r"\bfriendly fire\b|\blost wingman\b", low):
        return Call("ack", fighting=False)
    if _has(r"\bcommit|\btally\b|\bengag|\block|\bjudy\b|\bsort|\btarget(?:ed|ing)"
            r"\b|\bnails\b", low) and not _has(_IDENTIFY, low):
        return Call("quiet")      # they know what it is and are on it
    if _has(_CONTACT, low) or _has(_IDENTIFY, low):
        call = _with_place(Call("identify", fighting=False), low)
        if call.has_place:
            return call
        if _has(rf"\b{_ENEMY}\b.*\b(?:in sight|visual|ahead|low|high|close)\b|"
                rf"^(?:{_NUM} )?{_ENEMY}$|\b(?:new|unknown) (?:contact|{_ENEMY})\b",
                low):
            return call
    if _has(_MANOEUVRE, low) and not _has(r"\brequest", low):
        return Call("quiet", fighting=not _has(
            r"\bfence|\bfeet\b|\bpopeye\b|\banchor|\bresuming\b|\btiger\b", low))
    return None


# ---------- live units ----------

def _off(a: float, b: float) -> float:
    return abs((a - b + 180) % 360 - 180)


def in_direction(units, origin: tuple[float, float], bearing: float,
                 sector: float, reach_nm: float, own=None) -> list:
    """Aircraft in the air in one direction, nearest first."""
    found = []
    for unit in units:
        if unit is own or not is_flying(unit):
            continue
        at, miles = bearing_distance(*origin, unit.lat, unit.lon)
        if miles <= reach_nm and _off(at, bearing) <= sector:
            found.append((miles, unit))
    return [unit for _, unit in sorted(found, key=lambda item: item[0])]


def around(units, point: tuple[float, float], own=None) -> list:
    """Aircraft in the air at a reported position, nearest first."""
    return in_direction(units, point, 0.0, 180.0, DECLARE_RADIUS_NM, own)


def threat(units, side: int, origin: tuple[float, float],
           aspect) -> Group | None:
    """The nearest enemy group that must be called out to the pilot."""
    for group in hostile_groups(units, side, origin):
        miles = bearing_distance(*origin, group.lead.lat, group.lead.lon)[1]
        if miles <= THREAT_ANY_NM or (miles <= THREAT_NM
                                      and aspect(group.lead, origin) == "hot"):
            return group
    return None
