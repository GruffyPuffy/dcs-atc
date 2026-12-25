"""The bot against the kneeboard cards, line by line.

The dialogs are read from `scripts/kneeboard.py`, which draws the cards from
the Master Arms wiki. Every pilot line on them is said to the bot, and every
ATC line must be what the bot answers. So the cards, the bot and the SOP cannot
drift apart. If a test here fails, the bot is wrong, not the card.
"""

import ast
import re
from pathlib import Path

import pytest

import simulator
from test_main_flow import (C, G, S, T, _bullseye, _final, _from_field,
                            _new_flight, _past_exit, _ramp, _threshold,
                            fly_to)

SOURCE = Path(__file__).parents[2] / "scripts" / "kneeboard.py"
AGENCY = {"GND": G, "TWR": T, "CTL": C, "AWACS": S}
# Said on the old channel, so the next section is on another one.
PUSH = {"7": "Tower", "8": "Control", "3": "Stingray", "6": "Ground"}
# On the cards and not in the trainer: it has no RAMROD authentication, and
# Stingray hands a flight over without hailing it first.
NOT_FLOWN = ("authenticate",)
NOT_HAILED = "Handoff back to Control"


def _pages():
    for node in ast.parse(SOURCE.read_text()).body:
        if (isinstance(node, ast.Assign)
                and getattr(node.targets[0], "id", "") == "PAGES"):
            return {page["file"]: page
                    for page in ast.literal_eval(node.value)}
    raise AssertionError("no PAGES in scripts/kneeboard.py")


def _lines(page):
    return [line for title, lines in _pages()[page]["sections"]
            for line in (lines[2:] if title == NOT_HAILED else lines)
            if not any(word in line[1] for word in NOT_FLOWN)]


def _whole_flight():
    """Cards 1, 3 and 2 in the order they are flown: out, mission, home."""
    return (_lines("01-start-takeoff") + _lines("03-airborne")
            + _lines("02-rtb-landing"))


def _past_the_exit(sc):
    if sc.brain._pilot("Colt 1-1").exit_gate:
        _past_exit(sc)
    else:  # the light path has no clearance and so no exit
        _from_field(250, 9, 1400.0, 250.0)(sc)


# Where the aircraft is when the pilot says it, or the monitor speaks.
PLACES = [
    (r"on Ramp South", _ramp), (r"holding short", _threshold),
    (r"Tower, Adder1, ready for departure", _threshold),
    (r"contact control on channel 8$", _past_the_exit),
    (r"contact Stingray", _bullseye(65, 40, 12000.0)),
    (r"contact Kutaisi Control", _from_field(90, 45, 12000.0, 270.0)),
    (r"^Kutaisi Control", _from_field(90, 35, 12000.0, 330.0)),
    (r"^Tower, .*Entry East", _from_field(83, 8, 1500.0, 250.0)),
    (r"on final|turning final", _final), (r"contact Ground", _ramp),
]
# What the cards give as an example and the flight decides itself.
VALUES = [
    (r"(?:turn (?:left|right) )?exit \w+", "EXIT"),
    (r"(?:right turnout|left turnout|right turn out|left turn out|"
     r"fly runway heading|runway heading)", "TURNOUT"),
    (r"(?:turn (?:left/right|left|right)|fly) heading \d+", "HEADING"),
    (r"angels \d+", "ANGELS"), (r"wind (?:calm|\d+ \d+ knots)", "WIND"),
    (r"(?:descend and maintain|descend to) \d+ feet", "DESCENT"),
    (r"taxi to ramp \w+ via [\w ]+", "TAXI TO RAMP"),
    (r" high terrain beyond.*", ""),
    (r"high terrain ahead climb when clear of the zone ", ""),
]


def _plain(text):
    """A call without punctuation, agency name and example values.

    The bot names its agency in every call, the cards only in the first.
    """
    text = re.sub(r"[.,!]", " ", text.lower().replace("take-off", "takeoff"))
    text = " ".join(text.replace("adder11", "colt 1-1").split())
    text = re.sub(r"(colt 1-1) (?:ground|tower|control|stingray)(?= \S)",
                  r"\1", text)
    for pattern, name in VALUES:
        text = re.sub(pattern, name, text)
    # "Cleared to land" and the wind, in either order.
    return " ".join(sorted(text.split())) if "land" in text else text


def _pilot_line(sc, text, heard):
    """A line of the card as this flight says it: own name, own numbers."""
    text = text.replace("Adder11", "Colt 1-1").replace("Adder12", "Colt 1-2")
    text = text.replace("Adder1", "Colt 1").replace("north of", "east of")
    text = text.replace("35 miles north", "35 miles east")
    for pattern in (r"(?:turn (?:left|right) )?Exit \w+", r"Angels \d+",
                    r"Ramp \w+ via [\w ]+"):
        told = re.search(pattern, heard)
        if told:
            text = re.sub(pattern.replace(") )?", "),? )?"), told[0], text)
    turnout = re.search(r"(?:left|right) turnout|runway heading", heard)
    if turnout:
        text = text.replace("Right turn out", turnout[0].capitalize())
    heading = re.search(r"heading (\d+)", heard)
    if heading:
        text = text.replace("150 to join", f"{heading[1]} to join")
    feet = re.search(r"(?:maintain|descend to) (\d+) feet", heard)
    if feet:
        text = text.replace("1500 feet", f"{feet[1]} feet")
    text = text.replace("marking bull, 077 for 41", "marking bull, 065 for 40")
    text = text.replace("Kutaisi 200 for 20, angels 5",
                        "Kutaisi 076 for 36, angels 12")
    if "Bullseye 065" in text:
        text = re.sub(r"Angels \d+", "Angels 12", text)
    return text


def _by_radar(check):
    return lambda sc: getattr(sc.brain, check)("Colt 1-1", sc._track())


def _rtb_handoff(sc):
    sc.brain._pilot("Colt 1-1").rtb_control_handoff_not_before = 0.0
    return sc.brain.check_stingray_rtb_handoff("Colt 1-1", sc._track())


def _lead_in(sc):
    """Two sweeps on the way in to the assigned entry."""
    _from_field(83, 14, 5000.0, 260.0)(sc)
    sc.brain.check_arrival_tower_handoff("Colt 1-1", sc._track())
    _from_field(83, 9, 3000.0, 260.0)(sc)


def _vacated(sc):
    sc.brain.check_landing_handoff("Colt 1-1", True, rollout=True)
    return sc.brain.check_landing_handoff("Colt 1-1", False)


# What ATC says without being called.
MONITORED = {
    "contact control on channel 8": _by_radar("check_departure_handoff"),
    "contact stingray on channel 3": _by_radar("check_stingray_handoff"),
    "contact kutaisi control on channel 8": _rtb_handoff,
    "contact ground on channel 6": _vacated,
    "contact tower on channel 7": _by_radar("check_arrival_tower_handoff"),
}


def _fly_card(airfield, lines, start):
    sc = _new_flight(airfield)
    _ramp(sc)
    agency, reply, heard = start, "", ""
    talk = []
    for role, text in lines:
        # "Turning final" already got the clearance (the wiki allows both).
        if role == "P" and "on final" in text and "cleared to land" in reply:
            continue
        for pattern, move in PLACES:
            if re.search(pattern, text, re.IGNORECASE if role != "P" else 0):
                move(sc)
        if role == "CTL" and "contact Tower" in text:
            _lead_in(sc)
        if role in AGENCY:
            check = next((name for words, name in MONITORED.items()
                          if words in text.lower()), None)
            if check and not reply:
                reply = check(sc) or ""
            talk.append((text, reply))
            if reply:
                heard, reply = reply, ""
            continue
        # An answer the card does not show is as wrong as a missing one.
        if reply:
            talk.append(("(nothing)", reply))
            heard, reply = reply, ""
        if role == "W":
            sc.speaker, wing = "Wing", sc.speaker
            said = _pilot_line(sc, text, heard)
            assert sc.brain.handle(said, sc._track(), controller=agency,
                                   speaker="Wing") in ("", None)
            sc.speaker = wing
            continue
        for name, to in (("Ground, ", G), ("Tower, ", T), ("Control, ", C),
                         ("Stingray, ", S)):
            if name in text:
                agency = to
        reply = sc.say(_pilot_line(sc, text, heard), agency) or ""
        pushed = re.search(r"channel (\d), push", text) or re.search(
            r" on (\d), Adder1$", text)
        if pushed:
            assert reply == "", f"{text!r} was answered {reply!r}"
            agency = {"7": T, "8": C, "3": S, "6": G}[pushed[1]]
    if reply:
        talk.append(("(nothing)", reply))
    return talk


# Answered although the cards show no answer: Ground cannot know at the very
# first call that two aircraft check in, and Stingray confirms a position.
EXTRA = {"Colt 1-1, Ground.", "Colt 1-1, Stingray, radar contact."}


def _single_ship(lines):
    """The same cards for one aircraft: no check-ins, and "Tower on 7"."""
    for role, text in lines:
        push = re.fullmatch(r"Adder1, channel (\d), push", text)
        if push:
            yield role, f"{PUSH[push[1]]} on {push[1]}, Adder11"
        elif role != "W" and text != "Adder1":
            yield role, text.replace("two-ship Hornets", "single Hornet"
                                     ).replace("2-ship ", "")


@pytest.mark.parametrize("lines,start", [
    pytest.param(_whole_flight(), G, id="two-ship"),
    pytest.param(list(_single_ship(_whole_flight())), G, id="single"),
    pytest.param(_lines("04-light-path"), T, id="light-path"),
])
def test_every_line_of_the_cards(airfield, lines, start):
    talk = _fly_card(airfield, lines, start)
    assert len(talk) >= 10
    wrong = [(card, reply) for card, reply in talk
             if _plain(card) != _plain(reply)
             and not (card == "(nothing)" and reply in EXTRA)]
    assert wrong == []


@pytest.mark.parametrize("agency,channel,at", [
    (G, "Tower on 7", "Channel 7, Colt 1"),
    (T, "Control on 8", "Control, Colt 1, at 1500 ft"),
    (C, "Stingray on 3", "Stingray, Colt 1"),
    (S, "Control on 8",
     "Kutaisi Control, Colt 1, inbound 35 miles east at Angels 12"),
    (C, "Tower on 7", "Tower, Colt 1, Entry East"),
    (T, "Ground on 6", "Ground, Colt 1, requesting taxi to parking")])
@pytest.mark.parametrize("wording", [
    "{0}, Colt 1-1", "{0}, Colt one one", "{0}", "{1} on channel {2}, Colt 1",
    "{1} on {3}. Colt 1-1.", "Roger, {0}, Colt 1", "Colt 1, {0}"])
def test_the_answer_to_a_handoff_ends_the_talk(airfield, agency, channel, at,
                                               wording):
    name, number = channel.split(" on ")
    word = {"7": "seven", "8": "eight", "3": "three", "6": "six"}[number]
    sc = fly_to(airfield, at)
    before = sc.phase()
    assert sc.say(wording.format(channel, name, number, word), agency) == ""
    assert sc.phase() == before


@pytest.mark.parametrize("said,agency,at,answer", [
    ("Colt 1, request Tower on 7", G, "Channel 7, Colt 1", "contact Tower"),
    ("Colt 1, is Tower on 7", G, "Channel 7, Colt 1", "7"),
    ("Tower, Colt 1, at runway 25, ready for departure", T,
     "Tower, Colt 1, at runway 25, ready for departure", "line up")])
def test_a_request_is_no_such_answer(airfield, said, agency, at, answer):
    assert answer in fly_to(airfield, at).say(said, agency)


def test_control_never_leaves_a_returning_pilot_waiting(airfield):
    at = "Kutaisi Control, Colt 1, inbound 35 miles east at Angels 12"
    sc = fly_to(airfield, at)
    _from_field(90, 35, 12000.0, 330.0)(sc)
    assert sc.say("Kutaisi Control, Colt 1", C) == "Colt 1-1, Control."
    assert "to join via Entry East" in sc.say("Kutaisi Control, Colt 1", C)


@pytest.mark.parametrize("name", ["sop", "two_ship"])
def test_the_simulated_flight_speaks_the_cards(airfield, tmp_path, name):
    def spoken(text):
        text = _plain(re.sub(r"Adder1\b", "Colt 1", text))
        text = re.sub(r"ramp \w+(?: via [\w ]+)?(?= colt)|\d{3} for \d+|"
                      r"\d+ miles \w+|\b\d+ to join|entry \w+|state [\d.]+",
                      "#", text)
        return re.sub(r"information \w+|\(|\)|colt 1(?:-\d)?|[#\s]", "", text)
    cards = _whole_flight()
    if name == "sop":
        cards = list(_single_ship(cards))
    cards = {spoken(text) for role, text in cards if role in "PW"}
    cards |= {spoken("vacate left, Adder11")}  # Tower's own instruction
    flown, _ = simulator.transcript(name, airfield, tmp_path)
    said = [line.split(": ", 1)[1] for line in flown.splitlines()
            if "Colt" in line.split(" > ")[0] and " > " in line]
    assert [text for text in said if spoken(text) not in cards] == []
