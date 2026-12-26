"""Hears what a pilot most likely said, from what speech recognition wrote.

"Run way in sight", "string ray", "holding shot": one word is wrong, but the
words around it leave no doubt. Every repair here needs that context, so the
same word elsewhere is left alone, and a repair never invents a figure, a gate
or a callsign. It only ever helps the pilot to be understood.

`expected` runs once, before anything else looks at the call. Figures that ran
together are cleared up later, see `AtcBrain._position_by_radar`. Something new
in a debrief? Add it here and to `HEARD` in `misheard.py`, which tests it.
"""

from __future__ import annotations

import re

_FIGURE = (r"(?:\d|zero|one|two|three|four|five|six|seven|eight|nine|niner|"
           r"ten|eleven|twelve|oh|to five|too five)")
_ASK = r"(?:request(?:s|ed|ing)?|quest(?:ing)?)"

def _ready(match: re.Match) -> str:
    """ "Red far departure" and "already do copy" are "ready for", "ready to"."""
    return ("ready to " if match[1].lower() in ("to", "do", "too", "two")
            else "ready for ")


# (what is written, what was said), on every frequency.
_ANYWHERE = [
    # A request, but not "as requested" or "the altitude you requested".
    (r"(?<!\bas )(?<!\byou )(?<!\bi )(?<!\bthe )(?<!\byour )"
     r"\b(?:quest|requests|requested|we request)(?=\s+[a-z])", "request"),
    (r"(?<!\byou )\bquesting(?=\s+[a-z])", "requesting"),
    (rf"\b({_ASK}|cleared|clear|ready (?:to|for))(\s+(?:a\s+|to\s+)?)"
     r"(?:taxing|taxied|tax|taxes|taxie|taxis|tacksy|tacky|text)\b", r"\1\2taxi"),
    # Clearance and departure.
    (r"\b(?:already|red|read|reddy|reading|readies|ray|reedy|ready)\s+"
     r"(for|to|far|ford|fort|fur|thor|do|too|two)\s+(?=(?:the\s+)?"
     r"(?:depart|parture|clear|clarence|copy|coffee|taxi|take|start))",
     _ready),
    (r"\bready to (?:coffee|copying|copied|coppy|cope|copper|cop|coy|coping)\b",
     "ready to copy"),
    (rf"\b(ready to copy|ready for|{_ASK})(\s+(?:the\s+|our\s+)?)(?:clarence|"
     r"clearances|clearing|clear ants|clear)(?=\s*(?:[.,]|$))",
     r"\1\2clearance"),
    (rf"\b(ready for|{_ASK}|after)\s+(?:the parture|the party|department|"
     r"departures|departed|depart|the departure)\b", r"\1 departure"),
    (r"\b(with)\s+(?:in formation|informations?|inform nation)\b",
     r"\1 information"),
    # Runway.
    (r"\b(?:one way|run ?away|run way|runways|rum way|runaways)"
     rf"(?=[\s,]+(?:in\b|and sight|insight|inside|vacate|heading|{_FIGURE}\b))",
     "runway"),
    (r"\brunning(?=\s+(?:in (?:sight|site|side)|vacated))", "runway"),
    (r"\b(runway|fields?|airfield)\s+(?:(?:in|and|on|int|ins|end)\s+(?:sight|"
     r"site|side|cite|sites|sights|insight|inside|fight|sigh|sighted|sighting)|insight|inside)\b", r"\1 in sight"),
    (r"\b(?:hold(?:ings|en)|hording|holing|hoarding)\s+(?=short|shot|sort|chart|shirt)", "holding "),
    (r"\bfolding\s+(?:short|shorts|shot|sort)\b", "holding short"),
    (r"\b(hold|holding)\s+(?:shorts|chart|shore|shot|sort|shirt|shut|shorted|shorter|sharp)\b",
     r"\1 short"),
    (r"\b(?:only|old|olding)\s+(?:short|shot|chart)"
     rf"(?=[\s,]+(?:of\s+|for\s+)?(?:runway|{_FIGURE})\b)", "holding short"),
    (r"\b(?:line ?up(?: up)?|lying up|lining up|line of|fine up|nine up|"
     r"lied up|lie up|lime up|lines up|lined up|lina up)\s+(?:and|in|an|the|end|ant)\s+(?:wait|weight|weigh|wade|way)\b",
     "line up and wait"),
    (r"\bline ?up\s+(?:await|a wait|a weight)\b", "line up and wait"),
    (r"\b(?:clared|cleaned|clears|cleveland|clearly|cleaner|gentleman)"
     r"(?=[\s,]+(?:to land|for (?:the )?(?:left|right|take)|take ?off|taxi))",
     "cleared"),
    (r"\btake-off\b", "takeoff"),
    # The circuit.
    (r"\b((?:re|we )?-?join(?:ing)?\W+(?:the\W+)?(?:left|right)\W+)(?:hand\W+)?"
     r"(?:alvin|down ?win|down when|down wing|town ?wind|down wind)\b",
     r"\1downwind"),
    (r"\bin the (?:brakes?|breaks|bray|brick|beak|bleak|breaker)\b", "in the break"),
    (r"\b(on|turning|short|long)\s+(?:a\s+)?(?:finals|finally|vinyl|fine all|"
     r"finale|finely)\b", r"\1 final"),
    (r"\b(?:(?:going|go|doing) a round|(?:go in|goin|growing) a?round|"
     r"going round)\b", "going around"),
    (r"\btouch(?:ing|ed|es)?[\s-]+(?:(?:and|end|ant|n|an|in|'n)[\s-]+)?go(?:es)?\b",
     "touch and go"),
    (r"\bair\s+(?:born|borne|bourne|bourn)\b|\bairborn\b", "airborne"),
    (rf"\b((?:runway|runway[\s,]+{_FIGURE}(?:[\s,-]*{_FIGURE})?)[\s,]+(?:is\s+)?)(?:evacuated|vacates?|vacation|"
     r"vacating|they gated|vacay|vacant|fake ated|dedicated)\b", r"\1vacated"),
    # Taxiways.
    (r"\b(?:ciara|sarah|siara|cierra|sierras)(?=[\s,]+(?:echo|echoes|ecko|eko|"
     r"ecco|eco|a co)\b)", "sierra"),
    (r"\bsee our(?=[\s,]+(?:echo|whiske?y|alpha|bravo|charlie|delta|"
     r"november)\b)", "sierra"),
    (r"\b(whiske?y|echo)([\s,]+)see our\b", r"\1\2sierra"),
    (r"\b(sierra[\s,]+)(?:echoes|ecko|eko|ecco|eco|a co|acho)\b", r"\1echo"),
    # Figures.
    (r"\b(?:thousands|thousan|tousand|thousend|tousands|thouzand)\b",
     "thousand"),
    (rf"\b({_FIGURE}\s+)(?:hundreds|100)(?=\s+(?:feet|ft|or below))",
     r"\1hundred"),
    (r"\b(hundred|thousand|\d00)\s+(?:feat|feed|fit|foot|fleet|feets)\b",
     r"\1 feet"),
    (r"\bangels?\s+(\d)\s?-\s?(\d)\b", r"angels \1\2"),
    (r"\bdown to (\d),?000\b(?!\s*(?:feet|ft))", r"descend to \g<1>000 feet"),
    (r"\b(?:chanel|channels|general|panel|tunnel|shannel)"
     rf"(?=[\s,]+(?:to\s+)?{_FIGURE}\b)", "channel"),
    # The bullseye.
    (r"\b(?:bulls|bull's|bull|bowls|both|balls|bulls')\s+(?:eyes?|i|ai|side)"
     rf"(?=[\s,]+(?:at\s+)?{_FIGURE})|\bbullseyes\b", "bullseye"),
]

# Only when talking to Tower. "End of the break" is the whole report, next to a
# callsign or a pause: "say again the end of the break" is something else.
_TOWER = [
    (rf"(^\W*|[,.]\s*|\b{_FIGURE}\s+)(?:and|end)\s+(?:of\s+)?the\s+"
     r"(?:break|brakes?|breaks)(?=\s*(?:[,.]|$))", r"\1in the break"),
]

# Only when talking to Stingray.
_STINGRAY = [
    (r"\b(?:mocking|parking|market|making|barking|mark in|marketing|marking)\s+"
     rf"(both sides|(?:both|bulls?|balls|bowls|bullseye)\b)(?=[\s,]+(?:at\s+)?{_FIGURE})",
     r"marking \1"),
    (rf"(\b(?:bulls?|bullseye)[\s,]+(?:at\s+)?(?:{_FIGURE}[\s,-]*){{2,3}}\s)"
     r"(?:far|fort|fur|thor)\b", r"\1for"),
    (rf"(?<!\bmarking )\b(?:balls|bills|bowls|bulse|pulls|poles|bolts)"
     rf"(?=[\s,]+(?:at\s+)?{_FIGURE})", "bulls"),
    (rf"\b({_ASK})(\s+(?:a\s+|the\s+)?)(?:pitcher|pictures|picker|pictured)\b",
     r"\1\2picture"),
    (rf"\b({_ASK})(\s+(?:a\s+|training\s+)?)(?:asking|tasting|task in|"
     r"taskings|testing|basking|taking)\b", r"\1\2tasking"),
    (r"\b(?:bogi|boogie|boogy|bow gay|bokey|bogy)\b", "bogey"),
    (r"\b(?:foggy|buggy|bogey)\s+(?:dope|dob|hope|dough|dove|doe|dopes|dote|doped|dupe)\b",
     "bogey dope"),
    (r"\b(?:the clear|they clear|declared|to clear)"
     r"(?=[\s,]+(?:group|contact|bogey|bulls?|bullseye|bandit))", "declare"),
    (rf"\b(?:flash|slash|splashed)(?=\s+(?:one|two|three|four|\d)\b)",
     "splash"),
    (r"\b(?:fox|fax|forks|folks|box|fogs|sox)\s+(?:three|tree|free|3)\b",
     "fox three"),
    (r"\b(?:fax|forks|folks|box|fogs)\s+(one|two)\b", r"fox \1"),
    (r"\b(?:depending|defend in|the fending)"
     r"(?=[\s,.]*(?:$|missile|sam\b|north|south|east|west))", "defending"),
    (rf"\b(?:spiced|spite|spikes|spied|piked)(?=[\s,]+{_FIGURE})", "spiked"),
]

_AGENCIES = {
    "ground": ("6|six", r"round|brown|crown|grand|ground's|the ground|grounds|"
                        r"grounded|browned"),
    "tower": ("7|seven", r"power|hour|our|taller|tour|towers|towel|the tower|"
                         r"tower's|dower|towed"),
    "control": ("8|eight", r"controls|can troll|controlled|patrol|country|"
                           r"control's|the control|console|contral"),
    "stingray": ("3|three", r"sting ray|string ray|staying ray|think ray|"
                            r"thinkray|stingrays|stink ray|sting gray|"
                            r"sting right|sting great|dingray|stringray|"
                            r"thing ray|the stingray"),
}


_KUTAISI = (r"kutasi|qutaisi|cutaisi|kutaisy|kutaisa|kutaissi|kut icy|"
            r"kuta easy|could i see|put icy|placing|kutaisi's")


# "35 miles east of Kutaisi at Angels 12, lowest state 4.5": only a flight on
# its way home tells Control its fuel, so the lost word is "inbound".
_COMING_HOME = re.compile(
    r"\bmiles?\b.*\b(?:lowest\s+)?(?:state|fuel)\s+\d", re.IGNORECASE)
_SAYS_WHERE_TO = re.compile(
    r"\b(?:inbound|outbound|rtb|return\w*|landing|depart\w*|airborne|climb\w*|"
    r"exit)\b", re.IGNORECASE)


def _compiled(rules):
    return [(re.compile(heard, re.IGNORECASE), said) for heard, said in rules]


_FIELD = re.compile(
    rf"^(\W*)(?:{_KUTAISI})(?=\s+(?:ground|tower|control|"
    + "|".join(sounds for _, sounds in _AGENCIES.values()) + r")\b)",
    re.IGNORECASE)
_ANYWHERE = _compiled(_ANYWHERE)
_TOWER = _compiled(_TOWER)
_STINGRAY = _compiled(_STINGRAY)
_CALLED = {agency: re.compile(
    rf"^(\W*(?:hello\s+|and\s+)?(?:kutaisi\s+)?)(?:{sounds})"
    r"(?=\s*(?:,|\s))", re.IGNORECASE)
    for agency, (_, sounds) in _AGENCIES.items()}
_ON_CHANNEL = [(re.compile(rf"\b(?:{sounds})(?=\s+on\s+(?:channel\s+)?"
                           rf"(?:{channel})\b)", re.IGNORECASE), agency)
               for agency, (channel, sounds) in _AGENCIES.items()]


def expected(text: str, agency: str, callsigns=None) -> str:
    """The call as it was most likely said to `agency` ("tower", ...).

    `callsigns` finds a flight in a text: "Crown, Colt one" is a call to
    Ground, but only when a flight is named, or nothing else is said.
    """
    if not text:
        return text
    for heard, said in _ON_CHANNEL:
        text = heard.sub(said, text)
    text = _FIELD.sub(r"\1Kutaisi", text)
    called = _CALLED.get(agency)
    opening = called.match(text) if called else None
    if opening:
        rest = text[opening.end():]
        word = opening.group(0)[len(opening.group(1)):]
        named = callsigns is None or bool(callsigns.extract_name(rest))
        if named and not (callsigns and callsigns.extract_name(word)):
            text = f"{opening.group(1)}{agency.capitalize()}{rest}"
    for heard, said in _ANYWHERE:
        text = heard.sub(said, text)
    if (agency == "control" and _COMING_HOME.search(text)
            and not _SAYS_WHERE_TO.search(text)):
        text = text.rstrip(" .") + ", inbound"
    if agency == "tower":
        for heard, said in _TOWER:
            text = heard.sub(said, text)
    if agency == "stingray":
        for heard, said in _STINGRAY:
            text = heard.sub(said, text)
    return text
