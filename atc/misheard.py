"""How speech recognition writes the figures a pilot says correctly.

Every style was seen in the debriefs, or is a small variation of one that was.
"Bullseye 040 for 40" may arrive as "bullseye 04440": "for" is heard as "four",
zeros disappear and the pauses do too. The tests put many positions through
every style, and the simulated pilots with a bad radio use them as well.

Found a new one in a debrief? Add it here and it is tested everywhere.
"""

import random
import re

_ONES = "zero one two three four five six seven eight niner".split()
_TEENS = ("ten eleven twelve thirteen fourteen fifteen sixteen seventeen "
          "eighteen nineteen").split()
_TENS = "- - twenty thirty forty fifty sixty seventy eighty ninety".split()


def digits(figure) -> list[str]:
    """ "065" -> ["zero", "six", "five"]."""
    return [_ONES[int(digit)] for digit in str(figure)]


def number(value: int) -> str:
    """53 -> "fifty three"."""
    if value < 20:
        return (_ONES + _TEENS)[value]
    return _TENS[value // 10] + (f" {_ONES[value % 10]}" if value % 10 else "")


# Bearing as the pilot says it ("040"), range as a number.
POSITIONS = {
    "as said": lambda b, r: f"Bulls {b} for {r}",
    "for is a 4, glued to the range": lambda b, r: f"Bullseye, {b}, 4{r}",
    "and the zeros are lost": lambda b, r: f"marking Bulls, {int(b)}, 4{r}",
    "for is a 4 of its own": lambda b, r: f"marking bullseye, {b}, 4, {r}",
    "all glued": lambda b, r: f"Bulls {b}4{r}",
    "all glued, zeros lost": lambda b, r: f"Bulls {int(b)}4{r}",
    "all glued, for is lost": lambda b, r: f"Bulls {b}{r}",
    "zeros lost": lambda b, r: f"Bulls {int(b)} for {r}",
    "for is lost": lambda b, r: f"Bulls {b}. {r}",
    "words": lambda b, r: f"Bulls {' '.join(digits(b))} for {number(r)}",
    "words and four": lambda b, r:
        f"Bulls {' '.join(digits(b))} four {number(r)}",
    "words with commas": lambda b, r:
        f"Bulls, {', '.join(digits(b))}, four, {number(r)}",
    "every word alone": lambda b, r:
        f"Bulls, {', '.join(digits(b))}, four, "
        f"{number(r).replace(' ', ', ')}",
    "range digit by digit": lambda b, r:
        f"Bulls {b} for {' '.join(digits(r))}",
    "dashes": lambda b, r: f"Bulls {'-'.join(b)} for {r}",
    "F-30": lambda b, r: f"Bulls {b}, F-{r}",
    "niner at the end": lambda b, r: f"Bulls {b} for {r}er",
    "and range": lambda b, r: f"Bulls {b} and range {r}",
    "booth": lambda b, r: f"booth {b} 4{r}",
    "both": lambda b, r: f"marking both, {b}, 4{r}",
    "both sides": lambda b, r: f"marking both sides, {int(b)}, 4{r}",
    "goes": lambda b, r: f"marking goes {int(b)}, 4, {r}",
    "balls": lambda b, r: f"marking balls, {b}, 4{r}",
}

# Runway 25. What the bot must also never take for the other end.
RUNWAY = ("two five", "two, five", "two-five", "2-5", "2 5", "Q5", "to five",
          "25E")
OTHER_RUNWAY = ("07", "zero seven", "zero, seven", "0-7")
QNH_2992 = ("two niner niner two", "two, Niner, Niner, two", "2-9-9-2",
            "2-9-9-9-2", "2-9-0-9-0-2", "2-909-02", "2-99-02", "29.92",
            "two nine and ninety two")
HEADING_260 = ("260", "two six zero", "two, six, zero", "2-6-0", "two sixty",
               "2 60", "26-0")
HEADING_250 = ("250", "two five zero", "two, five, zero", "2-5-0", "two fifty")
ANGELS_12 = ("Angels, 12", "Angel 12", "angles 12", "angels one two",
             "angels one, two", "angels twelve", "12,000 feet")
FEET_5000 = ("5,000 feet", "five thousand", "five, thousand feet",
             "5 000 feet", "five tousand feet")
FEET_1500 = ("1,500 feet or below", "1500 feet from below",
             "one thousand five hundred feet or below",
             "one thousand, five hundred feet or below",
             "fifteen hundred or below")
CHANNEL_7 = ("channel seven, push", "channel seven push", "channel 7 to push",
             "generate, push", "button seven, push", "channel, seven, push",
             "channel seven, push out of one")

# What single words and phrases are heard as. From the debriefs, and from how
# speech is misheard in general: the last consonant is lost first, p/t/k and
# b/d/g change places, and Swedes say "sh" for "ch", "t" for "th", "v" for "w".
# In all of these the rest of the call makes clear what was meant.
HEARD = {
    "airborne": ("air born", "airborn", "air bourne"),
    "and wait": ("in wait", "a wait", "await", "in weight", "and weight"),
    "angels": ("angel", "angles", "angle", "engels", "and gels", "angers"),
    "angels twelve": ("angels 12", "angels 1-2", "angels 12th"),
    "below": ("blow", "bellow", "billow", "be low"),
    "bingo": ("bingos", "bing go"),
    "bogey": ("bogie", "boogie", "bogy", "bogi", "bow gay"),
    "break": ("brake", "brakes", "breaks", "bray", "beak", "bleak"),
    "bulls": ("bull", "balls", "bowls", "pulls", "bulse", "bills"),
    "bullseye": ("bulls eye", "bull's eye", "bullseyes", "bulls i",
        "both eye", "bull side", "bowls eye"),
    "channel": ("chanel", "tunnel", "channels", "general", "panel"),
    "clearance": ("clearing", "clearances", "clarence", "clear"),
    "cleared": ("clear", "clears", "cleaned", "cleveland", "clared"),
    "climb": ("climbs", "clime", "crime", "time"),
    "climbing": ("climb", "climbin", "timing", "primed", "claiming"),
    "control": ("patrol", "controls", "can troll", "controlled", "country"),
    "copy": ("coffee", "copying", "copied", "coppy", "coy", "coping"),
    "declare": ("the clear", "declared", "they clear"),
    "defending": ("defend in", "depending", "the fending"),
    "departure": ("departures", "the parture", "depart", "department"),
    "descend": ("descent", "dissent", "the send", "defend", "ascend",
        "descending"),
    "descending": ("descend", "the sending", "dissenting"),
    "dope": ("dough", "hope", "dob", "dote", "dupe"),
    "east": ("yeast", "is", "eased", "beast", "least", "eat"),
    "echo": ("eko", "ecko", "echoes", "a co"),
    "entry": ("entries", "n3", "and tree", "enter", "entre", "and three",
        "country"),
    "exit": ("exist", "exits", "x it", "excite", "next it", "exec"),
    "feet": ("feed", "fit", "feat", "foot", "ft"),
    "final": ("finals", "vinyl", "finally", "fine all"),
    "five thousand": ("5000", "5,000", "5 thousand", "fife thousand"),
    "for": ("far", "fort"),
    "fox": ("box", "folks", "forks", "fax"),
    "fragged": ("flagged", "fragment", "fracked", "frag", "fact", "ragged"),
    "gear": ("here", "year"),
    "going around": ("go around", "going a round", "go in around"),
    "ground": ("round", "brown", "crown", "grand", "ground's", "the ground"),
    "heading": ("had in", "headings", "headed", "hitting", "heading's",
        "heeding", "hiding"),
    "holding": ("holdings", "folding", "hold", "holden", "hoarding",
        "holing"),
    "hornet": ("hornets", "horn at"),
    "hundred": ("hundreds", "100"),
    "in use": ("in youth", "and use", "news", "abuse"),
    "inbound": ("in bound", "unbound", "in bounds", "imbound"),
    "information": ("info", "in formation", "informations"),
    "join": ("joint", "joined", "john", "joining"),
    "kutaisi": ("kutasi", "qutaisi", "kut icy", "kuta easy", "could i see",
        "cutaisi", "kutaisy"),
    "land": ("lend", "lands", "landed", "lance"),
    "left": ("laughed", "lift", "lefts"),
    "line": ("lined", "lying", "lineup", "fine", "nine", "lie", "lines"),
    "line up": ("lineup", "lying up", "line of"),
    "maintain": ("maintained", "maintaining", "main thing"),
    "marking": ("mocking", "parking", "market", "making", "barking",
        "mark in", "marketing"),
    "mayday": ("may day", "made a"),
    "miles": ("mile", "smiles", "myles"),
    "miller": ("mueller", "mirror", "milla", "military"),
    "oscar": ("oskar", "oscars"),
    "overhead": ("over head", "overheard", "overheads"),
    "parking": ("barking", "park", "packing"),
    "picture": ("pitcher", "pictures", "picker"),
    "push": ("pushed", "bush", "posh", "pushing"),
    "qnh": ("q n h", "cue and h", "qnh's", "qn8", "queen h", "cue n h"),
    "ramp": ("ram", "lamp", "ramps", "rant"),
    "ready": ("red", "already", "reddy", "read", "reedy"),
    "request": ("requests", "quest", "requested", "we request"),
    "requesting": ("request", "requested", "questing", "requesting a"),
    "rtb": ("r t b", "rgb", "are to be", "artie b", "r2b", "r.t.b."),
    "runway": ("run way", "one way", "running", "runaway", "run away",
        "runways"),
    "short": ("shorts", "sort", "shot", "chart", "shorter"),
    "sierra": ("siera", "ciara", "see era", "sarah", "see our"),
    "sight": ("site", "side", "cite", "insight", "fight", "sigh"),
    "south": ("self", "mouth", "sauce"),
    "spiked": ("spike", "spiced", "spied"),
    "splash": ("flash", "slash"),
    "stingray": ("sting ray", "stingrays", "string ray", "sting right",
        "dingray", "staying ray", "thinkray", "sting great"),
    "takeoff": ("take off", "take-off", "takeover", "take of"),
    "tanker": ("tankers", "thanker", "anchor"),
    "tasking": ("tasting", "task in", "asking", "task", "taking"),
    "taxi": ("taxing", "tax", "taxie", "text", "taxis", "tacksy", "taxied"),
    "thousand": ("thousands", "tousand", "thousan"),
    "three": ("tree", "free"),
    "time": ("times", "tim"),
    "touch and go": ("touch n go", "touch-and-go", "touching go"),
    "tower": ("power", "hour", "towers", "taller", "tour", "our", "towed"),
    "two five": ("to five", "25", "two fife", "too five", "2 5", "2-5"),
    "vacated": ("vacate", "evacuated", "vacation", "vacating", "they gated",
        "vacay"),
    "vector": ("victor", "factor", "vectors"),
    "via": ("fire", "why a", "by", "wire", "vie"),
    "wait": ("weight", "weigh", "waits", "wade"),
    "west": ("rest", "best", "wes", "vest", "wet"),
}

_POSITION = re.compile(r"\bbullseye (\d{3}) for (\d{1,2})\b", re.IGNORECASE)


def any_position(text: str) -> str:
    """The same call, with a position in it misheard one way or another."""
    return _POSITION.sub(
        lambda said: random.choice(list(POSITIONS.values()))(
            said[1], int(said[2])), text)


def variants(text: str):
    """(word, what it is heard as, the whole call) for every word in HEARD."""
    for word, sounds in HEARD.items():
        if re.search(rf"\b{word}\b", text, re.IGNORECASE):
            for heard in sounds:
                yield word, heard, re.sub(rf"\b{word}\b", heard, text,
                                          flags=re.IGNORECASE)


def one_word(word: str) -> str:
    """A single word misheard, or "" (lost) for one that is not in HEARD."""
    bare = word.lower().strip(".,")
    return random.choice(HEARD[bare]) if bare in HEARD else ""
