"""Questions a pilot can ask an agency at any time, in any order.

A question asks for information. It is not a request that changes the plan, so
answering it must never change the pilot's phase, clearance or pending readback:
`AtcBrain.handle` answers it before anything else happens to the call.

`parse` only accepts a transmission that is a question as a whole. "On final,
wind check" or "ready for departure, any traffic?" therefore still reaches the
normal flow, which answers the part that matters.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Question:
    """What the pilot wants to know. `detail` depends on `kind`."""

    kind: str
    detail: str = ""


# Different ways to say the same, so that the patterns below stay readable.
_SAME = [(re.compile(rf"\b(?:{old})\b"), new) for old, new in (
    (r"what's|whats|what're|what are|what was", "what is"),
    (r"how's|hows", "how is"), (r"where's|wheres", "where is"),
    (r"who's|whos", "who is"), (r"there's", "there is"),
    (r"we'd like|i'd like|we would like", "i would like"),
    (r"are we", "am i"), (r"we are|we're|i'm", "i am"), (r"we", "i"),
    (r"our", "my"), (r"us", "me"),
    (r"anybody|any body|any one|someone|somebody", "anyone"),
    (r"(?:air)?planes?|aircrafts|jets?", "aircraft"),
    (r"q n h|q and h", "qnh"),
    (r"the (?:air)?field|kutaisi|kutasi|the airport|the base", "field"),
    (r"air field|airfield|airport", "field"),
)]
_LEAD_RE = re.compile(
    r"^(?:(?:uh|um|er|and|so|well|okay|ok|hey|hi|hello|yeah|please|sorry|also|"
    r"then|now|just|quick question|question|one question|"
    r"do you know|(?:can|could|would) you(?: please)? (?=\w)|"
    r"i (?:want|need|would like) to (?:know|ask|check)|"
    r"this is(?= (?:request|need|say|can|what|where))|"
    r"(?:just )?(?:wondering|asking|curious)|tell me|let me know) ?)+")
_TAIL_RE = re.compile(
    r"(?: (?:please|thanks|thank you|again|right now|now|currently|today|"
    r"at the moment|at this time|over|sir|for me|there|then|was that|was it|"
    r"is that))+$")

# "Say the current", "what is your", "request a", "can I get the".
_ASK = (r"(?:(?:say|request(?:ing)?|confirm|check|give(?: me)?|tell(?: me)?|"
        r"what is|what|which|how is|read(?: me)?|"
        r"(?:can|could|may) i (?:get|have)|i (?:need|would like)|need|"
        r"do you have) "
        r"(?:(?:the|my|your|a|an|any|some|current|latest|local|updated|new|"
        r"present|field) )*)")
_NEAR = (r"(?: (?:near|nearby|around|close(?: to)?|close by|ahead(?: of)?|"
         r"in front of|behind|above|below|in|for|on)(?: (?:the|my|this|me|here))?"
         r"(?: (?:area|vicinity|zone|control zone|way|sector|frequency|route))?)?")
_TRAFFIC = r"(?:other )?(?:traffic|aircraft|contacts?|flights?)"
_PATTERN = (r"(?:in |on |inbound(?: to)? |turning )?(?:the )?"
            r"(?:pattern|circuit|final|short final|approach|downwind|base|"
            r"break|landing sequence)")
_RUNWAY = r"(?:the )?(?:active )?runway(?: (?:\d+|(?:\w+ )?(?:five|seven)))?"
_AGENCY = r"(ground|tower|control|approach|stingray|awacs|atis)"

_PATTERNS: tuple[tuple[str, str], ...] = (
    ("qnh", rf"{_ASK}(?:qnh|altimeter|pressure|barometer)"
            r"(?: (?:setting|check|is))?(?: (?:at|for) field)?"
            r"|(?:qnh|altimeter) check"),
    ("weather", rf"{_ASK}(?:weather|visibility|cloud ?base|ceiling|clouds|"
                r"weather (?:report|information|conditions|update|check)|"
                r"conditions|field conditions)"
                r"(?: (?:like|over|at|around|down|up|in|out|here|there|field|"
                r"looking))*"
                r"|weather check|how is it looking (?:over|at|down)?.*field"),
    ("time", rf"{_ASK}(?:time|local time|mission time)(?: is it| check)?"
             r"|time check"),
    ("speed_limit",
     rf"{_ASK}(?:(?:maximum|max|cleared|assigned|allowed|approach|restricted) "
     r"(?:air ?|ground ?)?speed|(?:air ?)?speed (?:restrictions?|limits?))"
     r"(?: (?:here|in|for|inside|outside|on)(?: \w+){0,4})?"
     r"|(?:is there |are there )?(?:any|a) (?:speed (?:restrictions?|limits?)|speed)"
     r"(?: (?:here|in|for|inside|outside|on)(?: \w+){0,4})?"
     r"|(?:speed (?:restrictions?|limits?)|maximum speed)"
     r"|how fast (?:can|may|should) i (?:fly|go|be)"
     r"|what speed (?:can|may|should) i (?:fly|go|keep|maintain|be)"),
    ("speed",
     rf"{_ASK}(?:ground ?|air ?)?speed(?: (?:check|readout))?"
     r"|(?:ground ?|air ?)?speed check|how fast am i(?: (?:going|flying))?"),
    ("elevation", rf"{_ASK}(?:field )?(?:elevation|height)(?: of field)?"),
    ("runway_clear",
     rf"(?:is|confirm|check(?: if)?|say if) {_RUNWAY} (?:is )?"
     r"(?:clear|free|empty|occupied|available|open)"
     r"(?: of (?:other )?(?:traffic|aircraft))?"
     rf"|(?:is there |is |any |do you have |confirm )?"
     rf"(?:anyone|anything|any {_TRAFFIC}|{_TRAFFIC})(?: else)? on {_RUNWAY}"),
    ("sequence",
     r"(?:what|which) (?:is my )?(?:number|sequence|position)"
     r"(?: (?:am i|in line))?"
     r"(?: (?:for|to|in) (?:the )?(?:landing|land|sequence|queue|pattern|line|"
     r"departure|takeoff))?"
     r"|say my (?:number|sequence|landing sequence)"
     r"|(?:can i (?:get|have)|request(?:ing)?|give me) (?:a|my) number"
     r"(?: (?:for|to) (?:landing|land|departure|takeoff))?"
     r"|am i (?:number (?:\w+)|next|first)"
     r"(?: (?:for|to) (?:landing|land|the runway|departure|takeoff|depart))?"
     r"|(?:who|what|how many|anyone|is there anyone|is anyone)(?: is| aircraft)*"
     r"(?: are)? (?:ahead of|in front of|before) me"
     r"(?: (?:for (?:landing|departure|takeoff)|to (?:land|depart)))?"),
    ("pattern",
     rf"(?:how many)(?: {_TRAFFIC}| others?)?(?: (?:are|is))?(?: there)?"
     rf" {_PATTERN}"
     rf"|(?:is there |are there |there |is |do you have |any |confirm )?"
     rf"(?:any )?(?:anyone|others?|any {_TRAFFIC}|{_TRAFFIC}|other {_TRAFFIC})(?: else)?"
     rf"(?: (?:is|are))? (?:{_PATTERN}|landing|inbound|departing)"
     r"|(?:is|confirm) (?:the )?(?:pattern|circuit) (?:is )?"
     r"(?:clear|empty|full|busy|open|free)"
     r"|how (?:busy|full) is (?:the )?(?:pattern|circuit|field)"
     r"|who is " + _PATTERN),
    ("traffic",
     rf"(?:is there |do you (?:see|have|show) |i see no |say |check for )?"
     rf"any {_TRAFFIC}{_NEAR}"
     r"|(?:request(?:ing)?|say|need|give me|i need|check)(?: a| the| my)? traffic"
     r"(?: (?:information|info|advisory|advisories|update|check|report|call))?"
     r"(?: please)?"
     rf"|(?:who|anyone|is anyone|is there anyone)(?: is)?(?: else)?"
     r" (?:near|around|close to|close by|up here|out here|near me|behind me)"
     r"(?: me| here)?"
     rf"|where is (?:the )?(?:nearest|closest|other) {_TRAFFIC}"
     rf"|(?:what|where) is (?:the )?(?:nearest|closest) {_TRAFFIC}"
     r"|am i clear of traffic|traffic (?:check|advisory)"),
    ("delay",
     r"(?:any|is there(?: a| any)?|expect(?:ing)?(?: a| any)?|"
     r"what is the(?: expected)?|say(?: expected)?) (?:delay|wait|hold up)s?"
     r"(?: for (?:departure|takeoff|landing|taxi))?"
     r"|how long (?:is the (?:wait|delay|queue)|do i (?:have to |need to )?wait|"
     r"will (?:it|this) take|until (?:departure|takeoff))"),
    ("cleared_land",
     r"(?:am i|confirm(?: that)?(?: i am)?) (?:cleared|clear) "
     r"(?:to land|for landing)|do i have (?:a )?landing clearance"),
    ("cleared_takeoff",
     r"(?:am i|confirm(?: that)?(?: i am)?) (?:cleared|clear) "
     r"(?:for (?:takeoff|take off|departure)|to (?:take off|takeoff|depart|go))"
     r"|do i have (?:a )?(?:takeoff|take off) clearance"),
    ("exit", rf"(?:{_ASK}|which way is my )(?:assigned )?"
             r"(?:exit|departure) ?(?:gate|point)?"
             r"(?: (?:do i (?:use|take|fly|have)|am i (?:using|taking|on)))?"),
    ("entry", rf"(?:{_ASK}|which way is my )(?:assigned )?"
              r"(?:entry|arrival) ?(?:gate|point)?"
              r"(?: (?:do i (?:use|take|fly|have)|am i (?:using|taking)))?"),
    ("altitude",
     rf"{_ASK}(?:assigned |departure |cleared )?(?:altitude|level|angels)"
     r"(?: (?:restriction|limit))?(?: (?:do i (?:use|keep|fly)|"
     r"for departure|am i cleared (?:to|for)))?"
     r"|how (?:high|low) (?:can i (?:go|climb|descend|fly)|am i cleared)"),
    ("break",
     r"(?:which|what) (?:way|side|direction) (?:is|for) (?:the )?"
     r"(?:overhead )?(?:break|pattern|circuit|downwind)"
     rf"|{_ASK}(?:break|pattern|circuit|downwind) (?:direction|side)"
     r"|(?:is it )?(?:a )?(?:left|right) or (?:left|right)"
     r"(?: hand)? (?:break|pattern|circuit|downwind)"),
    ("position",
     r"where am i|where do you (?:see|have|show) me"
     r"|(?:do|can) you (?:see|have) me(?: on (?:the )?(?:radar|scope))?"
     r"|am i on (?:your |the )?radar|(?:confirm|request) radar contact"
     r"|say my (?:current )?(?:position|location|distance)"
     r"|what is my (?:current )?(?:position|location|distance)"
     r"(?: (?:from|to) field)?"
     r"|how far (?:(?:out )?am i|out am i|is field|is it to field|to field|"
     r"from field)(?: out)?(?: (?:from|to) field)?"
     r"|how far (?:is it |am i )?(?:to|from) (?:the )?"
     r"(?:base|home(?: ?(?:base|plate))?)"),
    ("zone",
     r"am i (?:still )?(?:in|inside|out of|outside|clear of|within|leaving)"
     r"(?: of)? (?:the |your )?(?:control )?(?:zone|ctr|airspace)"
     r"(?: yet| already)?"),
    ("terrain",
     rf"{_ASK}(?:minimum|safe|safest|lowest|minimum safe|lowest safe)"
     r"(?: safe)? altitude(?: (?:here|in this area|around here|for terrain))?"
     r"|(?:how high|what) is the (?:terrain|ground|mountains?)"
     r"(?: (?:here|around here|around me|below me|ahead))?"
     r"|(?:any|is there(?: any)?) (?:high )?(?:terrain|mountains?|high ground)"
     r"(?: (?:here|around here|around me|ahead|near me))?"),
    ("channel",
     rf"(?:what|which) (?:channel|frequency|preset|button)(?: number)?"
     rf"(?: (?:is|for|do i use for))?(?: the)? {_AGENCY}(?: on| channel)?"
     rf"|(?:what is|say)(?: the)? {_AGENCY}(?: 's)? "
     r"(?:channel|frequency|preset)"
     rf"|where (?:is|can i find|do i find) {_AGENCY}"
     rf"|how do i (?:reach|contact|call) {_AGENCY}"),
    ("identity",
     r"who (?:is this|are you|am i (?:talking|speaking) (?:to|with))"
     r"|(?:what|which) (?:agency|station|channel|frequency) (?:is this|am i on)"),
    ("callsign", r"what is my callsign|say my callsign|who am i"),
    ("hear", r"(?:can|do|did) you (?:hear|read|copy) me"
             r"|are you (?:there|still there|awake|online)"
             r"|(?:is )?anyone (?:there|home|listening)|how do you hear me"),
    ("low_approach",
     r"(?:request(?:ing)?|can i (?:do|make|have|get)|i would like|like)"
     r"(?: to (?:do|make))?(?: a| the)? low approach"
     r"(?: (?:runway|for).*)?"),
    ("tanker",
     r"(?:where is|say|vectors? to|how far is|is there|any|do you have)"
     r"(?: (?:the|a|nearest|closest|my|position of|any))* "
     r"(?:tanker|texaco|(?:texaco|arco|shell) \w+)(?: (?:up|on station|around|available))?"),
    ("hostiles",
     r"(?:where (?:is|are)|any|is there(?: any)?|are there(?: any)?|"
     r"do you (?:see|have)(?: any)?)(?: (?:the|other))* "
     r"(?:bandits?|bogeys?|bogies|hostiles?|enem(?:y|ies)(?: aircraft)?|"
     r"threats?|bad guys)" + _NEAR),
    ("friend",
     r"(?:where is|do you (?:see|have)|say position of|position of|"
     r"how far (?:is|to))(?: my)? "
     r"(wingman|wing man|lead|flight lead|flight|"
     r"(?:number |dash )?(?:two|three|four|2|3|4))"),
)
_COMPILED = [(kind, re.compile(pattern)) for kind, pattern in _PATTERNS]

# On Stingray these are tactical requests, which have their own answers.
TACTICAL = frozenset({"traffic", "position", "tanker", "hostiles", "friend"})


def parse(body: str) -> Question | None:
    """The question in a call, or None if it is not a question as a whole.

    `body` is the transmission without the callsign and the agency it is
    addressed to.
    """
    text = re.sub(r"[^a-z0-9']+", " ", body.lower().replace("’", "'")).strip()
    for same, word in _SAME:
        text = same.sub(word, text)
    for attempt in (text, _LEAD_RE.sub("", text)):
        for wording in (attempt, _TAIL_RE.sub("", attempt)):
            for kind, pattern in _COMPILED:
                match = pattern.fullmatch(wording)
                if match:
                    detail = next((g for g in match.groups() if g), "")
                    return Question(kind, detail)
    return None


def is_where(body: str) -> bool:
    """What is left of "where is Colt 2" without the callsigns."""
    text = re.sub(r"[^a-z']+", " ", body.lower().replace("’", "'")).strip()
    return bool(re.fullmatch(
        r"(?:where(?:'s| is| are)?|say (?:the )?position of|position of|"
        r"how far (?:is|to)|do you (?:see|have))(?: on (?:the )?radar)?", text))


def is_repeat(body: str) -> bool:
    """"Say again", and nothing more."""
    text = re.sub(r"[^a-z']+", " ", body.lower()).strip()
    return bool(re.fullmatch(
        r"(?:sorry |please )*(?:say (?:that |it )?again|repeat(?: that)?|"
        r"come again)(?: please)?", text))
