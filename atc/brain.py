"""Rules-based ATC brain: recognize intents, produce canned ATC replies.

Deliberately dumb and deterministic — no LLM. Regexes tolerate the STT errors
we see in practice ("cold one" for "Colt 1", "Kutais/Kutasi" for "Kutaisi").

Reply wording lives in `phraseology.json` (templates with {placeholders}), so it
can be tuned to a community's SOP without touching this file. The *logic* — which
call triggers which intent, and the per-pilot state machine — stays here.

The brain is **controller-aware**: Ground, Tower and Control each answer their
own calls (see ATC.md §11). The bot maps the frequency a transmission arrived on
to a controller and passes it to `handle()`.

When a live position is available (from the DCS state bridge), replies become
distance-aware: an inbound call outside the CTR gets "report entering the
control zone", inside the CTR gets a radar-contact + downwind clearance.
"""

from __future__ import annotations

import json
import math
import random
import re
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

import coach
import combat
import deviations
import formation
import hearing
import questions
import smalltalk
import tactical
import terrain
import topgun
import wrong_readbacks
from atis import wind_speed_kt
from callsigns import CallsignRegistry, flight_name
from ctr import AircraftTrack, CtrEvent
from airspace import (DEPARTURE_CLIMB_RADAR_FALLBACK_MARGIN_NM,
                      GATE_ARC_HALF_ANGLE_DEG, _destination, bearing_distance)
from state_client import slot_callsign

TOWER = "Kutaisi Tower"
RUNWAY = "25"
DEFAULT_PHRASEOLOGY = Path(__file__).with_name("phraseology.json")

RADIO_NORMAL_POLICY = ("normal", 2.0)
RADIO_ANSWER_POLICY = ("answer", 5.0)
RADIO_EMERGENCY_POLICY = ("emergency", 2.0)
# Closer than this, a flight cleared to land is on final, whatever it says.
CLEARED_FINAL_NM = 5.0
_COMPASS = {"north": 0, "northeast": 45, "east": 90, "southeast": 135,
            "south": 180, "southwest": 225, "west": 270, "northwest": 315}
_DIRECTION = r"(?:north ?east|north ?west|south ?east|south ?west|north|south|east|west)"
# The whole call is a position, with nothing it is measured from.
_UNNAMED_POSITION_RE = re.compile(
    r"(?:(?:and|my|our|position|is|we are|we re|i am|i m|now|currently|about|"
    r"approximately|roughly|at) )*"
    rf"(?:(?P<m1>\d{{1,3}}) (?:(?:nautical )?miles? |nm )?(?:out )?(?:to the )?"
    rf"(?P<d1>{_DIRECTION})"
    rf"|(?P<d2>{_DIRECTION}) (?P<m2>\d{{1,3}}) (?:nautical )?(?:miles?|nm)"
    r"|(?P<bearing>[0-3]\d\d) (?:for|at) (?P<range>\d{1,3})(?: miles?| nm)?)"
    r"(?: (?:at )?(?:angels? \d+|\d[\d ]* ?(?:feet|ft)))?(?: is correct)?")
# A readback given twice within this time asks whether ATC heard it.
READ_BACK_AGAIN_S = 60.0
_CLEARANCE_GIVEN_RE = re.compile(
    r"\b(?:after departure|cleared|climb to|descend|to join via|heading)\b", re.I)
_READBACK_WORDS_RE = re.compile(
    r"\b(?:after departure|clear(?:ed)?|climb\w*|descend\w*|join\w*|heading|via|"
    r"hold short|taxi|turn|angels|below|feet|exit|entry)\b")
_FLYING_REPORT_RE = re.compile(
    r"\b(?:request\w*|passing|passed|reach\w*|level\w*|maintaining|established|"
    r"holding short|on final|turning final|in the break|airborne|rolling|vacat\w*|"
    r"ready|inbound|in sight|say again)\b")
_PUSH_RE = re.compile(r"\bcontact (?:[\w-]+ )?[\w-]+ on channel\b", re.I)
# A departing pilot who names an exit wants it with one of these words.
_EXIT_WISH_RE = re.compile(
    r"\b(intentions?|intend\w*|request\w*|like|prefer|want\w*|plan\w*|leav\w+|"
    r"depart\w*|clearance|possible|please|heading|headed|going|can|could|"
    r"information)\b")
# After the clearance only words that ask; the rest may be its readback.
_EXIT_CHANGE_RE = re.compile(
    r"\b(request\w*|like|prefer|want\w*|rather|instead|possible|please|"
    r"can (?:we|i)|could (?:we|i)|may (?:we|i)|change)\b")
_EXIT_READBACK_RE = re.compile(
    r"\bafter departure\b|\bor below\b|\bcleared\b|\b(?:what|which|confirm)\b")
READBACK_REMINDER_DELAY_SEC = 20.0
DEFAULT_READBACK_RETRIES = 1

# Only clearances with an immediate, specific readback expectation arm the
# reminder. Reports, handoffs, challenges, and generic answers do not.
READBACK_REMINDER_KEYS = frozenset({
    "departure_exit", "departure_exit_straight",
    "taxi", "taxi_parking", "line_up",
    "lineup_readback", "lineup_readback_straight", "lineup_readback_left",
    "takeoff", "cleared_land", "cleared_overhead", "touch_and_go_approved",
    "vacate_runway",
    "control_join", "control_join_straight", "control_join_nohdg",
    "control_join_requested", "control_join_requested_straight",
    "control_join_requested_nohdg", "control_climb", "control_descend",
    "control_descend_step", "control_descend_step_terrain",
    "control_descend_terrain", "stingray_training_task",
})

# These are replies where a pilot is reasonably expected to answer promptly:
# clearances/readbacks in the MA SOP, explicit requests for a report or repeat,
# corrections/challenges, and frequency handoffs. Reports requested for a later
# point in the flight deliberately stay on the normal gap.
RADIO_ANSWER_KEYS = frozenset({
    "taxi", "taxi_parking", "hold_short", "hold_short_traffic",
    "line_up", "lineup_readback", "lineup_readback_straight",
    "lineup_readback_left", "takeoff",
    "cleared_land", "cleared_overhead", "touch_and_go_approved",
    "vacate_runway", "rejoin_circuit", "touch_and_go_later",
    "departure_exit", "departure_exit_straight", "inbound_inside",
    "control_join", "control_join_straight", "control_join_nohdg",
    "control_join_requested", "control_join_requested_straight",
    "control_join_requested_nohdg",
    "control_climb", "control_descend", "control_descend_step", "control_descend_step_terrain",
    "control_descend_terrain",
    "control_too_early", "continue_approach", "position_challenge",
    "hold_short_final", "hold_short_number", "vacating_ack",
    "continue_number", "continue_departure", "too_high_break",
    "entry_deviation", "climb_reminder", "descend_reminder",
    "speed_reminder",
    "tower_position_bra_challenge", "tower_report_position", "vectors",
    "contact_ground", "contact_tower", "contact_tower_from_control",
    "contact_tower_terrain",
    "contact_control", "contact_control_terrain", "contact_stingray", "contact_agency",
    "control_handoff_repeat", "stingray_contact_control",
    "ground_info", "ground_info_weather", "ground_info_readback",
    "ground_info_runway_correction", "ground_info_readback_prompt",
    "ground_info_final_continue",
    "readback_incomplete", "readback_incomplete_retry",
    "say_again", "say_again_no_callsign",
    "speed_position_unknown", "speed_restriction_ctr",
    "stingray_bullseye_challenge", "stingray_marking_unclear",
    "stingray_angels_rounding",
    "stingray_angels_and_position", "stingray_radar_contact_altitude",
    "stingray_training_cancelled", "stingray_training_no_active",
    "cancel_clarify",
    "control_picture_challenge", "control_picture_unclear",
    "position_reference_prompt",
})

# Safety-priority traffic bypasses a pending ATC gap, while the SRS transmit
# loop still waits for the current radio user to stop transmitting.
RADIO_EMERGENCY_KEYS = frozenset({
    "go_around", "go_around_traffic", "go_around_ack",
    "runway_incursion", "ctr_warning", "altitude_bust",
    "terrain_alert", "takeoff_uncleared", "takeoff_uncleared_exit",
    "emergency_not_implemented",
})


# Tower instructions that replace whatever "say again" would otherwise replay.
# A go-around belongs here because it withdraws the landing clearance: replaying
# "cleared to land" after it would be unsafe.
TOWER_REPLAY_KEYS = frozenset({
    "line_up", "lineup_readback", "lineup_readback_straight",
    "lineup_readback_left",
    "cleared_overhead", "cleared_land", "touch_and_go_approved",
    "vacate_runway", "go_around", "go_around_traffic", "go_around_ack",
    "rejoin_circuit",
})
# The same for Control, whose readback checks keep `last_clearance` as it is.
CONTROL_REPLAY_KEYS = frozenset({
    "control_climb", "control_descend", "control_descend_step", "control_descend_step_terrain",
    "control_descend_terrain",
    "control_too_early", "control_join", "control_join_straight",
    "control_join_nohdg", "control_join_requested",
    "control_join_requested_straight", "control_join_requested_nohdg",
    "contact_stingray", "contact_tower_from_control", "contact_tower_terrain",
    "control_handoff_repeat",
})
GO_AROUND_KEYS = frozenset({"go_around", "go_around_traffic", "go_around_ack",
                            "rejoin_circuit"})


def radio_policy_for_key(key: str) -> tuple[str, float]:
    """Return the scheduling policy for one phraseology template key."""
    if key in RADIO_EMERGENCY_KEYS:
        return RADIO_EMERGENCY_POLICY
    if key in RADIO_ANSWER_KEYS:
        return RADIO_ANSWER_POLICY
    return RADIO_NORMAL_POLICY

# How far Control and Tower look when a pilot asks for traffic.
TRAFFIC_ADVISORY_NM = 20

# How close (NM) a pilot must be to a named entry gate for an "at the entry"
# report to be accepted. Beyond this, Control challenges the position instead of
# handing the flight to Tower (a pilot who is not actually at the entry point
# should not be handed off).
ENTRY_REPORT_RADIUS_NM = 5.0
# Within this distance of the assigned entry, "approaching entry" is accepted.
APPROACHING_ENTRY_NM = 10.0
EXIT_REPORT_RADIUS_NM = 1.5  # retained for legacy map clients

# Arrival descent is stepped by distance to the entry gate: beyond
# `DESCENT_INTERMEDIATE_NM` -> intermediate step-down (5000 ft); at or within
# it -> final altitude (1500 ft). The closer final-descent monitor is a
# backstop if the voice exchange or readback is missed.
DESCENT_FINAL_NM = 15.0
DESCENT_INTERMEDIATE_NM = 25.0
DESCENT_INTERMEDIATE_FT = 5000
# Over high ground the descent follows the terrain on the straight line to the
# entry (terrain.py): steps keep this clearance and are rounded up to a whole
# thousand; the final altitude waits until the ground ahead allows it. At
# `DESCENT_LATEST_NM` the pilot gets it anyway, to use when clear of terrain,
# because Tower takes over soon after.
TERRAIN_CLEARANCE_FT = 1000
FINAL_DESCENT_MAX_GROUND_FT = 1000
DESCENT_LATEST_NM = 7.0
DESCENT_NEXT_STEP_FT = 3000  # do not step down for less than this
DESCENT_NEXT_STEP_NM = 10.0  # nor closer than this: the last one is near
# An exit is "high terrain" when the ground rises above this within the range.
HIGH_EXIT_GROUND_FT = 3000
HIGH_EXIT_RANGE_NM = 10.0
CLIMB_GROUND_RANGE_NM = 30.0  # the climb level clears the ground this far out
# Pattern altitude Control descends an arrival to, and the slop for "you are
# there" (altimeter / radar, not a hard deck).
PATTERN_ALT_FT = 1500
PATTERN_ALT_SLOP_FT = 200
# The radar-driven landing clearance is a BACKSTOP for a silent pilot: it
# must fire EARLY enough to be useful — before the typical "on final" call
# point (~2 NM), not at it. A post-break final is flown from ~3 NM, so 3 NM
# gives the voice call the whole final to happen (and win), while a silent
# pilot is cleared with ~1 minute to run before the threshold (debrief
# 2026-10-18 21:24: the 2 NM backstop would have fired during the flare).
RADAR_CLEAR_NM = 3.0
# How close an arrival may come before it is sent around: to a runway with
# someone on it, and to one that was promised to someone else.
GO_AROUND_NM = 1.0
# So long the takeoff clearance of the lead is good for the wingmen behind.
TAKEOFF_COVERED_S = 300.0
GO_AROUND_WAITING_NM = 0.5
# Lower than this on final is an approach, and not the way to the break.
LOW_FINAL_FT = 1000.0
# How long a pilot who breaks off has to say so, before Tower says something.
FLEW_AWAY_WAIT_S = 12.0
# A touch-and-go may be cleared before the last turn. So long it keeps others
# off the runway, also while the pilot is still on downwind.
TOUCH_AND_GO_VALID_S = 240.0
# A wingman so much further round the circuit than the lead is still with them.
SAME_APPROACH_NM = 4.0
_BREAKS_OFF_RE = re.compile(
    r"\b(?:wav(?:e|ing) ?off|going missed|(?:discontinu|abort|break)\w* "
    r"(?:off )?(?:the |my |our )?(?:approach|landing)|overshooting|"
    r"unable to land)\b")
_REJOINS_RE = re.compile(
    r"\b(?:re-?join\w*|join\w*|back (?:to|on|in|into)|turning)\b.*"
    r"\b(?:down ?wind|pattern|circuit)\b")
_TOUCH_AND_GO_RE = re.compile(
    r"\btouch(?:\s+|-)and(?:\s+|-)go\b"
    r"|\b(?:request\w*|for|like|want)\b(?: \w+){0,3} (?:the option|bounce|"
    r"closed (?:pattern|traffic)|pattern work|(?:another|one more) "
    r"(?:pattern|circuit))\b"
    r"|\bstay(?:ing)? in the (?:pattern|circuit)\b")
_FULL_STOP_RE = re.compile(
    r"\bfull[ -]stop\b|\b(?:no|cancel|negative|without)(?: the| my)? "
    r"touch(?:\s+|-)and(?:\s+|-)go\b")
# Something else in the same call that Tower has to look at.
_CIRCUIT_REPORT_RE = re.compile(
    r"\b(?:final|base|br(?:eak|ake)|down ?wind|entry|sight|visual|inbound|"
    r"bulls\w*|miles?)\b")
# A line-up clearance that is not used for this long no longer stops others.
# A jet just taking off that wants to land again says one of these.
_COMING_BACK_RE = re.compile(
    r"\b(?:(?<!others )(?<!other )(?<!anyone )(?<!traffic )inbound|"
    r"land(?:ing)?|return(?:ing)?|rtb|(?:coming|turning|heading) "
    r"back|abort\w*|request\w*|pattern|circuit|closed|touch|go(?:ing)? around|"
    r"on the go|down ?wind|cross ?wind|up ?wind|final|break|emergency)\b")
RUNWAY_CHANGE_MAX_S = 900.0  # how long traffic may hold up a runway change
LINE_UP_VALID_S = 120.0
# A pilot's spoken "on final" is checked primarily against the final-approach
# wedge. Allow a wide heading spread so wind correction and small alignment
# inputs do not provoke a false position challenge; the radar landing-clearance
# backstop keeps its separate, stricter established-final check.
ON_FINAL_REPORT_HEADING_TOLERANCE_DEG = 90.0
# Departure climb targets cycle through Angels 12–18. This is a trainer
# variation for flight-to-flight altitude variety; the assignment is stored on
# each pilot and drives that flight's Stingray handoff.
DEPARTURE_CLIMB_ANGELS_MIN = 12
DEPARTURE_CLIMB_ANGELS_MAX = 18
DEFAULT_DEPARTURE_CLIMB_ANGELS = 15
ANGELS_HANDOFF_SLOP_FT = 500
STINGRAY_TRAINING_INSIDE_SAMPLES = 3
BLUE_COALITION = 2  # DCS side of a pilot we cannot find among the live units
# Master Arms describes the RTB handoff as usually occurring 25–80 NM from
# base. Use a single midpoint trigger; a pilot can still request Control early.
RTB_CONTROL_HANDOFF_NM = 50.0
RTB_CONTROL_HANDOFF_DELAY_SEC = 5.0
LATE_READBACK_S = 60.0  # of a training task, after "no further readback needed"

# Bullseye picture-call tolerance. The pilot reads bullseye off their HSI and
# STT mangles numbers, so a call is only "off" when it is clearly wrong; an off
# call is coached, never blocked (the flight continues either way).
# Recorded flights: honest calls are within 3 degrees and mostly 1 mile, but a
# fast jet moves 2 miles while its pilot talks. The SOP report to Stingray is
# the exercise itself; everywhere else a rough position is good enough.
BULLSEYE_TOLERANCE_DEG = 15.0
# Figures that had to be guessed from a garbled call must fit better, or a
# wrong position could be made right.
GUESSED_TOLERANCE_DEG = 10.0
GUESSED_TOLERANCE_NM = 3.0
ROUGH_TOLERANCE_DEG = 20.0
FIRST_CONTACT_S = 10.0  # how long Control waits after "Adder 1-1, Control"
MIC_OPEN_MAX_S = 45.0  # a call that never ended is forgotten after this
BULLSEYE_TOLERANCE_NM = 5.0
RANGE_TOLERANCE_SHARE = 0.1  # of a long distance
ROUGH_RANGE_TOLERANCE_SHARE = 0.15
# Angels tolerance for a picture call, in whole Angels either side of the
# rounded actual altitude (e.g. actual Angels 16 accepts a report of 15–17).
ANGELS_TOLERANCE = 1

# How many consecutive polls with the aircraft on the runway before the
# "vacate immediately" incursion warning fires (~2 s poll cadence -> 10 s).
# A pilot creeping forward to line up right after the Ground->Tower handoff
# clips the pavement briefly; warning them then is noise, not safety.
INCURSION_POLLS = 5
# A pilot who was never told to hold short, only sent to Tower, gets longer.
INCURSION_POLLS_HOLDING = 12
DEVIATION_WAIT_S = 6.0
# Above this, an arrival is told to descend before the overhead break.
BREAK_MAX_ALT_FT = 4500

# Spoken number words -> digits. STT writes what it *hears*, so a clearance
# figure arrives as words ("runway seven", "QNH two nine nine six") while every
# intent regex is written for the digits a DCS pilot reads off the cockpit.
# Covers digit words, teens and tens so compound altides ("angels thirty two")
# parse as 32, not as 302.
_ONES = {"zero": "0", "one": "1", "two": "2", "three": "3", "four": "4",
         "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
         "niner": "9"}
_TEENS = {"ten": "10", "eleven": "11", "twelve": "12", "thirteen": "13",
          "fourteen": "14", "fifteen": "15", "sixteen": "16",
          "seventeen": "17", "eighteen": "18", "nineteen": "19"}
_TENS = {"twenty": "20", "thirty": "30", "forty": "40", "fifty": "50",
         "sixty": "60", "seventy": "70", "eighty": "80", "ninety": "90"}
_NUMBER_WORDS = {**_ONES, **_TEENS, **_TENS}

# Casual speech and Whisper commonly render these number pronunciations as
# ordinary words. They are only applied by the readback decoder, where the
# clearance supplies the expected value; they are not global STT rewrites.
_READBACK_NUMBER_ALIASES = {
    "wun": "one", "won": "one",
    "too": "two", "to": "two",
    # Whisper can render spoken "two" as the letter Q in a runway readback
    # ("Q5" for runway 25). Applied only by the context-gated readback decoder;
    # "QNH" remains its own token and its pressure digits are unaffected.
    "q": "two",
    "tree": "three", "free": "three",
    "fower": "four", "for": "four",
    "fife": "five",
    "ait": "eight", "ate": "eight",
}
# What STT wrote for the taxiways of a clearance.
_TAXIWAY_SOUNDS = {
    "is here": "sierra",  # observed for "Sierra" in the MP debrief
    "see era": "sierra",
    "sea era": "sierra",
    "siera": "sierra",
    "cr echo": "sierra echo",
    "cra go": "sierra echo",  # observed for "Sierra Echo"
    "number": "november",
    "no member": "november",
    "whisky": "whiskey",
}
# Words that Whisper writes for a compass name after "exit", "entry" or "ramp".
# Used only to look for the value the clearance expects.
_COMPASS_SOUNDS = {
    "north": "nor|norse|norf|forth", "south": "sow|mouth|sout|souf",
    "east": "beast|yeast|least|eased|feast|is|ist|est|eat", "west": "rest|vest|wes|best|wet|weft|est|wist",
}
# Stingray-only STT renderings of the radio abbreviation RTB (including the
# observed R2D-style transcripts). These are intentionally not global aliases.
_RTB_STT_VARIANT = r"(?:rtb|rg[bv]|r\s*2\s*[- ]?\s*[bd]|r\s*[- ]?\s*t\s*[- ]?\s*[bdv])"
_RTB_INTENT_RE = re.compile(
    rf"\b(miller time|bingo|joker|bugout|bug out|bugging out|winchester|"
    rf"{_RTB_STT_VARIANT}|return(?:ing)?\s+to\s+(?:(?:the\s+)?base|land|the field|the boat)|"
    rf"(?:want|need|like|ready|time)\s+(?:for\s+(?:me|us)\s+)?to\s+(?:go|get|head|come|fly|turn)\s+(?:back\s+)?(?:home|to\s+(?:the\s+)?base)|"
    rf"com(?:e|ing) back (?:to|and) land|return(?:ing)?\s+home|going home|head(?:ing)?(?: back)? "
    rf"(?:to base|home)|"
    rf"request(?:ing)?\s+(?:to\s+)?(?:{_RTB_STT_VARIANT}|return)|"
    rf"recover(?:ing|y))\b", re.IGNORECASE)
# More ways to say it to Stingray, where nothing else can be meant.
_STINGRAY_HOME_RE = re.compile(
    r"(?!.*\b(?:not|don't|won't|request\w*|vectors?|where|how)\b).*"
    r"\b(?:com(?:ing|e) home|(?:back|returning) to (?:the )?(?:base|kutaisi)|"
    r"(?:heading|going|coming) back(?=\W*$|,))")
_STINGRAY_TRAINING_CANCEL_RE = re.compile(
    r"\b(?:abort|end|stop|cancel|skip)\s+"
    r"(?:(?:the|this|current)\s+)?"
    r"(?:(?:training)\s+)?(?:task(?:ing)?|training)\b",
    re.IGNORECASE)

# A wind check on its own. Matched against the whole request, so "on final,
# wind check" still reaches the landing handler (whose clearance states it).
_WIND_CHECK_RE = re.compile(
    r"(?:and\s+)?(?:(?:tower|ground|control)\s+)?"
    r"(?:(?:request(?:ing)?|say|confirm|give me)\s+)?(?:the\s+|a\s+)?"
    r"(?:(?:current|surface)\s+)?"
    r"(?:winds?\s+(?:check|information|please)|(?<=say )winds?|"
    r"(?<=request )winds?|(?<=requesting )winds?)"
    r"|(?:what's|what is|how's|how is)\s+the\s+(?:current\s+|surface\s+)?"
    r"winds?")
_RADIO_CHECK_RE = re.compile(
    r"(?:request(?:ing)?\s+)?(?:radio|comm|comms)\s+check|"
    r"how do you (?:read|copy)(?: me)?")
_TACTICAL_CALL_RE = re.compile(r"\b(picture|declare|bogey dope|snap)\b")
# "What's the runway in use?", "say active runway".
_RUNWAY_CHECK_RE = re.compile(
    r"(?:(?:what's|what is|which|which is|say|confirm|request(?:ing)?)\s+)"
    r"(?:the\s+)?(?:(?:active\s+)?runway(?:\s+is)?(?:\s+in\s+use)?)")
# "I just want to report an F-16 on the ramp": a remark, not a flight report.
_REMARK_RE = re.compile(r"\b(?:want(?:s|ed)?|like) to report\b")
_FLIGHT_REPORT_RE = re.compile(
    r"\b(?:runway|sight|entry|exit|holding|short|final|base|position|airborne|"
    r"vacated|emergency|inbound|bulls?\S*|marking|angels)\b")
# "Standing here in front of the runway and want to fly", without the words
# "holding short". The live position is checked before it is believed.
_AT_RUNWAY_RE = re.compile(
    r"\b(?:at|in front of|next to|before|short of)\s+the\s+(?:active\s+)?"
    r"runway\b.*\b(?:ready|waiting|want|like|fly|depart\w*|take\s?off)\b"
    r"|\b(?:ready|waiting)\b.*\b(?:at|in front of|before|short of)\s+the\s+"
    r"(?:active\s+)?runway\b"
    # "Ready, runway 25", but not "ready to taxi, runway 25".
    r"|\bready[\s,]+(?:at\s+|for\s+)?runway\b")
# "We are good to roll out to the runway": a taxi request without "taxi".
_ROLL_TO_RUNWAY_RE = re.compile(
    r"\b(?:ready|good|like|want|need|can|could|may|request\w*)\b.*"
    r"\b(?:move|roll|go|head|proceed|drive)\b.*\b(?:taxiway|runway)\b")
# "What's my assigned altitude?"
_ALTITUDE_QUESTION_RE = re.compile(
    r"\b(?:what(?:'s|s| is| was)?|which|confirm|say)\s+(?:\w+\s+){0,2}"
    r"(?:altitude|angels|level)\b(?!\D*\d)"
    r"|\bhow (?:high|low) (?:can|may|am|are|do) (?:i|we)\b")
# A pilot introducing themselves on the ramp, as opposed to a taxi call.
_ATIS_LETTER_RE = re.compile(
    r"\b(?:information|info)\s*,?\s*(?:[a-z]\b|alpha|bravo|charlie|delta|echo|"
    r"foxtrot|golf|hotel|india|juliet|kilo|lima|mike|november|oscar|papa|"
    r"quebec|romeo|sierra|tango|uniform|victor|whiske?y|x-ray|yankee|zulu)\b")
_AIRCRAFT_INTRO_RE = re.compile(
    r"\b(?:singleton|single|\w+[ -]ship|hornets?|vipers?|tomcats?|eagles?|"
    r"f-?\d+)\b")
# "What's my position to Bulls?", "say my position".
_OWN_POSITION_RE = re.compile(
    r"\b(?:what's|what is|whats|say|confirm|request(?:ing)?|give me)\s+"
    r"(?:my|our)\s+(?:current\s+)?(?:position|bulls?eye|bulls?)\b")
# "We do not wish to return", "not returning to base", "not RTB".
_DECLINES_RETURN_RE = re.compile(
    r"\b(?:not|don't|dont|won't|no longer)(?:\s+\w+){0,3}?\s+"
    r"(?:return\w*|rtb|recover\w*|inbound)\b")
# "Departing Kutaisi exit west": leaving the field, whatever comes after.
_LEAVING_FIELD_RE = re.compile(
    r"\b(?:depart(?:ed|ing)|leaving|left)[\s,]+"
    r"(?:the\s+)?(?:kutaisi|field|airfield|exit)\b")

# "Inbound Romeo 82 for a bombing run", "inbound the range": outbound for us.
_INBOUND_RANGE_RE = re.compile(
    r"\bi\.?\s?p\.?[\s,]+inbound\b(?!\W*(?:kutaisi|field|base|home))|"
    r"\binbound[\s,]+(?:to\s+|for\s+|from\s+)?(?:(?:the|our|a)\s+)?"
    r"(?:ip\b|(?:romeo|r)[\s-]*\d|(?:bombing\s+)?(?:range|target(?:\s+area)?)\b"
    r"(?!\W*(?:\d|kutaisi|field|base))|bombing\s+run\b)")
# "Outbound to Romeo 82", "going to the range", "continuing outbound". Only for
# a call that nothing else on Stingray understood, and never one that asks for
# something or names home.
_OUTBOUND_RE = re.compile(
    r"(?!.*\b(?:kutaisi|field|airfield|base|home|entry|land\w*|rtb|request\w*|"
    r"where|what|how|when|vectors?|not|unable)\b)"
    r".*\b(?:out\s?bound\b|(?:heading|proceeding|moving|going|flying|turning|"
    r"routing|departing|continuing|direct|en ?route|on (?:my|our) way)\s+"
    r"(?:out\s+)?(?:(?:to|towards?|for|on)\s+)?(?:(?:the|our|my|a)\s+)?"
    r"(?:(?:romeo|r)[\s-]*\d|(?:bombing\s+)?range\b|target\b|"
    r"bombing\s+run\b))")
# "Slowing, 300 knots or below" after "reduce speed". Every word must fit, as
# misheard as they come ("is loading", "free 50 knots").
_SPEED_ANSWER_RE = re.compile(
    r"(?=.*\b(?:slow\w*|loading|lowing|reduc\w*|decelerat\w*|speed|knots|"
    r"copy|roger|wilco)\b)"
    r"(?:\W*\b(?:slow\w*|loading|lowing|reduc\w*|decelerat\w*|speed|knots|copy|"
    r"roger|wilco|is|are|we|we're|i|i'm|am|and|to|now|down|the|free|three|tree|"
    r"hundred|fifty|zero|\d+|or|below|less|under|inside|control|zone|will|"
    r"sorry)\b)+\W*")

# Whole-request cancellation wording (see `_cancellation_kind`). Both are used
# with fullmatch, so a keyword inside a longer call never cancels anything.
_CANCEL_EXPLICIT_RE = re.compile(
    r"(?:(?:we're|we are|i'm|i am|request(?:ing)?(?:\s+to)?)\s+)?"
    r"(?:(?:cancel(?:l?ing)?|abort(?:ing)?)"
    r"(?:\s+(?:cancel(?:l?ing)?|abort(?:ing)?))*"
    r"(?:\s+(?:my|the))?"
    r"(?:\s+(?:take\s?off|landing|departure|taxi|approach|inbound|break|"
    r"descent|climb))?(?:\s+clearance)?(?:\s+runway\s+\d{1,2})?"
    r"|cancellation\s+of\s+(?:my|the)\s+clearance"
    r"|disregard\s+(?:my|the)\s+clearance)")
_CANCEL_AMBIGUOUS_RE = re.compile(
    r"(?:disregard|scratch|belay|cancel)\s+(?:that|this|it|"
    r"(?:my\s+)?last(?:\s+(?:call|transmission))?)"
    r"|disregard|scratch|belay|do not cancel|don't cancel|you said cancel"
    r"|disregard\s+(?:(?:we're|we are)\s+)?descending")

# The words a figure may be built from, longest first so "twenty" is preferred
# over a hypothetical "two" prefix match inside it.
_FIGURE_WORD = "|".join(sorted(_NUMBER_WORDS, key=len, reverse=True))

# A spoken figure after a number context: a runway, channel, heading or
# altitude. Both the digit-by-digit form ("heading one four four" -> 144) and
# the compound form ("angels thirty two" -> 32) are captured, with an optional
# trailing "thousand" ("flight level two four zero", "angels two one thousand").
_FIGURE_CONTEXT_RE = re.compile(
    r"\b(runway|channel|heading|angels?|altitude|flight level)\s+"
    rf"((?:(?:{_FIGURE_WORD})\s*){{1,4}}(?:thousand)?)",
    re.IGNORECASE)

# Departure check-ins also commonly report altitude as "at one thousand feet".
# Keep this recognition scoped to an explicit altitude unit rather than treating
# arbitrary spoken numbers after "at" as numeric context.
_SPOKEN_ALTITUDE_WORD = rf"(?:{_FIGURE_WORD}|hundred|thousand)"
_SPOKEN_ALTITUDE_REPORT_RE = re.compile(
    rf"\bat\s+(?:\d+|{_SPOKEN_ALTITUDE_WORD}"
    rf"(?:\s+{_SPOKEN_ALTITUDE_WORD})*)\s+(?:feet|ft)\b",
    re.IGNORECASE)


# "Passing 1400 feet", a departure's first call to Control.
_PASSING_ALTITUDE_RE = re.compile(
    r"\b(?:passing|through|leaving)\s+(?:altitude\s+)?[\d,]+\s*(?:feet|ft)\b",
    re.IGNORECASE)


def _fold_spoken_hundreds(text: str) -> str:
    """ "one thousand five hundred" and "fifteen hundred" -> "1500".

    A number word right before belongs to the same figure ("two one thousand
    five hundred"), so that is left alone rather than misread.
    """
    small = rf"(?:{'|'.join([*_TEENS, *_ONES])}|\d{{1,2}})"

    def fold(match: re.Match) -> str:
        if re.search(rf"\b(?:{_FIGURE_WORD})\s+$", text[:match.start()],
                     re.IGNORECASE):
            return match.group(0)
        thousands, hundreds = (
            int(_NUMBER_WORDS.get((g or "0").lower(), g or "0"))
            for g in match.groups())
        return str(thousands * 1000 + hundreds * 100)

    return re.sub(rf"\b(?:({small})\s+thousand\s+(?:and\s+)?)?"
                  rf"({small})\s+hundred\b", fold, text, flags=re.IGNORECASE)


def _join_figures(text: str) -> str:
    """ "Runway two-five", "2-5 in use" and "Q5 in use" as 25, for reading."""
    figure = rf"(?:\d|{'|'.join(_ONES)}|niner)"

    def joined(figures: str) -> str:
        return "".join(
            word if word.isdigit() else _ONES.get(word.lower(), "9")
            for word in re.findall(r"\d|[a-z]+", figures, re.IGNORECASE))

    # Only where a number belongs: "Ford 2-1" is a callsign.
    run = rf"{figure}(?:-{figure})+\b"
    text = re.sub(rf"\b(runway|heading|qnh|channel|altitude|angels)([\s,]+)({run})",
                  lambda m: m.group(1) + m.group(2) + joined(m.group(3)), text,
                  flags=re.IGNORECASE)
    text = re.sub(rf"\b{run}(?=\s+in use\b)", lambda m: joined(m.group(0)),
                  text, flags=re.IGNORECASE)
    text = re.sub(r"\bq(?=\d\b)", "2", text, flags=re.IGNORECASE)
    return re.sub(rf"\b{figure}\s+{figure}(?=\s+in use\b)",
                  lambda m: joined(m.group(0)), text, flags=re.IGNORECASE)


def _normalize_phrases(text: str) -> str:
    """Repair "marking bulls" and "hold short" as STT has written them."""
    for heard, said in (
            (r"\bmocking\s+(bulls?|bullseye)\b", r"marking \1"),
            (r"\bhold\s+in\s+short\b", "holding short"),
            (r"\b(?:hold\s+(?:sort|shot|shirt)|(?:hole|old)\s+short)\b",
             "hold short"),
            (r"\bholding\s+(?:sort|shot|shirt)\b", "holding short")):
        text = re.sub(heard, said, text, flags=re.IGNORECASE)
    return text


def _normalize_radio_stt(text: str) -> str:
    """Repair small STT slips around radio altitude and numeric cues.

    Keep these transformations bounded to an explicit number cue: ordinary
    uses of "angel" and words ending in "er" must remain untouched.
    """
    figure = rf"(?:\d+|{_FIGURE_WORD})"
    text = re.sub(r"\bthousand\s*,\s*(?=\w+\s+hundred\b)", "thousand ", text,
                  flags=re.IGNORECASE)
    text = _fold_spoken_hundreds(text)
    # "Button seven" is common military usage for the preset channel.
    text = re.sub(rf"\b(?:button|preset)(?=\s+{figure}\b)", "channel", text,
                  flags=re.IGNORECASE)
    text = re.sub(
        rf"\bangel(?=\s*,?\s*{figure}\b)",
        lambda match: match.group(0) + "s", text,
        flags=re.IGNORECASE)
    text = re.sub(r"\bsay (?:it|that) again\b|\bcome again\b", "say again",
                  text, flags=re.IGNORECASE)
    # Heard in real sorties: "1500 feet from below", "vacay", "run my insight".
    text = re.sub(r"\b(feet|ft|hundred|\d{3,4})\s+(?:from|for|our|are|score)\s+"
                  r"below\b", r"\1 or below", text, flags=re.IGNORECASE)
    text = re.sub(r"\boverhead(?=[\s,]+(?:kutaisi|kutasi)\b)", "over", text,
                  flags=re.IGNORECASE)
    text = re.sub(r"\btousand\b", "thousand", text, flags=re.IGNORECASE)
    text = re.sub(r"\bvacay\b", "vacated", text, flags=re.IGNORECASE)
    text = re.sub(r"\brun my in ?sight\b", "runway in sight", text,
                  flags=re.IGNORECASE)
    cue = (r"runway|channel|heading|angels?|altitude|qnh|feet|ft|speed|"
           r"airspeed|knots?|kt|bulls?|bull'?s?eye|for|at|range")
    return re.sub(
        rf"\b({cue})(\s*,?\s*)(\d{{1,5}})er\b",
        r"\1\2\3", text, flags=re.IGNORECASE)


@dataclass(frozen=True)
class CorrectionCheck:
    """Result of applying an explicit, field-labeled spoken correction."""

    text: str
    corrected: bool = False
    ambiguous: bool = False


_CORRECTION_MARKER_RE = re.compile(
    r"\b(?:sorry|correction|i mean|i meant|my mistake|error|scratch that)\b",
    re.IGNORECASE)
_CORRECTION_FIELD_RE = re.compile(
    r"\b(?:taxi\s+route|hold\s+short|runway|exit|entry|heading|"
    r"q\.?n\.?h\.?|altitude|angels?)\b", re.IGNORECASE)


def check_correction(text: str) -> CorrectionCheck:
    """Apply clear spoken corrections while preserving unrelated readback items.

    This intentionally handles only corrections that repeat a field label:
    "runway 25, exit north, sorry runway 07" becomes "exit north, runway 07".
    The latest explicit value for a field wins. Unlabeled or malformed
    corrections are left untouched and marked ambiguous for callers that want
    to ask for clarification. This is a textual repair only; agency handlers
    still validate the resulting values against the active clearance.
    """
    source = text or ""
    match = _CORRECTION_MARKER_RE.search(source)
    if not match:
        return CorrectionCheck(source)

    prefix, correction = source[:match.start()], source[match.end():]
    corrected_fields = [field.group(0).lower()
                        for field in _CORRECTION_FIELD_RE.finditer(correction)]
    if not corrected_fields:
        # A bare replacement value (sorry, 07) has no safe field binding.
        # An apology, request to repeat, or filler after sorry is not a
        # correction attempt and should remain ordinary text.
        bare_value = re.match(
            rf"\s*(?:(?:\d+|{_FIGURE_WORD})(?:\s+(?:\d+|{_FIGURE_WORD}))*"
            rf"(?:\s+(?:feet|foot|ft))?|north|south|east|west)"
            rf"(?=\s*(?:[,;.!]|$))",
            correction, re.IGNORECASE)
        return CorrectionCheck(source, ambiguous=bool(bare_value))

    # Only rewrite when the correction explicitly repeats a field that was
    # already spoken. Work from right to left so source offsets remain valid.
    prefix_fields = list(_CORRECTION_FIELD_RE.finditer(prefix))
    replacements: list[tuple[int, int]] = []
    for field in corrected_fields:
        prior = [candidate for candidate in prefix_fields
                 if candidate.group(0).lower() == field]
        if not prior:
            # A newly named field is additive, not a replacement. Leave it
            # for the normal parser rather than deleting an unrelated item.
            return CorrectionCheck(source)
        old = prior[-1]
        following = next((candidate for candidate in prefix_fields
                          if candidate.start() > old.start()), None)
        # A field value ends at the next labeled item or the end of the
        # pre-correction clause. Preserve the separator and every other item.
        end = following.start() if following else len(prefix)
        while end > old.end() and prefix[end - 1].isspace():
            end -= 1
        start = old.start()
        # Include a separator immediately before the superseded field when
        # present, avoiding empty/doubled punctuation after removal.
        while start > 0 and prefix[start - 1].isspace():
            start -= 1
        if start > 0 and prefix[start - 1] in ",;":
            start -= 1
        replacements.append((start, end))

    cleaned = prefix
    for start, end in sorted(set(replacements), reverse=True):
        cleaned = cleaned[:start] + cleaned[end:]
    # Normalize only punctuation made redundant by removing the old item.
    cleaned = re.sub(r"\s*[,;]\s*([,;])\s*", r", ", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" ,;-")
    corrected = correction.strip(" ,;-")
    result = ", ".join(part for part in (cleaned, corrected) if part)
    return CorrectionCheck(result, corrected=True)


def _spoken_position_report(text: str) -> bool:
    """Recognize concise non-BRA position reports without global `at` rules."""
    if re.search(r"\b(marking|bull'?s?eye|bulls?)\b", text):
        return False
    home = r"(?:kutaisi|kutasi|(?:the )?(?:airfield|field|airport|base))"
    location = (r"(?:kutaisi|kutasi|airfield|(?:exit|gate)\s+"
                r"(?:north|south|east|west|northeast|northwest|"
                r"southeast|southwest))")
    direction = (r"north|south|east|west|northeast|northwest|"
                 r"southeast|southwest")
    return bool(
        re.search(rf"\b(?:at|over|overhead|near|past|passed|passing)\b.*"
                  rf"\b{location}\b",
                  text)
        or re.search(rf"\b{location}\b.*\b(?:at|over|near|past|passed|passing)\b",
                     text)
        or re.search(rf"\b\d+\s*(?:miles?|nm)\s+(?:{direction})\s+"
                     rf"(?:of|from)\s+{home}\b", text)
        or re.search(rf"\b(?:{direction})\s+of\s+{home}\b", text)
        or re.search(rf"\bposition\W+(?:is\s+)?\d+\s*(?:miles?|nm)\s+"
                     rf"(?:to the\s+)?(?:{direction})\b", text))


def _compass_marking_report(text: str) -> bool:
    """A marking call with a compass direction instead of a bearing.

    "marking Kutaisi to the west, 30 miles" is a clear position, just not BRA.
    """
    return bool(
        parse_marking_call(text) is None
        and re.search(r"\bmarking\b[\s,]+[a-z']+\b.*\b(?:north|south|east|west|"
                      r"northeast|northwest|southeast|southwest)\b", text)
        and re.search(r"\b\d{1,3}\s*(?:nautical\s+)?(?:miles?|nm)\b", text))


def _position_error(said: tuple[float, float], actual: tuple[float, float],
                    rough: bool = False, guessed: bool = False) -> float:
    """How far a reported (bearing, range) is from the radar's, as a share of
    what is allowed: up to 1 is close enough."""
    off = abs((said[0] - actual[0] + 180) % 360 - 180)
    miles = abs(said[1] - actual[1])
    if guessed:
        return max(off / GUESSED_TOLERANCE_DEG, miles / GUESSED_TOLERANCE_NM)
    share = ROUGH_RANGE_TOLERANCE_SHARE if rough else RANGE_TOLERANCE_SHARE
    return max(off / (ROUGH_TOLERANCE_DEG if rough
                      else BULLSEYE_TOLERANCE_DEG),
               miles / max(BULLSEYE_TOLERANCE_NM, share * actual[1]))


def _vague_position_report(text: str) -> bool:
    """Recognize a distance-only position update that needs a reference."""
    return bool(re.search(r"\b\d+\s*(?:miles?|nm)\s+out\b", text,
                         re.IGNORECASE))


def _normalize_picture_transcription(text: str) -> str:
    """Repair common Whisper punctuation/wording inside BRA calls."""
    if not re.search(r"\b(bull'?s?eye|bulls?|marking)\b", text,
                     re.IGNORECASE):
        return text

    # "Bulls zero ninety-two": a bearing said as zero and a two-digit number.
    tens_digit = {word: value[0] for word, value in _TENS.items()}
    text = re.sub(
        rf"\b(marking[\s,]+(?!{_FIGURE_WORD}\b)[a-z']+|bull'?s?eye|bulls?)"
        rf"([\s,]+)zero[\s,-]+({'|'.join(_TENS)})(?:[\s-]+({'|'.join(_ONES)}))?\b",
        lambda m: (f"{m.group(1)}{m.group(2)}0 {tens_digit[m.group(3).lower()]} "
                   f"{_ONES[m.group(4).lower()] if m.group(4) else 0}"),
        text, flags=re.IGNORECASE)

    # The complete spoken form, three bearing digits then "for" (often heard as
    # "four") then a range: "three three nine four twenty five" = 339 for 25.
    # Later passes see only part of it and would read 3394 or drop the "five".
    digit = rf"(?:{'|'.join(_ONES)}|\d)"
    gap = r"[\s,-]+"
    spoken_bra = re.compile(
        rf"\b(marking[\s,]+(?!{_FIGURE_WORD}\b)[a-z']+|bull'?s?eye|bulls?)"
        rf"(?:{gap}at)?{gap}({digit}){gap}({digit}){gap}({digit})"
        rf"{gap}(?:for|four|at){gap}"
        rf"((?:{'|'.join(_TENS)})(?:{gap}(?:{'|'.join(_ONES)}))?"
        rf"|{'|'.join(_TEENS)})\b(?!{gap}{digit}\b)", re.IGNORECASE)

    def fold_spoken_bra(match: re.Match) -> str:
        bearing = "".join(
            _ONES.get(match.group(i).lower(), match.group(i))
            for i in (2, 3, 4))
        distance = _spoken_figure(re.sub(gap, " ", match.group(5).lower()))
        if int(bearing) > 360 or not distance:
            return match.group(0)
        return f"{match.group(1)} {bearing} for {distance}"

    text = spoken_bra.sub(fold_spoken_bra, text)
    # "marking Kutaisi at 255 for 27": the first "at" is filler.
    text = re.sub(
        r"\b(marking[\s,]+[a-z']+|bull'?s?eye|bulls?)[\s,]+at[\s,]+"
        r"(?=\d{3}\b)", r"\1 ", text, flags=re.IGNORECASE)

    # Whisper sometimes preserves pauses as commas between every spoken
    # digit.  Fold the common Bullseye report shape before the generic figure
    # pass can consume only its first digit ("zero, seven, six, four, ninety
    # three" = 076 for 93; the spoken "four" is the separator "for").
    comma_report = re.compile(
        rf"\b(bull'?s?eye|bulls?)\s*,?\s*"
        rf"({_FIGURE_WORD})\s*,\s*({_FIGURE_WORD})\s*,\s*({_FIGURE_WORD})"
        rf"\s*,\s*(?:for|four)\s*,?\s*"
        rf"({_FIGURE_WORD}(?:\s*,?\s*{_FIGURE_WORD}){{0,2}})",
        re.IGNORECASE)

    def fold_comma_report(match: re.Match) -> str:
        bearing = _spoken_figure(" ".join(match.group(i)
                                            for i in (2, 3, 4)))
        range_words = re.sub(r"\s*,\s*", " ", match.group(5))
        distance = _spoken_figure(range_words)
        # Whisper may append the spoken "for" as a 4 to the range. Accept
        # that interpretation only for the characteristic 4xx form.
        if distance.startswith("4") and len(distance) == 3:
            distance = distance[1:]
        if not bearing or not distance:
            return match.group(0)
        return f"{match.group(1)} {bearing.zfill(3)} for {distance}"

    text = comma_report.sub(fold_comma_report, text)
    # A trailing spoken unit after a tens word can remain outside the bounded
    # comma-group match ("ninety three" -> "90 three"). Rejoin only in the
    # parsed BRA range, where this is an unambiguous numeric continuation.
    units = "|".join(sorted(_ONES, key=len, reverse=True))
    text = re.sub(
        rf"(\bfor\s+(?:20|30|40|50|60|70|80|90))\s+({units})\b",
        lambda m: f"for {int(m.group(1).split()[-1]) + int(_ONES[m.group(2).lower()])}",
        text, flags=re.IGNORECASE)
    # Repair number pronunciations only in the picture-call tail. Position is
    # checked against radar later, so this merely supplies plausible BRA
    # candidates; it never makes a guessed position correct by itself.
    aliases = {key: value for key, value in _READBACK_NUMBER_ALIASES.items()
               if key not in {"to", "for"}}
    aliases["oh"] = "zero"
    tail_match = re.search(r"\b(bull'?s?eye|bulls?|marking)\b", text,
                           re.IGNORECASE)
    if tail_match:
        head, tail = text[:tail_match.start()], text[tail_match.start():]
        for heard, canonical in aliases.items():
            tail = re.sub(rf"\b{heard}\b", canonical, tail,
                          flags=re.IGNORECASE)
        # 'to' is a likely STT form of 'two' only inside a numeric run.
        tail = re.sub(rf"\bto(?=\s+(?:{_FIGURE_WORD}|\d)\b)",
                      "two", tail, flags=re.IGNORECASE)
        text = head + tail
    # Whisper sometimes hears "marking bulls" as "marking balls". In a
    # marking/BRA report, that is the bullseye reference, not a named point.
    text = re.sub(r"\b(marking\s+)balls?\b", r"\1bulls", text,
                  flags=re.IGNORECASE)
    # Whisper can render "marking bulls" as "marking both sides". In this
    # constrained marking/BRA phrase, accept it as the Bullseye reference.
    text = re.sub(r"\bmarking\s+both\s+sides\b", "marking bulls", text,
                  flags=re.IGNORECASE)
    # Whisper sometimes inserts a comma after "marking" and between each
    # spoken digit: "marking, Kutaisi, one, three, five, four, eight miles".
    # Fold this constrained named-point form into the normal BRA grammar.
    def normalize_named_marking(match: re.Match) -> str:
        bearing = _spoken_figure(match.group(2).replace(",", " "))
        distance = _spoken_figure(match.group(3).replace(",", " "))
        if not bearing or not distance:
            return match.group(0)
        return f"marking {match.group(1)} {bearing} for {distance}"

    text = re.sub(r"\bmarking\s*,\s*([a-z']+)\s*,\s*"
                  r"([a-z']+(?:\s*,\s*[a-z']+){2})"
                  r"\s*,\s*([a-z']+(?:\s*,\s*[a-z']+){0,2})"
                  r"(?=\s+(?:miles?|nm)\b)",
                  normalize_named_marking, text, flags=re.IGNORECASE)
    # The radio phrase "for thirty" is often transcribed as "F-30".
    text = re.sub(r"\bf\s*[-–—]\s*(\d{1,3})\b", r"for \1", text,
                  flags=re.IGNORECASE)
    # "angels fifteen" is occasionally transcribed as "in just fifteen".
    # Keep this repair scoped to picture calls so ordinary speech is untouched.
    return re.sub(r"\bin just(?=\s+(?:\d|" + _FIGURE_WORD + r")\b)",
                  "angels", text, flags=re.IGNORECASE)


_BARE_POSITION_RE = re.compile(
    r"^(?:(?:this is|i am|i'm|we are|we're|is|now|currently|position|at)[\s,]+)*"
    rf"(?=(?:{_FIGURE_WORD}|\d)[^a-z]*\b.*\b(?:angels?|as\s*frag\w*)\b)"
    rf"(?=(?:(?:{_FIGURE_WORD}|for|\d+)[\s,-]+)+(?:at\s+)?(?:angels?|as\b))",
    re.IGNORECASE)


def _name_the_reference(text: str, body: str, bare: bool) -> str:
    """Say "bulls" where a position call leaves out what it is measured from.

    "Marking 272 for 57" and, if `bare`, "065 for 40, Angels 12": the bullseye
    is what everybody measures from. Also what "marking bulls" is misheard as.
    `body` is `text` without callsign and address.
    """
    text = re.sub(rf"\bmarking(?=[\s,]+(?:at\s+)?(?:{_FIGURE_WORD}|\d))",
                  "marking bulls", text, flags=re.IGNORECASE)
    text = re.sub(rf"\bmarking[\s,]+(?:goes|rules|pulls|pools|bills)"
                  rf"(?=[\s,]+(?:{_FIGURE_WORD}|\d))", "marking bulls", text,
                  flags=re.IGNORECASE)
    if bare and not re.search(r"\bmarking\b|\bbull", text, re.IGNORECASE):
        start = _BARE_POSITION_RE.match(body)
        if start:
            return "marking bulls " + body[start.end():]
    return text


def _spoken_figure(phrase: str) -> str:
    """Parse a spoken figure ("one five", "thirty two", "fifteen") to digits.

    Returns "" when the phrase is not a clean number. A trailing "thousand"
    multiplies by 1000 ("two one thousand" -> "21000").
    """
    words = phrase.split()
    scale = ""
    if words and words[-1] == "thousand":
        words, scale = words[:-1], "000"
    if not words or any(w not in _NUMBER_WORDS for w in words):
        return ""
    # Compound tens+units ("thirty two") is one *value*; a trailing tens/teens
    # word is the last two digits ("four forty" -> 440, "one forty" -> 140,
    # "fifteen" -> 15); anything else is digit-by-digit ("one five" -> 15,
    # "zero seven zero" -> 070). Every word is known to be a number word here,
    # so `_NUMBER_WORDS` is safe for the leading digits too — a teen in the
    # middle ("fifteen seven zero three") used to raise KeyError and kill the
    # reply entirely, and "heading one forty" (a very common heading call) hit
    # the same crash.
    if len(words) >= 2 and words[-2] in _TENS and words[-1] in _ONES:
        head = [_NUMBER_WORDS[w] for w in words[:-2]]
        digits = "".join(head) + str(int(_TENS[words[-2]])
                                    + int(_ONES[words[-1]]))
    elif words[-1] in _TENS or words[-1] in _TEENS:
        digits = "".join(_NUMBER_WORDS[w] for w in words[:-1]) \
            + _NUMBER_WORDS[words[-1]]
    else:
        digits = "".join(_NUMBER_WORDS[w] for w in words)
    return digits + scale


def _fold_spoken_figures(text: str) -> str:
    """Fold spoken number words into figures where the context is a number.

    "runway zero seven" -> "runway 07", "channel three" -> "channel 3",
    "channel two five seven" -> "channel 257", "heading one four four" ->
    "heading 144", "angels thirty two" -> "angels 32".

    This is the post-STT normalisation the intent regexes want: they are all
    written for figures (``\\bchannel\\s*\\d\\b``), because DCS pilots read
    *digits* off the cockpit, but STT transcribes the *words*. Folding the
    words to figures at one choke point removes a whole class of "say again"
    for numbers we already know how to handle (debrief 2026-10-22: every
    channel readback was rejected by a digits-only test, and "angels fifteen"
    compared against a "15" clearance as if the pilot had said nothing).

    It is deliberately **context-gated** rather than a blanket word->digit
    substitution: a global replace would rewrite "one" in "the one on final"
    and destroy the formation ("two-ship") and flight-check-in ("two") word
    forms. The flight check-in runs on the original text, before this.
    """
    # Whisper often preserves pauses as commas between spoken digits. Fold
    # those runs after explicit numeric cues before the ordinary context regex
    # can consume only the first word ("runway two, five" -> 25; "angels one,
    # five" -> 15; "heading two, three, niner" -> 239).
    cue_word = rf"(?:{_FIGURE_WORD}|niner|oh|wun|won|too|tree|free|fower|fife|ait|ate|thousand)"
    comma_context = re.compile(
        rf"\b(runway|channel|heading|angels?|altitude|flight level|qnh)"
        rf"\s*,?\s+({cue_word}\s*,\s*{cue_word}"
        rf"(?:(?:\s*,\s*|\s+){cue_word}){{0,3}})",
        re.IGNORECASE)
    aliases = {"niner": "nine", "oh": "zero", "wun": "one",
               "won": "one", "too": "two", "tree": "three",
               "free": "three", "fower": "four", "fife": "five",
               "ait": "eight", "ate": "eight"}

    def fold_comma_context(match: re.Match) -> str:
        spoken = re.sub(
            rf"\b({'|'.join(aliases)})\b",
            lambda alias: aliases[alias.group(1).lower()], match.group(2),
            flags=re.IGNORECASE)
        figure = _spoken_figure(re.sub(r"\s*,\s*", " ", spoken))
        if not figure:
            return match.group(0)
        if match.group(1).lower() == "runway":
            figure = figure.zfill(2) if len(figure) < 2 else figure
        else:
            figure = figure.lstrip("0") or "0"
        return f"{match.group(1)} {figure}"

    text = comma_context.sub(fold_comma_context, text)

    def merge(match: "re.Match") -> str:
        figure = _spoken_figure(match.group(2))
        if not figure:
            return match.group(0)
        # Runway designators keep their leading zero ("zero seven" -> "07");
        # every other figure is a plain number ("angels fifteen" -> "15").
        if match.group(1).lower() == "runway":
            figure = figure.zfill(2) if len(figure) < 2 else figure
        else:
            figure = figure.lstrip("0") or "0"
        # Replace only the figure words, leaving the surrounding text — and in
        # particular the whitespace after them — untouched. Rebuilding the whole
        # match welded "7" onto the next word ("channel seven push" became
        # "channel 7push"), so the channel regex rejected a valid readback
        # (debrief 2026-10-22, 22:06:45).
        # Group 2 is the figure words plus any trailing whitespace the regex
        # allowed; keep that whitespace so the next word stays separate.
        spoken = match.group(2)
        trailing = spoken[len(spoken.rstrip()):]
        return match.group(1) + " " + figure + trailing

    return _FIGURE_CONTEXT_RE.sub(merge, text)


def _normalize_gate_transcription(text: str) -> str:
    """Repair two observed STT variants for named gate prefixes.

    Keep these tied to a cardinal direction and the relevant gate phrase so
    ordinary calls containing letters/numbers are not rewritten.
    """
    text = re.sub(
        r"\b(join\s+(?:via|the)\s+)n\s*(?:3|three)\s+"
        r"(east|west|north|south)\b",
        r"\1entry \2", text, flags=re.IGNORECASE)
    text = re.sub(
        r"\b(?:x\s+it|xit)\s+(east|west|north|south)\b",
        r"exit \1", text, flags=re.IGNORECASE)
    return re.sub(r"\benter\s+(east|west|north|south)\b",
                  r"entry \1", text, flags=re.IGNORECASE)


# A bullseye or marking call's figures, folded as one unit. The bearing follows
# the point name ("marking Kutaisi two zero zero") or the keyword itself
# ("bullseye zero six five"); the range follows "for"/"at" — or just a comma, as
# in Mags' "marking bull, zero seven seven, four forty". Folded separately from
# the general context above because "for" is far too common a word to fold
# globally; this only runs when the transmission is a bullseye/marking call.
# The point name is any word that is *not* a number word, so "bullseye zero six
# five" does not read "zero" as the point. Bearing and range are folded in one
# pass so the range cannot be mistaken for the bearing (a separate range pass
# would match the comma *before* the bearing and strip its leading zero).
_BULLSEYE_FOLD_RE = re.compile(
    rf"\b(bull'?s?eye|bulls?|marking)"
    rf"((?:\s+(?!(?:{_FIGURE_WORD})\b)[a-z]+)?)"
    rf"([\s,]+)((?:(?:{_FIGURE_WORD})\s*){{1,4}})"
    rf"(?:(for|at|,)([\s,]*)((?:(?:{_FIGURE_WORD})\s*){{1,4}}))?",
    re.IGNORECASE)


def _fold_bullseye_figures(text: str) -> str:
    """Fold spoken figures in a bullseye/marking call.

    "bullseye zero six five for four zero" -> "bullseye 065 for 40",
    "marking Kutaisi two zero zero for twenty" -> "marking Kutaisi 200 for 20".

    Runs *after* `_fold_spoken_figures` (which already handles the trailing
    "angels five"), and only when the transmission is a bullseye/marking call —
    the range context ("for"/"at"/",") is far too common to fold globally.
    """
    if not re.search(r"\b(bull'?s?eye|bulls?|marking)\b", text,
                     re.IGNORECASE):
        return text

    def merge(match: "re.Match") -> str:
        out = match.group(1) + (match.group(2) or "") + match.group(3)
        for figure_group, sep_groups in ((4, (5, 6)), (7, ())):
            spoken = match.group(figure_group)
            if spoken is None:
                continue
            figure = _spoken_figure(spoken)
            if figure:
                # Keep the whitespace the regex allowed after the figure, so
                # the next word stays separate (the same trap as
                # `_fold_spoken_figures`).
                trailing = spoken[len(spoken.rstrip()):]
                # A bearing is always three digits ("zero six five" -> 065);
                # the range is a plain number ("four zero" -> 40).
                if figure_group == 4:
                    figure = figure.zfill(3)
                else:
                    figure = figure.lstrip("0") or "0"
                out += figure + trailing
            else:
                out += spoken
            out += "".join(match.group(i) or "" for i in sep_groups)
        return out

    folded = _BULLSEYE_FOLD_RE.sub(merge, text)
    # Whisper sometimes renders the spoken separator "for" as a stray 4,
    # leaving three comma-separated groups: "marking bulls, 63, 4, 46".
    # Without this repair parse_marking_call consumes "63, 4" as the BRA and
    # silently ignores the actual range (46). Restrict the repair to a
    # bullseye/marking phrase and keep the existing live-position verification
    # as the authority on whether the resulting BRA is correct.
    def repair_stray_four(match: re.Match) -> str:
        spoken_range = re.sub(r"\s*,\s*", " ", match.group(2)).strip()
        distance = (spoken_range if re.fullmatch(r"\d{1,3}", spoken_range)
                    else _spoken_figure(spoken_range))
        if not distance:
            return match.group(0)
        distance = distance.lstrip("0") or "0"
        return f"{match.group(1)} for {distance}"

    return re.sub(
        rf"(\b(?:bulls?|bull'?s?eye|marking(?:\s+[a-z']+)?)[\s,]+"
        rf"\d{{2,3}})\s*,\s*(?:4|four)\s*,\s*"
        rf"((?:(?:{_FIGURE_WORD}|\d)\s*,?\s*){{1,3}})"
        rf"(?=\s|[.,]|$)",
        repair_stray_four, folded, flags=re.IGNORECASE)


def _stem(word: str) -> str:
    """A regex fragment matching a verb in its common spoken forms.

    STT transcribes inflections: "descending", "maintaining", "cleared".
    `\bword\b` misses them ("descend" does not match "descending"), so match
    the stem with optional suffixes instead.
    """
    return rf"\b{word}(?:ing|ed|s)?\b"


# A bullseye picture call: "bullseye 065 for 40, Angels 15" -> bearing, range
# and (optionally) angels. The bearing is a 2-3 digit group, the range follows
# "for"/"at", and angels is the altitude in thousands of feet. Module-level so
# the map server can parse the same call for its debug overlay (one parser, so
# the drawn arrow can never disagree with what the brain checked).
_BULLSEYE_CALL_RE = re.compile(
    r"\b(?:bull'?s?eye|bulls?)\b\s*,?\s*(\d{2,3})"
    r"\s*,?\s*(?:for|at|,)\s*(\d{1,3})")
_ANGELS_RE = re.compile(r"\bangels?\s*,?\s*(\d{1,3})\b", re.IGNORECASE)
# An exact-altitude statement: "angels 15703", "15703 feet", "15703 tf". The SOP
# wants whole thousands ("angels 16"); reading the digits off the altimeter is a
# habit the trainer should coach out (Mags: "Apollo blir irriterad om man läser
# siffrorna exakt"). Deliberately 4-5 digits, so it cannot collide with the
# 1-3 digit angels figure above.
_EXACT_ALT_RE = re.compile(
    r"\b(?:angels?\s*(\d{4,5})|(\d{4,5})\s*(?:feet|foot|ft|tf)\b)",
    re.IGNORECASE)
# A marking call: "marking <point> <bearing> for <range>". The point is the
# bullseye ("bull"/"bulls"/"bullseye") or a named point ("Kutaisi"). The range
# separator is "for"/"at" or just a comma (Mags' "marking bull, 077, 440").
# Matched against the folded text, so spoken figures work too.
_MARKING_RE = re.compile(
    r"\bmarking\s*,?\s*([a-z']+)\s*,?\s*(\d{2,3})"
    r"\s*,?\s*(?:for|at|,)\s*(\d{1,3})\b")
# The words a pilot uses for the bullseye itself, as opposed to a named point.
_BULLSEYE_WORDS = {"bull", "bulls", "bullseye", "bull's", "bulls'", "bullseye's"}


def _angels(alt_ft: float) -> str:
    """Altitude in whole thousands of feet, as spoken after "Angels"."""
    return str(int(alt_ft / 1000.0 + 0.5))


def _clock(relative_bearing: float) -> int:
    """A bearing relative to the nose as a clock position, 1 to 12."""
    return round(relative_bearing % 360 / 30) % 12 or 12


def _spoken_altitude(alt_ft: float) -> str:
    """ "Angels 8", or "1500 feet" where thousands are too coarse."""
    if alt_ft >= 5000:
        return f"Angels {_angels(alt_ft)}"
    return f"{max(100, round(alt_ft / 100) * 100)} feet"


def _group_size(group: "tactical.Group") -> str:
    count = len(group.units)
    return "single" if count == 1 else f"{count} aircraft"


def parse_bullseye_call(text: str) -> tuple[float, float] | None:
    """Parse "bullseye 065 for 40" -> (bearing, range_nm), or None.

    Reads the folded text, so spoken numbers ("zero six five") work too.
    """
    match = _BULLSEYE_CALL_RE.search(text or "")
    if not match:
        return None
    return float(match.group(1)), float(match.group(2))


def _picture_bra_variants(bearing: float,
                          distance: float) -> list[tuple[float, float]]:
    """Return plausible BRA readings for STT joining "for" into a figure.

    Keep the literal reading first. STT can turn "for 57" into "457" and
    "for 5" into "45"; try removing that leading four from either BRA field.
    A candidate is only accepted when the live position verifies it within the
    normal tolerances, so legitimate 045 / 45 readings remain valid too.
    """
    canonical = (bearing, distance)
    choices = [canonical]
    bearings = [bearing]
    ranges = [distance]

    def without_joined_four(value: float) -> float | None:
        # Three digit form: "457" -> "57". Two digit form: "45" -> "5".
        if 400 <= value < 500:
            return value % 100
        if 40 <= value < 50:
            return value % 10
        return None

    bearing_variant = without_joined_four(bearing)
    range_variant = without_joined_four(distance)
    if bearing_variant is not None:
        bearings.append(bearing_variant)
    if range_variant is not None:
        ranges.append(range_variant)
    for candidate_bearing in bearings:
        for candidate_range in ranges:
            candidate = (candidate_bearing, candidate_range)
            if candidate not in choices:
                choices.append(candidate)
    return choices


def _picture_call_variants(text: str) -> list[tuple[float, float]]:
    """Read all plausible bullseye BRA values from a folded call."""
    canonical = parse_bullseye_call(text)
    return (_picture_bra_variants(*canonical) if canonical is not None else [])


def parse_marking_call(text: str) -> tuple[str, float, float] | None:
    """Parse "marking Kutaisi 200 for 20" -> ("kutaisi", 200.0, 20.0), or None.

    The point is returned lower-cased; "bull"/"bulls"/"bullseye" mean the
    coalition bullseye itself. Reads the folded text, so spoken figures work.
    """
    match = _MARKING_RE.search(text or "")
    if not match:
        return None
    point = match.group(1).lower()
    if point in _BULLSEYE_WORDS:
        point = "bullseye"
    return point, float(match.group(2)), float(match.group(3))


# A position as speech recognition may write it: the reference, then anything
# that is only figures and the small words between them.
_HEARD_POSITION_RE = re.compile(
    r"\b(?P<point>marking[\s,]+(?:both\s+sides|(?!(?:" + _FIGURE_WORD
    + r")\b)[a-z']+)|bull'?s?eye|bulls?|booth)\b[\s,.:]*(?:at\s+)?"
    r"(?P<figures>(?:(?:" + _FIGURE_WORD + r"|niner|oh|for|to|and|range|at|f"
    r"|\d+(?:er)?)\b[\s,.-]*)+)(?<![\s,.-])", re.IGNORECASE)
# Somebody else's position, or a place to go to.
_NOT_OWN_POSITION_RE = re.compile(
    r"\b(?:bog(?:e?y|ie)s?|bandits?|hostiles?|contacts?|groups?|targets?|"
    r"declare|proceed\w*)\b", re.IGNORECASE)


def _position_readings(figures: str) -> list[tuple[int, int]]:
    """Every (bearing, range) the figures of a misheard position can mean."""
    digits, split = "", None
    tens = False
    for word in re.findall(r"[a-z]+|\d+", figures.lower()):
        if word in ("for", "f", "range", "to", "at"):
            split = split if split is not None or not digits else len(digits)
        elif word.isdigit():
            digits += word
        elif tens and word in _ONES and word != "zero":
            digits = digits[:-1] + _ONES[word]
        elif word in ("niner", "oh"):
            digits += "9" if word == "niner" else "0"
        elif word in _NUMBER_WORDS:
            digits += _NUMBER_WORDS[word]
        tens = word in _TENS
    groups = re.findall(r"\d+", figures)
    if (split is None and len(groups) == 2 and len(groups[0]) == 3
            and "".join(groups) == digits):
        split = 3
    readings = []
    for cut in ([split] if split else range(min(3, len(digits) - 1), 0, -1)):
        said, rest = digits[:cut], digits[cut:]
        # "For" is heard as "four", in front of the range.
        ranges = [rest] + ([rest[1:]] if rest.startswith("4") else [])
        # A bearing has three digits, so in "04" one is lost: 004 or 040.
        bearings = [said] + ([said + "0"] if len(said) == 2
                             and said.startswith("0") else [])
        readings += [(int(b), int(r)) for b in bearings for r in ranges
                     if len(b) <= 3 and int(b) <= 360 and 1 <= len(r) <= 3]
    return readings


def parse_angels(text: str) -> float | None:
    """Parse "angels 15" -> 15.0 (thousands of feet), or None.

    Angels is the altitude in thousands of feet, so "angels 15" is 15,000 ft.
    """
    match = _ANGELS_RE.search(text or "")
    return float(match.group(1)) if match else None


def parse_exact_altitude(text: str) -> float | None:
    """Parse an exact-altitude statement -> feet, or None.

    "angels 15703", "15703 feet" and "15703 tf" all mean the pilot read the
    digits off the altimeter instead of rounding to whole thousands. Returns the
    stated altitude in feet so the trainer can coach the correct call.
    """
    match = _EXACT_ALT_RE.search(text or "")
    if not match:
        return None
    return float(match.group(1) or match.group(2))


# Spoken digits, for the frequency-change patterns. STT writes what it hears, so
# a channel is usually a *word* ("channel seven"), never a figure: a
# `channel\s*\d` guard silently missed every real readback (debrief 2026-10-22:
# "Stingray, channel three" and "pushing channel three" both got "say again").
_CHANNEL_NUMBER = r"(?:\d+|" + "|".join(_NUMBER_WORDS) + r")"
# A mention of an agency, for the bare check-in test ("Tower, Colt 1"). Matched
# against the agency names rather than the *own* agency so the message can also
# be a check-in on the wrong frequency.
# "Echo 2, check", "Echo 2 flight, check in": the lead calls the flight. Not
# "checking in", which is said to the agency.
_FLIGHT_CHECK_RE = re.compile(r"\bflight\b|\bcheck(?:[ -]?in)?\b", re.I)
COUNT_OFF_S = 20.0  # the wingmen answer the lead's call within this time
_BARE_CHECKIN_RE = re.compile(
    r"\b(?:tower|ground|control|approach|departure|center|centre|atis)\b")
# A pilot acknowledging a frequency change: "channel 8, push", "channel seven
# tower", "pushing channel three", "switching to channel 3", "going to 257".
_CHANNEL_CHANGE_RE = re.compile(
    rf"\bchannel\s*{_CHANNEL_NUMBER}\b"
    rf"|\b(?:push(?:ing)?|switch(?:ing)?|chang(?:ing|e)|going|moving|"
    rf"contacting|diall?ing)\b[^.]*\bchannel\b"
    # STT sometimes inserts "button" in the natural acknowledgment
    # "pushing button seven" (debrief 2026-11-07). Keep the number required so
    # an unrelated "pushing buttons" call cannot be swallowed as a handoff ack.
    rf"|\bpush(?:ing)?\s+(?:the\s+)?button\s*{_CHANNEL_NUMBER}\b"
    # In the logged "contact Ground of six", STT omitted both "on" and
    # "channel". The agency plus a spoken channel number is still a clear
    # frequency-change acknowledgment.
    rf"|\bcontact\s+(?:ground|tower|control|approach|departure|stingray|"
    rf"awacs|magic|overlord|center|centre)\s+of\s+{_CHANNEL_NUMBER}\b"
    rf"|\bpush\b")
# The SOP answer of a single aircraft: "Tower on 7, Adder11". A flight says
# "Adder1, channel 7, push". Only when it is the whole call: see
# `_acknowledges_channel`.
_AGENCY_ON_CHANNEL_RE = re.compile(
    r"\b(?:ground|tower|control|approach|departure|stingray|awacs|magic|"
    r"overlord|tactical|center|centre|package)[\s,]+(?:is\s+)?"
    r"(?:on|at|own|and|in|of)[\s,]+(?:the\s+)?(?:channel|button|preset)?\s*"
    rf"(?:{_CHANNEL_NUMBER}|tree|free|ate)\b")
# A pilot *asking to change frequency*, rather than acknowledging one. A real
# controller answers this ("contact Stingray on channel 3"), instead of leaving
# the pilot to guess — this was 4 minutes of the 2026-10-22 sortie.
#
# Covers every way a pilot asks to move: naming a channel/frequency, naming an
# agency ("request Control", "request Tower", "request Stingray"), or asking
# generically ("request channel change", "when can I push"). This is a trainer:
# the pilot may ask to move to *any* agency from any agency, so the request verb
# is matched against any agency name rather than a hand-picked list.
_AGENCY_WORDS = (r"ground|tower|control|approach|stingray|awacs|"
                 r"magic|overlord|tactical|center|centre")
_CHANNEL_REQUEST_RE = re.compile(
    rf"\b(?:request(?:ing)?|ask(?:ing)? for|like|need|want|would like|"
    rf"can i|when can i|permission to)\b[^.]*"
    rf"\b(?:channel|frequency|freq|push|switch|{_AGENCY_WORDS})\b"
    r"|\b(?:channel|frequency|freq)\s*(?:change|switch)\b"
    r"|\b(?:when can i|can i)\b[^.]*\bpush\b")

# Explicit requests for an already issued clearance. Keep this separate from
# ordinary clearance requests ("request clearance", "ready to copy clearance")
# so those continue into the current phase handler.
_LAST_CLEARANCE_RE = re.compile(
    r"\b(?:last|previous)\s+(?:(?:taxi|departure|takeoff|landing)\s+)?clearance\b"
    r"|\b(?:repeat|say again|read back|readback)\s+"
    r"(?:(?:my|the|that|last|previous)\s+)?"
    r"(?:(?:taxi|departure|takeoff|landing)\s+)?clearance\b"
    r"|\b(?:what(?:\s+was|\s+is|'s)?|remind me of)\s+"
    r"(?:(?:my|the|that|last|previous)\s+)?"
    r"(?:(?:taxi|departure|takeoff|landing)\s+)?clearance\b"
    r"|\b(?:forgot|missed|did not catch|didn't catch)\s+"
    r"(?:(?:my|the|that|last|previous)\s+)?"
    r"(?:(?:taxi|departure|takeoff|landing)\s+)?clearance\b"
    r"|\bclearance\s+again\b",
    re.IGNORECASE)
# Everything the pilot said that is *not* the call itself: the agency name, the
# callsign, the F-word of "F-word, calling" and punctuation. Used to tell a bare
# check-in ("Tower, Epic 4") from a real call ("Tower, Epic 4, requesting taxi").
_CALL_FILLER_RE = re.compile(
    r"\b(?:this is|calling|over)\b|[^a-z0-9]+")


class Controller(str, Enum):
    """Which controlling agency is being addressed (see ATC.md §11)."""

    GROUND = "ground"
    TOWER = "tower"
    CONTROL = "control"
    STINGRAY = "stingray"


class Phase(str, Enum):
    """Per-aircraft flight phase (see ATC.md §5)."""

    IDLE = "Idle"
    CLEARANCE = "Clearance"
    TAXI = "Taxi"
    HOLDING = "Holding"
    LINEUP = "Lineup"
    # Cleared for takeoff / rolling. Entered by the takeoff *readback*, i.e.
    # before the aircraft moves — hence "Takeoff", not "Departure" (the old name
    # made a Control check-in mis-classify a departure as an arrival).
    TAKEOFF = "Takeoff"
    AIRBORNE = "Airborne"
    # Handed to Stingray (AWACS) after the climb; the tactical leg before RTB.
    STINGRAY = "Stingray"
    INBOUND = "Inbound"
    LANDING = "Landing"


class _PhaseIntent(str, Enum):
    """Recognized actions that are allowed to change flight phase."""

    ARRIVAL = "arrival"
    DEPARTURE = "departure"


@dataclass
class PilotState:
    """Independent state for one callsign (multiplayer-safe)."""

    callsign: str
    phase: Phase = Phase.IDLE
    cleared_inbound: bool = False
    cleared_landing: bool = False
    # A recognized pilot readback of the active landing clearance. Once heard,
    # later "on final" status calls from this pilot need no reminder.
    landing_clearance_readback_received: bool = False
    # Tower has issued the overhead-break clearance (debrief 2026-10-18: the
    # pilot's readback "right overhead brake" must not re-trigger the request).
    break_cleared: bool = False
    # The pilot has reported the overhead-break turn, or radar has observed it.
    # Used by pattern/traffic handling; automatic radar landing clearance uses
    # radar_pattern_seen so a voice report cannot arm it by itself. This keeps
    # a straight-in arrival from looking "established on final" before it has
    # broken (debrief 2026-10-18 20:49:55: cleared 1 s after RWIS, 8 NM out).
    pattern_flown: bool = False
    # Radar independently observed this aircraft inside a pattern-turn slice
    # during the current approach. Required for automatic radar clearance.
    radar_pattern_seen: bool = False
    go_around_issued: bool = False
    already_cleared_landing_reminder_sent: bool = False
    # The pilot is flying the circuit after a go-around/touch-and-go. Keep
    # landing requests in this flow until a fresh landing clearance is issued.
    go_around_circuit: bool = False
    # Tower approved a touch-and-go and is waiting for the aircraft to report
    # airborne/on-the-go before treating a later final as a full-stop landing.
    touch_and_go_pending: bool = False
    touch_and_go_seen: bool = False  # on the runway in this approach
    touch_and_go_at: float = -1e9  # when it was cleared
    # They asked for a touch-and-go and have not flown it yet: the next
    # clearance is for that, and not for a full stop.
    wants_touch_and_go: bool = False
    # Radar saw them low on final in this approach. One who flies away after
    # that has used the clearance (`_watch_approach`).
    low_final_seen: bool = False
    # When they flew away without a word, though cleared to land: Tower tells
    # them where to go. 0: nothing to tell.
    flew_away_at: float = 0.0
    told_to_rejoin_at: float = -1e9
    liftoff_reported_at: float = -1e9  # "going around", "on the go"
    descend_issued: bool = False  # Control has issued the descent to 1500 ft
    descend_intermediate: bool = False  # Control issued the far-out step-down
    descend_step_ft: int = 0  # the altitude of the latest step-down
    climb_issued: bool = False  # Control has issued the departure climb
    departure_climb_angels: int | None = None  # this departure's climb target
    control_checkin_received: bool = False  # pilot checked in after handoff
    # Control has pushed the departure to Stingray (AWACS). Fires once; we do
    # not simulate channel 3, but the SOP call still goes out on Control.
    stingray_handoff_announced: bool = False
    stingray_radar_contact_confirmed: bool = False
    stingray_bullseye_failures: int = 0
    control_replay: str = ""  # latest Control instruction, for "say again"
    question_reply: str = ""  # latest answer to a question, for "say again"
    stingray_service_reply: str = ""  # latest service answer, for "say again"
    # One-shot coaching state for a position report without a usable reference.
    position_reference_prompt_pending: bool = False
    # Per-flight, persistent task history for the live map and saved debrief.
    stingray_training_tasks: list[dict] = field(default_factory=list)
    altitude_warned: bool = False  # warned about busting the CTR ceiling
    incursion_warned: bool = False  # warned about being on the runway uncleared
    incursion_streak: int = 0  # consecutive on-runway polls (debounce)
    exit_gate: str = ""  # assigned departure exit point
    requested_exit: str = ""  # exit the pilot asked Ground for, not yet given
    entry_gate: str = ""  # assigned arrival entry point
    arrival_join_issued: bool = False  # Control has assigned the inbound entry
    arrival_join_heading: str = ""  # heading assigned in the current join
    arrival_join_turn: str = ""  # left/right, or empty for fly heading
    arrival_join_readback_complete: bool = False
    arrival_join_readback_fails: int = 0
    arrival_join_readback_timed_out: bool = False
    vector_heading: str = ""  # latest assigned vector, used to consume readback
    vector_runway: str = ""
    departure_previous_range_nm: float | None = None
    departure_previous_bearing_deg: float | None = None
    arrival_previous_range_nm: float | None = None
    arrival_previous_bearing_deg: float | None = None
    arrival_previous_gate_range_nm: float | None = None
    # Held because the runway was occupied; the bot calls the pilot back when it
    # clears. `*_ready_announced` fires the unprompted "runway is clear" once.
    awaiting_takeoff: bool = False
    awaiting_landing: bool = False
    # When Tower told them to hold short, and to line up: the runway queue.
    holding_since: float = 0.0
    line_up_at: float = 0.0
    takeoff_ready_announced: bool = False
    landing_ready_announced: bool = False
    # The pilot has read back "line up and wait" but is not yet lined up on the
    # runway. The takeoff clearance waits until they are (see check_lineup).
    lineup_readback: bool = False
    # The pilot has read back the current descent clearance. This tracks the
    # descent sequence only; Tower handoff uses the assigned lead-in zone and
    # late entry-arc/CTR fallbacks.
    descend_readback: bool = False
    # Tower has pushed a landed flight to Ground (Master Arms SOP: "after
    # landing, tower will push you to the Ground channel"). Fires once per
    # landing; re-arms on the next approach (go-around / touch-and-go).
    landing_handoff_announced: bool = False
    # Landing exit instruction and ground handoff are separate events. The
    # rollout latch prevents a go-around from looking like runway vacating.
    landing_exit_instruction_announced: bool = False
    landing_exit_readback_feedback_sent: bool = False
    landing_rollout_seen: bool = False
    landing_runway: str = ""
    landing_exit_side: str = ""
    origin_ramp: str = ""
    # Tower has pushed a departure to Control (MA SOP: "expect instructions to
    # switch to control" once airborne). Re-armed by each takeoff clearance.
    departure_handoff_announced: bool = False
    # Gate whose outbound arc triggered the Tower-to-Control handoff.
    departure_handoff_gate: str = ""
    # Tracks entry into the existing Tower handoff zone for that exit, so the
    # missed-check-in climb can fire when radar observes the aircraft leave it.
    departure_handoff_zone_seen: bool = False
    # The flight has told Stingray it is returning to base ("Miller Time",
    # "Bingo", "requesting RTB"). Arms the handoff back to Control.
    rtb_requested: bool = False
    rtb_control_handoff_announced: bool = False
    rtb_control_handoff_not_before: float = 0.0
    tower_handoff_announced: bool = False
    # A wingman flying on the clearances of their lead: the lead gets the calls
    # and answers them.
    led: bool = False
    # On their own since a go-around or touch-and-go, until the next clearance
    # shows who still flies together (`_join_up`).
    alone: bool = False
    # Off the ground on the takeoff clearance of the lead, until airborne.
    takeoff_covered_at: float = -1e9
    formation: int = 0  # flight size (2+ = multi-ship), learned from calls
    counted_off: bool = False  # ...from the wingmen's "two", "three", not said
    # Internal DCS mission-log destination for radio echo; toggled by the
    # existing per-pilot echo on/off command.
    mission_radio_log: bool = False
    # The tanker this flight left Stingray for ("Texaco 2", or "tanker"), until
    # they call again. Stingray does not call them there.
    with_tanker: str = ""
    # Private, opt-in state-change trace for debugging this pilot's ATC flow.
    trainer_state_info: bool = False
    last_trainer_state_info: str = ""
    # One-shot private trainer note, delivered through the mission log.
    pending_trainer_info: str = ""
    # Ground has issued the taxi-to-parking clearance. Guards against the
    # readback ("cleared taxi to ramp north") re-matching the parking request
    # (it contains "to ramp") and re-issuing the clearance forever.
    parking_cleared: bool = False
    last_reply: str = ""  # last clearance, replayed on "say again"
    last_clearance: str = ""  # last clearance issued, for readback verification
    # A clearance may remain available for "say again" after its readback is
    # complete, but must no longer be treated as awaiting a readback.
    readback_pending: bool = False
    # Repeat the expected instruction after readback feedback, not the feedback.
    readback_replay: str = ""
    last_controller: str = ""  # last agency talked to (for the map view)
    # Radio handoff state is explicit so the map/debrief can distinguish the
    # agency last heard, the agency ATC asked the pilot to contact, and an
    # agency the pilot requested.
    checked_in_at: str = ""
    pending_handoff_to: str = ""
    requested_handoff_to: str = ""
    readback_fails: int = 0  # consecutive incomplete readbacks of one clearance
    # Last transmission was judged as a READBACK (verified via _check_readback/
    # _readback_coaching), so the coach can attach readback-specific wording
    # notes (e.g. a callsign leading the readback). Reset on every call.
    last_readback: bool = False
    # One-shot reminder for the currently spoken readback-required clearance.
    # The expected transmission is armed by _say and gets its deadline when
    # the TTS is queued. Any pilot transmission cancels both fields.
    readback_reminder_expected: str = ""
    readback_reminder_deadline: float | None = None
    # Ground has read out the runway/QNH (or weather) info, so a later call
    # naming "in use"/QNH is a readback of it. Without this, any transmission
    # that merely mentions "in use" was answered "readback correct".
    info_issued: bool = False
    # Ground has completed the departure ATIS/weather exchange. A bare Ground
    # check-in followed by a clearance request must first get the weather when
    # the pilot did not report an information letter.
    ground_checkin_seen: bool = False
    ground_information_complete: bool = False
    # The trainer requires a runway readback when Ground supplied weather
    # because the pilot did not report ATIS. ATIS-equipped MA samples may
    # proceed directly to the requested clearance after the info reply.
    ground_info_readback_required: bool = False
    # The pilot requested departure clearance before Ground had supplied
    # missing ATIS/weather information. Continue with that request after its
    # runway/QNH readback instead of asking them to request clearance again.
    pending_ground_clearance: bool = False
    # One correction is allowed for the runway readback. On a second miss,
    # restate the runway/QNH and let training continue rather than looping.
    ground_runway_readback_fails: int = 0
    # Wording-coach note for the LAST transmission (coach mode only), to be
    # delivered as a direct in-game message (not spoken on the radio). Set by
    # AtcBrain.handle; the controller worker takes and clears it after the
    # call ("take_coach") — never replayed by "say again".
    pending_coach: str = ""


class Phraseology:
    """Reply templates loaded from phraseology.json."""

    def __init__(self, templates: dict[str, str],
                 variables: dict[str, object]):
        self.templates = templates
        self.variables = variables

    @classmethod
    def load(cls, path: Path | str = DEFAULT_PHRASEOLOGY) -> "Phraseology":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(data.get("templates", {}), data.get("variables", {}))

    def render(self, key: str, **fields: object) -> str:
        template = self.templates.get(key)
        if template is None:
            raise KeyError(f"no phraseology template {key!r}")
        values = {**self.variables, **fields}
        return template.format(**values)


class AtcBrain:
    """State machine per aircraft. Recognizes intents, returns reply text."""

    def __init__(self, tower: str = TOWER, runway: str = RUNWAY,
                 phraseology: Phraseology | None = None,
                 callsigns: CallsignRegistry | None = None,
                 ground: str = "Ground", control: str = "Control",
                 stingray: str = "Stingray",
                 gates: list[str] | None = None,
                 gate_locator=None, airfield=None):
        self.tower = tower
        self.runway = runway
        self.ground = ground
        self.control = control
        self.stingray = stingray
        # Master Arms: an agency identifies itself by ROLE ("Tower", "Ground",
        # "Control"), not the full name ("Kutaisi Tower"). The full name is only
        # used by the pilot when initiating contact. Replies use the short name.
        self.tower_short = tower.split()[-1] if tower else "Tower"
        self.ground_short = ground.split()[-1] if ground else "Ground"
        self.control_short = control.split()[-1] if control else "Control"
        self.stingray_short = stingray.split()[-1] if stingray else "Stingray"
        self.gates = gates or []
        self.gate_locator = gate_locator  # callable(lat, lon) -> gate name
        self.airfield = airfield  # Airfield, for position cross-checks
        self.phraseology = phraseology or Phraseology.load()
        try:
            self.readback_retries = max(0, int(
                self.phraseology.variables.get(
                    "readback_retries", DEFAULT_READBACK_RETRIES)))
        except (TypeError, ValueError):
            self.readback_retries = DEFAULT_READBACK_RETRIES
        self.callsigns = callsigns or CallsignRegistry()
        self.pilots: dict[str, PilotState] = {}
        # Side-channel for the radio output scheduler. ``handle`` is called
        # under the shared brain lock, so the worker can take this policy
        # immediately after the reply is produced without changing reply text.
        self._radio_policy = RADIO_NORMAL_POLICY
        self._unparsed_say_again = False
        self.understood = ""  # the latest call, see `_as_understood`
        self._next_departure_climb_angels = DEPARTURE_CLIMB_ANGELS_MIN
        self.terrain = terrain.for_airfield(airfield)
        # For `check_deviation`: what the radar saw of each pilot before, and
        # when ATC last called them.
        self._watched: dict[str, deviations.Watch] = {}
        self._called_at: dict[str, float] = {}
        self._mic_open: dict[str, float] = {}  # who is talking, since when
        self._asked_again: set[str] = set()  # after a call without words
        self._runway_change_since: float | None = None
        # Wrong readbacks: callsign -> (what was corrected, how often, when).
        self._corrected: dict[str, tuple[str, int, float]] = {}
        # The clearance each pilot last read back right: (text, agency, when).
        self._read_back: dict[str, tuple[str, str, float]] = {}
        # Combat: when a pilot last said something from a fight, and which
        # enemy aircraft they have been warned about.
        self._fighting: dict[str, float] = {}
        self._told_threat: dict[str, set[str]] = {}
        self._formations = formation.Formations()
        self._mission_time: tuple[float, float] | None = None
        self.wind = "calm"  # spoken phrase, updated from live weather
        self.wind_dir = 0.0  # meteorological FROM, degrees
        self.wind_speed = 0.0  # as reported by weather (m/s)
        self.qnh = "2992"  # updated from live weather (inHg, 4 digits)
        # Weather phrase ("CAVOK" / visibility + clouds), from live weather.
        # Ground reads it out when a pilot checks in WITHOUT "with information X"
        # (MA SOP: "weather is CAVOK. Wind 270, 2 knots, Runway 25 in use, ...").
        self.weather = ""
        # Coalition bullseye (main reference point) from the mission, as
        # (lat, lon). None until the bridge supplies it; a bullseye call is then
        # acknowledged without a position check rather than inventing a point.
        self.bullseye: tuple[float, float] | None = None
        # Cockpit bearing convention (see airspace.py): how the pilot's
        # instruments display a geodesic-true bearing. Bullseye calls are
        # reported and answered in cockpit units, and every heading the bot
        # speaks is given in cockpit units so the HSI shows what it asked for.
        # Internal math, the bridge and the web map stay geodesic.
        self.cockpit_bearing_offset_deg = -float(
            getattr(airfield, "magnetic_variation_deg", 0.0)
            + getattr(airfield, "map_rotation_deg", 0.0))
        # TTS output volume, adjustable at runtime with "trainer, volume 0.3".
        # None = use the --tx-volume default.
        self.tx_volume: float | None = None
        # Trainer mode (GLOBAL, like tx_volume — not per pilot). Coach (the
        # default) is the teaching persona: wording-suggestion talkback lives
        # here later. Casual is the same semantic standards but relaxed — no
        # wording suggestions, just ATC. Readback VALUES stay checked in both
        # (they are semantics, not wording); there is deliberately no
        # in-flight "strict" — strictness lives in the debrief scoring.
        self.mode = "coach"
        # Rotates the departure exit gate between flights (no traffic), so a
        # pilot practises different exits instead of always the straight-out one.
        self._exit_rotation = 0
        # SRS speaker name -> individual callsign, learned from transmissions,
        # so automatic calls can address the pilot instead of the raw DCS name.
        self.speaker_callsigns: dict[str, str] = {}
        # Speaker-map keys seeded by the last `sync_speakers` poll, with the
        # callsign seeded. A seed is dropped when the player leaves or respawns;
        # a radio-learned binding on a dynamic slot is dropped the same way.
        self._seeded_keys: dict[str, str] = {}
        # Last DCS unit name per player from `sync_speakers`. A change is a new
        # spawn: the previous callsign is forgotten so the new slot can bind.
        self._online_players: dict[str, str] = {}
        # Last known pilot callsign for each DCS unit name. Synthetic slot names
        # cannot be parsed as callsigns, but a later player may reuse that slot.
        self._unit_callsigns: dict[str, str] = {}
        # Single-pilot training aid: when true, a transmission we do not
        # understand is prompted with "say again" (addressed to the one pilot)
        # instead of being ignored. Set from the live pilot count (see
        # `set_pilot_count`); a silent miss is confusing on a solo trainer.
        self.solo_mode = False
        # Callsigns currently online (from the state bridge). A single online
        # pilot whose flight is known becomes the fallback for a garbled call.
        self.active_pilots: list[str] = []
        # The last "Echo 2" on each channel: (callsign of the lead, when).
        self._flight_calls: dict[str, tuple[str, float]] = {}
        # TopGun easter egg (env-gated, off by default; see topgun.py). This is
        # a pure side-channel: it never touches a pilot's phase. `_topgun_armed`
        # holds the callsigns who have asked to bust the tower, so the stunt can
        # be caught off-mic without changing the ATC state machine.
        self._topgun_armed: set[str] = set()

    def set_pilot_count(self, count: int) -> None:
        """Enable solo training mode when there is a single player online."""
        self.solo_mode = count <= 1

    def set_active_pilots(self, callsigns) -> None:
        """Record the callsigns currently online (from the live state bridge).

        Used as the candidate set for attributing a garbled transmission to a
        known pilot when no callsign could be extracted (see
        `_resolve_speaker`).
        """
        self.active_pilots = [c for c in (callsigns or []) if c]

    def set_spawn_ramp(self, callsign: str, ramp: str | None) -> None:
        """Remember the ramp inferred from a player's first live spawn position."""
        if callsign:
            self._pilot(callsign).origin_ramp = ramp or ""

    def topgun_armed(self, callsign: str) -> bool:
        """True if `callsign` has asked to bust the tower (easter egg)."""
        return callsign in self._topgun_armed

    def disarm_topgun(self, callsign: str) -> None:
        """Clear the TopGun arm flag (fire the stunt sting at most once)."""
        self._topgun_armed.discard(callsign)

    def remember_speaker(self, who: str, callsign: str) -> None:
        """Map an SRS speaker name to the callsign they used.

        A speaker name can only ever map to one individual callsign, so we key on a
        normalised form (a stale mapping would send *another* pilot's automatic
        calls to the wrong aircraft). Any extra spelling of the same pilot that
        the registry knows about is mapped to the same callsign, so a player
        whose SRS name matches a known STT variant is recognised too.

        The binding is set **once per DCS spawn**. STT cannot jump Caveman from
        Adder 1 to Adder 2 mid-flight; changing flight means respawning in
        another slot and checking in again.
        """
        if not who or not callsign:
            return
        current = self.callsign_for_speaker(who)
        if current and current != who:
            return
        for key in self.callsigns.speaker_spellings(who):
            self.speaker_callsigns[key] = callsign
        who_keys = set(self._speaker_keys(who))
        for player, unit_name in self._online_players.items():
            if who_keys.intersection(self._speaker_keys(player)):
                self._unit_callsigns[unit_name] = callsign

    def sync_speakers(self, pairs: list[tuple[str, str]]) -> None:
        """Sync the callsign registry and speaker map from the live unit list.

        `pairs` is (player name, unit name) for every live player, as DCS
        reports them (`u:getPlayerName()` / `u:getName()`). DCS gives us the
        unit's *name*, never its radio callsign: for a mission slot the name
        often *is* the callsign ("Springfield11"), but on a user-made mission it
        can be unrelated ("Aerial-1-1") and a dynamically spawned slot gets a
        synthetic name ("Kutaisi_F/A-18C Lot 20_2- 1"). So the name is only
        trusted when `slot_callsign` can parse a callsign out of it; otherwise
        seeding would put the unit name on the air.

        This is the single entry point for keeping the brain in step with who is
        actually flying:

        - **Learn** flight names not in `env.mission` (dynamic slots), so a
          player who spawned into a dynamically created flight is recognised.
        - **Prune** learned names whose player has left, so a stale dynamic
          callsign cannot mis-match a later garbled call. Mission callsigns are
          never pruned.
        - **Seed** the speaker map directly ("Caveman -> Chevy 1-1") instead of
          waiting to learn it from what the pilot says. Because the map is keyed
          by player name, two players who share a callsign stay distinct.

        A player whose unit name carries no callsign stays unseeded and is bound
        from what they actually say (`remember_speaker`), keyed by their SRS
        name — but only if they have no binding yet this spawn. Leaving the
        server, or respawning into a different DCS unit, clears the binding so
        the new slot (or a fresh radio check-in) can set it again. STT cannot
        remap a live seat to another flight.
        """
        live_players: dict[str, str] = {}
        discovered: dict[str, str] = {}
        for player, unit_name in pairs:
            if not player:
                continue
            live_players[player] = unit_name or ""
            callsign = slot_callsign(unit_name or "")
            if callsign:
                discovered[player] = callsign
        live = list(discovered.values())
        self.callsigns.add(live)
        self.callsigns.prune(live)
        for player, unit_name in live_players.items():
            prev = self._online_players.get(player)
            if prev is not None and prev != unit_name:
                # A unit change is a respawn: clear the old flight and any
                # stale state already attached to the newly occupied slot.
                old_callsign = self.callsign_for_speaker(player)
                if old_callsign == player:
                    old_callsign = slot_callsign(prev) or ""
                if old_callsign:
                    self.reset_pilot_state(old_callsign)
                self._forget_speaker(player)
                new_callsign = (discovered.get(player)
                                or self._unit_callsigns.get(unit_name, ""))
                if new_callsign:
                    self.reset_pilot_state(new_callsign)
        for player in list(self._online_players):
            if player not in live_players:
                # Leaving drops the speaker binding. State is cleared at the
                # next detected join, so join and respawn share one reset rule.
                self._forget_speaker(player)
        for player, unit_name in live_players.items():
            if player not in self._online_players:
                # A player who reconnects in the same unit name has no unit
                # name change to signal a fresh flight; the online transition
                # itself must still clear their previous ATC phase.
                callsign = (discovered.get(player)
                            or self._unit_callsigns.get(unit_name, ""))
                if callsign:
                    self.reset_pilot_state(callsign)
        self._online_players = dict(live_players)
        self._seeded_keys = {}
        for player, callsign in discovered.items():
            if self.callsign_for_speaker(player) == player:
                for key in self._speaker_keys(player):
                    self.speaker_callsigns[key] = callsign
                    self._seeded_keys[key] = callsign
        for player, unit_name in live_players.items():
            callsign = discovered.get(player) or self.callsign_for_speaker(player)
            if callsign and callsign != player:
                self._unit_callsigns[unit_name] = callsign

    def reset_pilot_state(self, callsign: str) -> None:
        """Drop state that belongs to a completed or newly joined flight."""
        if not callsign:
            return
        self.pilots.pop(callsign, None)
        self._watched.pop(callsign, None)
        self._corrected.pop(callsign, None)
        self._read_back.pop(callsign, None)
        self._fighting.pop(callsign, None)
        self._told_threat.pop(callsign, None)
        self.disarm_topgun(callsign)

    def callsign_by_squawk(self, notice) -> str:
        """The pilot gets another callsign, or does not (`squawk_names`).

        What Ground says about it, or "". The old callsign starts afresh for
        whoever takes it next, and everybody in the aircraft gets the new one.
        """
        call = ""
        if notice.on_radio:
            call = self._say(
                "new_callsign" if notice.kind == "new" else "callsign_in_use",
                notice.old, agency=self.ground_short, squawk=notice.code,
                new=notice.new)
        if notice.kind == "new" and notice.old:
            self.reset_pilot_state(notice.old)
            self.speaker_callsigns = {
                who: callsign for who, callsign in self.speaker_callsigns.items()
                if callsign != notice.old}
        return call

    def known_callsigns(self, players: list[str]) -> list[str]:
        """The real callsigns of these online pilots, unknown ones omitted.

        A pilot is *known* once the speaker map resolves them to something other
        than their own name — either a slot-shaped unit name (see
        `sync_speakers`) or a callsign learned from their own transmission. Used
        as the candidate set for attributing a garbled call, so a raw unit name
        ("Kutaisi_F/A-18C Lot 20_2- 1") can never be compared against.
        """
        out: list[str] = []
        for who in players:
            callsign = self.callsign_for_speaker(who)
            if callsign and callsign != who and callsign not in out:
                out.append(callsign)
        return out

    @staticmethod
    def _norm_speaker(name: str) -> str:
        """Normalise a speaker name for lookup: lower-case, no separators.

        Digits are **significant** (see `state_client.norm_identity`): DCS
        appends a number to make duplicate names unique, so "caveman" and
        "caveman1" must NOT be conflated. A trailing-digit variant is matched
        explicitly in `_speaker_keys`, where it is safe.
        """
        return re.sub(r"[\s_-]+", "", (name or "").lower())

    @classmethod
    def _speaker_keys(cls, name: str) -> list[str]:
        """Every key a speaker name may be stored under.

        Includes the exact normalised name, plus — only when the raw name has no
        separator and no pre-existing digit — the trailing-"1" form (mirroring
        `CallsignRegistry.speaker_spellings` for a flight-name SRS name like
        "Springfield" vs "Springfield1"). This never conflates two distinct
        DCS-uniquified names ("Caveman" vs "Caveman-1"), because separators and
        digits in the raw name suppress the variant.
        """
        keys = [cls._norm_speaker(name)]
        if re.fullmatch(r"[A-Za-z]+", name or ""):
            keys.append(cls._norm_speaker(name) + "1")
        return keys

    def _forget_speaker(self, who: str) -> None:
        """Drop every speaker-map key for this player (end of a DCS spawn)."""
        keys = set(self._speaker_keys(who))
        keys.update(self.callsigns.speaker_spellings(who))
        for key in keys:
            self.speaker_callsigns.pop(key, None)
            self._seeded_keys.pop(key, None)

    def callsign_for_speaker(self, who: str) -> str:
        """Individual callsign for an SRS/DCS player name, or the name itself.

        The match is case- and separator-insensitive ("Caveman" == "caveman"),
        and a flight-name speaker ("Springfield") also matches the numbered
        form DCS sometimes reports ("Springfield1"). Digits are otherwise
        significant, so two DCS-uniquified players ("Caveman" vs "Caveman-1")
        stay distinct.
        """
        if not who:
            return who
        for key in self._speaker_keys(who):
            if key in self.speaker_callsigns:
                return self.speaker_callsigns[key]
        return who

    def stt_flight_names(self) -> list[str]:
        """Flight names to bias STT toward for the next transcription.

        Once DCS (or a prior radio call) has named the pilots currently online,
        only *their* names and known errors go into Whisper's hotword list —
        a 60-flight mission dictionary would be truncated and would pull the
        decoder toward the wrong word. Falls back to the full registry when
        nobody is identified yet (first contact).
        """
        names: list[str] = []
        for callsign in self.active_pilots:
            flight = flight_name(callsign)
            if flight and flight not in names:
                names.append(flight)
        return names or list(self.callsigns.names)

    def extract_callsign(self, text: str, speaker: str = "") -> str | None:
        """The callsign a transmission is *from*, or None.

        Prefers the speaker's own known callsign when the text names it, so a
        flight name that merely appears in the message (a readback "descend to
        Enfield 15" = heading 150 to Enfield) does not hijack the transmission;
        otherwise the first callsign named. A speaker never established still
        uses the first match, and a call with no callsign returns None (the
        caller may then fall back to `_resolve_speaker`).

        When we already know this speaker from DCS, their seat identity wins:
        STT cannot reassign them because it heard another callsign or garbled
        the individual element.
        """
        own = self.callsign_for_speaker(speaker) if speaker else ""
        if own and own != speaker:
            # The DCS seat mapping identifies the speaker more reliably than
            # STT. Keep the individual identity if the lead uses the flight
            # callsign (Adder 1), drops it, or STT garbles it.
            return own
        # Alone, it can only be them. With others online the rest may simply not
        # be identified yet, and must be heard under their own callsign.
        if self.solo_mode and len(self.active_pilots) == 1:
            return self.callsigns.extract(text, focus=self.active_pilots)
        found = self.callsigns.extract_all(text)
        if not found:
            return None
        return found[0]

    def _flight_size(self, callsign: str) -> int:
        """How many fly with this callsign, as far as we know: what the lead
        said, what the flight counted off, or who of them is online."""
        pilot = self.pilots.get(callsign)
        if pilot and pilot.formation == 1:
            return 1  # "single ship", whoever else is on the server
        # "Colt 1", a lead known only by voice, is "Colt 1-1" here.
        def full(name: str) -> str:
            return name if formation.element(name) else f"{name}-1"

        me = full(callsign)
        same = [name for name in self.active_pilots
                if self._same_flight(full(name), me)]
        said = [pilot.formation for name, pilot in self.pilots.items()
                if self._same_flight(full(name), me)]
        return max([len({me, *map(full, same)})] + said)

    def _count_off(self, text: str, speaker: str,
                   controller: Controller) -> None:
        """"Two", "three" after the lead's "Echo 2": that many are flying.
        The size the lead says ("two-ship") always wins."""
        lead, at = self._flight_calls.get(controller.value, ("", 0.0))
        number = re.sub(r"[^a-z0-9]+", "", text.lower())
        number = {"two": 2, "to": 2, "too": 2, "three": 3, "four": 4,
                  "for": 4}.get(  # also as speech recognition hears them
            number, int(number) if number in ("2", "3", "4") else 0)
        if not lead or not number or time.monotonic() - at > COUNT_OFF_S:
            return
        own = self.callsign_for_speaker(speaker) if speaker else ""
        if own == lead or own and own != speaker and not (
                self._same_flight(own, lead)
                and formation.element(own) in (0, number)):
            return  # the lead, or somebody of another flight
        pilot = self._pilot(lead)
        if not pilot.formation or pilot.counted_off:
            pilot.formation = max(pilot.formation, number)
            pilot.counted_off = True

    def _is_flight_checkin(self, text: str, speaker: str = "") -> bool:
        """Identify a transmission containing only a callsign or element number.

        Bare element numbers ("2", "3", "4" or their word forms) remain
        flight-internal check-ins and are ignored. A callsign by itself is
        treated by `handle()` as an agency call: it gets an acknowledgment when
        no reply is pending, or readback feedback when a clearance is pending.
        Real requests and agency-addressed calls are not bare check-ins.
        """
        rest = self.callsigns.strip(text)
        if speaker:
            # Drop the speaker's own name only when it is not an agency word: a
            # player whose SRS name is literally "Ground" must not have the
            # agency stripped out of "Ground, Dodge 1" (that is the agency
            # check-in, not a flight check-in).
            if speaker.lower() not in self._agency_words():
                rest = re.sub(rf"\b{re.escape(speaker)}\b", " ", rest,
                              flags=re.IGNORECASE)
        rest = _FLIGHT_CHECK_RE.sub(" ", rest)
        rest = re.sub(r"[^a-z0-9]+", "", rest.lower())
        return not rest or bool(re.fullmatch(r"[2-9]|two|too?|three|four|for|five|six|"
                                             r"seven|eight|niner|nine", rest))

    def _is_callsign_only_call(self, text: str, speaker: str,
                               callsign: str) -> bool:
        """True for a pilot calling the agency with only their callsign.

        The known speaker mapping also lets a short, digits-only STT rendering
        such as ``50-1-1`` count as that pilot's callsign. Bare element numbers
        remain flight-internal check-ins and are handled separately.
        """
        if not callsign:
            return False
        own = self.callsign_for_speaker(speaker) if speaker else ""
        if (own and own == callsign and re.fullmatch(
                r"\s*\d+(?:[\s,.-]+\d+){1,2}\s*", text)):
            return True
        if not self._is_flight_checkin(text, speaker):
            return False
        remainder = self.callsigns.strip(text)
        if speaker and speaker.lower() not in self._agency_words():
            remainder = re.sub(rf"\b{re.escape(speaker)}\b", " ", remainder,
                               flags=re.IGNORECASE)
        remainder = _FLIGHT_CHECK_RE.sub(" ", remainder)
        # A callsign is present only if the registry removed it. This excludes
        # bare wingman numbers/number words such as "2" or "two".
        return not re.sub(r"[^a-z0-9]", "", remainder.lower())

    def _agency_words(self) -> set[str]:
        """Lower-case agency names that address a controller, not a flight.

        Used so a pilot's own name is never mistaken for (or stripped as) an
        agency call: "Ground, Dodge 1" is the agency check-in even if the
        speaker happens to be called "Ground".
        """
        return {w.lower() for w in (self.tower_short, self.ground_short,
                                    self.control_short, self.stingray_short,
                                    "atis", "tower",
                                    "ground", "control", "approach",
                                    "departure", "center", "centre",
                                    "stingray", "awacs")}

    def _acknowledges_channel(self, low: str, speaker: str) -> bool:
        """True for "Tower on 7, Colt 1-1" and nothing else in the call."""
        rest, found = _AGENCY_ON_CHANNEL_RE.subn(
            " ", self.callsigns.strip(low), count=1)
        if not found:
            return False
        if speaker and speaker.lower() not in self._agency_words():
            rest = re.sub(rf"\b{re.escape(speaker.lower())}\b", " ", rest)
        rest = re.sub(r"\b(?:copy|roger|wilco|ok|okay|and|going|over|to|"
                      r"thanks|thank you)\b", " ", _CALL_FILLER_RE.sub(" ", rest))
        return set(re.findall(r"[a-z]+", rest)) <= self._agency_words()

    def _is_bare_checkin(self, text: str, speaker: str = "") -> bool:
        """True if the transmission is *only* an agency check-in.

        "Ground, Colt 1" / "Tower, Colt 1" / "Kutaisi Tower, Colt 1" name the
        agency and nothing else, so they are acknowledged ("Colt 1, Tower.").
        A call that carries a request ("Tower, Colt 1, ready for departure")
        is NOT bare — the request handler must have it.

        Without this, Tower had no acknowledgement at all and answered a bare
        check-in with "say again" (debrief 2026-10-22: every "Tower, Epic 4"
        was rejected, which left the pilot with no way to establish contact).
        """
        if not text or not self.callsigns.strip(text).strip():
            return False
        content = self.callsigns.strip(text)
        if speaker and speaker.lower() not in self._agency_words():
            content = re.sub(rf"\b{re.escape(speaker)}\b", " ", content,
                             flags=re.IGNORECASE)
        rest = _CALL_FILLER_RE.sub(" ", content.lower())
        if not rest.strip():
            return True  # "Tower, Colt 1" — the agency and nothing else
        words = set(rest.split())
        # The full agency name ("Kutaisi Tower") and the airfield name are part
        # of the address, not a request, so they count as filler too.
        allowed = self._agency_words() | {self.tower.lower(),
                                          self.ground.lower(),
                                          self.control.lower()}
        if self.airfield is not None:
            allowed.add(self.airfield.name.lower())
        allowed = {w for name in allowed for w in str(name).split()}
        return bool(words) and words <= allowed

    def _resolve_speaker(self, text: str, who: str) -> str | None:
        """Attribute a transmission with no extracted callsign to a pilot.

        Heuristic for training: if the transmission *resembles* a known pilot's
        callsign, treat it as that callsign — so a garbled "Spring fail 1-1"
        from the one pilot online is understood as "Springfield 1-1". Returns a
        callsign only when it is unambiguous, and **only when the text actually
        looks like that flight name**:

        - the speaker's own known callsign, if they earlier used it and this
          transmission still resembles it; or
        - in solo training, the *only* pilot online whose callsign it resembles.

        A transmission that does not reference any callsign (e.g. a readback
        that opens "Cleared taxi …" or "After departure …") is deliberately
        **not** attributed: those open with the content, and guessing there
        would risk acting on the wrong intent.
        """
        if not who:
            return None
        # 1) A pilot we have already identified, whose own callsign the text
        #    still resembles (a garbled repeat of their callsign).
        own = self.callsign_for_speaker(who)
        if own != who and self.callsigns.looks_like(text, own):
            return own
        # 2) Solo training: exactly one pilot online whose flight name it
        #    resembles.
        if not self.solo_mode:
            return None
        candidates = [c for c in self.active_pilots
                      if self.callsigns.looks_like(text, c)]
        if len(candidates) == 1:
            return candidates[0]
        return None

    def _note_formation(self, pilot: PilotState, low: str) -> None:
        """Learn the flight size from a position/formation call.

        A pilot says e.g. "two-ship Hornets" or "4-ship Adder11" when checking
        in; we remember it so controllers can address the flight correctly
        ("2-ship Adder11, cleared for the overhead break"). Only updates when a
        formation is actually stated, so it is not clobbered by later calls.
        """
        words = {"one": 1, "single": 1, "two": 2, "three": 3, "four": 4,
                 "five": 5, "six": 6}
        m = re.search(r"\b(\d{1,2})[\s-]*ship\b", low)
        if m:
            pilot.formation, pilot.counted_off = int(m.group(1)), False
            return
        m = re.search(r"\b(" + "|".join(words) + r")[\s-]*ship\b", low)
        if m:
            pilot.formation, pilot.counted_off = words[m.group(1)], False

    def _formation_prefix(self, pilot: PilotState) -> str:
        """A callsign prefix naming the flight size, or '' for a single ship."""
        n = pilot.formation
        return f"{n}-ship " if n >= 2 and not pilot.alone else ""

    def _flight_members(self, callsign: str) -> list[str]:
        """Every known pilot whose callsign belongs to the same flight.

        "Adder 1" and "Adder 2" (or "Adder11"/"Adder12") share the flight name
        "Adder" (`flight_name`). Used for the SOP rule that a lead's landing
        clearance covers the wingmen: they do not need individual clearances.
        Only *known* pilots count (someone who has actually transmitted), so a
        quiet wingman is not cleared by proxy before they ever call.
        """
        lead_of = self._formations.lead_of
        if not flight_name(lead_of.get(callsign, callsign)):
            return [callsign]
        return [cs for cs in self.pilots
                if cs != callsign and self._same_flight(cs, callsign)]

    def _same_flight(self, one: str, other: str) -> bool:
        """True for "Adder 1-1" and "Adder 1-2", not for "Adder 2-1".

        A callsign without an element number ("Adder 2") does not say which
        flight it is in, so there the name decides. A silent wingman without a
        known callsign belongs to the lead they fly with (formation.py).
        """
        lead_of = self._formations.lead_of
        one, other = lead_of.get(one, one), lead_of.get(other, other)
        if flight_name(one) != flight_name(other) or not flight_name(one):
            return False
        numbers = [re.search(r"(\d+)-\d+$", cs) for cs in (one, other)]
        return None in numbers or numbers[0][1] == numbers[1][1]

    # ---------- flying as one flight (formation.py) ----------

    def note_formations(self, players: list) -> None:
        """Radar update: who flies with whom. Before the other checks."""
        if self.airfield is None:
            return
        seen = []
        for unit in players:
            name = self._unit_callsign(unit) or unit.player
            named = bool(flight_name(name)) and name != unit.player
            seen.append(formation.Seen(
                name, unit, named,
                unit.alt_ft - self.airfield.elevation_ft > 50
                and getattr(unit, "speed_kt", 0.0) > formation.FLYING_KT))
        self._formations.update(
            seen, {name: pilot.formation for name, pilot in self.pilots.items()},
            {name for name, pilot in self.pilots.items()
             if pilot.phase in (Phase.LINEUP, Phase.TAKEOFF)},
            self._same_flight)
        for one in seen:
            pilot = self.pilots.get(one.name)
            if (pilot and one.flying and pilot.takeoff_covered_at > 0
                    and pilot.phase in (Phase.CLEARANCE, Phase.TAXI,
                                        Phase.HOLDING)):
                pilot.takeoff_covered_at = -1e9
                self._clear_arrival_state(pilot)
                pilot.phase = Phase.IDLE  # with the lead, nothing of their own

    def _unit_callsign(self, unit) -> str:
        """The callsign of a live unit, as well as we know it, or ""."""
        player = getattr(unit, "player", "")
        known = self.callsign_for_speaker(player) if player else ""
        if known and known != player:
            return known
        return slot_callsign(unit.callsign) or (
            player if player in self._formations.lead_of else "")

    def _flies_as_wingman(self, callsign: str) -> str:
        """The lead that this wingman is flying with now, or ""."""
        lead = self._formations.lead_of.get(callsign, "")
        if lead:
            return lead if self._formations.together(callsign, lead) else ""
        mine = formation.element(callsign)
        return min((name for name in self._flight_members(callsign)
                    if 0 < formation.element(name) < mine
                    and self._formations.together(callsign, name)),
                   key=formation.element, default="")

    def on_the_radio_for(self, callsign: str) -> PilotState | None:
        """The pilot who talks for this one, for the map: a wingman near the
        lead is on the frequency of the lead, also when they say nothing."""
        pilot = self.pilots.get(callsign)
        if pilot and pilot.alone:
            return pilot
        alias = self._formations.lead_of.get(callsign, "")
        mine = formation.element(callsign)
        leads = [alias] if alias else sorted(
            (name for name in (self._flight_members(callsign) if mine else ())
             if 0 < formation.element(name) < mine), key=formation.element)
        return next((self.pilots[name] for name in leads
                     if name in self.pilots
                     and self.pilots[name].checked_in_at
                     and self._formations.near(callsign, name)), pilot)

    def _cover_takeoff(self, callsign: str) -> None:
        """The wingmen at the runway may go, together with the lead or a bit
        later. One who is still at the ramp needs a clearance."""
        for name in self._flight_members(callsign):
            unit = self._formations.on_the_ground(name)
            wing = self.pilots.get(name)
            if unit is None or wing is None or self.airfield is None:
                continue
            # MA: two line up, #3 and #4 queue on the taxiway behind them.
            lead = self._formations.on_the_ground(callsign)
            queued = lead is not None and bearing_distance(
                lead.lat, lead.lon, unit.lat, unit.lon
                )[1] < formation.QUEUE_NM
            if (queued or self.airfield.runway_occupied([unit])
                    or self.airfield.is_holding_short(unit.lat, unit.lon)):
                wing.takeoff_covered_at = time.monotonic()

    @staticmethod
    def takeoff_covered(pilot: PilotState) -> bool:
        """May this wingman take off on the clearance of the lead?"""
        return time.monotonic() - pilot.takeoff_covered_at < TAKEOFF_COVERED_S

    def _cover_arrival(self, callsign: str, landing: bool,
                       touch: bool = False) -> None:
        """Master Arms: the break and landing clearances are for the flight.

        For every member in the arrival flow, and every one flying with the
        lead who never spoke to Tower. Not for a wingman who is parked or on a
        trip of their own.
        """
        pilot = self._pilot(callsign)
        if not landing:
            pilot.alone = False  # a new approach, as a flight
        if pilot.alone:
            return
        for name in self._flight_members(callsign):
            wing = self.pilots.get(name)
            if wing is None or name == callsign:
                continue
            together = self._formations.together(name, callsign)
            if wing.phase not in (Phase.INBOUND, Phase.LANDING):
                if not together:
                    continue
                self._clear_arrival_state(wing)
                wing.phase = Phase.LANDING
            if landing and wing.alone:
                continue
            wing.alone = False
            if self._flies_as_wingman(name):
                wing.led = True
                # Nobody checks in for them; they are where the lead is.
                wing.last_controller = Controller.TOWER.value
            if not wing.break_cleared:
                wing.radar_pattern_seen = False
            wing.break_cleared = wing.break_cleared or not landing or together
            if landing:
                self._share_clearance(wing, touch)

    def _share_clearance(self, wing: PilotState, touch: bool) -> None:
        self._forget_touch_and_go(wing)
        wing.cleared_landing = not touch
        wing.touch_and_go_pending = wing.go_around_circuit = touch
        wing.touch_and_go_at = time.monotonic()
        wing.landing_runway = self.runway
        wing.awaiting_landing = False
        wing.landing_clearance_readback_received = False
        wing.already_cleared_landing_reminder_sent = False

    def _join_up(self, callsign: str, touch: bool) -> str:
        """After a go-around or touch-and-go: the clearance is for the wingmen
        who fly along now and need one too. Returns "2-ship " or so, counted by
        radar: some of the flight may have landed."""
        pilot, ships = self._pilot(callsign), 1
        pilot.led = False
        mine = self._formations.seen.get(callsign)
        for name in self._flight_members(callsign) if mine else ():
            wing = self.pilots.get(name)
            if (wing is None or name == callsign
                    or self._flies_as_wingman(name) != callsign
                    or wing.phase not in (Phase.INBOUND, Phase.LANDING)
                    or wing.cleared_landing or wing.touch_and_go_pending
                    or self._miles_to_threshold(self._formations.seen[
                        name].unit) - self._miles_to_threshold(mine.unit)
                    > SAME_APPROACH_NM):
                continue
            wing.phase = Phase.LANDING
            wing.led, wing.alone = True, False
            wing.last_controller = Controller.TOWER.value
            self._share_clearance(wing, touch)
            ships += 1
        pilot.alone = ships == 1
        return f"{ships}-ship " if ships > 1 else ""

    def _lead_gets_the_call(self, pilot: PilotState) -> bool:
        """Is the lead of this wingman still waiting for the clearance that
        will cover them both?"""
        if pilot.go_around_circuit:
            # Who leads now? Not one far behind, and nobody waits for ever.
            name = self._flies_as_wingman(pilot.callsign)
            lead = self.pilots.get(name)
            if (lead is None or lead.phase not in (Phase.INBOUND, Phase.LANDING)
                    or lead.cleared_landing or lead.touch_and_go_pending):
                return False
            mine, theirs = (self._miles_to_threshold(
                self._formations.seen[who].unit)
                for who in (pilot.callsign, name))
            return mine > GO_AROUND_NM and theirs - mine < 1.5
        return pilot.led and any(
            not lead.led and not lead.cleared_landing
            and not lead.touch_and_go_pending
            and lead.phase in (Phase.INBOUND, Phase.LANDING)
            for lead in map(self._pilot,
                            self._flight_members(pilot.callsign)))

    def _lead_flies_on(self, pilot: PilotState) -> bool:
        """This wingman lands, and the lead is in the circuit again?"""
        alias = self._formations.lead_of.get(pilot.callsign, "")
        mine = formation.element(pilot.callsign)
        return any(
            lead.go_around_circuit and self._formations.flying(name)
            and lead.phase in (Phase.INBOUND, Phase.LANDING)
            for name in ([alias] if alias else
                         self._flight_members(pilot.callsign))
            if (alias or formation.element(name) < mine)
            and (lead := self.pilots.get(name)))

    def _nameless(self, callsign: str) -> bool:
        """A wingman whose callsign is not known (a dynamic slot): Tower has
        no name to call, and leaves them alone."""
        return callsign in self._formations.lead_of

    def _pilot(self, callsign: str) -> PilotState:
        state = self.pilots.get(callsign)
        if state is None:
            state = PilotState(callsign=callsign)
            self.pilots[callsign] = state
        return state

    def set_runway(self, runway: str) -> None:
        """Update the active runway (e.g. when the wind shifts)."""
        if runway and runway != self.runway:
            self.runway = runway

    def change_runway(self, runway: str) -> str:
        """The wind asks for another runway: change to it when nobody is
        taxiing out, departing or in the pattern for the old one, or at the
        latest after RUNWAY_CHANGE_MAX_S. Returns the runway in use."""
        now = time.monotonic()
        if not runway or runway == self.runway:
            self._runway_change_since = None
            return self.runway
        if self._runway_change_since is None:
            self._runway_change_since = now
        if (now - self._runway_change_since >= RUNWAY_CHANGE_MAX_S
                or not any(map(self._committed_to_runway,
                               list(self.pilots.values())))):
            self._runway_change_since = None
            self.set_runway(runway)
        return self.runway

    @staticmethod
    def _committed_to_runway(pilot: PilotState) -> bool:
        if pilot.landing_handoff_announced:
            return False
        if pilot.phase in (Phase.INBOUND, Phase.LANDING):
            return pilot.break_cleared or pilot.checked_in_at == "tower"
        return pilot.phase in (Phase.TAXI, Phase.HOLDING, Phase.LINEUP,
                               Phase.TAKEOFF)

    def set_wind(self, direction: float, speed: float) -> None:
        """Update the spoken wind (MA SOP: "270, 2 knots"; calm below ~1 kt).

        `speed` is DCS metres per second; the spoken figure is knots.
        """
        self.wind_dir = float(direction or 0.0)
        self.wind_speed = float(speed or 0.0)
        if self.wind_speed < 0.5:
            self.wind = "calm"
        else:
            self.wind = f"{direction:03.0f}, {wind_speed_kt(self.wind_speed)} knots"

    def set_qnh(self, qnh_inhg: float) -> None:
        """Update the spoken QNH (Master Arms read it as 4 digits, e.g. 2992)."""
        if qnh_inhg:
            self.qnh = f"{round(qnh_inhg * 100):04d}"

    def set_weather(self, summary: str) -> None:
        """Update the weather phrase ("CAVOK" / visibility + clouds)."""
        if summary:
            self.weather = summary

    def set_mission_time(self, seconds: float | None) -> None:
        """Remember the time of day in the mission, in seconds."""
        self._mission_time = (None if seconds is None
                              else (float(seconds), time.monotonic()))

    def mission_clock(self) -> str:
        """The time of day in the mission as "1435", or ""."""
        if self._mission_time is None:
            return ""
        seconds, read_at = self._mission_time
        minutes = int(seconds + time.monotonic() - read_at) // 60
        return f"{minutes // 60 % 24:02d}{minutes % 60:02d}"

    def set_bullseye(self, lat: float, lon: float) -> None:
        """Set the coalition bullseye (main reference point) from the mission.

        The pilot reads bullseye off their HSI, so this must be the mission's
        own point — a made-up one could not be verified. Until it is set, a
        bullseye call is acknowledged without a position check.
        """
        self.bullseye = (float(lat), float(lon))

    def clear_bullseye(self) -> None:
        """Clear the mission bullseye when a newly loaded mission has none."""
        self.bullseye = None

    def _say(self, key: str, callsign: str, agency: str | None = None,
             **fields: object) -> str:
        self._radio_policy = radio_policy_for_key(key)
        self._called_at[callsign] = time.monotonic()
        self._asked_again.discard(callsign)
        # The radio address is configurable per airfield. MA currently wants
        # the lead's individual element callsign (Adder 1-1) for both solo and
        # multi-ship flights. Legacy airfields can retain the formation-based
        # behavior: solo lead calls use the flight callsign (Adder 1).
        pilot = self.pilots.get(callsign)
        if pilot:
            individual_lead = bool(getattr(
                self.airfield, "address_lead_by_individual_callsign", False))
            if individual_lead:
                # A flight-level identity can be learned from a pilot call or
                # a one-digit DCS slot. In this mode reply to its lead element.
                flight_call = re.fullmatch(r"(.+?)\s+(\d+)", callsign)
                if flight_call:
                    callsign = (f"{flight_call.group(1)} "
                                f"{flight_call.group(2)}-1")
            elif pilot.formation == 1:
                solo_lead = re.fullmatch(r"(.+?)\s+(\d+)-1", callsign)
                if solo_lead:
                    callsign = f"{solo_lead.group(1)} {solo_lead.group(2)}"

        # Radio preset channels are per-airfield (airspace.json); fall back to
        # the global phraseology variables when the airfield does not define
        # them, so a bare brain (tests, no airfield) still renders. Only pass
        # the channels the airfield actually defines, so a missing one does not
        # override the phraseology default with None.
        channels = getattr(self.airfield, "channels", None) or {}
        overrides = {f"{role}_channel": channels[role]
                     for role in ("ground", "tower") if role in channels}
        if "control" in channels:
            overrides["channel"] = channels["control"]
        if "stingray" in channels:
            overrides["stingray_channel"] = channels["stingray"]
        # The overhead-break direction is per-airfield, per-runway (MA: at
        # Kutaisi the break is on the south side — left for 25, right for 07).
        # Derive it from the airfield so the clearance follows the active runway.
        if self.airfield is not None:
            overrides["downwind"] = self.airfield.break_direction(self.runway)
        reply = self.phraseology.render(
            key, callsign=callsign, tower=self.tower_short,
            agency=agency or self.tower_short,
            runway=self.runway, wind=self.wind, ground=self.ground_short,
            control=self.control_short, control_full=self.control,
            stingray=self.stingray_short,
            qnh=self.qnh, weather=self.weather,
            **overrides, **fields)
        if pilot and key in TOWER_REPLAY_KEYS:
            pilot.last_clearance = reply
            pilot.readback_replay = reply
            if key in GO_AROUND_KEYS:
                pilot.readback_pending = False
        elif pilot and key in CONTROL_REPLAY_KEYS:
            pilot.control_replay = reply
        elif pilot and key == "contact_ground":
            # The landing is complete, so its clearance is spent. "Say again"
            # now falls back to last_reply, which is this handoff.
            self._discard_clearance(pilot)
        if pilot and (key in READBACK_REMINDER_KEYS
                      or (key == "ground_info_weather"
                          and pilot.ground_info_readback_required)):
            # A wingman left alone need not know the radio: no reminder.
            silent = (pilot.alone and formation.element(callsign) > 1
                      and pilot.phase in (Phase.INBOUND, Phase.LANDING))
            pilot.readback_reminder_expected = "" if silent else reply
            pilot.readback_reminder_deadline = None
            pilot.readback_pending = True
        return reply

    @staticmethod
    def _discard_clearance(pilot: PilotState) -> None:
        """Forget a clearance that is no longer valid, so it is not replayed."""
        pilot.last_clearance = ""
        pilot.readback_replay = ""
        pilot.readback_pending = False

    @staticmethod
    def _join_readback_owed(pilot: PilotState) -> bool:
        """True while Control waits for the join readback before a descent.

        Nothing else moves such an arrival on, so its reminder may be put off
        by other radio calls but never dropped.
        """
        return (pilot.phase == Phase.INBOUND and pilot.arrival_join_issued
                and not pilot.arrival_join_readback_complete)

    def mark_transmission_spoken(self, callsign: str, text: str,
                                 audio_duration: float = 0.0) -> None:
        """Start a clearance reminder timer after its TTS is queued."""
        pilot = self.pilots.get(callsign)
        if pilot is None:
            return
        if (pilot.readback_reminder_expected == text
                or self._join_readback_owed(pilot)):
            pilot.readback_reminder_expected = ""
            pilot.readback_reminder_deadline = (
                time.monotonic() + max(0.0, audio_duration)
                + READBACK_REMINDER_DELAY_SEC)
        else:
            # A different ATC transmission supersedes any old expectation.
            pilot.readback_reminder_expected = ""
            pilot.readback_reminder_deadline = None

    def cancel_readback_reminder(self, callsign: str) -> None:
        pilot = self.pilots.get(callsign)
        if pilot:
            pilot.readback_reminder_expected = ""
            pilot.readback_reminder_deadline = (
                time.monotonic() + READBACK_REMINDER_DELAY_SEC
                if self._join_readback_owed(pilot) else None)

    def forget_readback(self, callsign: str) -> None:
        """The pilot left the server: nobody is there to read back."""
        if callsign in self.pilots:
            self.pilots[callsign].readback_reminder_deadline = None

    def pop_due_readback_reminders(self, now: float | None = None) -> list[str]:
        """Consume reminders that became due; each clearance fires once."""
        now = time.monotonic() if now is None else now
        due = []
        for callsign, pilot in self.pilots.items():
            deadline = pilot.readback_reminder_deadline
            if deadline is not None and now >= deadline:
                pilot.readback_reminder_deadline = None
                due.append(callsign)
        return due

    def readback_reminder(self, callsign: str) -> str:
        """Render the one-shot, non-blocking reminder for a pilot."""
        pilot = self.pilots.get(callsign)
        if pilot is not None and self._join_readback_owed(pilot):
            return self.phraseology.render(
                "join_readback_timeout", callsign=callsign,
                control=self.control_short)
        return self.phraseology.render("readback_reminder", callsign=callsign)

    def complete_join_readback_timeout(self, callsign: str) -> bool:
        """Release a silent join readback after its final reminder is queued."""
        pilot = self.pilots.get(callsign)
        if pilot is None or not self._join_readback_owed(pilot):
            return False
        pilot.arrival_join_readback_complete = True
        pilot.arrival_join_readback_fails = 0
        pilot.readback_pending = False
        pilot.arrival_join_readback_timed_out = True
        return True

    def take_radio_policy(self) -> tuple[str, float]:
        """Take the policy associated with the last generated reply."""
        policy, self._radio_policy = self._radio_policy, RADIO_NORMAL_POLICY
        return policy

    def take_unparsed_say_again(self) -> bool:
        """Whether the last handle call reached its final generic fallback."""
        value, self._unparsed_say_again = self._unparsed_say_again, False
        return value

    def _agency(self, controller: Controller) -> str:
        """Short name of the agency handling a controller role."""
        return {Controller.GROUND: self.ground_short,
                Controller.CONTROL: self.control_short,
                Controller.STINGRAY: self.stingray_short,
                Controller.TOWER: self.tower_short}.get(controller,
                                                         self.tower_short)

    def _radio_request_body(self, low: str, controller: Controller) -> str:
        """Return normalized request text without callsign/address at edges."""
        body = self.callsigns.strip(low)
        addresses = {
            self._agency(controller), controller.value,
            self.tower, self.ground, self.control, self.stingray,
        }
        # Address words are removable only at the two edges. In particular,
        # never delete an interior word to turn a longer request into a match.
        for _ in range(2):
            body = body.strip(" \t\r\n,;:.!?")
            changed = False
            for address in sorted((a for a in addresses if a),
                                  key=len, reverse=True):
                match = re.match(rf"^{re.escape(address)}\b\s*[,;:.!?-]*\s*",
                                 body, re.IGNORECASE)
                if match:
                    body = body[match.end():]
                    changed = True
                    break
                match = re.search(
                    rf"\s*[,;:.!?-]*\s*{re.escape(address)}$", body,
                    re.IGNORECASE)
                if match:
                    body = body[:match.start()]
                    changed = True
                    break
            if not changed:
                break
        body = body.lower().replace("’", "'").replace("-", " ")
        body = re.sub(r"(?<=\d),(?=\d{3}\b)", "", body)  # "1,500" -> "1500"
        body = re.sub(r"[\s,;:.!?]+", " ", body).strip()
        return body

    @staticmethod
    def _cancellation_kind(body: str) -> str:
        """Classify whole-request cancellation wording without keyword hits."""
        body = re.sub(r"^(?:please\s+)+", "", body)
        body = re.sub(r"(?:\s+please)+$", "", body)
        if _CANCEL_EXPLICIT_RE.fullmatch(body):
            return "explicit"
        if _CANCEL_AMBIGUOUS_RE.fullmatch(body):
            return "ambiguous"
        return "neither"

    def _report_kind(self, controller: Controller, pilot: PilotState,
                     low: str, *, prior_reply: str,
                     prior_controller: str) -> str:
        """Recognize only the narrow, non-mutating reports in the review."""
        body = self._radio_request_body(low, controller)
        if _WIND_CHECK_RE.fullmatch(body):
            return "wind_check"
        if _RUNWAY_CHECK_RE.fullmatch(body):
            return "runway_check"
        if _REMARK_RE.search(body) and not _FLIGHT_REPORT_RE.search(body):
            return "remark"
        if _RADIO_CHECK_RE.fullmatch(body):
            return "radio_check"
        # The agency name is cut off the end of `body`, but "request Stingray"
        # is complete.
        if (smalltalk.is_open_request(body) and re.search(
                r"\b(?:request(?:ing)?|question)\W*$",
                self.callsigns.strip(low))):
            return "open_request"
        # As a first call to an agency it is a check-in.
        if (smalltalk.is_stand_by(body)
                and prior_controller == controller.value):
            return "stand_by"
        figure = rf"(?:\d+|(?:{_FIGURE_WORD})(?:\s+(?:{_FIGURE_WORD}))*)"
        altitude = (rf"(?:\d+|(?:{_FIGURE_WORD})"
                    rf"(?:\s+(?:{_FIGURE_WORD}|thousand|hundred))*)")
        if (controller == Controller.TOWER
                and pilot.phase in (Phase.TAKEOFF, Phase.AIRBORNE)
                and re.fullmatch(
                    r"(?:yeah\s+)?(?:(?:we're|we are)\s+)?(?:now\s+)?"
                    r"descending(?:\s+now)?"
                    rf"(?:\s+(?:(?:down\s+)?to\s+|at\s+)?{altitude}"
                    r"(?:\s*(?:feet|ft))?(?:\s+or\s+below)?)?", body)):
            return "tower_descent"
        # The first Control call after a Stingray RTB may be only a position.
        # That call must still get its join (see `_handle_control`), so it is
        # not a plain report to acknowledge.
        if (controller == Controller.CONTROL and pilot.rtb_requested
                and not pilot.arrival_join_issued):
            return ""
        if controller == Controller.CONTROL and pilot.phase == Phase.INBOUND:
            if re.fullmatch(
                    rf"(?:position\s+is\s+)?{figure}\s*"
                    r"(?:(?:nautical\s+)?miles?|nm)\s+"
                    r"(?:(?:north|south)\s?(?:east|west)|"
                    r"north|south|east|west)(?:\s+is\s+correct)?", body):
                return "control_position_confirmation"
        if (controller == Controller.STINGRAY
                and pilot.phase == Phase.STINGRAY
                and body == "monitoring your frequency"):
            return "stingray_monitoring"
        if (controller in (Controller.STINGRAY, Controller.CONTROL)
                and ((controller == Controller.STINGRAY
                      and pilot.phase == Phase.STINGRAY)
                     or (controller == Controller.CONTROL
                         and pilot.phase == Phase.INBOUND))
                and prior_controller == controller.value
                and re.search(r"confirm your position\.\s*$", prior_reply,
                              re.IGNORECASE)
                and re.fullmatch(
                    r"(?:that's|that is|(?:that |the |my )?position is)?\s*"
                    r"correct", body)):
            return "position_challenge_ack"
        return ""

    def _is_side_of_gate(self, low: str, track: AircraftTrack | None,
                         gate: str) -> bool:
        """ "South of Entry East" is a place of its own; is it roughly true?"""
        said = re.search(
            r"\b(north|south)?[\s-]?(east|west)?(?<=\w) of (?:the )?entry\b",
            low)
        point = self.airfield.gates.get(gate.split()[-1])
        if track is None or point is None or not said or not any(said.groups()):
            return False
        bearing, _ = bearing_distance(*point, track.lat, track.lon)
        wanted = {"north": 0, "northeast": 45, "east": 90, "southeast": 135,
                  "south": 180, "southwest": 225, "west": 270,
                  "northwest": 315}["".join(filter(None, said.groups()))]
        return abs((bearing - wanted + 180) % 360 - 180) <= 60

    def _from_field(self, track: AircraftTrack) -> str:
        """ "11 miles southeast of Kutaisi": always with the reference."""
        if self.airfield is None:
            return track.relative
        return f"{track.relative} of {self.airfield.name}"

    def _unnamed_position(self, low: str, pilot: PilotState,
                          controller: Controller, track: AircraftTrack | None
                          ) -> tuple[str, str] | None:
        """A position without a reference ("11 miles southeast"), and what it
        is measured from: (the position, the reference).

        The pilot knows what they mean, so try what they are likely to use and
        take the first that fits the radar. The reference is empty if none
        fits. None if the call is something else.
        """
        if track is None or self.airfield is None:
            return None
        call = _UNNAMED_POSITION_RE.fullmatch(
            re.sub(r"[^a-z0-9]+", " ",
                   self._radio_request_body(low, controller)).strip())
        if call is None:
            return None
        if call["bearing"]:
            said, miles = int(call["bearing"]), int(call["range"])
            words, tolerance = (f"{call['bearing']} for {miles}",
                                ROUGH_TOLERANCE_DEG)
        else:
            compass = re.sub(r"\s", "", call["d1"] or call["d2"])
            miles = int(call["m1"] or call["m2"])
            said, tolerance = _COMPASS[compass], 45
            words = f"{miles} miles {compass}"
        ctr = self.airfield.ctr
        places = [(self.airfield.name, (ctr.center_lat, ctr.center_lon))]
        # On the way out they most likely measure from their exit, on the way in
        # from their entry; the other one is still worth a try.
        gates = [pilot.entry_gate,
                 pilot.exit_gate and self._exit_label(pilot.exit_gate)]
        if pilot.phase in (Phase.TAKEOFF, Phase.AIRBORNE):
            gates.reverse()
        places += [(gate, self.airfield.gates.get(gate.split()[-1]))
                   for gate in gates if gate]
        bulls = ("Bulls", self.bullseye)
        places.insert(0 if controller == Controller.STINGRAY else len(places),
                      bulls)
        for name, point in places:
            if point is None:
                continue
            bearing, distance = bearing_distance(*point, track.lat, track.lon)
            if call["bearing"]:
                bearing = self._cockpit_bearing(bearing)
            if (abs((bearing - said + 180) % 360 - 180) <= tolerance
                    and abs(distance - miles) <= max(BULLSEYE_TOLERANCE_NM,
                                                     ROUGH_RANGE_TOLERANCE_SHARE
                                                     * distance)):
                return words, name
        return words, ""

    def _unnamed_position_reply(self, callsign: str, pilot: PilotState,
                                low: str, controller: Controller,
                                track: AircraftTrack | None) -> str | None:
        """The answer to a position without a reference, where it is only a
        report. (Tower's arrivals: see `_handle_tower`.)"""
        outbound = pilot.phase in (Phase.TAKEOFF, Phase.AIRBORNE)
        if not (controller == Controller.CONTROL
                and (pilot.phase == Phase.INBOUND and pilot.arrival_join_issued
                     or pilot.phase == Phase.AIRBORNE and pilot.climb_issued)
                or controller == Controller.TOWER and outbound
                and not self._on_the_ground(track)
                or controller == Controller.STINGRAY
                and pilot.phase == Phase.STINGRAY):
            return None
        position = self._unnamed_position(low, pilot, controller, track)
        if position is None:
            return None
        words, name = position
        agency = self._agency(controller)
        if not name:
            return self._say("answer", callsign, agency=agency,
                             answer=f"I show you {self._from_field(track)}")
        if (pilot.last_reply.endswith("Confirm your position.")
                or controller != Controller.STINGRAY
                and name == self.airfield.name):
            # From the field is what everybody takes it to mean.
            return self._say("roger", callsign, agency=agency)
        place = (f"{name} {words}" if name == "Bulls" and " for " in words
                 else f"{words} from {name}" if " for " in words
                 else f"{words} of {name}")
        return self._say("answer", callsign, agency=agency,
                         answer=f"roger, {place}")

    def _challenge(self, callsign: str, agency: str,
                   track: AircraftTrack) -> str:
        """A realistic 'I don't show you there' challenge for a bad position
        report. Uses the live position so the pilot learns to report correctly.

        The challenge does NOT advance the pilot's state, so it must always
        carry a way out — otherwise a pilot whose report is (rightly or wrongly)
        rejected would be stuck. We append the escape reminder.
        """
        # Very close to the field reads better as "on the ground" than
        # "0 miles north".
        position = ("on the ground" if track.distance_nm < 1.0
                    else self._from_field(track))
        return self._say("position_challenge", callsign, agency=agency,
                         position=position)

    def _position_report_reply(self, callsign: str, pilot: PilotState,
                               agency: str, track: AircraftTrack | None,
                               vague: bool = False) -> str:
        """Coach once for a missing reference, then supply radar-derived BRA."""
        if vague and not pilot.position_reference_prompt_pending:
            pilot.position_reference_prompt_pending = True
            return self._say("position_reference_prompt", callsign,
                             agency=agency)

        pilot.position_reference_prompt_pending = False
        if track is None:
            return self._say("directions_unknown", callsign, agency=agency)
        if self.bullseye is None:
            return self._say("control_contact" if agency == self.control_short
                             else "stingray_radar_contact", callsign)
        bearing, distance = bearing_distance(
            self.bullseye[0], self.bullseye[1], track.lat, track.lon)
        angels = str(int(track.alt_ft / 1000.0 + 0.5))
        return self._say("position_radar_contact", callsign, agency=agency,
                         bearing=self._format_cockpit_bearing(bearing),
                         range=int(round(distance)), angels=angels)

    def _holding_point(self, track: AircraftTrack | None) -> str:
        """Name of the holding position nearest the aircraft, or ''."""
        if track is None or self.airfield is None:
            return ""
        return self.airfield.nearest_holding_point(track.lat, track.lon) or ""

    # ---------- readback training ----------
    # A trainer that never blocks: a readback is checked against the clearance
    # actually issued. A complete readback is confirmed; an incomplete one gets
    # one targeted "say again your X" (teaching) and the phase still advances, so
    # a fumbled readback never traps the pilot — they keep flying.

    # Word equivalents for the digits, so a spoken readback ("two five",
    # "one five hundred") can be compared with the numeric clearance. Shares the
    # tables with the post-STT folder so "angels fifteen" and "angels one five"
    # both compare equal to a "15" clearance.
    _WORD_DIGITS = _NUMBER_WORDS

    # A run of number words is one spoken figure ("two niner niner two" ->
    # 2992, "thirty two" -> 32, "one five zero zero" -> 1500), with an optional
    # trailing "thousand" ("two one thousand" -> 21000).
    _NUMBER_RUN_RE = re.compile(
        r"\b(?:" + _FIGURE_WORD + r")(?:\s+(?:" + _FIGURE_WORD + r"))*"
        r"(?:\s+thousand)?\b")

    @classmethod
    def _number_candidates(cls, text: str, *, spoken: bool = False) -> set[str]:
        """Decode numbers from clearance text or a spoken readback.

        Both paths share the same figure folding and punctuation handling.
        ``spoken=True`` additionally enables cautious aliases for common STT
        renderings (``tree``/3, ``to``/2, ``for``/4). Those aliases are only
        enabled when the surrounding words make a numeric reading plausible.
        "two niner niner two" -> {2992}; "0 7 0" -> {070}; "angels thirty two"
        -> {32}.
        """
        source = (text or "").lower()
        if spoken:
            tokens = list(re.finditer(r"[a-z]+|\d+", source))
            pieces = []
            numeric_words = set(_NUMBER_WORDS) | set(_READBACK_NUMBER_ALIASES)
            for index, token in enumerate(tokens):
                word = token.group()
                canonical = _READBACK_NUMBER_ALIASES.get(word)
                if canonical:
                    previous = tokens[index - 1:index]
                    following = tokens[index + 1:index + 2]
                    next_is_number = bool(following and (
                        following[0].group().isdigit()
                        or following[0].group() in numeric_words))
                    adjacent_number = any(
                        item.group().isdigit()
                        or item.group() in numeric_words
                        for item in previous + following)
                    prefix = source[:token.start()]
                    numeric_cue = bool(re.search(
                        r"\b(?:runway|channel|heading|angels?|altitude|qnh|"
                        r"feet|ft|bulls?|bull'?s?eye|marking)\s*$", prefix))
                    at_end = index == len(tokens) - 1
                    has_runway_cue = bool(re.search(
                        r"\b(?:runway|channel)\s*$", prefix))
                    qnh_trailing_to = bool(
                        word == "to"
                        and re.search(r"\bqnh\s+\d+(?:\s+\d+)*\s*$",
                                      prefix))
                    # A "to" after a complete heading is normally a
                    # preposition; runway/channel cues and following figures
                    # are explicit enough to read it as two.
                    if ((word == "to" and
                         (next_is_number or has_runway_cue or qnh_trailing_to))
                            or (word != "to" and
                                (adjacent_number or
                                 (numeric_cue and
                                  (at_end or next_is_number))))):
                        word = canonical
                pieces.append(word)
            source = " ".join(pieces)

        folded = re.sub(r"[.,]", "", source)
        folded = cls._NUMBER_RUN_RE.sub(
            lambda match: _spoken_figure(match.group(0)) or match.group(0),
            folded)
        folded = re.sub(r"(?<=\d)\s+(?=\d)", "", folded)
        return set(re.findall(r"\d+", folded))

    @staticmethod
    def _number_matches(expected: str, candidates: set[str]) -> bool:
        """Match an expected figure against decoded readings.

        STT can glue callsign digits onto the final figure ("runway 25" +
        callsign 1 -> "251"), so a candidate may start with the expected
        figure. Leading zeros are also ignored ("07" and "7").

        """
        bare = expected.lstrip("0") or "0"
        for candidate in candidates:
            candidate_bare = candidate.lstrip("0") or "0"
            if candidate == expected or candidate_bare == bare:
                return True
            if len(candidate) > len(expected) and candidate.startswith(expected):
                return True
        return False

    def _as_understood(self, text: str, controller: Controller,
                       track: AircraftTrack | None, speaker: str) -> str:
        """The call as we understand it, for people to read. Changes nothing.

        The same repairs as `handle` makes on its own copy, but the text keeps
        its capitals. `text` has been through `hearing.expected`.
        """
        callsign = self.extract_callsign(text, speaker) or ""
        pilot = self.pilots.get(callsign)
        said = _normalize_radio_stt(_normalize_phrases(_join_figures(text)))
        # "Angels, fifteen": the pause was written as a comma.
        said = re.sub(rf"\b(angels),\s+(?={_FIGURE_WORD}\b|\d)", r"\1 ", said,
                      flags=re.IGNORECASE)
        given = said
        radar = controller in (Controller.STINGRAY, Controller.CONTROL)
        if radar:
            repeats = bool(pilot and pilot.stingray_service_reply
                           and pilot.last_reply == pilot.stingray_service_reply)
            said = _name_the_reference(
                said, self._radio_request_body(said, controller),
                controller == Controller.STINGRAY and not repeats)
            if said.startswith("marking bulls") and callsign:
                said = f"{callsign}, {said}"  # it was cut off with the address
        said = _fold_bullseye_figures(_fold_spoken_figures(
            _normalize_picture_transcription(said)))
        said = _normalize_gate_transcription(said)
        if (said != given and "bull" in said.lower()
                and "bull" not in given.lower()):
            said = self._measured_from_home(said, track)
        if radar:
            said = self._position_by_radar(said, track)
        task = (pilot.stingray_training_tasks[-1]
                if pilot is not None and pilot.stingray_training_tasks else None)
        if (task and task.get("readback_clearance")
                and not task.get("readback_complete")
                and controller == Controller.STINGRAY):
            said = re.sub(r"\bBulls(?:\s+Bulls)+\b", "Bulls",
                          self._task_figures(said, task), flags=re.IGNORECASE)
            said = re.sub(r"\b(Bulls \d{3}) range (?=\d)", r"\1 for ", said)
        if pilot is not None and pilot.readback_pending:
            # The words that the readback check takes for those of the clearance.
            clearance = (pilot.last_clearance or pilot.last_reply).lower()
            route = re.search(r"\btaxi\s+(?:via\s+)?(.+?)(?: and |[.,]|$)", clearance)
            for heard, word in _TAXIWAY_SOUNDS.items():
                if route and word in route.group(1):
                    said = re.sub(r"\b" + r"[\s,]+".join(heard.split()) + r"\b",
                                  word.title(), said, flags=re.IGNORECASE)
            said = self._repair_compass_sounds(said, clearance)
        if callsign:
            said = self.callsigns.respell(said, callsign)
        if self.airfield is not None:
            said = re.sub(rf"\b{re.escape(self.airfield.name)}\b",
                          self.airfield.name, said, flags=re.IGNORECASE)
        said = re.sub(r"(?<=\bheading )\d{1,2}\b",
                      lambda m: m.group(0).zfill(3), said, flags=re.IGNORECASE)
        said = re.sub(r"(?<=\d) angels\b", ", Angels", said, flags=re.IGNORECASE)
        said = re.sub(r"\b(?:bulls|angels)\b",
                      lambda m: m.group(0).capitalize(), said, flags=re.IGNORECASE)
        return said[:1].upper() + said[1:]

    @staticmethod
    def _taxi_route_words(text: str) -> list[str]:
        """Normalize a few observed STT renderings of NATO taxiway names."""
        normalized = (text or "").lower()
        for heard, canonical in _TAXIWAY_SOUNDS.items():
            pattern = (r"\b" + r"[\s,]+".join(
                map(re.escape, heard.split())) + r"\b")
            normalized = re.sub(pattern, canonical, normalized)
        return re.findall(r"[a-z]+", normalized)

    def _taxi_runway_readback_matches(self, number: str, low: str) -> bool:
        """Accept contextual runway STT slips without weakening other numbers."""
        if not re.search(r"\bhold short\b", low):
            return False

        # Whisper can render spoken "two" as "to" in a runway number. Repair
        # that only immediately after an explicit runway/hold-short cue.
        digit = rf"(?:{_FIGURE_WORD}|\d)"
        repaired = re.sub(
            rf"\b(runway|hold short)\s+({digit})\s+to\b",
            r"\1 \2 two", low)
        if self._number_matches(
                number, self._number_candidates(repaired, spoken=True)):
            return True

        # Observed transcript: "hold short, running to 5" for runway 25.
        # Treat the final digit as sufficient only when "running to" is the
        # STT rendering, and this airfield has exactly one runway with that
        # suffix. Never infer a runway from a bare "to 5" or from other figures.
        if self.airfield is None or len(number) != 2:
            return False
        suffix = re.search(rf"\brunning to\s+({digit})\b", low)
        if not suffix:
            return False
        spoken_token = suffix.group(1)
        spoken_digit = (spoken_token if spoken_token.isdigit()
                        else _spoken_figure(spoken_token))
        candidates = [rwy for rwy in self.airfield.runways
                      if len(rwy) == len(number) and rwy.endswith(spoken_digit)]
        return candidates == [number]

    def _readback_item(self, low: str, clearance: str) -> str | None:
        """The label of the first item the pilot failed to read back, or None.

        Only the clearance's numbers (runway/QNH/altitude/heading) and gate names
        are required — the filler wording is ignored, so a normal abbreviated
        readback passes. Callsigns are stripped from both sides first: the
        clearance text contains the callsign ("Pontiac 1, Ground, ..."), and its
        flight number must not be compared as a clearance value (a readback
        ending "Pontiac 11" would otherwise look like a missing "1").
        """
        clearance = self.callsigns.strip(clearance or "")
        low = self._repair_compass_sounds(
            self.callsigns.strip(low or ""), clearance)
        spoken = self._number_candidates(low, spoken=True)
        # "Down to five thousand" may be 5000 as well as 25000: also accept
        # the words exactly as they were transcribed.
        # The same for "turn left to 260", which is not 2260.
        spoken |= {n for n in self._number_candidates(low.replace("-", " "))
                   if len(n) > 2}
        taxi_runway = re.search(
            r"\bhold short runway\s+(\d+)\b", clearance, re.IGNORECASE)
        missing_num = [
            n for n in self._number_candidates(clearance)
            if not self._number_matches(n, spoken)
            # "Runway 825": a stray figure before the right one.
            and not (re.search(rf"\brunway {n}\b", clearance, re.IGNORECASE)
                     and re.search(rf"\brunway\W+\d\W?{n}\b", low))
            and not (taxi_runway and n == taxi_runway.group(1)
                     and self._taxi_runway_readback_matches(n, low))]
        # Only a gate named as "Exit X" / "Entry X" counts. A bare gate word
        # collides with parking-area names ("Ramp South" contains "South"), so
        # matching the word alone would demand a gate the clearance never gave.
        gates = [g for g in self.gates
                 if re.search(rf"\b(?:exit|entry)\s+{re.escape(g)}\b",
                              clearance, re.IGNORECASE)]
        missing_gate = [g for g in gates if g.lower() not in low]
        # Taxi clearances include a route as well as runway/hold-short values.
        # Check that route explicitly; a readback containing only the runway
        # used to pass even when the pilot omitted the taxiway instruction.
        taxi_route = re.search(
            r"\bcleared taxi\s+(.+?)\s+and hold short runway\b",
            clearance, re.IGNORECASE)
        if taxi_route is None and re.search(r"\btaxi\b", clearance,
                                            re.IGNORECASE):
            taxi_route = re.search(r"\bvia\s+(.+?)(?:[.,]|$)",
                                   clearance, re.IGNORECASE)
        route_missing = False
        if taxi_route:
            route_words = re.findall(r"[a-z]+", taxi_route.group(1).lower())
            spoken_route_words = self._taxi_route_words(low)
            # Whisper may spell the NATO word as either "Whiskey" or
            # "Whisky", and pauses often become commas ("Charlie, November").
            # Compare normalized word sequences so those harmless transcript
            # differences do not turn a correct route readback into a miss.
            spelling_aliases = {"whisky": "whiskey"}
            route_words = [spelling_aliases.get(word, word)
                           for word in route_words]
            route_size = len(route_words)
            route_present = (route_size and any(
                spoken_route_words[index:index + route_size] == route_words
                for index in range(len(spoken_route_words) - route_size + 1)))
            if route_words and not route_present:
                route_missing = True
        # Another ramp than the assigned one. Leaving it out is accepted.
        ramp = self._spoken_parking(clearance.lower())
        spoken_ramp = self._spoken_parking(low) if ramp else None
        wrong_ramp = bool(spoken_ramp and spoken_ramp != ramp)
        if not (missing_num or missing_gate or route_missing or wrong_ramp):
            return None
        # Give the pilot every missing item, with values from the clearance.
        # Sorting by source position keeps the spoken coaching in clearance
        # order instead of set iteration order.
        labeled: list[tuple[int, str]] = []
        for number in missing_num:
            number_match = re.search(rf"\b{re.escape(number)}\b", clearance)
            if not number_match:
                continue
            start = number_match.start()
            prefix = clearance[max(0, start - 32):start]
            if re.search(r"\b(?:bulls?|bull'?s?eye)\s*$", prefix,
                         re.IGNORECASE):
                label = f"Bulls {number}"
            elif (re.search(r"\bfor\s*$", prefix, re.IGNORECASE)
                  and re.search(r"\b(?:bulls?|bull'?s?eye)\s+\d+\s+for\s*$",
                                prefix, re.IGNORECASE)):
                label = f"Bulls range {number}"
            elif re.search(r"\bq\.?n\.?h\.?\s*$", prefix, re.IGNORECASE):
                label = f"QNH {number}"
            elif taxi_runway and number == taxi_runway.group(1):
                label = f"hold short runway {number}"
            elif re.search(r"\brunway\s*$", prefix, re.IGNORECASE):
                label = f"runway {number}"
            elif re.search(r"\bheading\s*$", prefix, re.IGNORECASE):
                label = f"heading {number}"
            elif re.search(r"\bchannel\s*$", prefix, re.IGNORECASE):
                label = f"channel {number}"
            elif re.search(r"\bangels\s*$", prefix, re.IGNORECASE):
                label = f"Angels {number}"
            elif re.match(r"\s*(?:ft|feet)\b",
                          clearance[number_match.end():], re.IGNORECASE):
                after_unit = re.sub(
                    r"^\s*(?:ft|feet)\b", "",
                    clearance[number_match.end():], count=1,
                    flags=re.IGNORECASE)
                restriction = re.match(r"\s+or\s+(below|above)\b",
                                       after_unit, re.IGNORECASE)
                suffix = f" or {restriction.group(1)}" if restriction else ""
                label = f"altitude {number} ft{suffix}"
            elif re.search(r"\b(?:altitude|climb|descend|below)\b",
                           prefix, re.IGNORECASE):
                label = f"altitude {number}"
            else:
                label = self._item_label(clearance, [number], [])
            labeled.append((start, label))
        for gate in missing_gate:
            match = re.search(rf"\b(exit|entry)\s+{re.escape(gate)}\b",
                              clearance, re.IGNORECASE)
            if match:
                labeled.append((match.start(), f"{match.group(1)} {gate}"))
        if route_missing and taxi_route:
            labeled.append((taxi_route.start(),
                            f"taxi route {taxi_route.group(1).strip()}"))
        if wrong_ramp and ramp:
            labeled.append((clearance.lower().find(ramp.lower()), ramp))
        if not labeled:
            return self._item_label(clearance, missing_num, missing_gate)
        labels = [label for _, label in sorted(labeled, key=lambda item: item[0])]
        return self._join_readback_items(labels)

    def readback_vocabulary(self) -> dict[str, list[str]]:
        """The names that can occur in a clearance at this airfield."""
        field_ = self.airfield
        if field_ is None:
            return {"gate": list(self.gates)}
        routes = {route for table in (*field_.taxi_routes.values(),
                                      field_.parking_routes,
                                      *field_.parking_routes_by_exit.values())
                  for route in table.values()}
        return {"gate": list(self.gates), "runway": list(field_.runways),
                "taxiway": sorted(routes), "ramp": list(field_.parking_areas)}

    def acknowledge(self, callsign: str, controller: Controller) -> str:
        """"Roger" for a report, without any change to the pilot's state."""
        return self._say("roger", callsign, agency=self._agency(controller))

    @staticmethod
    def _repair_compass_sounds(low: str, clearance: str) -> str:
        """Read "exit rest" as "exit west" when the clearance says West."""
        for name, sounds in _COMPASS_SOUNDS.items():
            if re.search(rf"\b(?:exit|entry|ramp)\s+{name}\b", clearance,
                         re.IGNORECASE):
                low = re.sub(rf"\b(exit|entry|ramp)\s+(?:{sounds})\b",
                             rf"\1 {name}", low, flags=re.IGNORECASE)
        return low

    def readback_has_explicit_gate_conflict(self, transcript: str,
                                            clearance: str) -> bool:
        """Whether the pilot named a known but different exit/entry gate.

        This lets deterministic ATC correct an explicit wrong value directly;
        LLM assist is reserved for readbacks whose intended words are unclear.
        """
        if not self.gates:
            return False
        gate_words = "|".join(re.escape(gate) for gate in self.gates)
        pattern = re.compile(rf"\b(exit|entry)\s+({gate_words})\b",
                             re.IGNORECASE)
        expected = {(verb.lower(), gate.lower())
                    for verb, gate in pattern.findall(
                        self.callsigns.strip(clearance or ""))}
        heard = {(verb.lower(), gate.lower())
                 for verb, gate in pattern.findall(
                     self.callsigns.strip(transcript or ""))}
        if not expected or not heard:
            return False
        expected_verbs = {verb for verb, _gate in expected}
        return any(verb in expected_verbs and (verb, gate) not in expected
                   for verb, gate in heard)

    @staticmethod
    def _join_readback_items(items: list[str]) -> str:
        """Join coaching details naturally for one or several missed items."""
        if len(items) < 2:
            return items[0] if items else "readback"
        if len(items) == 2:
            return f"{items[0]} and {items[1]}"
        return f"{', '.join(items[:-1])}, and {items[-1]}"

    def _completes_clearance(self, low: str, pilot: PilotState) -> bool:
        """True if a short follow-up ("runway 07") supplies the item a prior
        readback was missing. Mirrors _readback_item's matching: numbers must
        match a clearance number (leading zeros tolerated), gates must be named
        with Exit/Entry.
        """
        clearance = self.callsigns.strip(pilot.last_clearance
                                         or pilot.last_reply)
        if not clearance:
            return False
        spoken = self._number_candidates(low, spoken=True)
        if all(self._number_matches(n, spoken)
               for n in self._number_candidates(clearance)):
            return True
        for g in self.gates:
            if re.search(rf"\b(?:exit|entry)\s+{re.escape(g)}\b",
                         clearance, re.IGNORECASE) \
                    and re.search(rf"\b(?:exit|entry)\s+{re.escape(g)}\b",
                                  low, re.IGNORECASE):
                return True
        return False

    def _check_readback(self, callsign, pilot, low, clearance, controller,
                        ok_key=None):
        """Confirm a readback, or flag it incomplete — but never block.

        A **correct** readback is acknowledged only when the controller has
        nothing else to say (real/MA practice): if a next instruction follows,
        the controller just gives it, so the default is **silent** (""). Pass
        `ok_key` to force an explicit acknowledgement: the departure clearance,
        a deliberate deviation from the SOP (see `_handle_ground`).

        The other exceptions: the same readback given twice is confirmed (see
        `_readback_again`), and if an *earlier* attempt at this clearance
        was incomplete (`readback_fails > 0`), the corrected readback IS
        confirmed with "readback correct". Saying nothing after a "readback
        incomplete" leaves the pilot unsure whether the fix landed (debrief
        2026-10-22: "ATC bör bekräfta att readbacken sedan har blivit korrekt").
        Any other clean first readback stays silent, as on the kneeboard.

        An incorrect or incomplete readback gets the expected item stated
        directly, with a retry prompt up to the configured limit. After that,
        the check is cleared so repeated errors cannot trap the pilot.
        """
        agency = self._agency(controller)
        pilot.readback_replay = clearance or pilot.last_clearance or pilot.last_reply
        item = self._readback_item(low, clearance)
        pilot.last_readback = True
        if item is None:
            pilot.readback_pending = False
            corrected = pilot.readback_fails > 0
            pilot.readback_fails = 0
            if ok_key or corrected:
                return self._say(ok_key or "readback_correct", callsign,
                                 agency=agency)
            return ""
        pilot.readback_fails += 1
        exhausted = pilot.readback_fails > self.readback_retries
        reply = self._readback_failure_reply(
            callsign, item, controller, pilot.readback_fails)
        if exhausted:
            pilot.readback_pending = False
            pilot.readback_fails = 0
        return reply

    def _readback_again(self, callsign: str, controller: Controller, low: str,
                        said: str) -> bool:
        """Is this the second correct readback of `said`, ATC's last call?

        DELIBERATE DEVIATION from the Master Arms SOP, which shows no answer: a
        pilot who reads back the same clearance twice is asking "did you get
        that?", so ATC says "readback correct" (debrief 2026-12-25, 18:13).
        """
        now = time.monotonic()
        heard, agency, at = self._read_back.get(callsign, ("", "", 0.0))
        if said == self._say("readback_correct", callsign,
                             agency=self._agency(controller)):
            said = heard  # asked once more
        if (not _CLEARANCE_GIVEN_RE.search(said)
                or not _READBACK_WORDS_RE.search(low)
                or _FLYING_REPORT_RE.search(low)
                or self._readback_item(low, said) is not None):
            return False
        self._read_back[callsign] = said, controller.value, now
        return (heard == said and agency == controller.value
                and now - at <= READ_BACK_AGAIN_S)

    def _readback_failure_reply(self, callsign: str, item: str,
                                controller: Controller, failures: int,
                                *, force_continue: bool = False) -> str:
        """State the expected item, then end the check at its retry limit."""
        key = ("readback_incomplete_retry"
               if failures <= self.readback_retries and not force_continue
               else "readback_incomplete")
        return self._say(key, callsign, agency=self._agency(controller),
                         item=item)

    def accept_assisted_readback(self, callsign: str, clearance: str,
                                 prior_failures: int,
                                 controller: Controller) -> str | None:
        """Accept only the current readback, after a constrained LLM check.

        The provider cannot choose an ATC action. This guarded operation only
        closes the same pending readback that the deterministic checker just
        marked incomplete; clearance issuance and phase changes stay in the
        regular state machine.
        """
        pilot = self.pilots.get(callsign)
        if (pilot is None or not pilot.readback_pending or not pilot.last_readback
                or (pilot.last_clearance or pilot.last_reply) != clearance
                or pilot.readback_fails != prior_failures + 1):
            return None
        pilot.readback_pending = False
        pilot.readback_fails = 0
        pilot.readback_replay = clearance
        # This method is used only after the worker has already transmitted
        # "stand by" while consulting the LLM. Even a first-try readback that
        # would normally be silently accepted needs an explicit completion
        # response, so the pilot is never left waiting after that cue.
        return self._say("readback_correct", callsign,
                         agency=self._agency(controller))

    def readback_assist_is_current(self, callsign: str, clearance: str,
                                   prior_failures: int) -> bool:
        """Whether an async assist result still refers to the pending exchange."""
        pilot = self.pilots.get(callsign)
        return bool(
            pilot is not None and pilot.readback_pending and pilot.last_readback
            and (pilot.last_clearance or pilot.last_reply) == clearance
            and pilot.readback_fails == prior_failures + 1
        )

    def _remember_arrival_join(self, pilot: PilotState,
                               heading: float | None,
                               turn: str = "") -> None:
        """Remember the assigned join values for its later pilot readback."""
        pilot.arrival_join_heading = (
            self._format_cockpit_bearing(heading)
            if heading is not None else "")
        pilot.arrival_join_turn = turn or ""
        pilot.arrival_join_readback_complete = False
        pilot.arrival_join_readback_fails = 0
        pilot.arrival_join_readback_timed_out = False

    def _arrival_join_readback_feedback(self, callsign: str,
                                        pilot: PilotState, low: str,
                                        controller: Controller) -> str:
        """Coach a wrong join heading/entry/turn without blocking the flow.

        MA's readback example requires the assigned heading and entry. Turn
        direction is checked when the pilot says one, but is not required in
        the readback. A wrong readback gets feedback while the arrival state
        continues to its next instruction.
        """
        if pilot.arrival_join_readback_complete:
            return ""
        if pilot.arrival_join_heading:
            turn_clause = (f"turn {pilot.arrival_join_turn} "
                           if pilot.arrival_join_turn else "fly ")
            clearance = (f"{turn_clause}heading "
                         f"{pilot.arrival_join_heading} to join via "
                         f"{pilot.entry_gate}")
        else:
            clearance = f"join via {pilot.entry_gate}"
        # The full transmission, so "say again" can tell whose words they are.
        pilot.readback_replay = pilot.control_replay or clearance
        item = self._readback_item(low, clearance)
        if pilot.arrival_join_heading:
            # Use the readback decoder here too: it contextually treats STT's
            # "to" as the spoken digit "two" before another number word (for
            # example, "turn left to niner niner" -> heading 299).
            # In "turn left to 260" it is only a "to".
            expected_heading = (pilot.arrival_join_heading.lstrip("0") or "0")
            said = self.callsigns.strip(low)
            if not self._number_matches(
                    expected_heading,
                    self._number_candidates(said, spoken=True)
                    | self._number_candidates(said.replace("-", " "))):
                item = f"heading {pilot.arrival_join_heading}"
        said_turn = re.search(r"\b(?:turn\s+)?(left|right)\b", low)
        if (item is None and said_turn
                and said_turn.group(1) != pilot.arrival_join_turn):
            item = f"turn {pilot.arrival_join_turn}"
        pilot.last_readback = True
        if item is None:
            pilot.readback_pending = False
            corrected = pilot.arrival_join_readback_fails > 0
            pilot.arrival_join_readback_fails = 0
            pilot.arrival_join_readback_complete = True
            # Any call restarts the wait for this readback. Here it is.
            pilot.readback_reminder_deadline = None
            if corrected:
                return self._say("readback_correct", callsign,
                                 agency=self._agency(controller))
            return ""
        pilot.arrival_join_readback_fails += 1
        exhausted = (pilot.arrival_join_readback_fails
                     > self.readback_retries)
        if item == "clearance":
            item = "entry"
        reply = self._readback_failure_reply(
            callsign, item, controller, pilot.arrival_join_readback_fails)
        if exhausted:
            pilot.arrival_join_readback_complete = True
            pilot.arrival_join_readback_fails = 0
            pilot.readback_pending = False
        return reply

    def _readback_coaching(self, callsign, pilot, low, clearance,
                           controller) -> str:
        """A readback-incomplete note for a clearance that is issued regardless.

        For the takeoff clearance (always given), so the pilot still gets the
        "incomplete — continue" feedback without the clearance being withheld.
        """
        pilot.last_readback = True
        pilot.readback_replay = clearance or pilot.last_clearance or pilot.last_reply
        item = self._readback_item(low, clearance)
        if item is None:
            pilot.readback_pending = False
            pilot.readback_fails = 0
            return ""
        pilot.readback_fails += 1
        if item == "clearance":
            # Wrong-item readback: the clearance itself follows right away, a
            # "say again" here would be noise.
            return ""
        # The next takeoff clearance follows immediately, so the pilot cannot
        # retry this line-up readback as a separate step.
        return self._readback_failure_reply(
            callsign, item, controller, pilot.readback_fails,
            force_continue=True) + " "

    @staticmethod
    def _item_label(clearance: str, missing_num, missing_gate) -> str:
        """A short label for the missing readback item ("say again your X")."""
        low = clearance.lower()
        if missing_gate:
            return "exit" if "exit" in low else "entry"
        if "qnh" in low or "q.n.h" in low:
            return "QNH"
        if "heading" in low:
            return "heading"
        if ("angels" in low or "climb" in low or "descend" in low
                or "ft" in low or "feet" in low or "below" in low):
            return "altitude"
        if "runway" in low:
            return "runway"
        if "hold short" in low:
            return "hold short"
        if "taxi" in low:
            return "taxi clearance"
        return "readback"

    def _runway_busy(self, traffic: list | None, exclude: str = "",
                     flight: str = "") -> bool:
        """True if the active runway is occupied by other traffic (players + AI).

        Used to sequence clearances: don't line up / clear to land onto an
        occupied runway. Without live traffic we trust the pilot (offline).

        `exclude` is the transmitting pilot's SRS/DCS name. The live units are
        keyed by DCS unit name, while the brain works in flight callsigns, so we
        exclude by the *player* name (falling back to the unit name) — otherwise
        the pilot counts as occupying the runway themselves and is wrongly told
        to hold short.
        """
        if not traffic or self.airfield is None:
            return False
        if flight:
            # A flight lines up, takes off and lands together, and keeps its
            # own separation: no wingman blocks the lead, or the other way.
            traffic = [unit for unit in traffic if not self._same_flight(
                self._unit_callsign(unit), flight)]
        if exclude and not any(exclude in (unit.player, unit.callsign)
                               for unit in traffic):
            # A back-seater: the aircraft carries the pilot's name.
            mine = [unit for unit in traffic if unit.player
                    and slot_callsign(unit.callsign)
                    == self.callsign_for_speaker(exclude)]
            if len(mine) == 1:
                exclude = mine[0].player
        return self.airfield.runway_occupied(traffic, exclude=exclude or None)

    # ---------- the runway queue ----------

    def _runway_traffic(self, traffic: list | None, callsign: str,
                        speaker: str, clearance: str,
                        track: AircraftTrack | None = None) -> tuple[str, int]:
        """Who has the runway before `callsign`: (reason, number in line).

        The one rule behind every line-up, takeoff and landing clearance.
        `clearance` is "line up", "takeoff" or "land". The reason is "" when
        the runway is theirs, else "occupied" (someone is on it), "departing"
        (someone may enter it, or asked before) or "final" (someone is landing).
        A flight shares its clearances, so its own members never count.
        """
        if self._runway_busy(traffic, exclude=speaker, flight=callsign):
            return "occupied", 2
        if not traffic or self.airfield is None:
            return "", 1
        me = self._pilot(callsign)
        miles = self._miles_to_threshold(track) if track else 0.0
        leaving = landing = 0
        for unit in traffic:
            pilot = self._pilot_of(unit)
            name = pilot.callsign if pilot else self._unit_callsign(unit)
            if (speaker and speaker in (unit.player, unit.callsign)
                    or name == callsign or self._same_flight(name, callsign)):
                continue
            left = self._miles_to_threshold(unit)
            if (pilot and pilot.touch_and_go_pending
                    and time.monotonic() - pilot.touch_and_go_at
                    < TOUCH_AND_GO_VALID_S and self._straight_miles(unit) < 4.0):
                landing += 1  # cleared, perhaps still on downwind
            elif self._lands_next(unit, pilot, left):
                if clearance == "land":
                    landing += (pilot is not None and pilot.cleared_landing
                                or left < miles)
                else:
                    landing += clearance == "line up" or left < 1.5
            elif clearance != "takeoff" and self._departs_next(
                    unit, pilot, me if clearance == "line up" else None):
                leaving += 1
        if landing:
            return "final", landing + 1
        return ("departing" if leaving else ""), leaving + 1

    def _straight_miles(self, unit) -> float:
        threshold = self.airfield.runway_threshold(self.runway)
        return (bearing_distance(unit.lat, unit.lon, *threshold)[1]
                if threshold else 99.0)

    def _miles_to_threshold(self, unit) -> float:
        """How far an arrival has left to fly: straight in on final, and
        around the turn from abeam the threshold."""
        threshold = self.airfield.runway_threshold(self.runway)
        if threshold is None:
            return 99.0
        bearing, miles = bearing_distance(unit.lat, unit.lon, *threshold)
        off = abs((bearing - self.airfield.runway_heading(self.runway) + 180)
                  % 360 - 180)
        return miles if off < 30 else miles * (1 + off / 45)

    def _lands_next(self, unit, pilot: PilotState | None,
                    miles: float) -> bool:
        """Is this aircraft in the last turn or on final, to land?"""
        above = unit.alt_ft - self.airfield.elevation_ft
        if (pilot and pilot.go_around_issued
                or self._straight_miles(unit) > 3.0):
            return False
        established = self.airfield.is_established_final(
            unit.lat, unit.lon, getattr(unit, "heading", 0.0), self.runway)
        off = abs((getattr(unit, "heading", 0.0)
                   - self.airfield.runway_heading(self.runway) + 180) % 360 - 180)
        if (pilot and pilot.phase == Phase.LANDING and pilot.cleared_landing
                and self._straight_miles(unit) < 1.5 and off < 90):
            return True  # also a little beside the final; not flying away
        if pilot and pilot.phase in (Phase.INBOUND, Phase.LANDING) and (
                pilot.cleared_landing or pilot.touch_and_go_pending
                or pilot.radar_pattern_seen):
            return (self.airfield.in_pattern_turn(unit.lat, unit.lon,
                                                  self.runway)
                    # The end of the turn too, before the nose is around.
                    or self.airfield.is_on_final(
                        unit.lat, unit.lon, getattr(unit, "heading", 0.0),
                        self.runway, max_heading_offset_deg=120.0))
        if above < 100:
            return False
        if pilot and pilot.break_cleared and not pilot.pattern_flown:
            return False  # still on the way to the break, at pattern altitude
        return established and above < 400 * miles + 300

    def _departs_next(self, unit, pilot: PilotState | None,
                      me: PilotState | None) -> bool:
        """May this aircraft enter the runway, or did it ask before `me`?"""
        if pilot is None or unit.alt_ft - self.airfield.elevation_ft > 100:
            return False
        if (time.monotonic() - pilot.takeoff_covered_at < LINE_UP_VALID_S
                and pilot.phase not in (Phase.INBOUND, Phase.LANDING)):
            return True  # the lead has gone, and this one is next to roll
        if not self.airfield.is_holding_short(unit.lat, unit.lon):
            return False
        if pilot.phase == Phase.LINEUP:
            # Someone who fell asleep at the holding point blocks nobody.
            return time.monotonic() - pilot.line_up_at < LINE_UP_VALID_S
        return bool(me and pilot.awaiting_takeoff
                    and (not me.awaiting_takeoff
                         or pilot.holding_since < me.holding_since))

    def _line_up_or_hold(self, callsign: str, pilot: PilotState,
                         traffic: list | None, speaker: str) -> str:
        """The answer to a pilot at the holding point who is ready."""
        reason, number = self._runway_traffic(traffic, callsign, speaker,
                                              "line up")
        if not reason:
            return self._line_up(callsign, pilot)
        # Held: remember it so the bot calls them back, unprompted, when the
        # runway is theirs (see check_runway_clear).
        if not pilot.awaiting_takeoff:
            pilot.holding_since = time.monotonic()
        pilot.phase = Phase.HOLDING
        pilot.awaiting_takeoff = True
        pilot.takeoff_ready_announced = False
        return self._say({"occupied": "hold_short_traffic",
                          "final": "hold_short_final",
                          "departing": "hold_short_number"}[reason],
                         callsign, number=number)

    def _line_up(self, callsign: str, pilot: PilotState) -> str:
        pilot.phase = Phase.LINEUP
        pilot.awaiting_takeoff = False
        pilot.line_up_at = time.monotonic()
        return self._say("line_up", callsign)

    def _line_up_expired(self, callsign: str, pilot: PilotState,
                         track: AircraftTrack, traffic: list | None,
                         speaker: str) -> str | None:
        """Take back a line-up clearance that was not used, when somebody else
        needs the runway. Without one it stays valid."""
        if (time.monotonic() - pilot.line_up_at < LINE_UP_VALID_S
                or not pilot.line_up_at
                or self.airfield.runway_occupied([track])
                or not self._runway_traffic(traffic, callsign, speaker,
                                            "line up")[0]):
            return None
        pilot.lineup_readback = False
        return self._line_up_or_hold(callsign, pilot, traffic, speaker)

    def _continue_approach(self, callsign: str, pilot: PilotState,
                           reason: str, number: int) -> str:
        """Held on approach: the bot clears them when the runway is theirs."""
        pilot.phase = Phase.INBOUND
        pilot.awaiting_landing = True
        pilot.landing_ready_announced = False
        return self._say({"occupied": "continue_approach",
                          "final": "continue_number",
                          "departing": "continue_departure"}[reason],
                         callsign, number=number)

    def runway_taken(self, callsign: str, track: AircraftTrack | None,
                     traffic: list | None, speaker: str) -> bool:
        """For the radar: must this pilot, held before, wait longer?"""
        pilot = self._pilot(callsign)
        if not (pilot.awaiting_takeoff or pilot.awaiting_landing):
            return self._runway_busy(traffic, exclude=speaker, flight=callsign)
        return bool(self._runway_traffic(
            traffic, callsign, speaker,
            "line up" if pilot.awaiting_takeoff else "land", track)[0]
            or pilot.awaiting_landing and pilot.wants_touch_and_go
            and self._others_in_pattern(callsign, pilot, traffic, speaker))

    def _others_in_pattern(self, callsign: str, pilot: PilotState,
                           traffic: list | None, speaker: str) -> bool:
        """Is it too early to say who comes first? Before the last turn, with
        somebody else in the circuit too."""
        if pilot.radar_pattern_seen or self.airfield is None:
            return False
        for unit in traffic or ():
            other = self._pilot_of(unit)
            if (other and other.callsign != callsign
                    and speaker not in (unit.player, unit.callsign)
                    and not self._same_flight(other.callsign, callsign)
                    and other.phase in (Phase.INBOUND, Phase.LANDING)
                    and other.break_cleared and not other.landing_rollout_seen
                    and unit.alt_ft - self.airfield.elevation_ft > 100):
                return True
        return False

    def landing_too_late(self, callsign: str, track: AircraftTrack,
                         traffic: list | None, speaker: str) -> bool:
        """For the radar: is it too late for the runway to become free?

        On the runway: a mile out. Somebody else has it: over the threshold.
        """
        miles = self._miles_to_threshold(track)
        if self._runway_busy(traffic, exclude=speaker, flight=callsign):
            return miles <= GO_AROUND_NM
        pilot = self._pilot(callsign)
        return (miles <= GO_AROUND_WAITING_NM and pilot.awaiting_landing
                and not pilot.cleared_landing
                and self.runway_taken(callsign, track, traffic, speaker))

    def handle(self, text: str, track: AircraftTrack | None = None,
               controller: Controller = Controller.TOWER,
               traffic: list | None = None,
               speaker: str = "") -> str | None:
        """Return the ATC reply for a pilot transmission, or None if we
        did not understand it (no callsign, unknown request).

        `track` is the aircraft's live position (if known), used to make
        inbound replies distance-aware. `controller` is which agency the
        transmission was addressed to (from the frequency it arrived on).
        `traffic` is every live unit (players + AI), used to sequence clearances
        against other traffic (e.g. hold short if the runway is occupied).
        `speaker` is the transmitting pilot's SRS/DCS name, used to exclude them
        from the runway-occupancy check (they are not traffic to themselves).
        """
        self._radio_policy = RADIO_NORMAL_POLICY
        self._unparsed_say_again = False
        text = hearing.expected(text, controller.value, self.callsigns)
        self.understood = self._as_understood(text, controller, track, speaker)
        # Noise, thanks and goodbyes leave everything as it was, including a
        # readback that is still owed and its reminder.
        small_talk = self._small_talk_kind(text, controller)
        if small_talk == "noise":
            return ""
        question = self._question(text, controller)
        # A reminder is canceled by any speech from this pilot, even an
        # unparseable call or a flight-internal check-in.
        known_speaker_call = self.callsign_for_speaker(speaker) if speaker else ""
        flight_checkin = self._is_flight_checkin(text, speaker)
        if (known_speaker_call and known_speaker_call != speaker
                and not flight_checkin
                and small_talk not in ("thanks", "farewell")
                and question is None
                and not self._repeats_answer(known_speaker_call, text,
                                             controller)):
            self.cancel_readback_reminder(known_speaker_call)
        # Bare element numbers are flight-internal check-ins; callsign-only
        # transmissions are treated as agency calls below. Check the shape
        # before extraction so a wingman's bare number is caught too (it names
        # no callsign).
        if flight_checkin:
            self._count_off(text, speaker, controller)
        # A callsign-only call is addressed to the agency and should receive a
        # useful response. Bare element numbers still belong to the flight's
        # internal check-in and remain silent.
        if flight_checkin and not re.search(r"[a-z]", text, re.IGNORECASE):
            return ""

        # Talk from a fight is taken here, before a word in it ("inbound",
        # "break", "contact", "two-ship") can be mistaken for flying business.
        fight = self._combat_call(text, controller, known_speaker_call)
        # Every callsign the text names, in order. A transmission can mention
        # several (a readback "descend to Enfield 15" names Enfield; a formation
        # call names two flights). Prefer the *speaker's own* callsign when it is
        # among them, so a content flight name does not hijack the transmission
        # (this was "Climbing to Enfield 15" being handled as flight Enfield).
        callsign = self.extract_callsign(text, speaker)
        if not callsign:
            if flight_checkin:
                return ""
            # Some calls may omit the flight number (e.g. "Colt help").
            name = self.callsigns.extract_name(text)
            if name and re.search(r"\btrainer\b", text.lower()) and re.search(
                    r"\b(help|assist|what do i do|what now|remind me)\b",
                    text.lower()):
                return self._help(name, self._pilot(name), controller, track)
            # A speaker we have already identified is trusted: use their own
            # callsign even when this transmission did not name it. STT often
            # drops or mangles the callsign, and we already know who is on the
            # radio (SRS player name -> callsign), so a good experience beats
            # testing the STT. Falls back to the resemblance heuristic.
            own = self.callsign_for_speaker(speaker) if speaker else ""
            if own and own != speaker:
                callsign = own
            else:
                callsign = self._resolve_speaker(text, speaker)
        # Whoever calls is back with us, except to end the push itself, and
        # "two" in the flight.
        if callsign and not (
                small_talk in ("thanks", "farewell") or self._ends_push(text)
                or flight_checkin and not self._is_callsign_only_call(
                    text, speaker, callsign)):
            self._note_tanker(callsign, "")
        if fight is not None:
            return self._combat_reply(fight, callsign, controller, track,
                                      traffic, speaker) if callsign else ""
        if not callsign:
            # Solo training: a transmission we cannot tie to a callsign gets a
            # spoken "say again" prompt, so the pilot knows they were heard but
            # not understood (most often a forgotten callsign). On a multi-pilot
            # server we stay silent instead, to avoid replying to traffic meant
            # for someone else.
            #
            # Only prompt a pilot we can place. With nobody known to be online
            # there is no callsign to learn — a dynamic slot has none, and STT
            # cannot render one we never knew — so the prompt would repeat
            # forever and the pilot could never satisfy it. Stay silent until
            # they sign in successfully; then the prompt works as intended.
            if self.solo_mode and self.active_pilots:
                return self._say("say_again_no_callsign", "",
                                 agency=self._agency(controller))
            return None
        if flight_checkin and not self._is_callsign_only_call(
                text, speaker, callsign):
            return ""
        pilot = self._pilot(callsign)
        # A question is answered here, before the call can touch any state.
        if question is not None:
            push = pilot.pending_handoff_to
            pilot.question_reply = self._answer(
                question, callsign, pilot, text, track, controller, traffic,
                speaker)
            if (push and pilot.question_reply
                    and pilot.last_controller == controller.value):
                pilot.question_reply = self._still_here(
                    callsign, pilot, controller, text.lower(),
                    pilot.question_reply, push, pilot.phase)
            return pilot.question_reply
        if self._repeats_answer(callsign, text, controller):
            return pilot.question_reply
        if small_talk:
            previous = pilot.checked_in_at or pilot.last_controller
            # "Tower, good day, Colt 1" opens the contact with a new agency.
            opening = (small_talk == "farewell" and previous != controller.value
                       and re.search(r"\bgood day\b", text, re.IGNORECASE))
            if small_talk in ("thanks", "farewell") and not opening:
                return self._small_talk_reply(callsign, pilot, small_talk,
                                              text, controller)
            if small_talk == "filler" and pilot.readback_pending:
                return ""
            # A greeting, or only "uh", with a callsign is a plain check-in.
            text = callsign
        pilot.question_reply = ""
        low = text.lower()
        prior_reply = pilot.last_reply
        prior_controller = pilot.checked_in_at or pilot.last_controller
        # "Echo 2" is a call to the wingmen, so what is still owed to us stays
        # owed. Not on the next channel.
        among_themselves = flight_checkin and self._flight_size(callsign) >= 2
        if not among_themselves or prior_controller != controller.value:
            self.cancel_readback_reminder(callsign)
        # One-shot state of the PREVIOUS transmission: the pending coach note
        # belongs to exactly one exchange, and the readback flag only truthful
        # for the call being judged. A caller that never took the note (headless
        # test, worker crash) must not be taught a stale clearance.
        pilot.pending_coach = ""
        pilot.pending_trainer_info = ""
        pilot.last_readback = False
        self._arrive_on(pilot, controller, track)
        self._note_formation(pilot, low)
        # "Adder1", "2": a flight checks in among themselves before the lead
        # calls the agency (MA SOP). Never answered, on any channel.
        if flight_checkin:
            if formation.element(callsign) in (0, 1):
                self._flight_calls[controller.value] = (
                    callsign, time.monotonic())
            if among_themselves:
                return ""
        # STT normalisation, applied once, at the point where every intent is
        # matched against the text: see `_fold_spoken_figures`. Done *after*
        # formation/check-in handling above, which need the word forms.
        low = _normalize_phrases(low)
        low = smalltalk.without_thanks_for_help(low)
        low = _normalize_radio_stt(low)
        given = low
        if controller in (Controller.STINGRAY, Controller.CONTROL):
            repeats = (pilot.stingray_service_reply
                       and pilot.last_reply == pilot.stingray_service_reply)
            low = _name_the_reference(
                low, self._radio_request_body(low, controller),
                controller == Controller.STINGRAY and not repeats)
        low = _normalize_picture_transcription(low)
        low = _fold_spoken_figures(low)
        low = _fold_bullseye_figures(low)
        low = _normalize_gate_transcription(low)
        if low != given and "bull" in low and "bull" not in given:
            low = self._measured_from_home(low, track)
        if controller in (Controller.STINGRAY, Controller.CONTROL):
            low = self._position_by_radar(low, track)
        if controller == Controller.STINGRAY:
            self._still_with_stingray(pilot, low)
        # "Taxi Sierra Echo, holding short 25", said on the ramp, is the
        # readback of the clearance and not a report from the holding point.
        if (controller == Controller.GROUND and pilot.phase == Phase.TAXI
                and pilot.readback_pending and self.airfield is not None
                and re.search(r"\b(?:taxi|alpha|bravo|delta|echo|november|"
                              r"sierra|whiskey)\b", low)
                and track is not None
                and not self.airfield.is_holding_short(track.lat, track.lon)):
            low = re.sub(r"\bholding short\b", "hold short", low)
        push = pilot.pending_handoff_to
        report_kind = self._report_kind(
            controller, pilot, low, prior_reply=prior_reply,
            prior_controller=prior_controller)
        cancel_kind = self._cancellation_kind(
            self._radio_request_body(low, controller))
        readback_was_pending = pilot.readback_pending
        ambiguous_cancel = cancel_kind == "ambiguous"
        post_break_position_report = (
            controller == Controller.TOWER
            and pilot.phase in (Phase.INBOUND, Phase.LANDING)
            and (pilot.break_cleared or pilot.cleared_landing)
            and re.search(r"\b(?:runway\s+(?:in\s+)?(?:sight|inside|insight)|"
                          r"visual|entry|marking|bull'?s?eye|bulls?|position|"
                          r"over|at|abeam|north|south|east|west)\b", low)
            # Anything that asks for or reports a real transition keeps the
            # ordinary readback cleanup.
            and not re.search(
                r"\b(request|go(?:ing)? around|missed approach|"
                r"touch(?:\s+|-)and(?:\s+|-)go|on the go|airborne|wheels up|"
                r"cancel|abort|reset|vacated|in the br(?:eak|ake)|"
                r"on final|turning final|base(?: leg| turn)?|"
                r"inbound|landing)\b", low))
        # A tactical question on another agency's frequency only gets advice, so
        # it must not cost the pilot the readback they still owe.
        protected_report = bool(
            report_kind or post_break_position_report
            or (controller != Controller.STINGRAY
                and _TACTICAL_CALL_RE.search(low)))
        # A clearly labeled correction replaces the earlier value for that
        # same readback field. Keep this limited to active readbacks; normal
        # conversation and first-time requests continue through untouched.
        if pilot.readback_pending and not (ambiguous_cancel or protected_report):
            correction = check_correction(low)
            if correction.ambiguous:
                # Do not let a superseded value elsewhere in the same
                # transmission accidentally satisfy the readback.
                return self._say("say_again", callsign,
                                 agency=self._agency(controller))
            if correction.corrected:
                low = correction.text
        # The position-reference prompt applies to the next transmission only.
        # A clear position/BRA report or an unrelated call starts a fresh turn.
        if (pilot.position_reference_prompt_pending
                and not _vague_position_report(low)):
            pilot.position_reference_prompt_pending = False
        # Keep the active expectation separate from last_clearance: the latter
        # remains useful for "say again" after a readback is complete. A short,
        # readback-shaped retry may continue an incomplete exchange; ordinary
        # conversation (especially long comments containing words like
        # "exit" or "taxi") moves on and discards the pending expectation.
        ground_taxi_position = (
            controller == Controller.GROUND
            and pilot.phase == Phase.TAXI
            and bool(re.search(r"\b(ramp|apron|parking)\b", low))
            and not bool(re.search(r"\b(request|taxi to|park at)\b", low)))
        if pilot.readback_pending and not (ambiguous_cancel or protected_report):
            if self._is_callsign_only_call(low, speaker, callsign):
                clearance = pilot.last_clearance or pilot.last_reply
                return self._check_readback(callsign, pilot, low, clearance,
                                            controller)
            readback_cue = re.search(
                r"\b(say again|repeat|readback|read back|copy|roger|wilco|cleared|clear|"
                r"hold short|line up|lined up|lining up|after departure|turn|heading|"
                r"descend|climb|angels|exit|via|runway|qnh|in use)\b", low)
            if _LAST_CLEARANCE_RE.search(low):
                readback_cue = True
            if _vague_position_report(low):
                readback_cue = None
            if ((not readback_cue or len(low.split()) > 18)
                    and not ground_taxi_position):
                pilot.readback_pending = False
        if self._is_callsign_only_call(low, speaker, callsign):
            if (controller == Controller.GROUND and pilot.info_issued
                    and pilot.ground_info_readback_required):
                return self._say("ground_info_readback_prompt", callsign)
            if (controller == Controller.TOWER
                    and pilot.phase in (Phase.INBOUND, Phase.LANDING)):
                return self._say("tower_report_position", callsign)
            return self._say("agency_ack", callsign,
                             agency=self._agency(controller))
        # Retain the expected instruction only for an immediate say-again.
        if (not (ambiguous_cancel or protected_report)
                and not re.search(r"\b(say again|repeat|repeat last|say again please)\b",
                                  low)
                and not _LAST_CLEARANCE_RE.search(low)):
            pilot.readback_replay = ""
        reply = self._change_exit(callsign, pilot, low, controller, track)
        if reply is None and self.airfield is not None:
            reply = self._correct_readback(callsign, pilot, low, track,
                                           controller)
        if reply is None:
            departing = (self._on_the_ground(track) and pilot.phase in (
                             Phase.HOLDING, Phase.LINEUP, Phase.TAKEOFF)
                         or track is not None and pilot.phase == Phase.TAKEOFF
                         and not _COMING_BACK_RE.search(low))
            before = dict(vars(pilot)) if departing else None
            phase = pilot.phase
            if (", reduce speed, " in prior_reply
                    and _SPEED_ANSWER_RE.fullmatch(self.callsigns.strip(low))):
                reply = ""
            else:
                reply = self._dispatch(
                    callsign, pilot, low, track, controller, traffic, speaker,
                    report_kind=report_kind)
            if (before and controller == Controller.TOWER
                    and pilot.phase in (Phase.INBOUND, Phase.LANDING)):
                # One misheard word ("base", "inbound", "entry") does not make
                # an arrival of a jet that is departing.
                vars(pilot).update(before)
                self._unparsed_say_again = True
                reply = self._say("say_again", callsign,
                                  agency=self._agency(controller))
            if (controller == Controller.STINGRAY and self._unparsed_say_again
                    and self.is_fighting(callsign)
                    and self.stingray_short.lower() not in low):
                # Shouting in a fight, not a call to us: do not step on it.
                self._unparsed_say_again = False
                reply = ""
            if push and reply:
                reply = self._still_here(callsign, pilot, controller, low,
                                         reply, push, phase)
            item, _, at = self._corrected.get(callsign, ("", 0, 0.0))
            if item and time.monotonic() - at > 60:
                self._corrected.pop(callsign)
            elif (item and reply == ""
                    and self._readback_item(low, item) is None):
                # Silence would leave them unsure whether it is right now.
                self._corrected.pop(callsign)
                reply = self._say("readback_correct", callsign,
                                  agency=self._agency(controller))
            if reply:
                # A new instruction, even in the same words, is read back anew.
                self._read_back.pop(callsign, None)
            elif reply == "" and self._readback_again(callsign, controller,
                                                      low, prior_reply):
                reply = self._say("readback_correct", callsign,
                                  agency=self._agency(controller))
        if (self._unparsed_say_again and readback_was_pending
                and len(low.split()) <= 10):
            # A short call we could not understand does not settle the
            # readback. A longer comment has moved the conversation on.
            pilot.readback_pending = True
        if reply:
            handoff = re.search(
                r"\bcontact\s+(?:(?:kutaisi|[\w-]+)\s+)?"
                r"(ground|tower|control|stingray)\b", reply, re.I)
            if handoff:
                pilot.pending_handoff_to = handoff.group(1).lower()
        if reply and not self._is_meta_reply(reply):
            # Remember the last clearance so the pilot can ask for it again
            # ("say again") — a trainer aid for missed readbacks. Meta replies
            # ("say again", readback corrections) are NOT stored: storing one
            # made a later "repeat" replay the "say again" itself, an endless
            # loop that hid the real clearance (debrief 2026-10-18 12:44:32).
            pilot.last_reply = reply
        # Coach step (AFTER last_reply is stored, so a coached clearance is
        # replayed clean by "say again" — the coach note is not part of the
        # clearance). Coach mode ONLY: casual mode never sets a note, so its
        # behaviour is byte-identical to the pre-coach bot.
        #
        # The note is NOT spoken on the radio: it would pollute the frequency
        # for everyone on the server. It is stored as `pending_coach` on the
        # pilot and the caller (controller worker) delivers it as a direct
        # in-game message to THAT pilot — the real ATC voice stays clean, and
        # a call that was RESOLVED fine (e.g. a readback that opened with the
        # callsign) still gets its teaching note in the pilot's feed.
        # The coach is a post-step on the utterance text: intent recognition
        # is untouched, and a note is never set on semantic feedback
        # (a readback correction already handled this transmission) or meta
        # chatter (trainer commands).
        if self.mode == "coach" \
                and not ("trainer" in reply.lower() if reply else False) \
                and not self._is_meta_reply(reply or ""):
            proper = coach.note(low)
            if not proper and pilot.last_readback:
                proper = coach.note_readback(low, callsign)
            if proper:
                pilot.pending_coach = self._say("coach_wording", callsign,
                                                proper=proper)
        return reply

    def _measured_from_home(self, low: str,
                            track: AircraftTrack | None) -> str:
        """A position without a reference that only fits from the field."""
        call = parse_marking_call(low)
        if call is None or track is None or self.airfield is None:
            return low
        ctr = self.airfield.ctr
        bearing, miles = bearing_distance(ctr.center_lat, ctr.center_lon,
                                          track.lat, track.lon)
        if _position_error(call[1:], (self._cockpit_bearing(bearing), miles),
                           guessed=True) <= 1:
            return re.sub(r"\bmarking bulls\b",
                          f"marking {self.airfield.name.lower()}", low)
        return low

    def _position_by_radar(self, low: str,
                           track: AircraftTrack | None) -> str:
        """Clear up a position whose figures speech recognition ran together.

        "Bullseye 040 for 40" is heard as "bullseye 04440". Radar decides: one
        of the possible readings must be where the aircraft is. If none is, the
        text is left as it was, so a wrong position is never made right.
        """
        heard = _HEARD_POSITION_RE.search(low)
        if (heard is None or track is None
                or _NOT_OWN_POSITION_RE.search(low)):
            return low
        name = "bullseye"
        if self.airfield is not None and re.search(
                rf"\b(?:{self.airfield.name}|kutasi)\b", heard.group("point"),
                re.IGNORECASE):
            name = self.airfield.name.lower()
        point = self._resolve_point(name)
        if point is None:
            return low
        bearing, miles = bearing_distance(*point[1], track.lat, track.lon)
        bearing = self._cockpit_bearing(bearing)
        for said, distance in _position_readings(heard.group("figures")):
            if _position_error((said, distance), (bearing, miles),
                               guessed=True) <= 1:
                label = "bulls" if name == "bullseye" else f"marking {name}"
                return (f"{low[:heard.start()]}{label} {said:03d} for "
                        f"{distance}{low[heard.end():]}")
        return low

    def _arrive_on(self, pilot: PilotState, controller: Controller,
                   track: AircraftTrack | None) -> None:
        """Note which agency the pilot talks to now, and what that means."""
        previous_controller = pilot.checked_in_at or pilot.last_controller
        if previous_controller and previous_controller != controller.value:
            pilot.readback_pending = False
            # A received check-in completes a transfer, even if the pilot
            # missed the push or changed frequency without one. Do not advance
            # the phase when ATC merely issues a handoff.
            # A pilot on the ground who calls Stingray is still on the ground:
            # keep the departure where it was.
            if not (controller == Controller.STINGRAY
                    and self._on_the_ground(track)):
                self._enter_agency(pilot, controller)
            if (controller == Controller.TOWER
                    and previous_controller == Controller.CONTROL.value
                    and pilot.phase == Phase.INBOUND):
                pilot.phase = Phase.LANDING
            if (pilot.pending_handoff_to
                    and pilot.pending_handoff_to != controller.value):
                # A direct check-in on another agency supersedes an old push.
                pilot.pending_handoff_to = ""
        pilot.last_controller = controller.value
        pilot.checked_in_at = controller.value
        if pilot.pending_handoff_to == controller.value:
            pilot.pending_handoff_to = ""
        if pilot.requested_handoff_to == controller.value:
            pilot.requested_handoff_to = ""

    def _correct_readback(self, callsign: str, pilot: PilotState, low: str,
                          track: AircraftTrack | None,
                          controller: Controller) -> str | None:
        """Correct a readback of another value than cleared; None if there is
        nothing to correct. After the usual retries the flight goes on."""
        item = wrong_readbacks.find(
            self, pilot, low, controller.value,
            track is None or self._on_the_ground(track))
        if not item:
            return None
        before, times, _ = self._corrected.get(callsign, ("", 0, 0.0))
        times = times + 1 if before == item else 1
        if times > self.readback_retries + 1:
            self._corrected.pop(callsign, None)
            return None
        self._corrected[callsign] = item, times, time.monotonic()
        pilot.last_readback = True
        return self._readback_failure_reply(callsign, item, controller, times)

    def _small_talk_kind(self, text: str, controller: Controller) -> str:
        """Noise, thanks, goodbye or greeting; "" for a call with content."""
        body = self._radio_request_body(text, controller)
        whole = re.sub(r"[^a-z0-9]+", "", text.lower())
        return smalltalk.classify(
            body, addressed=re.sub(r"[^a-z0-9]+", "", body) != whole)

    # ---------- questions ----------

    def _question(self, text: str,
                  controller: Controller) -> "questions.Question | None":
        """The question this call is as a whole, or None (see questions.py)."""
        # Agency names are cut off both ends of the body, but "what channel is
        # Stingray" ends with one.
        question = (questions.parse(self._radio_request_body(text, controller))
                    or questions.parse(self.callsigns.strip(text))
                    # A callsign that was lost or misheard: ", Pontiac".
                    or questions.parse(re.sub(
                        r",\s*[\w'-]+(?:\s+[\w-]+)?\W*$", "", text)))
        if question is None and self._friendly_request("", text.lower()):
            # "Where is Colt 2, Colt 1": the callsigns are part of the question.
            if questions.is_where(self._radio_request_body(text, controller)):
                question = questions.Question("friend")
        if (question is not None and controller == Controller.STINGRAY
                and question.kind in questions.TACTICAL):
            return None
        # "Request elevation" from a jet on Control: they want to climb.
        if (question is not None and question.kind == "elevation"
                and controller == Controller.CONTROL
                and re.search(r"\brequest\w*\s+elevation\b", text, re.I)):
            return None
        # Control assigns altitudes itself, so there it is part of the flow.
        if (question is not None and question.kind == "altitude"
                and controller not in (Controller.GROUND, Controller.TOWER)):
            return None
        return question

    def _repeats_answer(self, callsign: str, text: str,
                        controller: Controller) -> bool:
        """ "Say again" right after the answer to a question."""
        pilot = self.pilots.get(callsign)
        return bool(pilot and pilot.question_reply and questions.is_repeat(
            self._radio_request_body(text, controller)))

    def _answer(self, question: "questions.Question", callsign: str,
                pilot: PilotState, text: str, track: AircraftTrack | None,
                controller: Controller, traffic: list | None,
                speaker: str) -> str:
        """Answer a question. Must not change the pilot's state."""
        kind, agency = question.kind, self._agency(controller)

        def say(key: str, **fields: object) -> str:
            return self._say(key, callsign, agency=agency, **fields)

        def info(answer: str) -> str:
            return say("answer", answer=answer)

        if kind == "qnh":
            return info(f"QNH {self.qnh}")
        if kind == "weather":
            weather = f"weather is {self.weather}, " if self.weather else ""
            return info(f"{weather}wind {self.wind}, QNH {self.qnh}")
        if kind == "time":
            clock = self.mission_clock()
            return info(f"time {clock}" if clock else "unable, no time available")
        if kind == "hear":
            return say("radio_check")
        if kind == "callsign":
            return info(f"you are {callsign}")
        if kind == "identity":
            channel = self._channel_for(controller)
            return info(f"this is {agency}"
                        + (f", channel {channel}" if channel else ""))
        if kind == "channel":
            return self._channel_answer(question.detail, info)
        if kind == "low_approach":
            return info("unable low approach. Touch and go or full stop "
                        "available")
        if kind in ("tanker", "hostiles"):
            return say("capability_on_stingray", capability=(
                "PICTURE" if kind == "hostiles" else "tanker information"))
        if kind in ("exit", "entry"):
            gate = pilot.exit_gate if kind == "exit" else pilot.entry_gate
            if not gate:
                return info(f"no {kind} assigned yet")
            return info(f"your {kind} is "
                        + (self._exit_label(gate) if kind == "exit" else gate))
        if kind == "speed_limit":
            return self._speed_limit(callsign, track, agency)
        if kind == "speed" and track is not None:
            # What the radar measures. Their own dial shows less up high.
            speed = f"ground speed {track.speed_kt:.0f} knots"
            if self.airfield is None or self._on_the_ground(track):
                return info(speed)
            limit = self._speed_limit(callsign, track, agency)
            return info(f"{speed}, {limit.split(', ', 2)[2].rstrip('.')}")
        if kind == "altitude":
            if pilot.phase == Phase.AIRBORNE and pilot.climb_issued:
                return info(f"your climb is to Angels "
                            f"{pilot.departure_climb_angels}")
            if pilot.phase in (Phase.CLEARANCE, Phase.TAXI, Phase.HOLDING,
                               Phase.LINEUP, Phase.TAKEOFF) and pilot.exit_gate:
                limit = self.phraseology.variables.get("altitude", "1500 ft")
                return info(f"{limit} or below until clear of the control zone")
            return info("no altitude assigned")
        if kind in ("cleared_land", "cleared_takeoff"):
            return info(self._clearance_answer(kind, pilot, track,
                                               traffic, speaker))
        if self.airfield is None:
            return say("directions_unknown")
        if kind == "elevation":
            return info(f"field elevation {self.airfield.elevation_ft:.0f} feet")
        if kind == "break":
            return info(f"{self.airfield.break_direction(self.runway)} overhead "
                        f"break, runway {self.runway}")

        # Everything below needs the radar.
        if track is None:
            return say("directions_unknown")
        if kind == "position":
            return info(f"I show you {self._position_words(track)}")
        if kind == "zone":
            return info("you are " + ("inside" if self._inside_ctr(track)
                                      else "outside") + " the control zone")
        if kind == "terrain":
            highest = terrain.for_airfield(self.airfield).highest(
                track.lat, track.lon, 5.0)
            if highest is None:
                return info("unable, no terrain data for your position")
            safe = math.ceil((highest + 1000) / 1000) * 1000
            return info(f"minimum safe altitude {safe} feet within 5 miles")
        return info(self._traffic_answer(kind, callsign, text, track,
                                         controller, traffic, speaker))

    def _speed_limit(self, callsign: str, track: AircraftTrack | None,
                     agency: str) -> str:
        """The speed limit where the aircraft is: only the control zone has one."""
        if track is None or self.airfield is None:
            return self._say("speed_position_unknown", callsign, agency=agency)
        limit = self.airfield.ctr_speed_limit_kt
        if limit is None or not self._inside_ctr(track):
            return self._say("speed_restriction_none", callsign, agency=agency)
        return self._say("speed_restriction_ctr", callsign, agency=agency,
                         speed=f"{limit:g}")

    def _channel_answer(self, name: str, info) -> str:
        """ "What channel is Tower?" """
        if name == "atis":
            mhz = getattr(self.airfield, "atis_frequency_mhz", 0.0)
            return info(f"ATIS is on {mhz:.3f}" if mhz
                        else "ATIS is not available")
        target = {"ground": Controller.GROUND, "tower": Controller.TOWER,
                  "stingray": Controller.STINGRAY,
                  "awacs": Controller.STINGRAY}.get(name, Controller.CONTROL)
        channel = self._channel_for(target)
        return info(f"{self._agency(target)} is on channel {channel}" if channel
                    else f"{self._agency(target)} is not available")

    def _clearance_answer(self, kind: str, pilot: PilotState,
                          track: AircraftTrack | None,
                          traffic: list | None = None,
                          speaker: str = "") -> str:
        """ "Am I cleared to land?" The word "cleared" is only used for yes,
        and never while somebody else is on the runway."""
        if kind == "cleared_land":
            if pilot.landing_rollout_seen:
                return "negative, you have landed"
            if pilot.phase in (Phase.INBOUND, Phase.LANDING):
                if pilot.cleared_landing and self._runway_busy(
                        traffic, exclude=speaker, flight=pilot.callsign):
                    return (f"negative, continue approach, runway "
                            f"{self.runway} is occupied")
                if pilot.cleared_landing:
                    return f"affirm, runway {self.runway}, cleared to land"
                return "negative, continue approach"
            return "negative"
        if pilot.phase in (Phase.LINEUP, Phase.TAKEOFF) and (
                track is None or self._on_the_ground(track)):
            if self._runway_busy(traffic, exclude=speaker,
                                 flight=pilot.callsign):
                return f"negative, hold position, runway {self.runway} is occupied"
        if pilot.phase == Phase.TAKEOFF and (
                track is None or self._on_the_ground(track)):
            return f"affirm, cleared for takeoff runway {self.runway}"
        if pilot.phase == Phase.LINEUP:
            return f"negative, line up and wait runway {self.runway}"
        if track is None or self._on_the_ground(track):
            return f"negative, hold short runway {self.runway}"
        return "negative"

    def _position_words(self, track: AircraftTrack) -> str:
        """Where the radar shows an aircraft, in words."""
        if self._on_the_ground(track):
            if self.airfield.is_holding_short(track.lat, track.lon):
                return f"holding short of runway {self.runway}"
            ramp = self.airfield.nearest_parking_area(
                track.lat, track.lon, max_distance_nm=0.2)
            return f"on {ramp}" if ramp else "on the ground"
        return (f"{self._from_field(track)}, "
                f"{_spoken_altitude(track.alt_ft)}")

    def _traffic_answer(self, kind: str, callsign: str, text: str,
                        track: AircraftTrack, controller: Controller,
                        traffic: list | None, speaker: str) -> str:
        """Questions about other aircraft, from the live units."""
        # The pilot's own aircraft is one of the units, so an empty list means
        # that there is no data, not that the sky is empty.
        units = list(traffic or [])
        if not units:
            return "unable, no radar picture"
        own = tactical.own_unit(units, track, speaker)
        others = [u for u in units if u is not own]
        if kind == "friend":
            return self._friend_answer(callsign, text, others, own)
        # A wingman is not traffic to their own lead.
        others = [u for u in others if not self._same_flight(
            slot_callsign(u.callsign), callsign)]
        flying = [u for u in others if tactical.is_flying(u)]
        ctr = self.airfield.ctr
        if kind in ("runway_clear", "delay"):
            busy = self._runway_busy(others)
            if kind == "delay":
                return ("expect a short delay, traffic on the runway" if busy
                        else "no delay expected")
            # Not "the runway is clear": that is easily heard as a clearance.
            return (f"traffic on runway {self.runway}" if busy
                    else f"no traffic on runway {self.runway}")
        if kind == "pattern":
            near = [u for u in flying if ctr.contains(u.lat, u.lon, u.alt_ft)]
            if not near:
                return "no other traffic in the control zone"
            return (f"{len(near)} other aircraft in the control zone, nearest "
                    + self._relative_words(near, track))
        if kind == "sequence":
            if self._on_the_ground(track):
                if self._pilot(callsign).phase not in (Phase.HOLDING,
                                                       Phase.LINEUP):
                    return "report ready for departure when holding short"
                reason, number = self._runway_traffic(
                    traffic, callsign, speaker, "line up")
                if reason == "departing":
                    return f"you are number {number} for departure"
                return "you are number 1 for departure" + {
                    "occupied": f", runway {self.runway} is occupied",
                    "final": ", traffic on final"}.get(reason, "")
            ahead = [u for u in flying
                     if ctr.contains(u.lat, u.lon, u.alt_ft)
                     and ctr.distance_nm(u.lat, u.lon) < track.distance_nm
                     and self._phase_of(u) not in (
                         Phase.TAKEOFF, Phase.AIRBORNE, Phase.STINGRAY)]
            if not ahead:
                return "you are number 1"
            last = max(ahead, key=lambda u: ctr.distance_nm(u.lat, u.lon))
            return (f"you are number {len(ahead) + 1}, traffic ahead is "
                    + ctr.relative_position(last.lat, last.lon)
                    + f" of {self.airfield.name}")
        if controller == Controller.GROUND and self._on_the_ground(track):
            taxiing = [u for u in others
                       if getattr(u, "category", 0) in (tactical.AIRPLANE,
                                                        tactical.HELICOPTER)
                       and 3 < getattr(u, "speed_kt", 0.0) < 60
                       and ctr.distance_nm(u.lat, u.lon) < 3
                       and u.alt_ft < self.airfield.elevation_ft + 100]
            return (f"{len(taxiing)} other aircraft taxiing" if taxiing
                    else "no other aircraft taxiing")
        near = [u for u in flying if bearing_distance(
            track.lat, track.lon, u.lat, u.lon)[1] <= TRAFFIC_ADVISORY_NM]
        if not near:
            return f"no traffic within {TRAFFIC_ADVISORY_NM} miles"
        return "traffic, " + self._relative_words(near, track)

    def _phase_of(self, unit) -> Phase | None:
        """The phase of a live unit that is a pilot we have talked to."""
        pilot = self._pilot_of(unit)
        return pilot.phase if pilot else None

    def _pilot_of(self, unit) -> PilotState | None:
        """The pilot in a live unit, if we have talked to them."""
        player = getattr(unit, "player", "")
        name = self.callsign_for_speaker(player) if player else ""
        return self.pilots.get(name) or self.pilots.get(
            slot_callsign(unit.callsign))

    def _relative_words(self, units: list, track: AircraftTrack) -> str:
        """The nearest unit: "2 o'clock, 5 miles, Angels 8"."""
        bearing, distance, unit = min(
            ((*bearing_distance(track.lat, track.lon, u.lat, u.lon), u)
             for u in units), key=lambda item: item[1])
        miles = max(1, round(distance))
        where = (f"{_clock(bearing - track.heading)} o'clock, "
                 if not self._on_the_ground(track)
                 else f"{self._format_cockpit_bearing(bearing)} degrees, ")
        return (f"{where}{miles} mile{'' if miles == 1 else 's'}, "
                f"{_spoken_altitude(unit.alt_ft)}")

    def _friend_answer(self, callsign: str, text: str, others: list,
                       own) -> str:
        """ "Where is Colt 2?" on another agency than Stingray."""
        request = self._friendly_request(callsign, text.lower())
        wanted = request.detail if request else self.callsigns.strip(text)
        side = getattr(own, "coalition", None) or BLUE_COALITION
        target, match = self._friend(callsign, wanted, others, side, own)
        if match is None:
            return f"negative, no {target or 'such aircraft'} on radar"
        name, unit = match
        where = self.airfield.ctr.relative_position(unit.lat, unit.lon)
        if not tactical.is_flying(unit):
            return f"{name} is on the ground, {where} of {self.airfield.name}"
        return (f"{name} is {where} of {self.airfield.name}, "
                f"{_spoken_altitude(unit.alt_ft)}")

    def _small_talk_reply(self, callsign: str, pilot: PilotState, kind: str,
                          text: str, controller: Controller) -> str:
        """Answer thanks or a goodbye without touching the pilot's state."""
        if pilot.readback_pending:
            # The readback is still owed; its reminder says so.
            return ""
        return self._say(
            kind, callsign, agency=self._agency(controller),
            goodbye=("good night" if re.search(r"\bnight\b", text, re.I)
                     else "good day"))

    def _is_meta_reply(self, reply: str) -> bool:
        """True for housekeeping replies that must not shadow the clearance.

        "say again" and readback corrections are feedback about a readback,
        not clearances. If they replaced `last_reply`, a follow-up "repeat"
        would replay the feedback instead of the clearance the pilot asked
        for. `last_clearance` (set when a clearance is issued) is unaffected.
        """
        low = reply.lower().rstrip()
        if ("say again" in low or "readback incomplete" in low
                or low.endswith("no further readback needed.")):
            return True
        # Readback corrections now end with the expected value, without a
        # separate "read back again" prompt. Keep them meta so "say again"
        # still replays the clearance rather than the correction.
        return bool(re.search(
            r"\bnegative,\s+(?:altitude|angels|qnh|runway|heading|exit|"
            r"entry|channel|bulls|taxi route|hold short|turn|readback)\b",
            low))

    def remember_transmission(self, callsign: str, text: str) -> None:
        """Remember the latest ATC message addressed to a pilot for replay."""
        if callsign and text and "readback correct" not in text:
            self._read_back.pop(callsign, None)
        if callsign and text and not self._is_meta_reply(text):
            self._pilot(callsign).last_reply = text
    def _dispatch(self, callsign: str, pilot: PilotState, low: str,
                  track: AircraftTrack | None,
                  controller: Controller,
                  traffic: list | None = None,
                  speaker: str = "", *,
                  report_kind: str = "") -> str | None:
        """Route one transmission to the right intent handler."""
        # Trainer commands: "trainer, help" and "trainer, echo on|off" (or
        # "trainer, <callsign>, ..."). A namespaced trainer aid (NOT real
        # phraseology), available on any frequency and in any phase. Handled
        # before everything else so it can never be mistaken for a clearance.
        if re.search(r"\btrainer\b", low):
            return self._trainer(callsign, pilot, low, controller, track)

        # Authentication (RAMROD) is deliberately not implemented: it needs a
        # prebriefed key, which is a mission-design decision, not a trainer
        # feature. A pilot who tries it must not be left with a bare "say
        # again" — that reads as "you said it wrong" and invites them to keep
        # retrying a thing that can never work. Answer in ATC style and give
        # them a way forward. Handled before the controller dispatch so it
        # works on every frequency.
        if re.search(r"\b(auth|authenticat\w*|ramrod)\b", low):
            return self._say("authentication_not_implemented", callsign,
                             agency=self._agency(controller))

        # Emergency (MAYDAY / PAN-PAN / "declaring an emergency") is not
        # simulated, but it must NEVER be answered with a bare "say again" —
        # that reads as "you said it wrong" to a pilot who just declared an
        # emergency. Acknowledge it in ATC style and give them a way forward.
        # Handled before the controller dispatch so it works on every
        # frequency, and before the capability branch below (which would
        # otherwise match "declaring").
        if re.search(r"\b(mayday|pan[\s-]?pan|declaring an emergency|"
                     r"declaring emergency|emergency)\b", low):
            return self._say("emergency_not_implemented", callsign,
                             agency=self._agency(controller))

        if report_kind in ("runway_check", "remark"):
            return self._say("roger" if report_kind == "remark"
                             else "runway_check", callsign,
                             agency=self._agency(controller))

        if report_kind == "open_request":
            return self._say("say_request", callsign,
                             agency=self._agency(controller))
        if report_kind == "stand_by":
            return ""

        if report_kind == "wind_check":
            return self._say("wind_check", callsign,
                             agency=self._agency(controller))

        # On Stingray the pilot can ask for any service at any time.
        if controller == Controller.STINGRAY:
            reply = self._leaves_for_tanker(callsign, pilot, low, track,
                                            traffic, speaker)
            if reply is not None:
                return reply
            reply = self._stingray_service(callsign, pilot, low, track,
                                           traffic, speaker)
            if reply is not None:
                if reply:
                    pilot.stingray_service_reply = reply
                return reply

        # PICTURE, DECLARE, BOGEY DOPE and SNAP belong to Stingray. On another
        # frequency, say where to get them rather than a bare "say again".
        capability = _TACTICAL_CALL_RE.search(low)
        if controller != Controller.STINGRAY and capability and not re.search(
                r"\b(bullseye|bull'?s?eye|marking)\b", low):
            return self._say("capability_on_stingray", callsign,
                             agency=self._agency(controller),
                             capability=capability.group(1).upper())

        # Trainer aid: "<callsign> help" (also "assist", "what do I do", "what
        # now", "remind me") gives a state-aware hint. Accepted *without* the
        # "trainer" prefix: a stuck pilot says "Control, Epic 4, help", and
        # demanding a magic word made the aid unreachable exactly when it was
        # needed (debrief 2026-10-22: four help calls, all swallowed as
        # check-ins or "say again"). It must come *before* the controller
        # dispatch, because a bare "Control ..." is otherwise answered as a
        # frequency check-in and the real question is lost.
        if re.search(r"\b(help|assist|what do i do|what now|remind me)\b", low):
            return self._help(callsign, pilot, controller, track)

        if re.search(r"\b(speed restriction|speed limit|restricted speed|"
                     r"maximum speed|any speed|how fast)\b", low):
            return self._speed_limit(callsign, track, self._agency(controller))

        # "Vectors for Entry East" on Stingray is the way there. It is not yet
        # going home, just as "vector to home plate" is not.
        if (controller == Controller.STINGRAY and self.airfield is not None
                and re.search(r"\bvectors?\s+(?:to|for)\b.*"
                              r"\b(?:entry|entries)\b", low)):
            gate = (self._spoken_gate(low) or pilot.entry_gate
                    or self._pick_entry_gate(track, low, pilot) or "")
            point = self.airfield.gates.get(gate.split()[-1] if gate else "")
            if point is not None:
                pilot.stingray_service_reply = self._steer(
                    callsign, track, gate, point)
                return pilot.stingray_service_reply

        # Consume a readback of the assigned vector before handling requests.
        # Without this, "281, vectors, runway 07" was mistaken for a new
        # request and got a different heading as the aircraft moved.
        if re.search(r"\bvectors?\b", low):
            request_vector = bool(re.search(
                r"\b(request(?:ing)?|need|want|like|would like|asking for|"
                r"give me)\b", low))
            if not request_vector:
                spoken = self._number_candidates(low, spoken=True)
                runway_readback = (
                    not pilot.vector_runway
                    or self._number_matches(
                        pilot.vector_runway, spoken))
                if (pilot.vector_heading
                        and self._number_matches(
                            pilot.vector_heading, spoken)
                        and runway_readback):
                    return ""
                return self._say("say_again", callsign,
                                 agency=self._agency(controller))

        # Trainer aid: "<callsign> request vectors [for runway 25]" gives an
        # approach vector ("fly heading X, vectors for runway Y"). Real ATC
        # phraseology — distinct from a bearing/distance request. A *request*
        # for a heading ("request heading to the field") is the same aid; a
        # readback ("turn right heading 150") is not (it has no request verb).
        # A bullseye/marking call is excluded: "request vector to bullseye" is
        # a picture request, not an approach vector, and must not be answered
        # with a runway heading.
        vector_request = (
            (bool(re.search(r"\bvectors?\b", low)) and bool(re.search(
                r"\b(request(?:ing)?|need|want|like|would like|asking for|"
                r"give me)\b", low)))
            or (bool(re.search(r"\bheading\b", low)) and bool(re.search(
                r"\b(request(?:ing)?|like|prefer|would like|asking for|"
                r"need|give me|what)\b", low)))
        )
        if (vector_request
                and not re.search(r"\b(bullseye|bull'?s?eye|marking)\b", low)):
            return self._vectors(callsign, low, track, controller)

        # Trainer aid: "<callsign> request bearing and distance [to <gate>]"
        # gives a bearing/distance to a named entry/exit gate (or the field).
        # "azimuth" is a synonym for bearing.
        if re.search(r"\b(bearing|azimuth|directions?|how do i get|where is)\b",
                     low):
            return self._directions(callsign, low, track, controller, pilot)

        # Hidden TopGun easter egg (env-gated). A request to bust/buzz the tower
        # gets the film's canned denial and arms the stunt; it changes no phase.
        # Only Tower and Control handle it — a request on Ground is just "say
        # again" (you ask the tower, not the ramp), so the gag is not too easy.
        if topgun.enabled() and controller in (Controller.TOWER,
                                               Controller.CONTROL):
            if topgun.spike(low):
                self._topgun_armed.add(callsign)
                return topgun.NEGATIVE_LINE
            if callsign in self._topgun_armed and topgun.stall(low):
                self._topgun_armed.discard(callsign)
                return topgun.NEGATIVE_LINE

        # Escape hatches (any frequency). These exist so a pilot can never get
        # stuck in a wrong state during training:
        #   reset  -> back to the default (Idle) state
        #   cancel -> cancel the current clearance, step back one phase
        #   repeat -> replay the last clearance (missed readback)
        if re.search(r"\b(reset|restart|start over|new flight|reset state|"
                     r"back to start|scratch the flight)\b", low):
            return self._reset(callsign, pilot, controller)
        if re.search(r"\bnever\s*mind\b", low):
            return ""
        if (controller == Controller.STINGRAY
                and _STINGRAY_TRAINING_CANCEL_RE.search(low)):
            return self._cancel_stingray_training_task(callsign, pilot)
        cancellation = self._cancellation_kind(
            self._radio_request_body(low, controller))
        if cancellation == "ambiguous":
            return self._say("cancel_clarify", callsign,
                             agency=self._agency(controller))
        if (cancellation == "explicit" and controller == Controller.TOWER
                and pilot.phase in (Phase.INBOUND, Phase.LANDING)
                and pilot.break_cleared and _BREAKS_OFF_RE.search(low)):
            cancellation = ""  # "aborting the landing": going around
        if cancellation == "explicit":
            return self._cancel(callsign, pilot, controller)
        if (re.search(r"\b(say again|repeat|repeat last|say again please)\b",
                      low)
                or _LAST_CLEARANCE_RE.search(low)):
            if (controller == Controller.STINGRAY and pilot.last_reply
                    and pilot.last_reply == pilot.stingray_service_reply):
                return pilot.last_reply
            if (pilot.pending_handoff_to not in ("", controller.value)
                    and _PUSH_RE.search(pilot.last_reply)):
                return pilot.last_reply
            if controller == Controller.CONTROL and pilot.control_replay:
                return pilot.control_replay
            # Never repeat another agency's words: Control answering "say
            # again" with Tower's takeoff clearance would be wrong and unsafe.
            # A clearance for the runway is over once it has been used.
            taking_off = pilot.phase in (Phase.LINEUP, Phase.TAKEOFF) and (
                track is None or self._on_the_ground(track))
            landing = (pilot.phase in (Phase.INBOUND, Phase.LANDING)
                       and pilot.cleared_landing
                       and not pilot.landing_rollout_seen)
            others = {self.ground_short, self.tower_short, self.control_short,
                      self.stingray_short} - {self._agency(controller)}

            def repeatable(text: str) -> bool:
                return (bool(text)
                        and (taking_off or "takeoff" not in text)
                        and (landing or "cleared to land" not in text)
                        and (pilot.phase == Phase.LINEUP
                             or "line up and wait" not in text)
                        and not any(re.search(rf", {re.escape(other)}[,.]", text)
                                    for other in others))

            clearance = pilot.readback_replay or pilot.last_clearance
            # Nor while somebody else is on the runway.
            if (landing and controller == Controller.TOWER
                    and "cleared to land" in clearance
                    and self._runway_busy(traffic, exclude=speaker,
                                          flight=callsign)):
                return self._say("continue_approach", callsign)
            if (taking_off and controller == Controller.TOWER
                    and "cleared for takeoff" in clearance
                    and self._runway_busy(traffic, exclude=speaker,
                                          flight=callsign)):
                return self._say("answer", callsign,
                                 agency=self._agency(controller),
                                 answer="hold position, runway "
                                        f"{self.runway} is occupied")
            if repeatable(clearance):
                return clearance
            if _LAST_CLEARANCE_RE.search(low):
                return self._say("clearance_unavailable", callsign,
                                 agency=self._agency(controller))
            if repeatable(pilot.last_reply):
                return pilot.last_reply
            return self._say("say_again", callsign,
                             agency=self._agency(controller))

        # Frequency-change *request* ("request channel change", "request
        # Stingray", "when can I push"): a real controller answers this, so the
        # trainer must too. A pilot who is told "shut up and fly your clearance"
        # at this point has no way forward, which is what "man kan fastna på en
        # kanal" describes (debrief 2026-10-22: 4 minutes of Control round
        # trips after the Stingray handoff was already given).
        if _CHANNEL_REQUEST_RE.search(low):
            return self._channel_request(callsign, pilot, controller, low,
                                         track)

        # Frequency-change acknowledgement ("Colt 1, channel 8, push"): the pilot
        # is switching, so we stay *silent* — a "roger" would only step on the
        # new frequency's first call. Spoken numbers and the "pushing/going to"
        # forms count too: STT writes "channel seven", never "channel 7", so the
        # old digit-only guard let every real readback fall through to "say
        # again" (debrief 2026-10-22).
        #
        # This must run BEFORE the controller dispatch. Ground and Control each
        # re-issue a pending handoff for any call in the handed-off phase, so a
        # "channel seven, push" acknowledgement was answered with the handoff
        # again — twice in a row in the 2026-10-22 sortie, stepping on the pilot
        # as they changed frequency. A genuine request still reaches
        # _channel_request above (it is matched first), and "say again" still
        # works, so a pilot who missed the handoff is never stranded.
        if _CHANNEL_CHANGE_RE.search(low) \
                and not re.search(r"\b(request|clearance|taxi|inbound|requesting)\b",
                                  low):
            return ""

        if self._acknowledges_channel(low, speaker):
            return ""

        # Landed and sent to Ground, but still here: what they want now (taxi,
        # another departure) is Ground's to give.
        if (controller == Controller.TOWER and pilot.phase == Phase.TAXI
                and pilot.pending_handoff_to == Controller.GROUND.value
                and (track is None or self._on_the_ground(track))
                and re.search(r"\b(?:ready|vacated|taxi\w*|parking|ramp|"
                              r"holding short|departure|takeoff)\b", low)):
            return self._say("contact_ground", callsign)

        # Bare agency check-in ("Tower, Colt 1"): acknowledge it. Ground and
        # Control each already had a handler for this, but Tower had none at
        # all, so every bare Tower check-in was answered "say again" and the
        # pilot could not even establish contact (debrief 2026-10-22: seven
        # consecutive "Tower, Epic 4" calls, all rejected, while the pilot was
        # on final). Deliberately Tower-only: Ground and Control already answer
        # this correctly (and the Control one also arms the arrival flow), so
        # their behaviour is left byte-identical.
        if (controller == Controller.TOWER
                and _BARE_CHECKIN_RE.search(low)
                and self._is_bare_checkin(low, speaker)):
            if pilot.phase in (Phase.INBOUND, Phase.LANDING):
                return self._say("tower_report_position", callsign)
            return self._say("tower_ack", callsign, agency=self.tower_short)

        reply = self._unnamed_position_reply(callsign, pilot, low, controller,
                                             track)
        if reply is not None:
            return reply
        if (controller == Controller.CONTROL and pilot.phase == Phase.AIRBORNE
                and pilot.exit_gate and not pilot.climb_issued
                and self._unnamed_position(low, pilot, controller, track)):
            # A departure's first call: the position is their check-in.
            low += f", departing {self._exit_label(pilot.exit_gate).lower()}"

        if controller == Controller.GROUND:
            reply = self._handle_ground(callsign, pilot, low, track, traffic)
        elif controller == Controller.CONTROL:
            reply = self._handle_control(callsign, pilot, low, track,
                                         report_kind=report_kind)
        elif controller == Controller.STINGRAY:
            reply = self._handle_stingray(callsign, pilot, low, track,
                                          report_kind=report_kind)
        else:
            reply = self._handle_tower(callsign, pilot, low, track, traffic,
                                       speaker, report_kind=report_kind)
        if reply is not None:
            return reply

        agency = self._agency(controller)

        # Readback: a pilot repeating a clearance. Master Arms requires a
        # readback of the departure clearance, taxi clearance, line-up and the
        # Control join/descent; the controller confirms with "readback correct".
        # Only expected in phases where a readback is actually due.
        readback = re.search(
            r"\b(readback|read back|copy|roger|wilco|cleared|hold short|line up|"
            r"lined up|lining up|waiting|turn|heading|descend|descent|climb|"
            r"angels|exit|via|in use|qnh|q\.?n\.?h\.?)\b",
            low)
        if readback and pilot.readback_pending and pilot.phase == Phase.LINEUP:
            # Readback of "line up and wait". The takeoff clearance is NOT given
            # on the readback alone: the pilot has only acknowledged the
            # instruction, they have not yet taxied onto the runway. Wait until
            # the aircraft is actually lined up (at the threshold, pointing down
            # the runway, stationary) — the monitor issues the clearance then
            # (see check_lineup). Without a live track we cannot tell, so we
            # fall back to the old behaviour and clear on the readback.
            # Nor while someone else is on the runway: the monitor waits for both.
            if (not self._lined_up(track)
                    or self._runway_busy(traffic, exclude=speaker,
                                         flight=callsign)):
                pilot.lineup_readback = True
                return ""
            coach = self._readback_coaching(callsign, pilot, low,
                                            pilot.last_clearance or pilot.last_reply,
                                            controller)
            pilot.phase = Phase.TAKEOFF
            return coach + self._takeoff_clearance(callsign, pilot)
        if (readback and pilot.readback_pending
                and pilot.phase in (Phase.CLEARANCE, Phase.TAXI)):
            return self._check_readback(callsign, pilot, low,
                                        pilot.last_clearance or pilot.last_reply,
                                        controller)

        # shared intents, valid on any frequency
        if re.search(r"\bradio check\b|\bhow (do you )?(read|copy)\b|"
                     r"\breadability\b|\bcomm check\b", low):
            return self._say("radio_check", callsign, agency=agency)
        if re.search(r"\bchecking (in|out)\b|\bwith you\b", low):
            return self._say("roger", callsign, agency=agency)
        if re.search(r"\b(reading back|roger|wilco|copy)\b", low):
            return self._say("roger", callsign, agency=agency)
        # A check-in with the agency of another frequency: say who is here.
        wanted = self._requested_agency(low)
        if (wanted not in (None, controller)
                and self._is_bare_checkin(low, speaker)):
            return self._say("wrong_agency", callsign, agency=agency,
                             target=self._agency(wanted),
                             target_channel=self._channel_for(wanted))
        body = self._radio_request_body(low, controller)
        # Something the pilot reports in flight and that asks for nothing.
        if (smalltalk.is_plain_report(body)
                and not self._on_the_ground(track)
                and (track is not None or pilot.phase in (
                    Phase.TAKEOFF, Phase.AIRBORNE, Phase.STINGRAY,
                    Phase.INBOUND, Phase.LANDING))):
            return self._say("roger", callsign, agency=agency)
        if smalltalk.is_acknowledgement(body):
            return ""
        # The start of a sentence, cut off and without a callsign.
        if (smalltalk.is_cut_off(body)
                and self.callsigns.strip(low).strip() == low.strip()):
            return ""
        # bare callsign / unintelligible request: ask them to say again
        self._unparsed_say_again = True
        return self._say("say_again", callsign, agency=agency)

    def _channel_request(self, callsign: str, pilot: PilotState,
                         controller: Controller, low: str = "",
                         track: AircraftTrack | None = None) -> str:
        """Answer a pilot who asks to change frequency.

        This is a **trainer**: the pilot may ask to move to any agency from any
        agency, because we do not know what they want to practise. So the reply
        names the channel for the agency they asked for, and the pilot's phase
        is set to match where they are going — otherwise the next agency would
        treat them as if they had never left.

        When no agency is named ("request channel change"), the SOP "next" step
        for where they are is used: an airborne departure to Stingray, an
        arrival to Tower, a pilot on Ground to Tower, a pilot on Stingray back
        to Control.
        """
        # If a pilot names a configured channel, honor that destination even
        # when the request does not name an agency ("request channel 3").
        # This keeps the reply grounded in what they actually asked to tune.
        target = self._requested_agency(low) or self._requested_channel_agency(low)
        if target is None:
            target = self._next_agency(pilot, controller)
        if target == controller:
            # Asking for the agency they are already on: just acknowledge.
            return self._say("agency_ack", callsign,
                             agency=self._agency(controller))
        pilot.requested_handoff_to = target.value
        # Tower retains the departure until it passes its exit arc. An early
        # request is acknowledged with the expected point; the normal radar
        # handoff will happen automatically when that point is reached.
        if (controller == Controller.TOWER and target == Controller.CONTROL
                and pilot.phase == Phase.TAKEOFF):
            handoff = self.check_departure_handoff(callsign, track)
            if handoff:
                return handoff
            return ""
        return self._say("contact_agency", callsign,
                         agency=self._agency(controller),
                         target=self._agency(target),
                         target_channel=self._channel_for(target))

    def _requested_agency(self, low: str) -> Controller | None:
        """The agency a pilot named in a frequency request, or None.

        "request Control" -> CONTROL, "request Stingray" -> STINGRAY. AWACS
        synonyms (magic, overlord) map to Stingray, since that is the AWACS
        position this trainer simulates.

        Only the text *after* the request verb is searched: the opening address
        names the agency the pilot is already talking to ("Tower, Colt 1,
        request Control"), and matching that would read the request as "stay
        where you are".
        """
        match = re.search(
            r"\b(?:request(?:ing)?|ask(?:ing)? for|like|need|want|would like|"
            r"can i|when can i|permission to)\b(.*)$", low)
        tail = match.group(1) if match else low
        if re.search(r"\b(stingray|awacs|magic|overlord|tactical)\b", tail):
            return Controller.STINGRAY
        if re.search(r"\b(control|centre|center)\b", tail):
            return Controller.CONTROL
        if re.search(r"\btower\b", tail):
            return Controller.TOWER
        if re.search(r"\bground\b", tail):
            return Controller.GROUND
        return None

    def _requested_channel_agency(self, low: str) -> Controller | None:
        """Resolve an explicitly requested preset channel to its agency."""
        match = re.search(rf"\bchannel\s*({_CHANNEL_NUMBER})\b", low)
        if not match:
            return None
        spoken = match.group(1)
        channel = _NUMBER_WORDS.get(spoken, spoken)
        channels = getattr(self.airfield, "channels", None) or {}
        for agency, configured_channel in channels.items():
            if str(configured_channel).strip() == channel:
                try:
                    return Controller(agency)
                except ValueError:
                    continue
        return None

    def _next_agency(self, pilot: PilotState,
                     controller: Controller) -> Controller:
        """The SOP "next" agency when a pilot asks to move without naming one."""
        if controller == Controller.TOWER and pilot.phase == Phase.TAKEOFF:
            return Controller.CONTROL
        if controller == Controller.CONTROL:
            if pilot.phase in (Phase.INBOUND, Phase.LANDING):
                return Controller.TOWER
            if pilot.phase == Phase.AIRBORNE:
                return Controller.STINGRAY
        if controller == Controller.STINGRAY:
            return Controller.CONTROL
        if controller == Controller.GROUND and pilot.phase in (
                Phase.HOLDING, Phase.TAXI):
            return Controller.TOWER
        if controller == Controller.TOWER and pilot.phase in (
                Phase.LANDING, Phase.TAXI):
            return Controller.GROUND
        return controller

    def _still_with_stingray(self, pilot: PilotState, low: str) -> None:
        """Whoever talks to Stingray has not gone to Control.

        An old push they did not follow must not stand in the way of the one
        after their RTB (debrief 2026-12-25). Reading it back is no such call.
        """
        if (pilot.pending_handoff_to == Controller.CONTROL.value
                and not pilot.rtb_requested
                and self.callsigns.strip(low).strip(" ,.")
                and not re.search(
                    r"\b(?:control|channel|button|preset|push\w*|switch\w*|"
                    r"copy|copies|roger|wilco|eight|8)\b(?!\s+(?:for|miles))",
                    self.callsigns.strip(low))):
            pilot.pending_handoff_to = ""
            pilot.requested_handoff_to = ""

    def _still_here(self, callsign: str, pilot: PilotState,
                    controller: Controller, low: str, reply: str,
                    push: str, phase: Phase) -> str:
        """The answer to a pilot who was sent to `push` but talks here.

        A pilot is on the frequency we hear them on, so they missed the push
        or have not followed it: give it again, after the answer if there was
        one. `phase` is where the flight was before this call.
        """
        if (push == controller.value or pilot.pending_handoff_to != push
                or _PUSH_RE.search(reply) or " on channel " in reply):
            return reply
        if pilot.phase != phase:
            # The call moved the flight on, so the old push is history.
            pilot.pending_handoff_to = ""
            return reply
        target = Controller(push)
        again = self._say("contact_agency", callsign,
                          agency=self._agency(controller),
                          target=self._agency(target),
                          target_channel=self._channel_for(target))
        agency = re.escape(self._agency(controller))
        if self._unparsed_say_again:
            self._unparsed_say_again = False
            body = self.callsigns.strip(low)
            if (re.search(rf"\b{re.escape(self._agency(target).lower())}\b", body)
                    and self._agency(controller).lower() not in body
                    and len(body.split()) <= 6):
                return ""  # a mangled readback of the push
            return again
        if re.fullmatch(rf"[^,]+, {agency}(?:, roger)?\.", reply):
            return again
        if re.search(r"\b(?:negative|confirm|say again|say|unable|welcome|"
                     r"good day|suggests|read back|emergency|cleared|turn|climb|"
                     r"descend)\b", reply, re.I):
            return reply
        return f"{reply} C{again.split(', c', 1)[1]}"

    def _enter_agency(self, pilot: PilotState, target: Controller) -> None:
        """Set the phase to match the agency the pilot is moving to.

        Without this the new agency would treat them as if they had never left
        (e.g. a pilot who self-moves to Control would not be seen as inbound).
        """
        if target == Controller.STINGRAY:
            pilot.phase = Phase.STINGRAY
            pilot.rtb_requested = False
            pilot.rtb_control_handoff_announced = False
            pilot.rtb_control_handoff_not_before = 0.0
        elif target == Controller.CONTROL:
            # A departure moving from Tower to Control stays in the departure
            # flow. An arrival that returns to Control after a Tower check-in
            # stays in Landing, so it is sent back to Tower instead of being
            # given a fresh join. Stingray RTB and other arrivals begin inbound.
            if pilot.phase in (Phase.TAKEOFF, Phase.AIRBORNE):
                pilot.phase = Phase.AIRBORNE
            elif pilot.phase != Phase.LANDING:
                pilot.phase = Phase.INBOUND
            pilot.cleared_inbound = False
        elif target == Controller.TOWER:
            if pilot.phase in (Phase.IDLE, Phase.CLEARANCE, Phase.TAXI):
                pilot.phase = Phase.HOLDING
            elif pilot.phase in (Phase.AIRBORNE, Phase.STINGRAY,
                                 Phase.INBOUND, Phase.LANDING):
                # An airborne pilot who self-moves to Tower is arriving, not
                # departing: without this the phase stayed Airborne/Stingray and
                # Tower did not recognise them as an arrival (the "fastnade"
                # report — a pilot who moved to Tower could not get a landing).
                pilot.phase = Phase.INBOUND
        elif target == Controller.GROUND:
            if pilot.phase in (Phase.LANDING, Phase.INBOUND):
                pilot.phase = Phase.TAXI
            elif pilot.phase in (Phase.AIRBORNE, Phase.STINGRAY):
                # Same for Ground: an airborne pilot asking for Ground wants
                # ground handling, so treat them as taxiing rather than leaving
                # them in an airborne phase Ground has no handler for.
                pilot.phase = Phase.TAXI

    def _channel_for(self, controller: Controller) -> str:
        """The preset channel number for an agency (from airspace.json)."""
        channels = getattr(self.airfield, "channels", None) or {}
        return str(channels.get(controller.value, ""))

    def _trainer(self, callsign: str, pilot: PilotState, low: str,
                 controller: Controller,
                 track: AircraftTrack | None = None) -> str:
        """Handle a "trainer, ..." command (trainer aid, any frequency).

        Currently: "trainer, info on|off" writes state changes to this
        pilot's DCS mission log; bare "trainer, info" requests one snapshot;
        "trainer, echo on|off" toggles the transcript;
        "trainer, volume X" sets the GLOBAL TTS volume;
        "trainer, coach mode|casual mode" sets the GLOBAL trainer mode.
        Unknown trainer commands get a short usage hint.
        """
        agency = self._agency(controller)
        if re.search(r"\b(help|assist|what do i do|what now|remind me)\b", low):
            return self._help(callsign, pilot, controller, track)
        if re.search(r"\binfo(?:rmation)?\b", low):
            if re.search(r"\b(off|stop|disable)\b", low):
                pilot.trainer_state_info = False
                pilot.last_trainer_state_info = ""
                pilot.pending_trainer_info = "ATC state info off."
            elif re.search(r"\b(on|start|enable)\b", low):
                pilot.trainer_state_info = True
                pilot.last_trainer_state_info = ""
            else:
                # Keep bare `trainer, info` useful as a one-time snapshot.
                pilot.pending_trainer_info = self._trainer_info(callsign, pilot)
            return ""
        if re.search(r"\becho\b", low):
            if re.search(r"\b(off|stop|disable|no)\b", low):
                pilot.mission_radio_log = False
                return self._say("trainer_echo_off", callsign, agency=agency)
            if re.search(r"\b(on|start|enable|yes)\b", low):
                pilot.mission_radio_log = True
                return self._say("trainer_echo_on", callsign, agency=agency)
        if re.search(r"\bvolume\b", low):
            match = re.search(r"\bvolume\b\s*(?:to\s*)?(\d+(?:\.\d+)?)", low)
            if match:
                self.tx_volume = max(0.0, min(1.0, float(match.group(1))))
                return self._say("trainer_volume", callsign, agency=agency,
                                 volume=f"{self.tx_volume:.2f}")
        if re.search(r"\b(coach|teaching)\b", low):
            self.mode = "coach"
            return self._say("trainer_mode_coach", callsign, agency=agency)
        if re.search(r"\bcasual\b", low):
            self.mode = "casual"
            return self._say("trainer_mode_casual", callsign, agency=agency)
        return self._say("trainer_unknown", callsign, agency=agency)

    @staticmethod
    def _trainer_info(callsign: str, pilot: PilotState) -> str:
        """Build a compact private summary for the active agency only."""
        active_agency = (pilot.pending_handoff_to or pilot.checked_in_at
                         or pilot.last_controller).lower()
        checked_in = pilot.checked_in_at or "—"
        handoff = pilot.pending_handoff_to or "—"
        lines = [
            f"ATC {callsign} | phase={pilot.phase.value} | "
            f"checked in={checked_in} | handoff={handoff}"
        ]
        if active_agency not in {"ground", "tower", "control", "stingray"}:
            lines.append("Active agency: none")
            return "\n".join(lines)

        agency = active_agency.capitalize()
        substates: list[str] = []
        details: list[str] = []
        if pilot.readback_pending:
            substates.append("readback pending")
            if pilot.last_clearance:
                details.append(f"clearance=\"{pilot.last_clearance}\"")
        elif pilot.last_readback:
            details.append("readback=complete")

        if agency == "Ground":
            if pilot.ground_info_readback_required:
                substates.append("runway/QNH readback")
            if pilot.pending_ground_clearance:
                details.append("clearance=queued")
            if pilot.ground_information_complete:
                details.append("information=complete")
            if pilot.parking_cleared:
                substates.append("parking clearance issued")
            if pilot.phase == Phase.CLEARANCE and not pilot.readback_pending:
                substates.append("clearance readback complete")
                details.append("next=request taxi")
            elif pilot.phase == Phase.TAXI and not pilot.parking_cleared:
                substates.append("taxi")
                if not pilot.readback_pending:
                    details.append("next=report holding short")
        elif agency == "Tower":
            if pilot.phase == Phase.HOLDING:
                substates.append("ready for departure")
                details.append("expected=ready for departure")
            if pilot.exit_gate:
                details.append(f"exit={pilot.exit_gate}")
            if pilot.lineup_readback:
                substates.append("line-up readback received")
            if pilot.awaiting_takeoff:
                substates.append("takeoff clearance waiting")
            if pilot.break_cleared:
                substates.append("break cleared")
            if pilot.cleared_landing:
                substates.append("landing clearance issued")
            if pilot.pattern_flown:
                details.append("pattern_flown=True")
            if pilot.radar_pattern_seen:
                details.append("radar_pattern_seen=True")
        elif agency == "Control":
            if pilot.control_checkin_received:
                details.append("check-in=received")
            if pilot.climb_issued:
                substates.append("climb issued")
                details.append(f"Angels={pilot.departure_climb_angels}")
            if pilot.descend_issued:
                substates.append("descent issued")
            if pilot.descend_intermediate:
                details.append("intermediate_descent=True")
            if pilot.entry_gate:
                details.append(f"entry={pilot.entry_gate}")
            if pilot.arrival_join_issued:
                details.append(
                    f"join={pilot.arrival_join_turn} {pilot.arrival_join_heading}".strip())
            if pilot.tower_handoff_announced:
                details.append("Tower handoff=sent")
        else:  # Stingray
            if pilot.stingray_radar_contact_confirmed:
                substates.append("radar contact")
                details.append("radar contact=yes")
            else:
                details.append("radar contact=no")
            if pilot.stingray_bullseye_failures:
                details.append(f"bullseye attempts={pilot.stingray_bullseye_failures}")
            if pilot.rtb_requested:
                substates.append("RTB requested")
            if pilot.stingray_training_tasks:
                task = pilot.stingray_training_tasks[-1]
                status = ("complete" if task.get("completed") else
                          "cancelled" if task.get("abandoned") else "active")
                readback = ("complete" if task.get("readback_complete")
                            else "pending")
                target = (
                    f"Bulls {task.get('bearing', '?')} for "
                    f"{task.get('range', '?')}; Angels {task.get('angels', '?')}")
                details.append(
                    f"task={status}; {target}; readback={readback}")

        if not substates:
            substates.append(pilot.phase.value)
        if not details:
            details.append("—")
        lines.append(
            f"{agency} [{pilot.phase.value}, {', '.join(substates)}]* : "
            f"{'; '.join(details)}")
        return "\n".join(lines)

    def take_changed_trainer_info(self, callsign: str) -> str:
        """Return a private state summary only when its generated text changes."""
        pilot = self.pilots.get(callsign or "")
        if pilot is None or not pilot.trainer_state_info:
            return ""
        report = self._trainer_info(callsign, pilot)
        if report == pilot.last_trainer_state_info:
            return ""
        pilot.last_trainer_state_info = report
        return report

    def take_trainer_info(self, callsign: str) -> str:
        """Take and clear a one-shot `trainer, info` mission-log report."""
        pilot = self.pilots.get(callsign or "")
        if pilot is None:
            return ""
        report, pilot.pending_trainer_info = pilot.pending_trainer_info, ""
        return report

    def mission_radio_log_enabled(self, callsign: str) -> bool:
        """Internal mission-log destination toggled by the existing echo aid."""
        pilot = self.pilots.get(callsign)
        return bool(pilot and pilot.mission_radio_log)

    def take_coach(self, callsign: str) -> str:
        """Take and clear the pending wording-coach note (one-shot).

        Called by the controller worker after `handle`; the note is then
        delivered as a direct in-game message to that pilot. "" = nothing
        pending (casual mode, a proper call, or no such pilot).
        """
        pilot = self.pilots.get(callsign or "")
        if pilot is None:
            return ""
        note, pilot.pending_coach = pilot.pending_coach, ""
        return note

    def _reset(self, callsign: str, pilot: PilotState,
               controller: Controller) -> str:
        """Full reset to the default state (trainer escape hatch)."""
        pilot.phase = Phase.IDLE
        pilot.cleared_inbound = False
        pilot.cleared_landing = False
        pilot.landing_clearance_readback_received = False
        pilot.break_cleared = False
        pilot.pattern_flown = False
        pilot.radar_pattern_seen = False
        pilot.go_around_issued = False
        pilot.go_around_circuit = False
        self._forget_touch_and_go(pilot)
        pilot.descend_issued = False
        pilot.descend_intermediate = False
        pilot.descend_step_ft = 0
        pilot.climb_issued = False
        pilot.departure_climb_angels = None
        pilot.control_checkin_received = False
        pilot.stingray_handoff_announced = False
        pilot.stingray_radar_contact_confirmed = False
        self._abandon_stingray_training_task(pilot)
        pilot.departure_handoff_gate = ""
        pilot.departure_handoff_zone_seen = False
        pilot.exit_gate = ""
        pilot.requested_exit = ""
        pilot.entry_gate = ""
        pilot.arrival_join_issued = False
        pilot.arrival_join_heading = ""
        pilot.arrival_join_turn = ""
        pilot.arrival_join_readback_complete = False
        pilot.arrival_join_readback_fails = 0
        pilot.arrival_join_readback_timed_out = False
        pilot.vector_heading = ""
        pilot.vector_runway = ""
        pilot.arrival_previous_range_nm = None
        pilot.arrival_previous_bearing_deg = None
        pilot.arrival_previous_gate_range_nm = None
        pilot.readback_fails = 0
        self._discard_clearance(pilot)
        pilot.parking_cleared = False
        pilot.ground_checkin_seen = False
        pilot.ground_information_complete = False
        pilot.ground_info_readback_required = False
        pilot.pending_ground_clearance = False
        pilot.ground_runway_readback_fails = 0
        pilot.info_issued = False
        pilot.awaiting_takeoff = False
        pilot.awaiting_landing = False
        pilot.takeoff_ready_announced = False
        pilot.landing_ready_announced = False
        pilot.lineup_readback = False
        pilot.descend_readback = False
        pilot.landing_handoff_announced = False
        pilot.landing_exit_instruction_announced = False
        pilot.landing_exit_readback_feedback_sent = False
        pilot.landing_rollout_seen = False
        pilot.landing_runway = ""
        pilot.landing_exit_side = ""
        pilot.rtb_requested = False
        pilot.rtb_control_handoff_announced = False
        pilot.rtb_control_handoff_not_before = 0.0
        pilot.tower_handoff_announced = False
        pilot.pending_handoff_to = ""
        pilot.requested_handoff_to = ""
        pilot.with_tanker = ""
        pilot.pending_coach = ""
        pilot.pending_trainer_info = ""
        if controller == Controller.GROUND:
            return self._say("state_reset_ground", callsign,
                             agency=self.ground_short)
        return self._say("state_reset", callsign,
                         agency=self._agency(controller))

    def _cancel(self, callsign: str, pilot: PilotState,
                controller: Controller) -> str:
        """Cancel the current clearance and step back one phase.

        The ATC phrase is "cancel"; "abort" is accepted as a pilot synonym. A
        bare "disregard" is ambiguous and is clarified instead of cancelled. This is the "I want to undo that" call: a pilot who lined
        up but wants to go back to holding short, or who is on final and wants to
        go around.
        """
        back = {
            Phase.CLEARANCE: Phase.IDLE,
            Phase.TAXI: Phase.IDLE,
            Phase.HOLDING: Phase.TAXI,
            Phase.LINEUP: Phase.HOLDING,
            Phase.TAKEOFF: Phase.HOLDING,
            Phase.AIRBORNE: Phase.AIRBORNE,
            Phase.INBOUND: Phase.AIRBORNE,
            Phase.LANDING: Phase.INBOUND,
        }.get(pilot.phase, Phase.IDLE)
        pilot.phase = back
        pilot.cleared_landing = False
        pilot.landing_clearance_readback_received = False
        pilot.break_cleared = False
        pilot.pattern_flown = False
        pilot.radar_pattern_seen = False
        pilot.go_around_circuit = False
        self._forget_touch_and_go(pilot)
        pilot.descend_issued = False
        pilot.descend_intermediate = False
        pilot.descend_step_ft = 0
        pilot.awaiting_takeoff = False
        pilot.awaiting_landing = False
        pilot.lineup_readback = False
        pilot.descend_readback = False
        pilot.landing_handoff_announced = False
        pilot.landing_exit_instruction_announced = False
        pilot.landing_exit_readback_feedback_sent = False
        pilot.landing_rollout_seen = False
        pilot.landing_runway = ""
        pilot.landing_exit_side = ""
        self._discard_clearance(pilot)
        return self._say("cancel_ack", callsign,
                         agency=self._agency(controller))

    # ---------- Ground ----------

    def _issue_ground_departure_clearance(
            self, callsign: str, pilot: PilotState,
            traffic: list | None) -> str:
        """Issue the queued or newly requested Ground departure clearance."""
        pilot.phase = Phase.CLEARANCE
        pilot.info_issued = False
        pilot.ground_info_readback_required = False
        # Honour the exit the pilot asked for when it suits the runway in use;
        # otherwise assign one as usual.
        valid = (self.airfield.departure_gates(self.runway)
                 if self.airfield is not None else [])
        gate = (pilot.requested_exit if pilot.requested_exit in valid
                else self._pick_exit_gate(traffic))
        refused = pilot.requested_exit if pilot.requested_exit != gate else ""
        pilot.requested_exit = ""
        pilot.exit_gate = gate
        turn = "right"
        if self.airfield is not None:
            turn = self.airfield.exit_turn(gate, self.runway)
        key = "departure_exit" if turn else "departure_exit_straight"
        reply = self._say(key, callsign, gate=self._exit_label(gate),
                          turn=turn)
        if self._high_exit(gate):
            reply += " " + self._say("departure_terrain", callsign)
        # A new clearance starts a fresh readback check: a miss flagged on the
        # previous clearance must not affect this one.
        pilot.readback_fails = 0
        pilot.last_clearance = reply
        if refused:
            return reply.replace(
                ", after departure", f", unable {self._exit_label(refused)}, "
                "after departure", 1)
        return reply

    def _spoken_exit(self, low: str) -> str:
        """The exit a departing pilot names: "exit north", "a north exit",
        "departure to the north"; empty if none."""
        if not self.gates:
            return ""
        gates = "|".join(sorted((re.escape(g.lower()) for g in self.gates),
                                key=len, reverse=True))
        match = (re.search(rf"\bexit(?:ing)?\s+(?:(?:to|via|through|the|out)\s+)*"
                           rf"({gates})(?:ern|bound)?\b", low)
                 or re.search(rf"(?<!ramp )(?<!entry )\b({gates})(?:ern|erly|"
                              r"bound)?\s+(?:exit|departure)\b", low)
                 or re.search(r"\b(?:depart\w*|leav(?:e|ing)|head(?:ed|ing)(?: out)?|"
                              r"go(?:ing)?(?: out)?)\s+(?:(?:to|via|through|the|"
                              rf"towards?)\s+)*({gates})(?:ern|bound)?\b", low))
        return match.group(1).title() if match else ""

    def _change_exit(self, callsign: str, pilot: PilotState, low: str,
                     controller: Controller,
                     track: AircraftTrack | None) -> str | None:
        """Another exit, asked for after the clearance: given if the runway
        allows it. None if the call is not such a request."""
        if (controller == Controller.TOWER and pilot.phase == Phase.HOLDING
                and pilot.exit_gate and re.fullmatch(
                    rf"\W*(?:roger\W+)?exit {pilot.exit_gate.lower()}\W*"
                    r"(?:approved|copied)?\W*", self.callsigns.strip(low))):
            return ""  # the readback of the exit Tower just approved
        if (self.airfield is None or not pilot.exit_gate
                or not _EXIT_CHANGE_RE.search(low)
                or _EXIT_READBACK_RE.search(low)):
            return None
        on_ground = (controller == Controller.GROUND
                     and pilot.phase in (Phase.CLEARANCE, Phase.TAXI))
        on_tower = (controller == Controller.TOWER
                    and pilot.phase == Phase.HOLDING
                    and (track is None or self._on_the_ground(track)))
        if not (on_ground or on_tower):
            return None
        # "Unable exit west, request exit north" names the wanted one last.
        wanted = self._spoken_exit(re.sub(
            r"\b(?:unable|not|instead of|negative)\s+(?:the\s+)?exit\s+\w+", " ",
            low))
        if not wanted:
            return None
        if wanted not in self.airfield.departure_gates(self.runway):
            return self._say(
                "answer", callsign, agency=self._agency(controller),
                answer=f"unable {self._exit_label(wanted)}, runway "
                       f"{self.runway} in use, "
                       f"{self._exit_label(pilot.exit_gate)} as cleared")
        if on_tower:
            pilot.exit_gate = wanted
            return self._say(
                "answer", callsign, agency=self._agency(controller),
                answer=f"{self._exit_label(wanted)} approved")
        phase = pilot.phase
        pilot.requested_exit = wanted
        reply = self._issue_ground_departure_clearance(callsign, pilot, None)
        pilot.phase = phase
        return reply

    def _handle_ground(self, callsign: str, pilot: PilotState,
                       low: str, track: AircraftTrack | None,
                       traffic: list | None = None) -> str | None:
        # A new flight from the ramp without a new spawn. The previous one
        # ended in Taxi, so an introduction there starts from the beginning.
        if (pilot.phase == Phase.TAXI
                and re.search(r"\b(?:ramp|apron|parking|hangars?)\b", low)
                and _AIRCRAFT_INTRO_RE.search(low)
                and (pilot.parking_cleared or _ATIS_LETTER_RE.search(low))
                and not re.search(r"\b(?:request\w*|clear\w*|taxi\w*|via|"
                                  r"vacated|off|holding|report\w*)\b", low)
                and (track is None or self._on_the_ground(track))):
            self._reset(callsign, pilot, Controller.GROUND)
        # If the bridge could not identify the ramp on spawn (for example a
        # dynamic slot), capture it on the first Ground exchange while the
        # aircraft is still parked. Do not replace it later in the sortie.
        if (not pilot.origin_ramp and pilot.phase == Phase.IDLE
                and track is not None and self.airfield is not None):
            spoken_ramp = self._spoken_parking(low)
            pilot.origin_ramp = (spoken_ramp or
                self.airfield.nearest_parking_area(
                    track.lat, track.lon, max_distance_nm=0.75) or "")
        # Remember an exit the pilot asks for before the clearance is issued:
        # "intention to leave exit north", "ready to copy clearance, exit north".
        if pilot.phase == Phase.IDLE:
            wanted = self._spoken_exit(low)
            if wanted and _EXIT_WISH_RE.search(low):
                pilot.requested_exit = wanted
        # A handed-off pilot still on Ground ("Kutaisi Tower, ready to takeoff"
        # landed on Ground's frequency — the pilot dialled the wrong channel).
        # Re-issue the handoff instead of "say again"; any Ground-freq call in
        # the Holding phase is a wrong frequency by definition (Ground has
        # already told them to contact Tower).
        # Going back to parking is possible from the hold point too.
        to_parking = re.search(
            r"\b(?:request\w*|need|want|like)\b.*\b(?:parking|to (?:the )?ramp)\b",
            low) is not None
        if pilot.phase == Phase.HOLDING and not to_parking:
            return self._say("contact_tower", callsign)
        if (pilot.phase in (Phase.CLEARANCE, Phase.TAXI)
                and not pilot.readback_pending
                and re.search(r"\b(cleared|clear taxi|after departure|via)\b",
                              low)
                and not re.search(r"\b(holding short|vacated|vacating)\b",
                                  low)):
            # This sounds like a replay of a readback, but no readback is
            # currently due. Do not check it against an old clearance or fall
            # through to the generic check-in/weather flow.
            return ""
        # Readback of the runway-in-use/QNH info ("25 in use, QNH 2992") ->
        # "readback correct, advise when ready for clearance". Without this the
        # line has no trigger (none of {information, taxi, clearance}) and the
        # pilot gets "say again", stalling the flow at the very first exchange.
        if pilot.phase == Phase.IDLE and pilot.info_issued and re.search(
                r"\b(runway|in use|qnh|q\.?n\.?h\.?)\b", low):
            spoken = self._number_candidates(
                self.callsigns.strip(low), spoken=True)
            if not self._number_matches(self.runway, spoken):
                pilot.ground_runway_readback_fails += 1
                if (pilot.ground_runway_readback_fails
                        > self.readback_retries):
                    # Do not trap training in an endless readback loop. State
                    # the correct information once more, then release the
                    # information step without claiming the readback was right.
                    pilot.info_issued = False
                    pilot.ground_info_readback_required = False
                    pilot.ground_runway_readback_fails = 0
                    pilot.readback_pending = False
                    final = self._say("ground_info_final_continue", callsign)
                    if pilot.pending_ground_clearance:
                        pilot.pending_ground_clearance = False
                        clearance = self._issue_ground_departure_clearance(
                            callsign, pilot, traffic)
                        return f"{final} {clearance}"
                    return final
                # First wrong/missing runway: correct it and allow one retry.
                if (re.search(r"\b(?:runway|in use)\b", low)
                        and spoken):
                    return self._say("ground_info_runway_correction",
                                     callsign)
                return self._readback_failure_reply(
                    callsign, "runway", Controller.GROUND,
                    pilot.ground_runway_readback_fails)
            pilot.info_issued = False
            pilot.ground_info_readback_required = False
            pilot.readback_pending = False
            pilot.ground_runway_readback_fails = 0
            if pilot.pending_ground_clearance:
                pilot.pending_ground_clearance = False
                return self._issue_ground_departure_clearance(
                    callsign, pilot, traffic)
            return self._say("ground_info_readback", callsign)
        # Readback of the departure clearance ("after departure turn right Exit
        # North, 1500 ft or below") -> "readback correct". The pilot may read
        # back the gate name ("Northwest") without saying "Exit", so also accept
        # a configured gate name (the STT often drops the "Exit" prefix).
        if pilot.readback_pending and pilot.phase == Phase.CLEARANCE and (
                re.search(r"\b(after departure|turn|exit|1500|or below|below)\b",
                          low)
                or any(re.search(rf"\b{re.escape(gate.lower())}\b", low)
                       for gate in self.gates)):
            # Verify the readback against the clearance actually issued (kept in
            # last_clearance), then confirm — flagging a miss, never blocking.
            #
            # DELIBERATE DEVIATION from the Master Arms SOP (decided 2026-12-25):
            # the wiki shows no ATC line after this readback. We say "readback
            # correct" because it is a long clearance with several items, pilots
            # were left wondering whether ATC heard them, and it is always fine
            # for ATC to say so. We train pilots here, not controllers.
            return self._check_readback(callsign, pilot, low,
                                        pilot.last_clearance or pilot.last_reply,
                                        Controller.GROUND,
                                        ok_key="departure_readback")
        # "Ready to copy", or only "ready": for what comes next.
        body = self.callsigns.strip(low).strip(" .,!")
        body = re.sub(r"\bready copy$", "ready to copy", body)
        if re.search(r"\bready to copy$", body) or (
                re.fullmatch(r"(?:ground\W+)?(?:i am |we are |i'm |we're )?ready",
                             body)
                and pilot.phase == Phase.IDLE and not pilot.info_issued):
            low = body + " clearance" if "copy" in body else "ready for clearance"
        elif (pilot.phase == Phase.CLEARANCE and not pilot.readback_pending
                and re.fullmatch(r"(?:ground\W+)?(?:i am |we are |i'm |we're )?"
                                 r"ready", body)):
            low = "request taxi"
        # A clearance *request*: "ready to copy clearance", "request clearance",
        # "requesting IFR". Distinguished from a *readback* (handled above) by
        # the request verb, so "cleared taxi" / "request taxi" no longer fall in
        # here and get a fresh departure clearance by mistake. A call that is
        # about *taxi* clearance ("request taxi clearance") is left to the taxi
        # handler below, which answers with the taxi clearance.
        # "Request clear": the end of the word was lost in the transmission.
        low = re.sub(r"\b(request(?:ing)?) clear\W*$", r"\1 clearance", low)
        if re.search(r"\b(request(?:ing)?|ask(?:ing)? for|ready to copy|"
                     r"ready for|like|need|want|copy)\b[^.]*\b"
                     r"(clearance|ifr|clearance delivery)\b", low) \
                and not re.search(r"\btaxi", low):
            if re.search(
                    r"\b(?:information|info)\s+(?:[a-z]|alpha|bravo|"
                    r"charlie|delta|echo|foxtrot|golf|hotel|india|juliet|"
                    r"kilo|lima|mike|november|oscar|papa|quebec|romeo|"
                    r"sierra|tango|uniform|victor|whiskey|x-ray|yankee|"
                    r"zulu)\b", low, re.IGNORECASE):
                pilot.ground_information_complete = True
            if (pilot.phase == Phase.IDLE
                    and pilot.ground_info_readback_required
                    and pilot.info_issued):
                # Ground already supplied runway/QNH during check-in, but the
                # pilot is trying to move on before reading that information.
                # Hold the clearance request and require one runway readback.
                pilot.pending_ground_clearance = True
                return self._say("ground_info_readback_prompt", callsign)
            if (pilot.phase == Phase.IDLE and pilot.ground_checkin_seen
                    and not pilot.ground_information_complete):
                # A bare check-in is not proof that the pilot has the ATIS.
                # Give the weather, runway and QNH before issuing the
                # departure clearance. Keep this request pending so the pilot
                # can read back the information and continue without asking
                # for the same clearance twice.
                pilot.pending_ground_clearance = True
                pilot.info_issued = True
                pilot.ground_information_complete = True
                pilot.ground_info_readback_required = True
                pilot.ground_runway_readback_fails = 0
                return self._say("ground_info_weather", callsign)
            return self._issue_ground_departure_clearance(
                callsign, pilot, traffic)
        # Post-landing: a runway-vacated report is enough to receive a parking
        # taxi clearance. A pilot may name a preferred ramp in the same call;
        # otherwise assign the nearest configured ramp. Also accept a separate
        # taxi request for trainers following the longer kneeboard wording.
        # Must come before the taxi readback, which also matches "taxi".
        # Guarded by `parking_cleared`: the readback ("cleared taxi to ramp
        # north") contains "to ramp" and would otherwise re-issue the clearance
        # forever.
        vacated_report = re.search(
            r"\b(vacated|clear of the runway|off the runway|"
            r"runway vacated|clear of runway|rolling off|rolling out|"
            r"vacating|exiting (?:to the )?(?:left|right|runway)|"
            r"(?<!take )off runway)\b", low)
        # Straight after landing, "requesting taxi" means to parking. Only a
        # pilot who names the runway or a departure wants to go out again.
        just_landed = (pilot.landing_handoff_announced
                       and not pilot.parking_cleared)
        taxi_request = (just_landed and re.search(
            r"\brequest(?:ing)?\s+taxi\b", low) and not re.search(
                r"\b(?:runway|depart\w*|hold\w*)\b", low)) or re.search(
            r"\b(taxi to parking|to parking|to the ramp|to ramp|"
            r"taxi to the ramp|request(?:ing)?\s+(?:parking|"
            r"taxi\s+to\s+(?:parking|the ramp)))\b", low)
        requested_parking = self._spoken_parking(low)
        # A request cue and a ramp name must be connected by ramp/taxi intent.
        # Do not combine unrelated words across a sentence: e.g. "I want to
        # report an F-16 on Ramp South" is an observation, not a taxi request.
        named_ramp_intent = re.search(
            r"\b(?:request(?:ing)?|ask(?:ing)? for|prefer|want|need|"
            r"could we|can we|may we)\b"
            r"(?:\s+(?:to|the|a|for|taxi|taxiing|park|parking|go|head|"
            r"return|proceed|switch|change|at|in)){0,6}"
            r"\s+\b(?:ramp|apron)\b", low)
        named_ramp_request = (requested_parking is not None
                              and named_ramp_intent is not None)
        amended_ramp_request = (pilot.parking_cleared
                                and named_ramp_request)
        postlanding_vacated = bool(vacated_report and
                                   pilot.landing_handoff_announced)
        if ((not pilot.parking_cleared and
             (postlanding_vacated or taxi_request or named_ramp_request))
                or amended_ramp_request or to_parking):
            pilot.phase = Phase.TAXI
            pilot.parking_cleared = True
            parking = requested_parking or pilot.origin_ramp or None
            if parking is None and track is not None and self.airfield is not None:
                parking = self.airfield.nearest_parking_area(track.lat, track.lon)
            route = None
            if self.airfield is not None:
                lat = track.lat if track is not None else None
                lon = track.lon if track is not None else None
                route = self.airfield.parking_route(lat, lon, parking)
            reply = self._say("taxi_parking", callsign,
                              parking=parking or "the ramp",
                              taxi_route=route or "Whiskey")
            # Remember this clearance so the pilot's readback is checked against
            # it — not the previous (departure) taxi clearance, which named a
            # runway and would make a correct parking readback look incomplete.
            # A new clearance starts a fresh readback check: a miss
            # flagged on the *previous* clearance must not make the first
            # correct readback of this one look like a correction.
            pilot.readback_fails = 0
            pilot.last_clearance = reply
            return reply
        # A combined taxi readback + holding-short report is common and its
        # clauses may arrive in either order. Validate the live position first
        # (a claimed hold-short while still on the ramp is not accepted), then
        # check the clearance and hand off to Tower in the same exchange.
        holding_short_report = bool(
            re.search(r"\bholding short\b", low)
            or (not pilot.readback_pending and not pilot.parking_cleared
                and _AT_RUNWAY_RE.search(low)))
        hold_short_readback = bool(re.search(r"\bhold short\b", low))
        # The taxi clearance read back once more, after it was accepted.
        if (pilot.phase == Phase.TAXI and not pilot.readback_pending
                and hold_short_readback and not holding_short_report
                and re.search(r"\btaxi\b", low)
                and "taxi" in pilot.last_clearance
                and self._readback_item(low, pilot.last_clearance) is None):
            return ""
        if (pilot.phase == Phase.TAXI
                and (holding_short_report
                     or (hold_short_readback and not pilot.readback_pending))):
            if (track is not None and self.airfield is not None
                    and not self.airfield.is_holding_short(
                        track.lat, track.lon)):
                challenge = self._challenge(callsign, self.ground_short,
                                            track)
                route = (self.airfield.taxi_route(
                    track.lat, track.lon, self.runway)
                    if self.airfield is not None else None)
                instruction = self._say(
                    "ground_continue_taxi", callsign,
                    taxi_route=route or "Sierra Echo")
                # Keep TAXI/readback state: the pilot still needs to reach the
                # hold point and report again. The explicit instruction makes
                # the next action clear after the position challenge.
                return f"{challenge} {instruction}"
            readback_reply = ""
            if pilot.readback_pending and re.search(
                    r"\b(clear|cleared|copy|roger|via|taxi)\b", low):
                readback_reply = self._check_readback(
                    callsign, pilot, low,
                    pilot.last_clearance or pilot.last_reply,
                    Controller.GROUND)
            pilot.phase = Phase.HOLDING
            handoff = self._say("contact_tower", callsign)
            return f"{readback_reply} {handoff}".strip()

        # Once taxi clearance has been issued, a ramp/apron report is not a new
        # check-in. Keep the pilot in the current taxi step and restate the
        # route; do not send the initial weather/runway information again.
        if (pilot.phase == Phase.TAXI
                and re.search(r"\b(ramp|apron|parking)\b", low)
                and not re.search(r"\b(request|taxi to|park at)\b", low)
                and not (pilot.parking_cleared and pilot.readback_pending)):
            route = (self.airfield.taxi_route(
                track.lat, track.lon, self.runway)
                if track is not None and self.airfield is not None else None)
            return self._say("ground_taxi_position", callsign,
                             taxi_route=route or "Sierra Echo")

        # Runway/QNH information belongs to the initial Ground exchange. If it
        # arrives after taxi clearance, identify the active clearance instead
        # of grading it against the taxi-route readback.
        if (pilot.phase == Phase.TAXI
                and re.search(r"\b(qnh|q\.n\.h\.|in use)\b", low)
                and not re.search(r"\b(taxi|via|hold short|holding short)\b",
                                  low)):
            route = (self.airfield.taxi_route(
                track.lat, track.lon, self.runway)
                if track is not None and self.airfield is not None else None)
            return self._say("ground_taxi_clearance_reminder", callsign,
                             taxi_route=route or "Sierra Echo")

        # Readback of the taxi clearance ("cleared taxi Sierra Echo and hold
        # short runway 25") -> "readback correct". Require clearance-like words
        # rather than the word "taxi" alone, which can appear in an unrelated
        # comment and otherwise replays a stale readback error. A parking
        # readback may name only the ramp ("Ramp North, Alpha November") with
        # no keyword, so a named parking area also counts.
        if pilot.readback_pending and pilot.phase == Phase.TAXI and (
                re.search(r"\b(clear|cleared|copy|roger|via|"
                          r"hold short|runway)\b", low)
                or self._spoken_parking(low)) \
                and not re.search(r"\bholding\b", low):
            return self._check_readback(callsign, pilot, low,
                                        pilot.last_clearance or pilot.last_reply,
                                        Controller.GROUND)
        if (pilot.phase == Phase.CLEARANCE
                and _ROLL_TO_RUNWAY_RE.search(low)) or re.search(
                     r"\b(request(?:ing)?|asking for|like)\b.*\btaxi(?:ing)?\b"
                     r"|\btaxi(?:ing)?\b.*\b(startup|start up|start|runway)\b"
                     r"|\b(request(?:ing)?|ready)\b[^.]*\b(start(?:-?up)?|"
                     r"pushback|push back|engine start)\b"
                     r"|\bready\b[^.]*\btaxi(?:ing)?\b"
                     r"|\btaxi\b(?:\s*clearance)?\s*$",
                     low):
            pilot.phase = Phase.TAXI
            # Taxi route to the ACTIVE runway from the aircraft's ramp (routes
            # are configured per runway + ramp; DCS has no taxiway names).
            route = None
            if self.airfield is not None:
                lat = track.lat if track is not None else None
                lon = track.lon if track is not None else None
                route = self.airfield.taxi_route(lat, lon, self.runway,
                                                 pilot.origin_ramp)
            reply = self._say("taxi", callsign, taxi_route=route or "Sierra Echo")
            # A new clearance starts a fresh readback check: a miss
            # flagged on the *previous* clearance must not make the first
            # correct readback of this one look like a correction.
            pilot.readback_fails = 0
            pilot.last_clearance = reply
            return reply
        # A duplicate or out-of-context runway-vacated report is acknowledged.
        # The normal post-landing report was handled above with its taxi
        # clearance; both MA's "rolling off" and standard "vacated" are valid.
        if vacated_report:
            return self._say("roger", callsign, agency=self.ground_short)
        if re.search(r"\bhold(?:ing)? short\b", low) and pilot.phase == Phase.TAXI:
            # The combined report is handled above, including the case where
            # no clearance readback is due.
            pilot.phase = Phase.HOLDING
            return self._say("contact_tower", callsign)
        # Bare runup/hold-short follow-up: a pilot who got "say again" on a
        # readback may answer with just the missing item ("runway 07", 12:50:10
        # in the pancake debrief). If that item actually completes the previous
        # clearance, accept it instead of another "say again" that stalled the
        # flow and left the pilot re-asking.
        if (pilot.phase in (Phase.TAXI, Phase.CLEARANCE)
                and pilot.readback_fails > 0
                and self._completes_clearance(low, pilot)):
            pilot.readback_fails = 0
            return self._say("roger", callsign, agency=self.ground_short)

        # Initial check-in: "Ground, Adder11" -> "Adder11, Ground". A position/
        # formation report ("two-ship Hornets on Ramp South") gets the runway and
        # QNH. MA SOP: if the pilot did NOT listen to ATIS (no "with information
        # X"), Ground also reads out the weather ("weather is CAVOK. Wind 270,
        # 2 knots, Runway 25 in use, QNH 2992."); with the information letter the
        # call is just runway/QNH.
        if (pilot.phase == Phase.IDLE
                and re.search(r"\b(ramp|apron|parking|taxiway|ship|hornets?|vipers?|"
                              r"information|info)\b", low)):
            pilot.info_issued = True
            pilot.ground_runway_readback_fails = 0
            pilot.ground_checkin_seen = True
            pilot.ground_information_complete = True
            if re.search(r"\b(?:information|info)\b", low):
                pilot.ground_info_readback_required = False
                return self._say("ground_info", callsign)
            pilot.ground_info_readback_required = True
            return self._say("ground_info_weather", callsign)
        if re.search(r"\bground\b", low):
            if pilot.phase == Phase.IDLE:
                pilot.ground_checkin_seen = True
            return self._say("ground_ack", callsign)
        return None

    # ---------- Tower ----------

    def _handle_tower(self, callsign: str, pilot: PilotState, low: str,
                      track: AircraftTrack | None,
                      traffic: list | None = None,
                      speaker: str = "", *,
                      report_kind: str = "") -> str | None:
        # Turning back early. Tower keeps a flight that has not left the zone;
        # one already handed over gets its way home from Control.
        if (_RTB_INTENT_RE.search(low) and not _DECLINES_RETURN_RE.search(low)
                and (pilot.phase in (Phase.INBOUND, Phase.LANDING)
                     or self._airborne(pilot, track))):
            if pilot.phase == Phase.AIRBORNE:
                return self._say("contact_control", callsign)
            if pilot.go_around_circuit:
                return self._say("go_around_continue_circuit", callsign)
            if pilot.phase == Phase.TAKEOFF:
                pilot.phase = Phase.LANDING
                pilot.cleared_inbound = True
                return self._say("report_runway_in_sight", callsign)
            return self._say("roger", callsign, agency=self.tower_short)
        # Told off the runway, and on the way: they still need a clearance.
        if (pilot.incursion_warned or pilot.phase == Phase.HOLDING) and re.search(
                r"\b(?:vacat\w+|leaving|off|exiting|clear of) (?:the )?runway\b",
                low):
            pilot.phase = Phase.HOLDING
            return self._say("vacating_ack", callsign)
        # "ready for departure/takeoff" is unambiguous; a bare "ready" only
        # counts once Ground has advanced the phase (avoids false positives).
        # Master Arms: Tower answers with "line up and wait"; the takeoff
        # clearance follows the pilot's readback (see handle()).
        if re.search(r"\bready for departure\b|\bready for takeoff\b|\bready to go\b",
                     low):
            # An *arrival* never asks for departure — a pilot who does is on the
            # wrong call (or a mis-parse); guide them to the arrival report
            # instead of wrongly clearing a takeoff.
            if pilot.phase in (Phase.INBOUND, Phase.LANDING):
                return self._say("arrival_wrong_call", callsign)
            # Already cleared for takeoff: re-issue the clearance (idempotent)
            # rather than dropping the pilot back to Lineup.
            if pilot.phase == Phase.TAKEOFF:
                pilot.awaiting_takeoff = False
                return self._takeoff_clearance(callsign, pilot)
            # Already lined up and waiting: this "ready" call is the natural
            # trigger for the takeoff clearance (the pilot has done the line-up
            # and is telling us they are ready to go). Without this, a pilot who
            # reports ready again instead of reading back "line up and wait"
            # would be stuck in Lineup forever.
            if pilot.phase == Phase.LINEUP:
                # Already lined up: this "ready" call is the natural trigger for
                # the takeoff clearance. Still sequence against traffic, and
                # still wait until the aircraft is actually lined up.
                if self._runway_busy(traffic, exclude=speaker,
                                     flight=callsign):
                    pilot.awaiting_takeoff = True
                    pilot.takeoff_ready_announced = False
                    return self._say("hold_short_traffic", callsign)
                if not self._lined_up(track):
                    pilot.lineup_readback = True
                    return ""
                pilot.phase = Phase.TAKEOFF
                pilot.awaiting_takeoff = False
                return self._takeoff_clearance(callsign, pilot)
            # Cross-check: a pilot who says "ready for departure" but is not at
            # the runway gets challenged, and is NOT cleared to line up.
            if track is not None and self.airfield is not None \
                    and not self.airfield.is_holding_short(track.lat, track.lon):
                return self._challenge(callsign, self.tower_short, track)
            return self._line_up_or_hold(callsign, pilot, traffic, speaker)
        if re.search(r"\bready\b", low) and pilot.phase in (
                Phase.TAXI, Phase.HOLDING, Phase.CLEARANCE, Phase.LINEUP):
            if pilot.phase == Phase.LINEUP:
                # already lined up: a bare "ready" also clears takeoff
                if self._runway_busy(traffic, exclude=speaker,
                                     flight=callsign):
                    pilot.awaiting_takeoff = True
                    pilot.takeoff_ready_announced = False
                    return self._say("hold_short_traffic", callsign)
                if not self._lined_up(track):
                    pilot.lineup_readback = True
                    return ""
                pilot.phase = Phase.TAKEOFF
                pilot.awaiting_takeoff = False
                return self._takeoff_clearance(callsign, pilot)
            return self._line_up_or_hold(callsign, pilot, traffic, speaker)
        # Holding short report addressed to Tower (the pilot may switch frequency
        # before Ground hands them over, or simply repeat where they are). Tower
        # owns the runway, so answer the report rather than "say again" (debrief
        # 2026-10-22: "Tower, Epic 4, holding short runway 07" was rejected,
        # leaving the pilot at the hold point with no way to get a clearance).
        if pilot.phase in (Phase.TAXI, Phase.HOLDING) and re.search(
                r"\bhold(?:ing)? short\b", low):
            if track is not None and self.airfield is not None \
                    and not self.airfield.is_holding_short(track.lat, track.lon):
                return self._challenge(callsign, self.tower_short, track)
            return self._line_up_or_hold(callsign, pilot, traffic, speaker)
        # A go-around is a real state transition, not an optional pattern
        # status call. Acknowledge it and re-arm the next landing clearance.
        # In the arrival flow, a bare "airborne" / "wheels up" report means
        # the aircraft has gone around (or is continuing after a touch-and-go),
        # not that it is starting a normal departure. Keep it with Tower and
        # invalidate the previous landing clearance. Outside the arrival flow,
        # the same words continue through the normal departure handling below.
        if pilot.phase in (Phase.INBOUND, Phase.LANDING):
            low = self._circuit_words(low, pilot, track)
        explicit_go_around = re.search(
            r"\b(go(?:ing)? around|missed approach)\b", low)
        arrival_liftoff = (
            pilot.phase in (Phase.INBOUND, Phase.LANDING)
            and re.search(r"\b(airborne|departing|leaving|departed|"
                          r"on the way out|taking off|wheels up|"
                          r"off the ground|on the go)\b", low))
        if explicit_go_around or arrival_liftoff:
            if explicit_go_around:
                others = self._others_go_around(callsign, low)
                if others is not None:
                    return others
            repeated = pilot.go_around_issued or (
                time.monotonic() - pilot.told_to_rejoin_at < 30)
            self._reports_liftoff(pilot, bool(explicit_go_around))
            self._wings_go_along(callsign)
            if repeated:
                return ""
            return self._say("go_around_ack", callsign)
        if (_FULL_STOP_RE.search(low)
                and pilot.phase in (Phase.INBOUND, Phase.LANDING)
                and not re.search(r"\b(?:then|followed by|after)\b", low)):
            # A landing on a touch-and-go clearance is fine as it is.
            pilot.wants_touch_and_go = False
            low = _FULL_STOP_RE.sub(" ", low)
            if (pilot.touch_and_go_pending
                    or not _CIRCUIT_REPORT_RE.search(low)):
                return self._say("roger", callsign, agency=self.tower_short)
        if _TOUCH_AND_GO_RE.search(low):
            asks = re.search(r"\b(request|requesting|clearance)\b", low)
            # A readback of the approval is not a second request.
            if re.search(r"\b(approved|cleared)\b", low) and not asks:
                return ""
            if pilot.phase in (Phase.INBOUND, Phase.LANDING):
                reply = self._ask_touch_and_go(callsign, pilot, low, track,
                                               traffic, speaker, bool(asks))
                if reply is not None:
                    return reply
                low = _TOUCH_AND_GO_RE.sub(" ", low)
            elif asks:
                return None
        # Accept a spoken exit report while still on Tower. A valid report
        # beyond the matching outbound arc can complete the automatic handoff;
        # an early report gets a useful instruction instead of "say again".
        spoken_exit = self._spoken_gate(low)
        if (pilot.phase == Phase.AIRBORNE and spoken_exit
                and re.search(r"\bexit\b", low)):
            # Already handed to Control, but still here: say it again.
            return self._contact_control(callsign, pilot)
        if (pilot.phase == Phase.TAKEOFF and spoken_exit
                and re.search(r"\b(exit|passing|passed|crossing)\b", low)):
            gate = spoken_exit.split()[-1]
            if (track is not None and self.airfield is not None
                    and gate in self.airfield.departure_gates(self.runway)
                    and self.airfield.gate_arc_passed_outbound(
                        track.lat, track.lon, gate)):
                pilot.phase = Phase.AIRBORNE
                pilot.departure_handoff_announced = True
                pilot.departure_handoff_gate = gate
                pilot.departure_handoff_zone_seen = False
                pilot.departure_previous_range_nm = None
                pilot.departure_previous_bearing_deg = None
                note = self._exit_deviation_note(pilot, gate)
                return self._contact_control(callsign, pilot, note)
            return ""
        # Departure handoff: once airborne, Tower hands the flight to Control.
        # "rolling" alone is NOT a departure call — a landing pilot says
        # "rolling off runway 25" (handled below), so require a departure word.
        # "wheels up" is the MA departure report; guard it against landing
        # phrases ("wheels up on the go" after a touch-and-go is not one).
        if re.search(r"\b(airborne|departing|leaving|departed|on the way out|"
                     r"taking off|wheels up|off the ground)\b", low) \
                and not re.search(r"\b(vacated|rolling off|rolling out|"
                                  r"touch and go|on the go|go around)\b", low):
            if pilot.phase == Phase.TAKEOFF:
                handoff = self.check_departure_handoff(callsign, track)
                if handoff:
                    return handoff
                return ""
            # A departure report may confirm an aircraft already in the
            # departure flow, but it must not create that flow from an
            # unrelated phase (for example, a taxiing pilot whose STT text
            # happened to include "airborne"). Arrival liftoffs were handled
            # above as go-arounds.
            if not self._apply_phase_intent(
                    pilot, _PhaseIntent.DEPARTURE,
                    allowed_from=frozenset({Phase.AIRBORNE})):
                return self._say("say_again", callsign,
                                 agency=self.tower_short)
            return self._contact_control(callsign, pilot)
        # Readback of "report runway in sight" is not the actual runway-in-sight
        # report. Stay silent as in the MA kneeboard; only the subsequent
        # position report triggers the break clearance. STT also drops the "in"
        # ("report runway sight", debrief 2026-10-18 13:06:55), so accept that
        # mangled readback too.
        if re.search(r"\b(report|reporting|wilco|roger|copy)\b.*"
                     r"\brunway (?:in )?(?:sight|inside|insight)\b", low):
            return ""
        # Whisper may drop "in" ("runway sight") or hear the phrase as
        # "runway inside". These are useful only as a runway-visibility report;
        # the explicit instruction-readback guard above keeps "report runway
        # inside" silent.
        # "Runway in use" at this point is a misheard "runway in sight"; a
        # question about the runway was answered before we got here.
        if (pilot.phase in (Phase.INBOUND, Phase.LANDING)
                and not pilot.break_cleared
                and re.search(r"\brunway in use\W*$",
                              self.callsigns.strip(low))):
            low = "runway in sight"
        low = re.sub(r"\b(?:field|airfield|airport) in ?sight\b",
                     "runway in sight", low)
        if re.search(r"\b(runway (?:in )?(?:sight|inside|insight)|visual)\b",
                     low):
            if pilot.go_around_circuit and not pilot.cleared_landing:
                return self._say("go_around_continue_circuit", callsign)
            if pilot.break_cleared or pilot.cleared_landing:
                return ""
            if track is not None and track.alt_ft > BREAK_MAX_ALT_FT \
                    and self._watch(callsign).once("too high"):
                return self._say("too_high_break", callsign,
                                 actual=round(track.alt_ft / 100) * 100,
                                 altitude=f"{PATTERN_ALT_FT} feet")
            pilot.phase = Phase.LANDING
            pilot.radar_pattern_seen = False
            pilot.break_cleared = True
            # Master Arms: the break clearance is valid for the whole flight
            # (same as the landing clearance — see the OHB branch below).
            self._cover_arrival(callsign, landing=False)
            return self._say("cleared_overhead", callsign,
                             flight=self._formation_prefix(pilot))
        # Consume the OHB clearance readback before the general position
        # report matcher below. Whisper may render "overhead break" as
        # "over a break", where the word "over" would otherwise be mistaken
        # for a position report. Match the clearance and break concepts without
        # depending on word order or whether Whisper hears "clear" or "cleared".
        if pilot.phase == Phase.LANDING and re.search(
                r"\bclear(?:ed)?\b", low) \
                and re.search(r"\b(overhead|break|brake)\b", low) \
                and not re.search(r"\b(to land|on final|in the br(eak|ake))\b",
                                  low):
            pilot.break_cleared = True
            return ""
        # Whisper may transcribe the OHB readback "right overhead break" as
        # "right after a break". Accept it only after Tower has issued the
        # break clearance; on its own this wording is not a new request.
        if (pilot.phase == Phase.LANDING and pilot.break_cleared
                and re.search(r"\b(?:right\s+)?after\s+(?:(?:the|a)\s+)?"
                              r"br(?:eak|ake)\b", low)):
            return ""
        # Tower asks for a position after check-in. Accept an assigned entry
        # report, a named marking/BRA report, or a plain location report; use
        # radar to decide whether the aircraft has reached its entry point.
        spoken_gate = self._spoken_gate(low)
        gate = (spoken_gate or pilot.entry_gate
                or (self._pick_entry_gate(track, None, pilot)
                    if pilot.phase in (Phase.INBOUND, Phase.LANDING) else ""))
        is_entry_report = (re.search(r"\bentry\b", low) is not None
                           or (pilot.phase in (Phase.INBOUND, Phase.LANDING)
                               and self._spoken_gate(low) is not None))
        is_marking_report = (re.search(
            r"\b(marking|bullseye|bull'?s?eye|bulls?)\b", low)
            is not None)
        is_location_report = (re.search(
            r"\b(position|over|at|abeam|north|south|east|west)\b", low)
            is not None)
        unnamed = (self._unnamed_position(low, pilot, Controller.TOWER, track)
                   if pilot.phase in (Phase.INBOUND, Phase.LANDING) else None)
        if unnamed is not None:
            if pilot.break_cleared or pilot.cleared_landing:
                return ""
            if not unnamed[1]:
                return self._say("answer", callsign, agency=self.tower_short,
                                 answer=f"I show you {self._from_field(track)}")
            # True: a place and not the name of an entry.
            is_location_report, is_entry_report = True, False
            spoken_gate = None
        if (pilot.phase in (Phase.INBOUND, Phase.LANDING)
                and (is_entry_report or is_marking_report or is_location_report)):
            already_in_ctr = bool(
                track is not None and self.airfield is not None
                and self.airfield.ctr.contains_horizontal(track.lat, track.lon))
            if is_marking_report:
                # A complete BRA is checked against its named reference when
                # available. A short "marking bulls/Kutaisi" still counts as
                # a position report because radar supplies the actual fix.
                off = self._verify_picture(callsign, low, track)
                if off and off.get("turned_around"):
                    return self._say("answer", callsign,
                                     agency=self.tower_short,
                                     answer=off["turned_around"])
                if off:
                    return self._say("tower_position_bra_challenge", callsign,
                                     agency=self.tower_short, **off)
            # Once the break or landing clearance is active, a stray generic
            # location update cannot send an arrival back to Entry. A genuine
            # BRA conflict above still receives its normal challenge.
            if pilot.break_cleared or pilot.cleared_landing:
                return ""
            at_entry = bool(gate and self._at_entry(track, gate))
            in_assigned_handoff_zone = bool(
                pilot.entry_gate and gate == pilot.entry_gate
                and (spoken_gate is None or spoken_gate == pilot.entry_gate)
                and track is not None and self.airfield is not None
                and self.airfield.in_arrival_handoff_zone(
                    track.lat, track.lon, pilot.entry_gate))
            if (is_entry_report and gate and not already_in_ctr
                    and not at_entry and not in_assigned_handoff_zone):
                if track is not None:
                    return self._challenge(callsign, self.tower_short, track)
                return self._say("tower_continue_entry", callsign, gate=gate)
            if (not is_entry_report and gate and not already_in_ctr
                    and not self._at_entry(track, gate)):
                return self._say("tower_continue_entry", callsign, gate=gate)
            pilot.phase = Phase.LANDING
            pilot.cleared_inbound = True
            if (is_entry_report and spoken_gate and pilot.arrival_join_issued
                    and pilot.entry_gate not in ("", spoken_gate)
                    and self._watch(callsign).once("entry")):
                return self._say("entry_deviation", callsign,
                                 assigned_gate=pilot.entry_gate)
            return self._say("report_runway_in_sight", callsign)
        # Overhead-break calls. "overhead break" / "initial" is the request for
        # the break clearance. "in the break" and "turning final" are optional
        # position reports (MA: in the break if traffic nearby; turning final
        # is good practice). None of them is required — "on final" still
        # clears to land if they skip the pattern calls.
        if re.search(r"\b(overhead br(eak|ake)|initial)\b", low) \
                and not re.search(r"\bcleared\b", low):
            pilot.phase = Phase.LANDING
            if pilot.break_cleared:
                # Readback of the break clearance without "cleared" (STT also
                # writes "brake"). Silence, same as a full readback.
                return ""
            pilot.break_cleared = True
            pilot.radar_pattern_seen = False
            # Master Arms: the break clearance is valid for the whole flight.
            # Mark same-flight wingmen already in the arrival flow as covered,
            # so their own pattern calls/radar flow work without an
            # individual break clearance (mirrors _issue_landing_clearance).
            self._cover_arrival(callsign, landing=False)
            return self._say("cleared_overhead", callsign,
                             flight=self._formation_prefix(pilot))
        if re.search(r"\b(?:in the br(eak|ake)|on the br(eak|ake)|"
                     r"in br(eak|ake)|br(?:eak|ak)ing)\b", low):
            # Position report only (MA: if traffic nearby). Not a landing
            # request and not a cue to skip "turning final" — stay silent.
            pilot.phase = Phase.LANDING
            if pilot.break_cleared:
                pilot.pattern_flown = True
            return ""
        # The MA SOP allows the lead to request landing clearance with a
        # position report in the base turn or on final. Only accept base-turn
        # wording after the OHB clearance; with radar available, confirm the
        # flight is in a pattern-turn slice before clearing it.
        turning_final_report = bool(re.search(
            r"\bturn(?:ing)?(?:\s+to|\s+onto)?\s+final\b", low))
        if re.search(r"\b(?:base(?:\s+(?:leg|turn))?|"
                     r"turn(?:ing)?\s+(?:to\s+|onto\s+)?base)\b", low) \
                or turning_final_report:
            pilot.phase = Phase.LANDING
            if (not pilot.break_cleared or pilot.cleared_landing
                    or pilot.touch_and_go_pending):
                return ""
            if track is not None and self.airfield is not None:
                in_turn = self.airfield.in_pattern_turn(
                    track.lat, track.lon, self.runway)
                established_final = (turning_final_report
                    and self.airfield.is_established_final(
                        track.lat, track.lon, track.heading, self.runway))
                if not in_turn and not established_final:
                    return self._challenge(callsign, self.tower_short, track)
            pilot.pattern_flown = True
            reason, number = self._runway_traffic(
                traffic, callsign, speaker, "land", track)
            if reason:
                return self._continue_approach(callsign, pilot, reason, number)
            return self._issue_landing_clearance(callsign, pilot)
        # Other pattern position reports (MA: optional, no reply). “Downwind”,
        # “upwind”, and “crosswind” are status only. “Turning final” was
        # handled above as a position report and landing-clearance request.
        if re.search(r"\b(up ?wind|cross ?wind|down ?wind)\b", low):
            pilot.phase = Phase.LANDING
            return ""
        # Readback of the takeoff clearance once already cleared ("right turn
        # out, cleared for takeoff, 33, Colt 1"). Must come before the "final"
        # check, so a readback containing "turn" is not misread as a landing.
        # Master Arms: after the takeoff clearance readback there is no extra
        # call — the next transmission is the airborne handoff.
        if pilot.phase == Phase.TAKEOFF and re.search(
                r"\b(cleared|takeoff|take off|right turn|left turn|turnout)\b",
                low):
            return ""
        # A live state monitor performs the normal handoff once rollout has
        # left the runway zone. Keep the spoken report as an offline fallback;
        # with live state, do not hand off early merely because the pilot says
        # "vacated" while still inside the runway zone.
        if re.search(r"\b(vacated|clear of the runway|off the runway|"
                     r"runway vacated|clear of runway|rolling off|"
                     r"rolling out)\b", low):
            if pilot.landing_handoff_announced:
                return self._say("roger", callsign, agency=self.tower_short)
            # With live state, wait for the aircraft to actually leave the
            # runway zone. Offline/manual operation retains the spoken-report
            # fallback so the flow can still complete without DCS telemetry.
            if (track is not None and self.airfield is not None
                    and self.airfield.runway_occupied(
                        [track], runway=pilot.landing_runway or self.runway,
                        on_runway=True)):
                return ""
            pilot.landing_handoff_announced = True
            pilot.phase = Phase.TAXI
            pilot.pending_handoff_to = Controller.GROUND.value
            return self._say("contact_ground", callsign)
        # Once Tower has issued its vacate instruction, any pilot transmission
        # is enough to hand off to Ground. Avoid readback correction here: the
        # pilot is rolling and should switch/check in before reporting clear.
        # Radar remains a fallback if the pilot does not transmit again.
        if (pilot.landing_exit_instruction_announced
                and pilot.landing_exit_side
                and not pilot.landing_handoff_announced):
            pilot.landing_handoff_announced = True
            pilot.phase = Phase.TAXI
            pilot.pending_handoff_to = Controller.GROUND.value
            return self._say("contact_ground", callsign)
        # Readback of the landing clearance ("runway 25, cleared to land") once
        # already cleared. Master Arms (Landing Procedures §Comms): "after the
        # landing clearance (and your readback) there's generally no need for
        # additional comms" — so the bot stays SILENT (no "roger"). The branch
        # still exists so the readback is not misrouted to another intent.
        # "" is the deliberate-silence convention (see workers._handle).
        # A wingman covered by the lead's clearance (same flight, lead already
        # cleared to land) is in the same boat: their "on final" needs no
        # individual clearance, so it is acknowledged with silence too.
        if pilot.phase == Phase.LANDING and re.search(
                r"\b(cleared|clear to land|copy|roger|wilco|readback)\b", low):
            if (pilot.cleared_landing and re.search(
                    r"\bclear(?:ed)?\s+to\s+land\b", low)):
                pilot.landing_clearance_readback_received = True
            return ""
        if pilot.phase == Phase.INBOUND and pilot.cleared_landing \
                and re.search(r"\b(on final|short final|final)\b", low):
            # Covered by the lead's clearance: the wingman is effectively
            # cleared, so advance them to Landing (the post-landing handoff
            # and go-around logic then treat them like any cleared arrival).
            pilot.phase = Phase.LANDING
            return self._already_cleared_landing_reminder(
                    callsign, pilot, traffic, speaker)
        # Readback of "report on final" (the in-the-break cue), not the
        # position report. "reporting on final" / "on final" still land.
        if re.search(r"\breport on final\b", low) \
                and not re.search(r"\breporting\b", low):
            return ""
        # "on final" is a landing clearance (distinct from a general inbound call).
        # Bare "final" is accepted so a clipped "Adder 1 final" still works;
        # "turning final" already returned above.
        if re.search(r"\b(on final|short final|final)\b", low):
            # The touch-and-go clearance already authorizes this approach. A
            # full-stop landing clearance belongs to a later circuit.
            if pilot.touch_and_go_pending:
                return ""
            # After the clearance (voice or radar), this status report may
            # mean the pilot missed the earlier call. Remind once if its
            # readback has not been recognized; after a recognized readback,
            # MA practice is to stay silent on further final status calls.
            if pilot.cleared_landing:
                if pilot.landing_clearance_readback_received:
                    return ""
                return self._already_cleared_landing_reminder(
                    callsign, pilot, traffic, speaker)
            # Zones check: a pilot still in the pattern turn (inside a slice)
            # has NOT rolled out yet — their "on final" does not match the
            # radar picture. The SOP answer to a position report that does
            # not match reality is the position challenge (ATC.md §"on final"
            # not on final); no invented "continue" call.
            if track is not None and self.airfield is not None \
                    and self.airfield.in_pattern_turn(track.lat, track.lon,
                                                      self.runway) \
                    and not self.airfield.is_established_final(
                        track.lat, track.lon, track.heading, self.runway):
                return self._say("tower_early_final_challenge", callsign,
                                 agency=self.tower_short)
            # Cross-check: only clear to land if actually on final.
            if track is not None and self.airfield is not None \
                    and not self.airfield.is_on_final(track.lat, track.lon,
                                                      track.heading,
                                                      self.runway,
                                                      max_heading_offset_deg=(
                                                          ON_FINAL_REPORT_HEADING_TOLERANCE_DEG)):
                return self._challenge(callsign, self.tower_short, track)
            if track is not None and self.airfield is not None \
                    and self._too_high_to_land(track):
                return self._challenge(callsign, self.tower_short, track)
            # A valid on-final report is also beyond the break stage. This
            # arms the close-in runway-traffic monitor if clearance must wait.
            pilot.pattern_flown = True
            # Traffic: if the runway is occupied, sequence instead of clearing.
            reason, number = self._runway_traffic(
                traffic, callsign, speaker, "land", track)
            if reason:
                return self._continue_approach(callsign, pilot, reason, number)
            return self._issue_landing_clearance(callsign, pilot)
        if re.search(r"\binbound\b|\bon approach\b|\blanding\b|\bentry\b|"
                     r"\brequest(?:ing)?\s+(?:to\s+)?land\b|\bready to land\b|"
                     r"\brequest\s+landing\b", low):
            if pilot.go_around_circuit and pilot.phase in (
                    Phase.INBOUND, Phase.LANDING):
                return self._say("go_around_continue_circuit", callsign)
            if (pilot.phase == Phase.LANDING and pilot.cleared_landing
                    and not pilot.landing_rollout_seen
                    and track is not None and self.airfield is not None
                    and self._off_home(track)[1] < CLEARED_FINAL_NM):
                # Cleared and close in: a stray "inbound" is not a new arrival.
                if pilot.landing_clearance_readback_received:
                    return ""
                return self._already_cleared_landing_reminder(
                    callsign, pilot, traffic, speaker)
            pilot.phase = Phase.INBOUND
            pilot.cleared_inbound = True
            return self._inbound_reply(callsign, pilot, track, low)
        if report_kind == "tower_descent":
            return self._say("roger", callsign, agency=self.tower_short)
        return None

    # ---------- the circuit: touch-and-go and going around ----------

    def _circuit_words(self, low: str, pilot: PilotState,
                       track: AircraftTrack | None) -> str:
        """Other ways to say "going around" and "on the go"."""
        low = re.sub(r"\btouch and go(?: is)? (?:complete[d]?|done)\b",
                     "on the go", low)
        low = re.sub(r"\bback in the air\b", "airborne", low)
        low = _BREAKS_OFF_RE.sub("going around", low)
        # On the first downwind it is only a report. Past the runway it says
        # that this approach is over.
        if (_REJOINS_RE.search(low) and track and self.airfield
                and (pilot.cleared_landing or pilot.touch_and_go_pending)
                and not pilot.landing_rollout_seen
                and (pilot.touch_and_go_seen or pilot.low_final_seen)
                and track.alt_ft - self.airfield.elevation_ft > 100):
            low += " going around"
        return low

    def _others_go_around(self, callsign: str, low: str) -> str | None:
        """The lead speaks for a wingman ("two is going around") or for all.
        None: they speak for themselves."""
        said = self.callsigns.strip(low)
        flight = [name for name in self._flight_members(callsign)
                  if name != callsign and name in self.pilots
                  and self.pilots[name].phase in (Phase.INBOUND, Phase.LANDING)]
        if re.search(r"\b(?:both|all|everybody|flight|\w+[ -]ship)\b", said):
            for name in flight:
                if self._formations.flying(name):
                    self._reports_liftoff(self.pilots[name], True)
            return None
        wing = re.search(
            r"\b(two|three|four|[234]|wing ?man)\b,?(?: is| will be|'s)?"
            r" (?:go(?:ing)? around|missed approach)", said)
        if not wing or formation.element(callsign) != 1:
            return None
        number = {"two": 2, "three": 3, "four": 4}.get(
            wing[1], int(wing[1]) if wing[1].isdigit() else 2)
        name = next((n for n in flight if formation.element(n) == number), "")
        if not name:  # radar sees what the wingman does
            return self._say("roger", callsign, agency=self.tower_short)
        self._reports_liftoff(self.pilots[name], True)
        return self._say("go_around_ack", name)

    def _wings_go_along(self, callsign: str) -> None:
        """The lead goes around once more, before a new clearance: that is
        also said for the wingmen beside them. Not for one who is cleared."""
        for name in self._flight_members(callsign):
            wing = self.pilots.get(name)
            if (wing and name != callsign and wing.go_around_circuit
                    and wing.phase in (Phase.INBOUND, Phase.LANDING)
                    and not wing.cleared_landing
                    and not wing.touch_and_go_pending
                    and self._on_the_wing(name) == callsign):
                self._send_around(wing)

    def _reports_liftoff(self, pilot: PilotState, around: bool) -> None:
        """This approach is over, says the pilot."""
        # Not flown yet: they still want it on the next approach. "Going
        # around" after the touchdown is a touch-and-go that is done.
        again = around and not pilot.touch_and_go_seen and (
            pilot.touch_and_go_pending or pilot.wants_touch_and_go)
        self._send_around(pilot)
        pilot.wants_touch_and_go = again
        pilot.liftoff_reported_at = time.monotonic()

    def _ask_touch_and_go(self, callsign: str, pilot: PilotState, low: str,
                          track: AircraftTrack | None, traffic: list | None,
                          speaker: str, asks: bool) -> str | None:
        """A touch-and-go waits for the runway like a landing. None: noted,
        and the rest of the call is for the normal flow."""
        if pilot.touch_and_go_pending:
            return self._say("touch_and_go_approved", callsign,
                             flight="") if asks else ""
        pilot.wants_touch_and_go = True
        if (track is not None and self.airfield is not None
                and not pilot.break_cleared and not self.airfield.is_on_final(
                    track.lat, track.lon, track.heading, self.runway)):
            if _CIRCUIT_REPORT_RE.search(low):
                return None
            return self._say("roger", callsign, agency=self.tower_short)
        if self._others_in_pattern(callsign, pilot, traffic, speaker):
            pilot.phase = Phase.LANDING
            return self._say("touch_and_go_later", callsign)
        reason, number = self._runway_traffic(
            traffic, callsign, speaker, "land", track)
        if reason:
            pilot.cleared_landing = False
            return self._continue_approach(callsign, pilot, reason, number)
        return self._issue_landing_clearance(callsign, pilot)

    # ---------- Control ----------

    @staticmethod
    def _apply_phase_intent(pilot: PilotState, intent: _PhaseIntent,
                            *, allowed_from: frozenset[Phase] | None = None
                            ) -> bool:
        """Commit a recognized phase intent through one gate.

        Arrival intent cannot pull a flight back from Landing, and departure
        intent cannot turn an active arrival back into an outbound flight. A
        handler may further narrow the phases from which its specific utterance
        is valid. Reply selection stays separate from phase-change policy.
        """
        if allowed_from is not None and pilot.phase not in allowed_from:
            return False
        if intent == _PhaseIntent.ARRIVAL:
            if pilot.phase == Phase.LANDING:
                return False
            pilot.phase = Phase.INBOUND
            return True
        if intent == _PhaseIntent.DEPARTURE:
            if pilot.phase in (Phase.INBOUND, Phase.LANDING):
                return False
            pilot.phase = Phase.AIRBORNE
            return True
        return False

    @staticmethod
    def _leave_arrival(pilot: PilotState) -> None:
        """The pilot is not coming home after all: back to the outbound leg."""
        pilot.phase = Phase.AIRBORNE
        pilot.cleared_inbound = False
        pilot.entry_gate = ""
        pilot.arrival_join_issued = False
        pilot.arrival_join_heading = ""
        pilot.arrival_join_turn = ""
        pilot.arrival_join_readback_complete = False
        pilot.arrival_join_readback_fails = 0
        pilot.descend_issued = False
        pilot.descend_intermediate = False
        pilot.descend_step_ft = 0
        pilot.descend_readback = False
        pilot.tower_handoff_announced = False
        pilot.rtb_requested = False
        pilot.readback_pending = False

    @staticmethod
    def _inbound_elsewhere(low: str) -> bool:
        """True for "departed Kutaisi, inbound Romeo 82": not coming home."""
        if not _LEAVING_FIELD_RE.search(low):
            return bool(_INBOUND_RANGE_RE.search(low)
                        and not _RTB_INTENT_RE.search(low))
        destination = re.search(r"\binbound\b(.*)$",
                                _LEAVING_FIELD_RE.sub(" ", low))
        return bool(destination
                    and re.search(r"[a-z]", destination.group(1))
                    and not re.search(
                        r"\b(kutaisi|field|airfield|base|home|entry|land\w*|"
                        r"rtb)\b", destination.group(1)))

    def _terse_join_readback(self, pilot: PilotState, low: str) -> str:
        """Spell out a bare "073, entry east" readback of a pending join.

        Without the words "heading" or "join" it looks like a position report
        at the entry. Without a heading it is left alone, so a real entry report
        still gets its position check.
        """
        if (pilot.phase != Phase.INBOUND or not pilot.arrival_join_issued
                or pilot.arrival_join_readback_complete
                or not pilot.arrival_join_heading
                or re.search(r"\b(join|via|heading|turn)\b", low)):
            return low
        # Only the heading: "two six one, Colt 1".
        alone = re.fullmatch(r"\W*([0-3]) ?(\d) ?(\d)\W*",
                             self.callsigns.strip(low))
        if alone:
            return f"heading {''.join(alone.groups())}"
        gate = self._spoken_gate(low)
        if not gate or not re.search(r"\bentry\b", low):
            return low
        digits = "".join(
            _ONES.get(word, word) for word in re.findall(
                rf"\b(?:{'|'.join(_ONES)}|\d+)\b", self.callsigns.strip(low)))
        # A trailing 4 is the spoken "for": "zero seven three for entry east".
        # A wrong heading is spelled out too, so that it gets corrected.
        if not re.fullmatch(r"[0-3]\d\d4?", digits):
            return low
        return f"heading {digits[:3]} join via {gate.lower()}"

    def _handle_control(self, callsign: str, pilot: PilotState, low: str,
                        track: AircraftTrack | None, *,
                        report_kind: str = "") -> str | None:
        if pilot.pending_handoff_to == Controller.TOWER.value:
            return self._say("control_handoff_repeat", callsign)
        # Already handed off to Tower (Landing): Control has nothing further to
        # say. Without this, a later Control call parsed as an inbound/entry
        # report re-cleared a join and pulled the arrival back off Tower — the
        # 3-minute Control/Tower ping-pong in the 2026-10-22 sortie. Repeat the
        # handoff so a pilot who missed it is never stranded.
        if pilot.phase == Phase.LANDING:
            return self._say("control_handoff_repeat", callsign)
        if report_kind in ("control_position_confirmation",
                           "position_challenge_ack"):
            return self._say("roger", callsign, agency=self.control_short)
        # "We do not wish to return": undo the arrival and continue outbound.
        declines_return = bool(_DECLINES_RETURN_RE.search(low))
        if declines_return and pilot.phase == Phase.INBOUND:
            self._leave_arrival(pilot)
            if self._inside_ctr(track):
                return self._say("control_too_early", callsign,
                                 gate=self._departure_gate(pilot))
            if pilot.climb_issued:
                return self._say("roger", callsign, agency=self.control_short)
            pilot.control_checkin_received = True
            return self._issue_departure_climb(callsign, pilot)
        # "Departing Kutaisi exit west, inbound Romeo 82": inbound somewhere
        # else, so this is a departure check-in and not an arrival.
        if self._inbound_elsewhere(low):
            low = re.sub(r"\binbound\b", "outbound", low)
            if (pilot.phase == Phase.INBOUND and not pilot.arrival_join_issued
                    and not pilot.rtb_requested):
                pilot.phase = Phase.AIRBORNE
        # Became an arrival by a misheard word, but is still on the way out.
        if (pilot.phase == Phase.INBOUND and pilot.exit_gate
                and not (pilot.climb_issued or pilot.arrival_join_issued
                         or pilot.cleared_inbound or pilot.rtb_requested)
                and not re.search(r"\binbound\b|\bentry\b|\bland", low)
                and not _RTB_INTENT_RE.search(low)
                and track is not None and self._off_home(track)[0] > 90):
            pilot.phase = Phase.AIRBORNE
        if _OWN_POSITION_RE.search(low) or _compass_marking_report(low):
            return self._position_report_reply(
                callsign, pilot, self.control_short, track)
        low = self._terse_join_readback(pilot, low)
        low = re.sub(
            r"\b(?:clear(?:ed)?|request(?:ing)?|like)\s+(?:to\s+)?(?:go\s+)?"
            r"(?:elevate|elevator|elevation|higher)\b", "request climb", low)
        if _ALTITUDE_QUESTION_RE.search(self.callsigns.strip(low)):
            if pilot.phase == Phase.AIRBORNE and pilot.climb_issued:
                return self._say("control_climb", callsign,
                                 angels=pilot.departure_climb_angels)
            if pilot.phase == Phase.AIRBORNE:
                low = "request climb"
            elif "descend" in pilot.control_replay:
                return pilot.control_replay
            elif pilot.phase == Phase.INBOUND:
                return self._say("answer", callsign, agency=self.control_short,
                                 answer="no altitude assigned")
        # Explicit entry request ("Control, Colt 1, request Entry North"):
        # approve the pilot's chosen gate and remember it, so the join and any
        # follow-up use it. A bare direction in an inbound call ("35 miles
        # north") is a *position*, not a request, so it does not override the
        # best entry (see `_requested_gate`).
        requested = self._requested_gate(low)
        if requested:
            # Approve the pilot's requested gate and remember it in the pilot
            # state (so the inbound/join and the map trail use it too).
            pilot.entry_gate = requested
            pilot.arrival_join_issued = False
            pilot.arrival_previous_range_nm = None
            pilot.arrival_previous_bearing_deg = None
            pilot.arrival_previous_gate_range_nm = None
            if not self._apply_phase_intent(
                    pilot, _PhaseIntent.ARRIVAL):
                return self._say("control_handoff_repeat", callsign)
            pilot.cleared_inbound = True
            heading = None
            if track is not None and self.airfield is not None:
                heading = self.airfield.join_heading(track.lat, track.lon,
                                                     requested)
            if heading is None:
                self._remember_arrival_join(pilot, None)
                pilot.arrival_join_issued = True
                return self._say("control_join_requested_nohdg", callsign,
                                 gate=requested)
            turn = self._join_turn(track, heading)
            self._remember_arrival_join(pilot, heading, turn)
            key = ("control_join_requested" if turn
                   else "control_join_requested_straight")
            pilot.arrival_join_issued = True
            return self._say(key, callsign, gate=requested,
                             heading=self._format_cockpit_bearing(heading),
                             turn=turn)
        # Stingray has already established that this flight is returning when
        # it requests RTB. If its first Control call is only a position report
        # (rather than explicitly saying "inbound"), infer the inbound join
        # here. The arrival handoff lead-in zone is armed by an assigned join;
        # without this recovery the flight could pass that zone and only reach
        # Tower at the entry-arc or CTR fallback. This is one-shot and scoped
        # to an RTB initiated on Stingray; ordinary Control check-ins are not
        # promoted to inbound.
        if (pilot.phase == Phase.INBOUND and pilot.rtb_requested
                and not pilot.arrival_join_issued):
            # "Kutaisi Control, Adder11" -> "Adder11, Control" (kneeboard page
            # 2). Whatever comes next, also the same call again, gets the join.
            hello = self._say("control_ack", callsign,
                              agency=self.control_short)
            if self._is_bare_checkin(low) and pilot.last_reply != hello:
                return hello
            return self._join_after_rtb(callsign, pilot, track, low)
        # Readback of the join clearance ("150 to join via Entry East") ->
        # Control issues the descent to 1500 ft (once). Tower handoff is
        # position-driven at the assigned entry's outward-facing lead-in zone,
        # with entry-arc and CTR fallbacks; descent readback does not gate it.
        # NOTE: a *request* for a heading/vector/azimuth is a trainer aid and is
        # matched in `_dispatch` BEFORE controller dispatch, so it never reaches
        # this readback branch. Only a genuine readback ("150 to join via Entry
        # East") gets here.
        if pilot.phase == Phase.INBOUND and re.search(
                r"\b(join|via|heading|turn|descend\w*|descent|maintain\w*|"
                r"level(?:ling|ling off)?|1500?|[1-9]\d?000|"
                r"\w+ thousand|fifteen hundred|one thousand five hundred)\b",
                low) and not (
                    # "11 miles southeast of Kutaisi, 2000 feet" says where
                    # they are; the altitude in it is no readback.
                    pilot.arrival_join_readback_complete
                    and _spoken_position_report(low)
                    and not re.search(r"\b(?:join\w*|heading|turn\w*|descen\w*|"
                                      r"maintain\w*|level\w*)\b", low)):
            join_feedback = ""
            join_pending = (pilot.arrival_join_issued
                            and not pilot.arrival_join_readback_complete)
            if join_pending:
                if re.search(r"\b(join|via|entry|heading|turn)\b", low):
                    join_feedback = self._arrival_join_readback_feedback(
                        callsign, pilot, low, Controller.CONTROL)
                    # Keep the join and descent exchanges serial. In
                    # particular, do not append a descent clearance to
                    # feedback for an incomplete/incorrect join readback.
                    if not pilot.arrival_join_readback_complete:
                        return join_feedback
                elif re.search(r"\b(descend\w*|descent|maintain\w*|"
                               r"level(?:ling|ling off)?|1500?|[1-9]\d?000)\b",
                               low):
                    # A descent phrase cannot satisfy a still-pending join
                    # readback, and must not trigger the next clearance.
                    return self._say(
                        "readback_incomplete_retry", callsign,
                        agency=self._agency(Controller.CONTROL),
                        item="assigned heading and entry")
            if not pilot.descend_issued:
                # Step the descent by distance: far out -> an intermediate
                # altitude; close to the entry -> the final 1500 ft. The
                # final descent is part of the SOP, but handoff monitoring is
                # independent so a missed descent call cannot block transfer.
                # A pilot still above the step-down altitude gets silence here
                # (the descent plan is acknowledged; see _descend_reply) — but
                # their readback is remembered for the clearance state; the
                    # handoff monitor independently watches the assigned
                    # entry lead-in zone and its fallbacks.
                if pilot.descend_readback:
                    # Already read back the descent plan. The monitor handles
                    # the assigned entry lead-in zone and late fallbacks.
                    return join_feedback
                descent = self._descend_reply(callsign, pilot, track)
                return (f"{join_feedback} {descent}".strip()
                        if join_feedback else descent)
            pilot.descend_readback = True
            return join_feedback
        # Already inbound / handed off, and the pilot reports being at or near
        # the entry point -> hand to Tower. NEVER re-issue the join here: once
        # the join has been given, an "entry" mention must not loop the arrival
        # back to the start (it did — any call containing "entry" re-issued the
        # join regardless of phase, so a handoff could be undone).
        if pilot.phase in (Phase.INBOUND, Phase.LANDING) and re.search(
                r"\b(passing|entering|at the entry|entry|established|abeam)\b",
                low):
            # Once Control has already handed them off, the arrival's phase is
            # Landing and the *next* agency is Tower: re-clearing or
            # re-challenging here would leave them stuck on Control (debrief
            # 2026-10-22: 3 minutes of Control/Tower ping-pong, and the sortie
            # ended with no landing clearance at all). Just re-state the
            # handoff, so a pilot who missed it is never stranded.
            if pilot.phase == Phase.LANDING:
                return self._say("control_handoff_repeat", callsign)
            # Cross-check the report against the live position: a pilot who
            # claims to be at the entry point but is still far away is
            # challenged, and is NOT handed to Tower (they would arrive
            # unannounced). The named gate is used if given, else the assigned
            # one. Without a live track we trust the pilot.
            gate = self._spoken_gate(low) or pilot.entry_gate
            if gate and not self._at_entry(track, gate):
                # "Entry East, Colt 1" after the join is what they heard, not
                # where they are.
                if (gate == pilot.entry_gate and pilot.arrival_join_issued
                        and re.fullmatch(
                            r"\W*(?:(?:roger|copy|and|ok|okay)\W+)?entry \w+\W*",
                            self.callsigns.strip(low))):
                    if pilot.arrival_join_readback_complete:
                        return ""
                    return self._arrival_join_readback_feedback(
                        callsign, pilot, low, Controller.CONTROL)
                # "Approaching" does not claim to be there yet. When it is true,
                # acknowledge; the monitor pushes Tower at the lead-in zone.
                distance = self._distance_to_gate(track, gate)
                if (re.search(r"\b(approaching|nearing|coming up on|almost|"
                               r"nearly|close to)\b", low)
                        and gate == pilot.entry_gate and distance is not None
                        and distance <= APPROACHING_ENTRY_NM):
                    return self._say("roger", callsign,
                                     agency=self.control_short)
                inbound_there = (
                    gate == pilot.entry_gate and pilot.arrival_join_issued
                    and re.search(r"\b(?:inbound|heading|proceeding|direct|"
                                  r"joining|en ?route)\s+(?:(?:to|for|via|the|"
                                  r"towards?)\s+)*entry\b", low))
                miles = re.search(
                    r"\b(\d+)\s*(?:miles?|nm)\s+(?:out\s+)?(?:from|to|off|of)\s+"
                    r"(?:the\s+)?entry\b", low)
                near = (miles and distance is not None and abs(
                    distance - int(miles.group(1))) <= BULLSEYE_TOLERANCE_NM)
                if (inbound_there or near
                        or self._is_side_of_gate(low, track, gate)):
                    return self._say("roger", callsign,
                                     agency=self.control_short)
                return self._challenge(callsign, self.control_short, track)
            pilot.pending_handoff_to = Controller.TOWER.value
            pilot.tower_handoff_announced = True
            return self._say("contact_tower_from_control", callsign)
        # First arrival check-in ("inbound ..."). Blocked once the flight has
        # been handed to Tower (Landing), so a stray "inbound" cannot loop the
        # arrival back; on the first call it issues the join, and a follow-up
        # inbound (still with Control) keeps the assigned/requested gate.
        # Arrival check-in takes priority over the departure keywords: it often
        # names an altitude ("inbound 35 miles north at Angels 12"), which must
        # NOT be read as a departure check-in (that would answer a joining
        # aircraft with "climb to Angels 15").
        # A departure may report its assigned exit while checking in with
        # Control. Whisper can substitute "entry" for "exit" (e.g. "at entry
        # west"). If that direction matches this flight's assigned departure
        # exit, prefer the departure context. Explicit inbound calls still
        # take the arrival path.
        spoken_gate = self._spoken_gate(low)
        spoken_direction = (spoken_gate.removeprefix("Entry ")
                            if spoken_gate else "")
        assigned_exit = pilot.exit_gate.removeprefix("Exit ")
        departure_exit_report = (
            pilot.phase == Phase.AIRBORNE
            and (re.search(r"\bexit\s+(?:north|south|east|west|northeast|"
                           r"northwest|southeast|southwest)\b", low)
                 or (re.search(r"\bentry\b", low)
                     and spoken_direction
                     and assigned_exit
                     and spoken_direction.lower() == assigned_exit.lower()))
            and not re.search(r"\binbound\b", low))
        # "Which entry was that", misheard, from a jet on the way out.
        flying_out = (pilot.phase == Phase.AIRBORNE and not spoken_gate
                      and not re.search(r"\binbound\b", low)
                      and track is not None and self._off_home(track)[0] > 90)
        if (pilot.phase != Phase.LANDING and not departure_exit_report
                and not flying_out
                and (re.search(r"\binbound\b|\bentry\b", low)
                     or self._sounds_inbound(pilot, low, track))):
            if not self._apply_phase_intent(
                    pilot, _PhaseIntent.ARRIVAL):
                return self._say("control_handoff_repeat", callsign)
            pilot.tower_handoff_announced = False
            pilot.arrival_previous_range_nm = None
            pilot.arrival_previous_bearing_deg = None
            pilot.arrival_previous_gate_range_nm = None
            pilot.arrival_join_issued = False
            pilot.cleared_inbound = True
            gate = self._pick_entry_gate(track, low, pilot)
            pilot.entry_gate = gate
            # Compute the join heading from the pilot's live position (not a
            # canned value); fall back to the static variable without a track.
            heading = None
            if track is not None and self.airfield is not None:
                heading = self.airfield.join_heading(track.lat, track.lon, gate)
            if heading is None:
                self._remember_arrival_join(pilot, None)
                pilot.arrival_join_issued = True
                return self._say("control_join_nohdg", callsign, gate=gate)
            turn = self._join_turn(track, heading)
            self._remember_arrival_join(pilot, heading, turn)
            key = "control_join" if turn else "control_join_straight"
            pilot.arrival_join_issued = True
            return self._say(key, callsign, gate=gate,
                             heading=self._format_cockpit_bearing(heading),
                             turn=turn)
        # A distance-only report is not a heading/climb readback even when the
        # pilot also says an altitude. Coach its missing reference before the
        # broad departure check-in keywords (notably "angels") can consume it.
        if _vague_position_report(low):
            return self._position_report_reply(
                callsign, pilot, self.control_short, track, vague=True)
        # An inbound pilot's location update is not a departure check-in just
        # because it includes altitude. Entry-zone handoff logic above remains
        # authoritative; other reports get the radar-derived Bulls position.
        if (pilot.phase == Phase.INBOUND
                and _spoken_position_report(low)):
            return self._position_report_reply(
                callsign, pilot, self.control_short, track)
        # Explicit BRA calls always follow the vector comparison path, even
        # when the pilot also reports Angels (which is otherwise a broad
        # departure-check-in cue).
        if re.search(r"\b(marking|bullseye|bull'?s?eye|bulls?)\b", low):
            if (parse_marking_call(low) is not None
                    or parse_bullseye_call(low) is not None
                    or re.search(r"\b\d+\b|\b(?:" + _FIGURE_WORD + r")\b",
                                 low)):
                return self._control_picture_reply(callsign, low, track)
            return self._say("roger", callsign, agency=self.control_short)
        # Departure check-in ("airborne, 5 miles east climbing" / "at 1500 ft"):
        # radar contact and a climb clearance. Only the *first* check-in gets the
        # climb — a readback or a follow-up level report ("climbing angels 15",
        # "at angels 16") is acknowledged, not re-cleared, so the pilot is not
        # handed an endless "climb to Angels 15".
        if (re.search(r"\b(airborne|climbing|climb|departing|departed|level|"
                      r"angels|on the way|at \d+|checking in|with you|"
                      r"ready to climb)\b", low)
                or _SPOKEN_ALTITUDE_REPORT_RE.search(low)
                or (pilot.phase == Phase.AIRBORNE
                    and _PASSING_ALTITUDE_RE.search(low))
                or (pilot.phase == Phase.AIRBORNE
                    and (_spoken_position_report(low)
                         or departure_exit_report))):
            # A departure stays a departure: it must NOT be flipped to Inbound
            # here, or Control would treat the outbound leg as an arrival
            # (debrief 2026-10-22: the post-takeoff check-in moved the pilot
            # Lineup -> Inbound and the join flow then fought the departure
            # flow). The arrival flow is armed by an explicit inbound call.
            if not self._apply_phase_intent(
                    pilot, _PhaseIntent.DEPARTURE):
                return self._say("say_again", callsign,
                                 agency=self.control_short)
            pilot.control_checkin_received = True
            # A pilot who checks in with Control while still inside the CTR
            # (below the ceiling) is on the wrong frequency: Tower owns the
            # zone up to the ceiling. Real Control would not clear them up
            # through the zone — it tells them to stay low until clear. As a
            # trainer we guide them back rather than issue the climb.
            if self._inside_ctr(track):
                return self._say("control_too_early", callsign,
                                 gate=self._departure_gate(pilot))
            if pilot.climb_issued:
                # Climb readback / level report. MA SOP next step is the
                # Stingray handoff once they reach their assigned Angels level
                # (radar, not a second call) — stay silent, same as any readback
                # that has a next instruction. Do not "roger".
                if _spoken_position_report(low):
                    return self._position_report_reply(
                        callsign, pilot, self.control_short, track)
                return ""
            return self._issue_departure_climb(callsign, pilot)
        # Readback of the "remain below 1500 ft until clear of the control
        # zone" instruction (a departure still inside the CTR), or a report at
        # the exit point -> acknowledge. Without this the readback fell through
        # to "say again" (it names no departure keyword).
        if pilot.phase == Phase.AIRBORNE and re.search(
                r"\b(remain|remaining|below|1500|clear of the control zone|"
                r"exit)\b", low):
            return self._say("roger", callsign, agency=self.control_short)
        # Near the field, Control hands the flight to Tower (e.g. "on final",
        # "runway in sight", "overhead break", "passing the entry point").
        # "request landing" belongs here too: a pilot who asks Control to land
        # is asking to be handed over, and answering "say again" left them
        # stranded on the wrong frequency (debrief 2026-10-22). It is the same
        # handoff the "on final" phrasing already got.
        if re.search(r"\b(on final|final|runway in sight|visual|overhead|"
                     r"break|initial|passing|entering|abeam|"
                     r"established\s+on\b|"
                     r"request(?:ing)?\s+(?:to\s+)?land|request\s+landing|"
                     r"landing)\b", low):
            pilot.pending_handoff_to = Controller.TOWER.value
            pilot.tower_handoff_announced = True
            return self._say("contact_tower_from_control", callsign)
        # Common ways to say RTB. Resolve plain-language and STT variants the
        # same way as the abbreviation so accepted wording still enters arrival.
        if _RTB_INTENT_RE.search(low):
            if not self._apply_phase_intent(
                    pilot, _PhaseIntent.ARRIVAL):
                return self._say("control_handoff_repeat", callsign)
            pilot.cleared_inbound = True
            gate = self._pick_entry_gate(track, low, pilot)
            pilot.entry_gate = gate
            # A direct RTB request to Control is itself the inbound request.
            # When radar places the aircraft outside the CTR, give the same
            # computed join vector used for an ordinary inbound call. Keep the
            # no-heading form for an aircraft already inside the CTR or when
            # position data is unavailable. Stingray RTB is handled by its
            # separate delayed handoff and recovery path above.
            heading = None
            if (track is not None and self.airfield is not None
                    and not self._inside_ctr(track)):
                heading = self.airfield.join_heading(
                    track.lat, track.lon, gate)
            if heading is None:
                self._remember_arrival_join(pilot, None)
                pilot.arrival_join_issued = True
                return self._say("control_join_nohdg", callsign, gate=gate)
            turn = self._join_turn(track, heading)
            self._remember_arrival_join(pilot, heading, turn)
            key = "control_join" if turn else "control_join_straight"
            pilot.arrival_join_issued = True
            return self._say(key, callsign, gate=gate,
                             heading=self._format_cockpit_bearing(heading),
                             turn=turn)
        # Initial Control check-in, bare: "Kutaisi Control, Adder11" (Master Arms
        # kneeboard page 2, step 1) -> "Adder11, Control". Answer it instead of
        # "say again"; the pilot follows with the inbound call.
        # NOTE: exclude "control zone" — a departure readback ("remain below
        # 1500 ft until clear of the control zone") contains "control" and was
        # wrongly treated as an arrival check-in, flipping the phase to Inbound.
        # Airborne pilots (post-departure, before/at the handoff to Control)
        # also say just "Control, callsign" when switching frequency — that is
        # a frequency-change check-in, not an inbound check-in. Don't flip
        # Airborne -> Inbound on it; just answer. The same guard covers a
        # check-in right AFTER the Tower handoff (debrief 2026-10-18 12:55:33):
        # once the join has been issued (cleared_inbound) a bare check-in must
        # not re-arm the join flow by flipping Landing -> Inbound.
        if re.search(r"\b(picture|for \d{2,3}|radar contact)\b", low):
            return self._say("roger", callsign, agency=self.control_short)
        if _spoken_position_report(low) or _vague_position_report(low):
            return self._position_report_reply(
                callsign, pilot, self.control_short, track,
                vague=_vague_position_report(low))
        if re.search(r"\bcontrol\b(?!\s+zone)", low):
            if pilot.phase == Phase.AIRBORNE or pilot.cleared_inbound:
                return self._say("control_ack", callsign,
                                 agency=self.control_short)
            # A pilot who is already a *departure* (lined up, or just airborne)
            # is switching to Control for the climb, not starting an arrival.
            # Flipping them to Inbound here made Control treat the outbound leg
            # as an arrival, and the join flow then fought the departure flow
            # (debrief 2026-10-22: this is the check-in that moved the pilot
            # Lineup -> Inbound seconds after takeoff).
            if pilot.phase in (Phase.LINEUP, Phase.TAKEOFF):
                self._apply_phase_intent(
                    pilot, _PhaseIntent.DEPARTURE)
                return self._say("control_ack", callsign,
                                 agency=self.control_short)
            if not self._apply_phase_intent(
                    pilot, _PhaseIntent.ARRIVAL):
                return self._say("control_handoff_repeat", callsign)
            return self._say("control_ack", callsign,
                             agency=self.control_short)
        return None

    def _join_after_rtb(self, callsign: str, pilot: PilotState,
                        track: AircraftTrack | None,
                        low: str | None = None) -> str:
        """The turn and the entry for a flight Stingray sent home."""
        self._apply_phase_intent(
            pilot, _PhaseIntent.ARRIVAL)
        pilot.cleared_inbound = True
        pilot.rtb_requested = False
        pilot.arrival_previous_range_nm = None
        pilot.arrival_previous_bearing_deg = None
        pilot.arrival_previous_gate_range_nm = None
        gate = self._pick_entry_gate(track, low, pilot)
        pilot.entry_gate = gate
        heading = None
        if track is not None and self.airfield is not None:
            heading = self.airfield.join_heading(track.lat, track.lon,
                                                 gate)
        if heading is None:
            self._remember_arrival_join(pilot, None)
            pilot.arrival_join_issued = True
            return self._say("control_join_nohdg", callsign, gate=gate)
        turn = self._join_turn(track, heading)
        self._remember_arrival_join(pilot, heading, turn)
        key = "control_join" if turn else "control_join_straight"
        pilot.arrival_join_issued = True
        return self._say(key, callsign, gate=gate,
                         heading=self._format_cockpit_bearing(heading),
                         turn=turn)

    def _may_still_report(self, callsign: str) -> bool:
        """The pilot is talking, or has just been answered and may go on."""
        now = time.monotonic()
        return (now - self._mic_open.get(callsign, -1e9) < MIC_OPEN_MAX_S
                or now - self._called_at.get(callsign, -1e9)
                < FIRST_CONTACT_S)

    def mic_open(self, speaker: str) -> None:
        """This pilot started to talk; what they say is not known yet."""
        self._mic_open[self.callsign_for_speaker(speaker)] = time.monotonic()

    def mic_closed(self, speaker: str) -> None:
        """What this pilot said has been dealt with, or was dropped."""
        self._mic_open.pop(self.callsign_for_speaker(speaker), None)

    def unheard(self, speaker: str, controller: Controller) -> str:
        """Answer a call without any words in it.

        Only a pilot who owes a readback is asked, and only once: anyone else
        may just have touched the switch.
        """
        callsign = self.callsign_for_speaker(speaker)
        pilot = self.pilots.get(callsign)
        if (pilot is None or callsign in self._asked_again
                or self.working_controller(callsign) != controller
                or not (self._join_readback_owed(pilot)
                        or pilot.readback_reminder_deadline is not None)):
            return ""
        reply = self._say("say_again", callsign,
                          agency=self._agency(controller))
        self._asked_again.add(callsign)
        pilot.readback_reminder_expected = reply  # and wait once more
        return reply

    def _sounds_inbound(self, pilot: PilotState, low: str,
                        track: AircraftTrack | None) -> bool:
        """A first call from far away, on the way to the field, in which the
        word "inbound" was lost: "Control, Colt 1, 35 miles east, Angels 12"."""
        if (pilot.phase != Phase.IDLE or track is None or self.airfield is None
                or not (_spoken_position_report(low) or re.search(
                    r"\b(?:angels|miles)\b", low))
                or re.search(r"\b(?:climb\w*|depart\w*|airborne|outbound|"
                             r"passing|leaving|marking|bull\w*)\b", low)):
            return False
        off, miles = self._off_home(track)
        return miles > 20 and off < 60

    def _off_home(self, track: AircraftTrack) -> tuple[float, float]:
        """(degrees the nose points away from the field, miles to it)."""
        if self.airfield is None:
            return 0.0, 0.0
        ctr = self.airfield.ctr
        home, miles = bearing_distance(track.lat, track.lon,
                                       ctr.center_lat, ctr.center_lon)
        return abs((track.heading - home + 180) % 360 - 180), miles

    def _on_the_ground(self, track: AircraftTrack | None) -> bool:
        """True if radar shows the aircraft parked or taxiing at the field."""
        return bool(track is not None and self.airfield is not None
                    and self._inside_ctr(track) and track.speed_kt < 60
                    and track.alt_ft < self.airfield.elevation_ft + 100)

    def _join_tactical(self, pilot: PilotState,
                       track: AircraftTrack | None) -> bool:
        """Any call to Stingray is a check-in; False if not on that leg.

        Changing frequency has already moved a flight that talked to another
        agency (`_enter_agency`). This covers a pilot whose first call is here.
        """
        if (pilot.phase in (Phase.IDLE, Phase.AIRBORNE)
                and not self._on_the_ground(track)):
            pilot.phase = Phase.STINGRAY
        return pilot.phase == Phase.STINGRAY

    def _resume_tactical(self, pilot: PilotState) -> None:
        """Forget a planned return, so a later RTB starts it from the top."""
        pending_control = pilot.pending_handoff_to == Controller.CONTROL.value
        if pilot.rtb_requested or pending_control or pilot.arrival_join_issued:
            self._leave_arrival(pilot)
            pilot.phase = Phase.STINGRAY
            pilot.rtb_control_handoff_announced = False
            pilot.rtb_control_handoff_not_before = 0.0
            if pending_control:
                pilot.pending_handoff_to = ""

    def _stingray_service(self, callsign: str, pilot: PilotState, low: str,
                          track: AircraftTrack | None, traffic: list | None,
                          speaker: str) -> str | None:
        """Answer a request for a tactical service, or None if it is not one.

        Services never depend on an earlier call and never move the flight:
        the SOP calls around them get the same answers as without them.
        """
        body = self.callsigns.strip(low)
        request = (self._friendly_request(callsign, low)
                   or tactical.parse_request(body))
        # Repeating the tanker they were just given is a readback.
        name = tactical.tanker_name(body)
        if (name and (request is None or request.kind == "intent")
                and pilot.stingray_service_reply
                and pilot.last_reply == pilot.stingray_service_reply
                and name in pilot.last_reply):
            return ""
        if request is None:
            # The pilot repeating a bearing they were just given.
            spoken = re.fullmatch(
                r"(?:(?:copy|roger|heading|steer|bearing|bearings?|to)\W+)*"
                r"(\d{3})\b[^a-z]*(?:(?:for|miles?|angels?|hot|cold|beaming|"
                r"flanking|stingray)\b[^a-z]*)*",
                body.strip(" ,.;:!?"))
            if (spoken and pilot.stingray_service_reply
                    and pilot.last_reply == pilot.stingray_service_reply
                    and spoken.group(1) in pilot.last_reply):
                return ""
            return None
        # Going home is never held up by another word in the same call. "Bingo,
        # request vector to the tanker" is the exception: that is not going home.
        if (request.kind not in ("tanker", "resume")
                and _RTB_INTENT_RE.search(low)):
            return None
        # "Proceeding to Bulls 058 for 69" may be the readback of a task.
        if request.kind == "intent" and any(
                not task["completed"] and not task["abandoned"]
                and not task.get("readback_complete", False)
                for task in pilot.stingray_training_tasks):
            return None

        self._join_tactical(pilot, track)
        agency = self.stingray_short
        if request.kind == "resume":
            if pilot.phase == Phase.STINGRAY:
                self._resume_tactical(pilot)
            return self._say("roger", callsign, agency=agency)
        if request.kind == "abort":
            # The attack is off, the flight is not. In any other phase the pilot
            # means their clearance, as on every frequency.
            if pilot.phase != Phase.STINGRAY:
                return None
            if any(not task["completed"] and not task["abandoned"]
                   for task in pilot.stingray_training_tasks):
                return self._cancel_stingray_training_task(callsign, pilot)
            return self._say("roger", callsign, agency=agency)
        if request.kind in ("intent", "report"):
            return self._say("roger", callsign, agency=agency)
        if request.kind == "chatter":
            return ""
        if request.kind == "mission":
            return self._say("stingray_mission_unavailable", callsign,
                             mission=request.detail)
        if request.kind == "own_position":
            return self._position_report_reply(callsign, pilot, agency, track)
        if request.kind == "home":
            if self.airfield is None:
                return self._say("directions_unknown", callsign, agency=agency)
            ctr = self.airfield.ctr
            return self._steer(callsign, track, self.airfield.name,
                               (ctr.center_lat, ctr.center_lon))
        if request.kind == "bullseye":
            if self.bullseye is None:
                return self._say("directions_unknown", callsign, agency=agency)
            return self._steer(callsign, track, "Bulls", self.bullseye)

        # Everything below needs the live units. The pilot is one of them, so
        # an empty list means that we have no data, not that the sky is empty.
        units = list(traffic or [])
        if not units:
            return self._say("stingray_no_picture", callsign)
        own = tactical.own_unit(units, track, speaker)
        side = getattr(own, "coalition", None) or BLUE_COALITION
        origin = ((track.lat, track.lon) if track is not None
                  else (own.lat, own.lon) if own is not None else None)

        if request.kind == "declare":
            position = tactical.declared_position(body)
            reference = (self.bullseye if position and position[0] else origin)
            if position is None or reference is None:
                return self._say("stingray_declare_position", callsign)
            # Pilots speak cockpit bearings; the map needs true ones.
            point = _destination(
                *reference, position[1] - self.cockpit_bearing_offset_deg,
                position[2])
            return self._say(
                "stingray_declare", callsign,
                answer=tactical.declare(units, side, point, own))
        if request.kind == "picture":
            return self._picture(callsign, units, side, origin)
        if origin is None:
            return self._say("directions_unknown", callsign, agency=agency)
        if request.kind == "bogey_dope":
            groups = tactical.hostile_groups(units, side, origin)
            if not groups:
                return self._say("stingray_picture_clean", callsign)
            self._told_threat.setdefault(callsign, set()).update(
                u.callsign for u in groups[0].units)
            return self._say_group("stingray_bogey_dope", callsign, groups[0],
                                   origin)
        if request.kind == "tanker":
            return self._tanker(callsign, units, side, own, track or own,
                                request.detail)
        return self._find_friendly(callsign, request.detail, units, side, own,
                                   track or own)

    # ---------- combat talk (combat.py) ----------

    def _combat_call(self, text: str, controller: Controller,
                     callsign: str) -> "combat.Call | None":
        """What this call says about a fight, or None."""
        body = _normalize_radio_stt(self._radio_request_body(
            text.lower(), controller))
        pilot = self.pilots.get(callsign)
        # A pilot on the tactical leg can have the wrong radio selected. Their
        # "going hot" on Control is not a check-in, unless they say Control.
        tactical_channel = controller == Controller.STINGRAY or (
            controller == Controller.CONTROL and pilot is not None
            and pilot.phase == Phase.STINGRAY and not pilot.rtb_requested
            and "control" not in text.lower())
        if tactical_channel:
            # The figure rules only read a Bulls call, and a bearing from the
            # nose is spoken the same way.
            named = re.search(r"\bbull", body)
            body = _fold_bullseye_figures(_fold_spoken_figures(
                _normalize_picture_transcription(body)))
            if not named:
                body = re.sub(
                    r"\b((?:zero|one|two|three|[0-3])(?:[\s,]+(?:zero|one|two|"
                    r"three|four|five|six|seven|eight|nine|niner|\d)){2})\b",
                    lambda m: _spoken_figure(re.sub(r"[\s,]+", " ", m.group(1)))
                    or m.group(1), body)
        call = combat.parse(body, tactical_channel)
        if call and call.kind == "help" and not self.is_fighting(callsign):
            return None
        return call

    def is_fighting(self, callsign: str) -> bool:
        """The pilot made a combat call a moment ago."""
        at = self._fighting.get(callsign)
        return at is not None and time.monotonic() - at < combat.ENGAGED_S

    def _combat_reply(self, call: "combat.Call", callsign: str,
                      controller: Controller, track: AircraftTrack | None,
                      traffic: list | None, speaker: str) -> str:
        """What ATC says to a call from a fight; mostly nothing.

        Never changes what the pilot is cleared for. A readback that is owed
        stays owed.
        """
        agency = self._agency(controller)
        if controller != Controller.STINGRAY:
            # Said on the wrong frequency. Only somebody in trouble is answered.
            if call.kind in ("hit", "down"):
                return self._say("emergency_not_implemented", callsign,
                                 agency=agency)
            return ""
        pilot = self._pilot(callsign)
        self._arrive_on(pilot, controller, track)
        self._join_tactical(pilot, track)
        if call.fighting:
            self._fighting[callsign] = time.monotonic()
        elif call.kind == "ack":
            self._fighting.pop(callsign, None)
        if call.kind == "quiet":
            return ""
        if call.kind in ("kill", "ack"):
            return self._say("roger", callsign, agency=agency)
        if call.kind == "rules":
            return self._say("stingray_rules", callsign)
        if call.kind == "down":
            return self._say("stingray_down", callsign)

        units = list(traffic or [])
        own = tactical.own_unit(units, track, speaker)
        here = track or own
        if call.kind == "hit":
            if here is None or self.airfield is None:
                return self._say("roger", callsign, agency=agency)
            ctr = self.airfield.ctr
            bearing, miles = bearing_distance(
                here.lat, here.lon, ctr.center_lat, ctr.center_lon)
            return self._say("stingray_hit", callsign, range=f"{miles:.0f}",
                             airfield=self.airfield.name,
                             heading=self._format_cockpit_bearing(bearing))
        if not units or here is None:
            return ("" if call.fighting
                    else self._say("stingray_no_picture", callsign))
        side = getattr(own, "coalition", None) or BLUE_COALITION
        origin = (here.lat, here.lon)
        if call.kind in ("chased", "help"):
            groups = tactical.hostile_groups(units, side, origin)
            if not groups:
                return self._say("stingray_picture_clean", callsign)
            return self._say_group("stingray_bogey_dope", callsign, groups[0],
                                   origin)
        if call.kind == "spike":
            return self._spike(call, callsign, units, side, own, here)
        return self._identify(call, callsign, units, side, own, here)

    def _direction_of(self, call: "combat.Call", here) -> float | None:
        """The true bearing the pilot means, or None if they gave none."""
        if call.clock is not None:
            return (here.heading + call.clock * 30) % 360
        if call.bearing is not None:
            return (call.bearing - self.cockpit_bearing_offset_deg) % 360
        return None

    def _spike(self, call: "combat.Call", callsign: str, units: list,
               side: int, own, here) -> str:
        """ "Spiked 030": whose radar that can be. Silent if we cannot tell."""
        origin = (here.lat, here.lon)
        bearing = self._direction_of(call, here)
        groups = [g for g in tactical.hostile_groups(units, side, origin)
                  if bearing_distance(*origin, g.lead.lat, g.lead.lon)[1]
                  <= combat.SPIKE_NM]
        if bearing is not None:
            seen = combat.in_direction(units, origin, bearing,
                                       combat.SPIKE_SECTOR_DEG,
                                       combat.SPIKE_NM, own)
            groups = [g for g in groups if g.lead in seen]
            if not groups:
                friendly = next((u for u in seen if u.coalition == side), None)
                if friendly is None:
                    return self._say("stingray_spike_clean", callsign)
                return self._say(
                    "stingray_spike_friendly", callsign, range="{:.0f}".format(
                        bearing_distance(*origin, friendly.lat,
                                         friendly.lon)[1]))
        else:
            # A radar that locks them points at them.
            groups = [g for g in groups
                      if tactical.aspect(g.lead, origin) in ("hot", "flanking")]
            if not groups:
                return ""
        return self._say_group("stingray_spike", callsign, groups[0], origin)

    def _identify(self, call: "combat.Call", callsign: str, units: list,
                  side: int, own, here) -> str:
        """ "Bogey, Bulls 030 for 40" or "bogey, 2 o'clock": whose it is."""
        origin = (here.lat, here.lon)
        if not call.has_place or call.from_bulls and call.miles is None:
            return self._say("stingray_contact_position", callsign)
        if call.from_bulls and self.bullseye is not None \
                and call.bearing is not None:
            origin = self.bullseye
        bearing = self._direction_of(call, here)
        if call.miles is not None:
            point = _destination(*origin, bearing, call.miles)
            return self._say("stingray_declare", callsign,
                             answer=tactical.declare(units, side, point, own))
        by_eye = call.clock is not None
        seen = combat.in_direction(
            units, origin, bearing,
            combat.VISUAL_SECTOR_DEG if by_eye else combat.SPIKE_SECTOR_DEG,
            combat.VISUAL_NM if by_eye else combat.SPIKE_NM, own)
        if not seen:
            return self._say("stingray_declare", callsign, answer="clean")
        near = seen[0]
        return self._say("stingray_declare", callsign, answer=tactical.declare(
            units, side, (near.lat, near.lon), own))

    def _say_group(self, key: str, callsign: str, group: "tactical.Group",
                   origin: tuple[float, float]) -> str:
        """Bearing, range, altitude and aspect (BRAA) of an enemy group."""
        lead = group.lead
        bearing, distance = bearing_distance(*origin, lead.lat, lead.lon)
        reply = self._say(
            key, callsign, bearing=self._format_cockpit_bearing(bearing),
            range=f"{distance:.0f}", angels=_angels(lead.alt_ft),
            aspect=tactical.aspect(lead, origin), size=_group_size(group))
        # A pilot who repeats it, or asks for it again, gets the right answer.
        pilot = self._pilot(callsign)
        pilot.last_reply = pilot.stingray_service_reply = reply
        return reply

    def check_threat(self, callsign: str, track: AircraftTrack | None,
                     traffic: list | None, speaker: str = "") -> str | None:
        """AWACS on its own: an enemy group is close and coming at the pilot.

        Said once for a group and a flight. Not to somebody who is fighting or
        was just told about the enemy: they know.
        """
        pilot = self.pilots.get(callsign)
        if (pilot is None or track is None or pilot.phase != Phase.STINGRAY
                or pilot.last_controller != Controller.STINGRAY.value
                or pilot.with_tanker or self._on_the_ground(track)):
            return None
        units = list(traffic or [])
        own = tactical.own_unit(units, track, speaker)
        side = getattr(own, "coalition", None) or BLUE_COALITION
        origin = (track.lat, track.lon)
        told = self._told_threat.setdefault(callsign, set())
        far = {u.callsign for u in units if bearing_distance(
            *origin, u.lat, u.lon)[1] > combat.THREAT_CLEAR_NM}
        told &= {u.callsign for u in units} - far
        group = combat.threat(units, side, origin, tactical.aspect)
        if group is None:
            return None
        names = {u.callsign for u in group.units}
        known = told | {name for other, seen in self._told_threat.items()
                        if self._same_flight(other, callsign) for name in seen}
        told |= names
        if names & known or self.is_fighting(callsign):
            return None
        return self._say_group("stingray_threat", callsign, group, origin)

    def _friendly_request(self, callsign: str,
                          low: str) -> "tactical.Request | None":
        """ "Where is Colt 2": the one request that names another callsign."""
        wanted = tactical.asks_where(low)
        # The name must come right after "where is" / "vector to". Later in the
        # call it is the pilot signing off with their own callsign.
        if not wanted or not self.callsigns.strip(wanted).startswith(" "):
            return None
        name = self.callsigns.extract_all(wanted)[0]
        if name == callsign or f"{name}-1" == callsign:
            return None
        return tactical.Request("friendly", name)

    def _note_tanker(self, callsign: str, tanker: str) -> None:
        """This flight goes to a tanker, or is back (""). The lead speaks for
        the wingmen."""
        names = {callsign}
        if callsign.endswith("-1"):
            names |= {name for name in self.pilots
                      if self._same_flight(name, callsign)}
        for name in names:
            if name in self.pilots:
                self.pilots[name].with_tanker = tanker

    def _ends_push(self, text: str) -> bool:
        """"Approved, channel 20": only confirms the push to a tanker."""
        return tactical.ends_push(
            self.callsigns.strip(text.lower()),
            getattr(self.airfield, "tankers", None) or {})

    def _leaves_for_tanker(self, callsign: str, pilot: PilotState, low: str,
                           track: AircraftTrack | None, traffic: list | None,
                           speaker: str) -> str | None:
        """ "Channel 20, push" and "request channel 20"; None for other calls.

        A push needs no answer, as with every other channel. A request gets
        one, and is not taken for a wish to go to Control.
        """
        known = getattr(self.airfield, "tankers", None) or {}
        push = tactical.push_to_tanker(self.callsigns.strip(low), known)
        if push is None and pilot.with_tanker and self._ends_push(low):
            return ""
        if (push is None or _RTB_INTENT_RE.search(low)
                or not self._join_tactical(pilot, track)):
            return None
        name = push.name or tactical.tanker_name(pilot.stingray_service_reply)
        units = list(traffic or [])
        own = tactical.own_unit(units, track, speaker)
        here = track or own
        if not name and here is not None:
            tanker = tactical.find_tanker(
                units, getattr(own, "coalition", None) or BLUE_COALITION,
                (here.lat, here.lon), getattr(own, "type", "") or "", "", known)
            name = tactical.tanker_name(tanker.callsign) if tanker else ""
        self._note_tanker(callsign, name or "tanker")
        if not push.asks:
            return ""
        channel = known.get(name, {}).get("channel")
        return self._say("stingray_tanker_approved", callsign, tanker=(
            (name or "contact the tanker")
            + (f" on channel {channel}" if channel else "")))

    def _tanker(self, callsign: str, units: list, side: int, own, here,
                wanted: str) -> str:
        """The tanker this aircraft can use, with all that is needed to join."""
        known = getattr(self.airfield, "tankers", None) or {}
        own_type = getattr(own, "type", "") or ""
        system = tactical.refuels_with(own_type)
        tanker = tactical.find_tanker(units, side, (here.lat, here.lon),
                                      own_type, wanted, known)
        if tanker is None:
            return self._say("stingray_not_found", callsign, target=(
                wanted or f"{system} tanker".strip()))
        name = tactical.tanker_name(tanker.callsign)
        reply = self._steer(callsign, here, name or "Tanker",
                            (tanker.lat, tanker.lon), tanker.alt_ft)
        extra = []
        offers = tactical.tanker_system(tanker)
        if offers != system:
            extra.append(offers)  # not known to fit: the pilot decides
        tacan = tactical.tanker_tacan(tanker)
        if tacan:
            extra.append(f"TACAN {tacan}")
        channel = known.get(name, {}).get("channel")
        if channel:
            extra.append(f"channel {channel}")
        return ", ".join([reply.rstrip("."), *extra]) + "."

    def _steer(self, callsign: str, track, name: str,
               point: tuple[float, float],
               alt_ft: float | None = None) -> str:
        """ "Kutaisi, heading 120, 45 miles." from the pilot's position."""
        if track is None:
            return self._say("directions_unknown", callsign,
                             agency=self.stingray_short)
        bearing, distance = bearing_distance(track.lat, track.lon, *point)
        fields = {"target": name, "range": f"{distance:.0f}",
                  "heading": self._format_cockpit_bearing(bearing)}
        if alt_ft is None:
            return self._say("stingray_steer", callsign, **fields)
        return self._say("stingray_steer_angels", callsign,
                         angels=_angels(alt_ft), **fields)

    def _picture(self, callsign: str, units: list, side: int,
                 origin: tuple[float, float] | None) -> str:
        """The nearest enemy groups, from Bulls so the whole flight can use it."""
        if self.bullseye is None and origin is None:
            return self._say("stingray_no_picture", callsign)
        groups = tactical.hostile_groups(units, side, origin or self.bullseye)
        if not groups:
            return self._say("stingray_picture_clean", callsign)
        spoken = []
        for group in groups[:tactical.MAX_PICTURE_GROUPS]:
            lead = group.lead
            bearing, distance = bearing_distance(
                *(self.bullseye or origin), lead.lat, lead.lon)
            figure = self._format_cockpit_bearing(bearing)
            place = (f"Bulls {figure} for {distance:.0f}" if self.bullseye
                     else f"bearing {figure}, {distance:.0f} miles")
            spoken.append(f"{place}, Angels {_angels(lead.alt_ft)}, "
                          f"{_group_size(group)}.")
        count = len(groups)
        return self._say(
            "stingray_picture", callsign,
            count=f"{count} group{'s' if count > 1 else ''}"
                  + (", nearest" if count > len(spoken) else ""),
            groups=" ".join(spoken))

    def _find_friendly(self, callsign: str, wanted: str, units: list,
                       side: int, own, track) -> str:
        """Bearing and distance to a wingman or another friendly flight."""
        target, match = self._friend(callsign, wanted, units, side, own)
        if not target:
            return self._say("say_again", callsign, agency=self.stingray_short)
        if match is None:
            return self._say("stingray_not_found", callsign, target=target)
        name, unit = match
        return self._steer(callsign, track, name, (unit.lat, unit.lon),
                           unit.alt_ft)

    def _friend(self, callsign: str, wanted: str, units: list, side: int,
                own) -> tuple[str, tuple | None]:
        """Who the pilot means, and their (callsign, unit) if on radar."""
        def name_of(unit) -> str:
            player = getattr(unit, "player", "")
            known = self.callsign_for_speaker(player) if player else ""
            return (known if known and known != player
                    else slot_callsign(unit.callsign))

        friends = sorted(
            ((name_of(u), u) for u in units
             if u is not own and getattr(u, "coalition", side) == side),
            key=lambda item: item[0])
        friends = [(name, unit) for name, unit in friends
                   if name and name != callsign]
        named = self.callsigns.extract_all(wanted)
        if named:
            target = named[0]
            match = next(((n, u) for n, u in friends
                          if n == target or n.startswith(f"{target}-")), None)
        else:
            number = tactical.mate_number(wanted)
            if number is None:
                return "", None
            flight = callsign.split("-")[0]
            target = f"{flight}-{number}" if number else "wingman"
            match = next(((n, u) for n, u in friends
                          if (n == target if number
                              else n.startswith(f"{flight}-"))), None)
        return target, match

    def _handle_stingray(self, callsign: str, pilot: PilotState, low: str,
                         track: AircraftTrack | None, *,
                         report_kind: str = "") -> str | None:
        """Stingray (AWACS) on the package channel — Master Arms SOP.

        The SOP calls: check in, give a bullseye picture, then RTB. None of
        them is a condition for another, and services (`_stingray_service`,
        handled first) can come at any point between them. The handoff back to
        Control re-enters the normal arrival flow, so the inbound dialogs are
        unchanged. Authentication (RAMROD) is not implemented yet.
        """
        # RTB: every way a flight says "I am going home". The reason is never
        # questioned — a trainer flight may be a strike, a fuel check, or just
        # a pilot who wants to head back, and all of them get the same "copy,
        # RTB" and arm the Control handoff.
        #   Miller Time  ordnance delivered (mission complete)
        #   Bingo        fuel state to return
        #   Joker        fuel state to start heading home
        #   Bugout       leaving the engagement
        #   Winchester   no ordnance remaining
        #   RTB / return to base / heading home / recovering  plain English
        if _DECLINES_RETURN_RE.search(low):
            pilot.rtb_requested = False
            pilot.rtb_control_handoff_announced = False
            return self._say("roger", callsign, agency=self.stingray_short)
        if self._inbound_elsewhere(low):
            return self._say("roger", callsign, agency=self.stingray_short)
        if _RTB_INTENT_RE.search(low) or _STINGRAY_HOME_RE.match(low):
            repeated = pilot.rtb_requested
            self._abandon_stingray_training_task(pilot)
            pilot.phase = Phase.STINGRAY
            pilot.rtb_requested = True
            if not repeated:
                pilot.rtb_control_handoff_announced = False
                pilot.rtb_control_handoff_not_before = (
                    time.monotonic() + RTB_CONTROL_HANDOFF_DELAY_SEC)
            if repeated and pilot.rtb_control_handoff_announced:
                # Still here, so they missed the push.
                pilot.pending_handoff_to = Controller.CONTROL.value
                return self._say("stingray_contact_control", callsign)
            if repeated:
                return ""
            return self._say("stingray_rtb_copy", callsign)

        # A pilot may drop the optional task and continue the tactical sortie.
        # Keep this ahead of readback handling so an order containing "task"
        # cannot swallow an explicit cancellation.
        if _STINGRAY_TRAINING_CANCEL_RE.search(low):
            return self._cancel_stingray_training_task(callsign, pilot)

        if report_kind in ("stingray_monitoring", "position_challenge_ack"):
            return self._say("roger", callsign, agency=self.stingray_short)

        # A task order is an instruction to be read back. Use the same
        # expected-content checker as other clearances, with the task's exact
        # Bullseye and altitude values. The narrow STT repair handles the
        # observed "booth 058469" rendering of "Bulls 058 for 69".
        active_task = next((task for task in reversed(
            pilot.stingray_training_tasks)
            if not task["completed"] and not task["abandoned"]), None)
        if (active_task is not None
                and re.search(r"\bproceed\s+(?:to\s+)?(?:bulls?|bull'?s?eye|booth|both)\b",
                              low)):
            # STT/debrief can duplicate a task readback after it has already
            # been accepted. Keep that instruction-shaped repeat out of the
            # picture-call verifier, which would otherwise challenge it as an
            # incorrect live Bullseye report.
            if active_task.get("readback_complete", False):
                return self._late_task_readback(callsign, active_task, low) or ""
            return self._stingray_training_readback(
                callsign, pilot, active_task, low)
        if (active_task is not None
                and not active_task.get("readback_complete", False)
                and re.search(r"\b(bulls?|bull'?s?eye|booth|both|angels?)\b", low)):
            return self._stingray_training_readback(
                callsign, pilot, active_task, low)

        if (active_task is not None
                and re.search(r"\b(bulls?|bull'?s?eye|booth|both|angels?)\b", low)):
            reply = self._late_task_readback(callsign, active_task, low)
            if reply is not None:
                return reply

        # Asking for the position, or giving it as a compass direction, is
        # answered from radar. It is not the picture call that unlocks tasking.
        if _OWN_POSITION_RE.search(low) or _compass_marking_report(low):
            return self._position_report_reply(
                callsign, pilot, self.stingray_short, track)

        # A bullseye picture call ("Bullseye 065 for 40, Angels 15, as fragged").
        # Verified against the mission's own bullseye when we have it; a call
        # that is off gets a coaching challenge (never a block — the pilot keeps
        # flying, exactly like the position cross-check). Repeatable: a pilot
        # practising bullseye calls can make as many as they like.
        if re.search(r"\b(bullseye|bull'?s?eye|bulls?|marking)\b", low):
            # An air-start (or any pilot who never checked in elsewhere) is on
            # the tactical leg by definition once they talk to Stingray, so the
            # map shows the right phase without a full departure first.
            if pilot.phase in (Phase.IDLE, Phase.AIRBORNE):
                pilot.phase = Phase.STINGRAY
            reply = self._bullseye_reply(callsign, pilot, low, track)
            if "radar contact" in reply.lower():
                pilot.stingray_radar_contact_confirmed = True
            return reply

        # Optional trainer-only tasking. The ordinary MA "as fragged" flow is
        # unchanged; a flight opts in whenever it wants to.
        if re.search(r"\brequest(?:ing)?[\s,]+(?:(?:a\s+)?"
                     r"(?:training|train)[\s,]+(?:task|tasking|taxi)|"
                     r"(?:a\s+)?task(?:ing)?|(?:some\s+)?training|another\s+task|"
                     r"new\s+task)\b"
                     r"|\b(?:ready|available|looking)\s+for\s+"
                     r"(?:(?:a|the|new|another|some)\s+)?(?:training\s+)?"
                     r"task(?:ing|s)?\b", low):
            return self._request_stingray_training_task(
                callsign, pilot, track)

        # Handoff back to Control ("request Control", "requesting channel 8",
        # "request landing", "inbound"). Stingray does not control the field, so
        # any of these means "I want to come home" — give the Control handoff,
        # which re-enters the normal arrival flow (the inbound dialogs are
        # reused). A pilot may ask to move on at any time; the trainer never
        # makes them wait for the controller to offer it.
        if re.search(r"\b(control|channel\s*8|channel eight|inbound|"
                     r"request(?:ing)?\s+(?:to\s+)?(?:land|landing|approach)|"
                     r"approach)\b", low):
            self._abandon_stingray_training_task(pilot)
            return self._say("stingray_contact_control", callsign)

        # Package-channel reports that need no answer from AWACS: the flight
        # pushing off the hold ("Adder1 pushing") and ordnance away ("one
        # away"). Both are SOP calls on this channel; answering "say again"
        # would train the pilot to stop making them. Stay silent — they are
        # reports to the package, not to the controller.
        if re.search(r"\b(pushing|push(?:ing)? time|one away|two away|"
                     r"rifle|fox\s*(?:one|two|three)|magnum)\b", low):
            return ""

        # Tactical readbacks do not need another controller transmission.
        # "ASFRAG" is a common clipped STT form of "as fragged".
        if re.search(r"\b(as\s*frag(?:ged)?|fragged)\b", low):
            return ""
        if re.search(r"\b(copies|copy(?: that)?|roger(?: that)?|wilco)\b",
                     low):
            return ""

        # Non-BRA position updates are ordinary tactical check-ins on Stingray.
        # Give the radar-derived Bulls position as coaching; explicit BRA calls
        # above retain their compare-and-correct behavior.
        if _spoken_position_report(low) or _vague_position_report(low):
            return self._position_report_reply(
                callsign, pilot, self.stingray_short, track,
                vague=_vague_position_report(low))

        # Bare check-in ("Stingray, Adder11") -> "Adder11, Stingray". An
        # air-start (or a pilot who never checked in elsewhere) is on the
        # tactical leg by definition once they talk to Stingray, so the map
        # shows the right phase without a full departure first.
        #
        # Deliberately *only* a genuine bare check-in: the old guard also
        # matched any call merely containing "stingray"/"awacs", so every
        # unrecognised call ("Stingray, Colt 1, picture") got a false
        # "Colt 1, Stingray." ack instead of falling through to its own
        # handling. A call that carries content is not a check-in. Repair two
        # debriefed STT renderings only for this bare-check-in check: "staying
        # ready" and "Dingray" for "Stingray".
        checkin_text = re.sub(
            r"\b(?:stay(?:ing)?\s+(?:ready|right|great|away)|still ready|"
            r"stinging ray|signal rate|dingray)\b", "stingray", low,
            flags=re.IGNORECASE)
        if self._is_bare_checkin(checkin_text, ""):
            if pilot.phase in (Phase.IDLE, Phase.AIRBORNE):
                pilot.phase = Phase.STINGRAY
            return self._say("stingray_ack", callsign)

        report = ("roger" if _OUTBOUND_RE.match(low)
                  else tactical.parse_report(self.callsigns.strip(low)))
        if report == "approved" and active_task is not None:
            return None  # the task has its own altitude
        if report:
            self._join_tactical(pilot, track)
            if report == "home" and self.airfield is not None:
                ctr = self.airfield.ctr
                return self._steer(callsign, track, self.airfield.name,
                                   (ctr.center_lat, ctr.center_lon))
            if report == "approved":
                return self._say("answer", callsign,
                                 agency=self.stingray_short, answer="approved")
            if self.is_fighting(callsign):
                return ""  # nobody needs a "roger" in a fight
            return self._say("roger", callsign, agency=self.stingray_short)

        return None

    def _cockpit_bearing(self, bearing: float) -> float:
        """A geodesic-true bearing converted to the cockpit's display
        convention (true − magnetic variation − DCS map rotation; see
        airspace.py Airfield.magnetic_variation_deg/map_rotation_deg)."""
        return (bearing + self.cockpit_bearing_offset_deg) % 360

    def _format_cockpit_bearing(self, bearing: float) -> str:
        """Format a cockpit bearing as three digits in the 000–359 range."""
        rounded = int(round(self._cockpit_bearing(bearing))) % 360
        return f"{rounded:03d}"

    def _bullseye_reply(self, callsign: str, pilot: PilotState, low: str,
                        track: AircraftTrack | None) -> str:
        """Acknowledge a bullseye/marking picture call, coaching if it is off.

        The pilot reads bullseye off their HSI, so the check is tolerant
        (BULLSEYE_TOLERANCE_DEG / _NM) and never blocks: an off call gets the
        real bearing/range so the pilot can correct, and the flight continues.
        The stated angels is checked too (a picture call includes the altitude),
        with the same tolerance. Without a mission bullseye (or a live track) we
        simply acknowledge.

        Two trainer-specific cases on top of the plain check:

        * An **exact-altitude** statement ("angels 15703", "15703 tf") is a
          format error, not a position error — the SOP wants whole thousands
          ("angels 16"). It is coached explicitly, because reading the digits
          off the altimeter is exactly the habit the trainer exists to break.
        * A **marking** call names a point ("marking Kutaisi two zero zero for
          twenty"). The point is resolved against the served airfield and the
          bullseye; a point we do not know is acknowledged without a check
          rather than guessed at.
        """
        # Do not let an unparsed BRA fall through to the generic "radar
        # contact" acknowledgment: that sounds like a position check passed.
        if (re.search(r"\bmarking\b", low)
                and parse_marking_call(low) is None):
            return self._stingray_bullseye_failure(
                callsign, pilot, track, "stingray_marking_unclear",
                airfield=self.airfield.name if self.airfield else "the airfield")
        if (re.search(r"\bbulls?\b", low)
                and parse_bullseye_call(low) is None):
            return self._stingray_bullseye_failure(
                callsign, pilot, track, "stingray_marking_unclear",
                airfield=self.airfield.name if self.airfield else "the airfield")
        exact = parse_exact_altitude(low)
        if exact is not None:
            # The altitude format was wrong; the position may still be off, so
            # combine both into one transmission (two "negative"s in a row would
            # not be said on the radio).
            rounded = f"{round(exact / 1000.0):.0f}"
            off = self._verify_picture(callsign, low, track)
            if off and off.get("turned_around"):
                pilot.stingray_bullseye_failures = 0
                return self._say(
                    "answer", callsign, agency=self.stingray_short,
                    answer=f"{off['turned_around']}, and say angels {rounded}")
            if off and off.get("reference_unclear"):
                return self._stingray_bullseye_failure(
                    callsign, pilot, track, "stingray_marking_unclear",
                    airfield=self.airfield.name if self.airfield else "the airfield")
            if off:
                if not off.get("altitude_only"):
                    return self._stingray_bullseye_failure(
                        callsign, pilot, track,
                        "stingray_angels_and_position", angels=rounded,
                        **off)
                return self._say("stingray_angels_and_position", callsign,
                                 angels=rounded, **off)
            return self._say("stingray_angels_rounding", callsign,
                             angels=rounded)
        off = self._verify_picture(callsign, low, track)
        if off and off.get("reference_unclear"):
            return self._stingray_bullseye_failure(
                callsign, pilot, track, "stingray_marking_unclear",
                airfield=self.airfield.name if self.airfield else "the airfield")
        if off and off.get("turned_around"):
            pilot.stingray_bullseye_failures = 0
            return self._say("answer", callsign, agency=self.stingray_short,
                             answer=off["turned_around"])
        if off:
            if off.get("altitude_only"):
                return self._say("stingray_radar_contact_altitude", callsign,
                                 angels=off["actual_angels"])
            return self._stingray_bullseye_failure(
                callsign, pilot, track, "stingray_bullseye_challenge", **off)
        pilot.stingray_bullseye_failures = 0
        return self._say("stingray_radar_contact", callsign)

    def _stingray_bullseye_failure(self, callsign: str, pilot: PilotState,
                                  track: AircraftTrack | None, key: str,
                                  **fields: str) -> str:
        """Coach the first two bad pictures, then state the radar position."""
        pilot.stingray_bullseye_failures += 1
        if pilot.stingray_bullseye_failures > 3:
            return ""
        if pilot.stingray_bullseye_failures == 3 and track is not None:
            point = self._resolve_point("bullseye")
            if point is not None:
                label, (lat, lon) = point
                bearing, distance = bearing_distance(
                    lat, lon, track.lat, track.lon)
                return self._say(
                    "stingray_bullseye_fallback", callsign,
                    point=label,
                    bearing=f"{self._cockpit_bearing(bearing):03.0f}",
                    range=f"{distance:.0f}",
                    actual_angels=str(int(track.alt_ft / 1000.0 + 0.5)))
        return self._say(key, callsign, **fields)

    def _control_picture_reply(self, callsign: str, low: str,
                               track: AircraftTrack | None) -> str:
        """Check a Control-channel marking report against the live position."""
        if (re.search(r"\bmarking\b", low)
                and parse_marking_call(low) is None):
            return self._say("control_picture_unclear", callsign,
                             agency=self.control_short)
        if (re.search(r"\bbulls?\b", low)
                and parse_bullseye_call(low) is None):
            return self._say("control_picture_unclear", callsign,
                             agency=self.control_short)
        off = self._verify_picture(callsign, low, track)
        if off and off.get("reference_unclear"):
            return self._say("control_picture_unclear", callsign,
                             agency=self.control_short)
        if off and off.get("turned_around"):
            return self._say("answer", callsign, agency=self.control_short,
                             answer=off["turned_around"])
        if off:
            return self._say("control_picture_challenge", callsign,
                             agency=self.control_short, **off)
        return self._say("control_contact", callsign)

    def _verify_picture(self, callsign: str, low: str,
                        track: AircraftTrack | None) -> dict | None:
        """Check the position in a bullseye/marking call.

        Returns the challenge fields (``point``/``bearing``/``range``/
        ``angels``) when the position is off, ``turned_around`` with the whole
        answer when only the bearing is the wrong way round, or None when it checks out or
        states no position we can verify (the caller then acknowledges).
        """
        pilot = self.pilots.get(callsign)
        rough = pilot is None or pilot.phase != Phase.STINGRAY
        marking = parse_marking_call(low)
        if marking is not None:
            name, reported_bearing, reported_range = marking
            reported_variants = _picture_bra_variants(reported_bearing,
                                                       reported_range)
            point = self._resolve_point(name)
            if point is None:
                if track is None:
                    return {"reference_unclear": True}
                possible = [self._resolve_point("bullseye")]
                if self.airfield is not None:
                    possible.append(self._resolve_point(
                        self.airfield.name.lower()))
                possible = [candidate for candidate in possible if candidate]
                matching_points = []
                for candidate in possible:
                    _, (plat, plon) = candidate
                    bearing, distance = bearing_distance(
                        plat, plon, track.lat, track.lon)
                    bearing = self._cockpit_bearing(bearing)
                    error = min(
                        _position_error(said, (bearing, distance), rough,
                                        guessed=number > 0)
                        for number, said in enumerate(reported_variants))
                    if error <= 1:
                        matching_points.append((error, candidate))
                # Two that fit equally well are no answer.
                matching_points.sort(key=lambda match: match[0])
                point = (matching_points[0][1] if len(matching_points) == 1
                         or len(matching_points) > 1
                         and matching_points[0][0] < matching_points[1][0] - 0.2
                         else None)
                if point is None:
                    return {"reference_unclear": True}
        else:
            reported_variants = _picture_call_variants(low)
            if not reported_variants:
                return None
            point = self._resolve_point("bullseye")
        if track is None:
            return None
        if point is None:
            return {"reference_unclear": True}
        label, (plat, plon) = point
        bearing, distance = bearing_distance(plat, plon, track.lat, track.lon)
        # The pilot reports BRA in cockpit units (true − variation − rotation,
        # see _cockpit_bearing); the challenge answers the same way.
        bearing = self._cockpit_bearing(bearing)
        # STT sometimes joins a spoken "four" to the next figure: "for 57"
        # becomes 457 and "for 40" becomes 440. Consider those interpretations
        # only when the aircraft's actual BRA confirms one within tolerance.
        matched = next((candidate for number, candidate
                        in enumerate(reported_variants)
                        if _position_error(candidate, (bearing, distance),
                                           rough, guessed=number > 0) <= 1),
                       None)
        # Angels: the call states the altitude in thousands of feet. Only
        # checked when the pilot actually said it (it is optional in the SOP
        # call), and only when we have a live altitude.
        reported_angels = parse_angels(low)
        actual_angels = track.alt_ft / 1000.0
        rounded_actual_angels = int(actual_angels + 0.5)
        off_angels = (abs(reported_angels - rounded_actual_angels)
                      if reported_angels is not None else 0)
        if matched is not None and off_angels > ANGELS_TOLERANCE:
            return {"altitude_only": True,
                    "actual_angels": str(rounded_actual_angels)}
        if matched is not None:
            return None
        if any(_position_error((said + 180, miles), (bearing, distance), rough,
                               guessed=number > 0) <= 1
               for number, (said, miles) in enumerate(reported_variants)):
            # The bearing to the point instead of from it. We know where they
            # are, so teach it and go on.
            place = "Bulls" if label == "bullseye" else label
            angels = (f", angels {rounded_actual_angels}"
                      if off_angels > ANGELS_TOLERANCE else "")
            return {"turned_around":
                    f"radar contact. I show you {place} {bearing:03.0f} for "
                    f"{distance:.0f}{angels}. Give the bearing from {place}, "
                    "not to it"}
        return {"point": label, "bearing": f"{bearing:03.0f}",
                "range": f"{distance:.0f}",
                "actual_angels": str(rounded_actual_angels)}

    def _resolve_point(self, name: str) -> tuple[str, tuple[float, float]] | None:
        """Resolve a picture-call point name to (label, (lat, lon)), or None.

        Only points the trainer actually knows: the coalition bullseye and the
        served airfield (the SOP example names the field — "marking Kutaisi two
        zero zero for twenty"). Anything else returns None, so the call is
        acknowledged without a check instead of being verified against a guess.
        """
        if name == "bullseye":
            if self.bullseye is None:
                return None
            return "bullseye", self.bullseye
        if self.airfield is None:
            return None
        label = self.airfield.name
        known = {label.lower()}
        if label.lower() == "kutaisi":
            known.add("kutasi")  # common STT spelling of Kutaisi
        ctr = getattr(self.airfield.ctr, "name", "") or ""
        if ctr.lower().endswith(" ctr"):
            known.add(ctr[:-4].strip().lower())
        if name not in known:
            return None
        return label, (self.airfield.ctr.center_lat, self.airfield.ctr.center_lon)

    def _inbound_reply(self, callsign: str, pilot: PilotState,
                       track: AircraftTrack | None, low: str = "") -> str:
        """Distance-aware inbound clearance (outside vs inside the CTR)."""
        if track is None:
            return self._say("report_runway_in_sight", callsign)
        if track.inside:
            return self._say("inbound_inside", callsign,
                             position=self._from_field(track))
        gate = pilot.entry_gate or self._pick_entry_gate(track, low)
        return self._say("inbound_via_gate", callsign, gate=gate)

    def _pick_exit_gate(self, traffic: list | None = None) -> str:
        """Choose a runway-valid departure exit, favoring straight-out.

        `departure_gates` orders candidates by how closely they match runway
        heading. Give the first candidate 50% probability and split the rest
        evenly, so pilots get some gate variation without losing the common
        straight-out departure. The assigned result is stored on the pilot and
        reused by Tower. `traffic` remains in the signature for call-site
        compatibility; gate selection is intentionally independent of it.
        """
        if self.airfield is not None:
            candidates = self.airfield.departure_gates(self.runway)
            if candidates:
                if len(candidates) == 1:
                    return candidates[0]
                weights = [0.5] + [0.5 / (len(candidates) - 1)] * (
                    len(candidates) - 1)
                return random.choices(candidates, weights=weights, k=1)[0]
        gate = self.gates[0] if self.gates else "North"
        return gate

    @staticmethod
    def _exit_label(gate: str) -> str:
        """Gate name as spoken in a clearance: "West" -> "Exit West"."""
        return gate if gate.lower().startswith("exit ") else f"Exit {gate}"

    def _traffic_near_gate(self, gate: str, traffic: list,
                           radius_nm: float = 5.0) -> int:
        """How many live units are within `radius_nm` of `gate` (lower = freer)."""
        if self.airfield is None:
            return 0
        target = self.airfield.gates.get(gate.split()[-1])
        if target is None:
            return 0
        count = 0
        for unit in traffic:
            _, distance = bearing_distance(unit.lat, unit.lon,
                                           target[0], target[1])
            if distance <= radius_nm:
                count += 1
        return count

    def _join_turn(self, track: AircraftTrack | None, heading: float) -> str:
        """Turn direction for the Control join: "left"/"right"/"".

        Computed from the aircraft's current heading to the join heading, so a
        pilot already pointing at the gate gets "fly heading X" (no turn) rather
        than a canned "turn right". Without a live heading we fall back to
        "right" (the historical default).
        """
        if track is None or self.airfield is None:
            return "right"
        return self.airfield.turn_to_heading(track.heading, heading)

    def _at_pattern_alt(self, track: AircraftTrack | None) -> bool:
        """True if the aircraft is at/below pattern altitude (or we cannot tell).

        Control holds the Tower handoff until the arrival has actually descended
        to 1500 ft. Without a live track we trust the pilot (offline tests and
        a missing radar still hand off on the readback).
        """
        if track is None:
            return True
        return track.alt_ft <= PATTERN_ALT_FT + PATTERN_ALT_SLOP_FT

    def _lined_up(self, track: AircraftTrack | None) -> bool:
        """True if the aircraft is lined up on the runway (or we cannot tell).

        Without a live track we cannot verify, so we trust the pilot (offline
        behaviour unchanged). With a track, the takeoff clearance waits until
        the aircraft is at the threshold, pointing down the runway, stationary.
        """
        if track is None or self.airfield is None:
            return True
        return self.airfield.is_lined_up(
            track.lat, track.lon, track.heading, self.runway,
            speed_kt=getattr(track, "speed_kt", None))

    def _takeoff_turnout(self, pilot: PilotState) -> str:
        """The turnout clause for the takeoff clearance: "left"/"right"/"straight".

        The turnout follows the assigned exit: left and right turns are both
        stated. A straight-out departure is told "fly runway heading".
        """
        if self.airfield is None:
            return "straight"
        gate = pilot.exit_gate or self._pick_exit_gate()
        turn = self.airfield.exit_turn(gate, self.runway)
        if turn == "right":
            return "right"
        if turn == "left":
            return "left"
        return "straight"

    @staticmethod
    def _clear_arrival_state(pilot: PilotState) -> None:
        """Drop the previous arrival's one-shot state before a new sortie.

        Done at takeoff rather than at the Ground handoff: `cleared_landing`
        still protects a rolling-out aircraft from an incursion warning.
        """
        pilot.led = pilot.alone = False
        pilot.cleared_landing = False
        pilot.landing_clearance_readback_received = False
        pilot.already_cleared_landing_reminder_sent = False
        pilot.break_cleared = False
        pilot.pattern_flown = False
        pilot.radar_pattern_seen = False
        pilot.go_around_issued = False
        pilot.go_around_circuit = False
        AtcBrain._forget_touch_and_go(pilot)
        pilot.awaiting_landing = False
        pilot.landing_ready_announced = False
        pilot.descend_issued = False
        pilot.descend_intermediate = False
        pilot.descend_step_ft = 0
        pilot.descend_readback = False
        pilot.tower_handoff_announced = False
        pilot.landing_handoff_announced = False
        pilot.landing_exit_instruction_announced = False
        pilot.landing_exit_readback_feedback_sent = False
        pilot.landing_rollout_seen = False
        pilot.landing_runway = ""
        pilot.landing_exit_side = ""

    def _takeoff_clearance(self, callsign: str, pilot: PilotState) -> str:
        """The takeoff clearance, with the turnout following the departure exit.

        Master Arms: "<callsign>, right turnout, cleared for take-off runway 25".
        State the assigned left or right turnout; a straight-out departure is
        told "fly runway heading".
        """
        self.begin_departure(pilot)
        self._cover_takeoff(callsign)
        turnout = self._takeoff_turnout(pilot)
        if turnout == "right":
            return self._say("lineup_readback", callsign, turnout=turnout)
        if turnout == "straight":
            return self._say("lineup_readback_straight", callsign)
        return self._say("lineup_readback_left", callsign)

    def begin_departure(self, pilot: PilotState) -> None:
        """The flight takes off now, with or without a clearance."""
        pilot.phase = Phase.TAKEOFF
        pilot.awaiting_takeoff = False
        pilot.lineup_readback = False
        # A pilot can land, taxi, and depart again in the same DCS spawn. The
        # Tower->Control handoff is one-shot per departure, not per spawn.
        pilot.departure_handoff_announced = False
        pilot.departure_handoff_gate = ""
        pilot.departure_handoff_zone_seen = False
        pilot.departure_previous_range_nm = None
        pilot.departure_previous_bearing_deg = None
        pilot.readback_fails = 0
        pilot.control_checkin_received = False
        pilot.climb_issued = False
        pilot.departure_climb_angels = None
        pilot.stingray_handoff_announced = False
        pilot.stingray_radar_contact_confirmed = False
        self._abandon_stingray_training_task(pilot)
        pilot.arrival_join_issued = False
        self._remember_arrival_join(pilot, None)
        pilot.parking_cleared = False
        self._clear_arrival_state(pilot)
        # The clearance covers the flight, so wingmen start fresh as well. One
        # still in the arrival flow keeps its active clearances.
        for wing in self._flight_members(pilot.callsign):
            wing_state = self.pilots.get(wing)
            if wing_state is not None and wing_state.phase not in (
                    Phase.INBOUND, Phase.LANDING):
                self._clear_arrival_state(wing_state)

    def _airborne(self, pilot: PilotState,
                  track: AircraftTrack | None) -> bool:
        """True for a departure that has left the ground."""
        return pilot.phase == Phase.AIRBORNE or (
            pilot.phase == Phase.TAKEOFF and track is not None
            and self.airfield is not None
            and track.alt_ft > self.airfield.elevation_ft + 200)

    def _inside_ctr(self, track: AircraftTrack | None) -> bool:
        """True if the aircraft is inside the CTR footprint below the ceiling.

        Used to catch a departure that checks in with Control too early: Tower
        owns the zone up to the ceiling, so Control must not clear them up
        through it. Without a live track we cannot tell, so we do not block.
        """
        if track is None or self.airfield is None:
            return False
        return self.airfield.ctr.contains(track.lat, track.lon, track.alt_ft)

    def _departure_gate(self, pilot: PilotState) -> str:
        """The departure exit gate to name (assigned, else the runway default)."""
        return pilot.exit_gate or self._pick_exit_gate()

    def _pick_entry_gate(self, track: AircraftTrack | None,
                         low: str = "", pilot: PilotState | None = None) -> str:
        """Arrival entry point.

        A gate the pilot **requested** (or was previously cleared) is honoured
        first, so an approved "request Entry North" survives the inbound call.
        Otherwise it is the gate that best sets up the landing: the CTR is
        joined from the **approach side**, so we suggest the gate aligned with
        the reciprocal of the landing heading (Kutaisi 25 -> Entry East, 07 ->
        Entry West) — the common-sense straight-in entry, matching the Master
        Arms practice. The pilot's reported *position* does not change it. Falls
        back to the nearest gate to the live position, then a default.
        """
        if pilot is not None and pilot.entry_gate:
            return pilot.entry_gate
        if self.airfield is not None:
            gate = self.airfield.best_entry_gate(self.runway)
            if gate:
                return f"Entry {gate}"
        if track is not None and self.gate_locator is not None:
            gate = self.gate_locator(track.lat, track.lon)
            if gate:
                return f"Entry {gate}"
        return "Entry East"

    def _requested_gate(self, low: str) -> str | None:
        """A gate explicitly requested ("request Entry North", "we'd like Entry
        West"), as an "Entry X" label, or None.

        Requires a request verb *and* a gate name, so a bare directional position
        report ("35 miles north") is not mistaken for a request.
        """
        # Do not turn an outbound exit request/report into an inbound Entry
        # merely because it contains a direction ("request exit west").
        if re.search(r"\bexit\b", low):
            return None
        if not re.search(r"\b(request(?:ing)?|like|prefer|would like|"
                         r"asking for)\b", low):
            return None
        return self._spoken_gate(low)

    def _spoken_gate(self, low: str) -> str | None:
        """Entry gate named in the transmission, e.g. 'north' -> 'Entry North'."""
        for gate in self.gates:
            if re.search(rf"\b{re.escape(gate.lower())}\b", low):
                return f"Entry {gate}"
        return None

    def _at_entry(self, track: AircraftTrack | None, gate: str) -> bool:
        """True if near the named gate and aligned with its radial entry arc.

        Used to cross-check an "at the entry" report before handing the flight
        to Tower. Without a live track we cannot tell, so we trust the pilot
        (offline behaviour unchanged).
        """
        if track is None or self.airfield is None:
            return True
        name = gate.split()[-1]  # "Entry West" -> "West"
        target = self.airfield.gates.get(name)
        if target is None:
            return True
        position = self.airfield.gate_arc_position(
            track.lat, track.lon, gate)
        return (position is not None
                and 0 <= position[2] - position[1] <= ENTRY_REPORT_RADIUS_NM
                and self.airfield.in_gate_arc_sector(
                    track.lat, track.lon, gate,
                    GATE_ARC_HALF_ANGLE_DEG))

    def _distance_to_gate(self, track: AircraftTrack | None,
                          gate: str) -> float | None:
        """Distance (NM) from the aircraft to `gate`, or None if unknown."""
        if track is None or self.airfield is None:
            return None
        name = gate.split()[-1]  # "Entry West" -> "West"
        target = self.airfield.gates.get(name)
        if target is None:
            return None
        _, distance = bearing_distance(track.lat, track.lon,
                                       target[0], target[1])
        return distance

    @staticmethod
    def _above_ground(ground_ft: float) -> int:
        """Lowest whole thousand feet that clears `ground_ft`."""
        return math.ceil((ground_ft + TERRAIN_CLEARANCE_FT) / 1000) * 1000

    def _ground_beyond(self, gate: str, range_nm: float) -> int:
        """Highest ground straight out from an exit, 0 if unknown."""
        point = (self.airfield.gates.get(gate.split()[-1])
                 if self.airfield is not None and gate else None)
        if point is None:
            return 0
        ctr = self.airfield.ctr
        _, distance = bearing_distance(ctr.center_lat, ctr.center_lon, *point)
        scale = range_nm / distance
        beyond = (point[0] + (point[0] - ctr.center_lat) * scale,
                  point[1] + (point[1] - ctr.center_lon) * scale)
        return self.terrain.highest_between(point, beyond) or 0

    def _high_exit(self, gate: str) -> bool:
        """True if a flight leaving through `gate` soon meets high ground."""
        return (self._ground_beyond(gate, HIGH_EXIT_RANGE_NM)
                > HIGH_EXIT_GROUND_FT)

    def _contact_control(self, callsign: str, pilot: PilotState,
                         note: str = "") -> str:
        """Tower's handoff to Control, with a climb where mountains wait."""
        gate = pilot.departure_handoff_gate or pilot.exit_gate
        push = self._say("contact_control_terrain" if self._high_exit(gate)
                         else "contact_control", callsign)
        if note:
            # In the same call the callsign and "Tower" are not said twice, and
            # what to do next replaces "continue as cleared".
            note = note.replace("; continue as cleared", "")
            push = push.split(", ", 2)[2]
            push = note + push[0].upper() + push[1:]
        return push

    def _arrival_ground(self, track: AircraftTrack | None,
                        gate: str) -> int:
        """Highest ground between the aircraft and `gate`, 0 if unknown."""
        point = (self.airfield.gates.get(gate.split()[-1])
                 if self.airfield is not None and gate else None)
        if track is None or point is None:
            return 0
        return self.terrain.highest_between((track.lat, track.lon), point) or 0

    def _levels_in_use(self, callsign: str) -> set[int]:
        """Altitudes (ft) Control has given to other flights over terrain.

        Climbs not yet with Stingray, and arrivals on a step above the SOP
        5000 ft. A flight shares its own level.
        """
        levels = set()
        for other, state in self.pilots.items():
            if other == callsign or self._same_flight(other, callsign):
                continue
            if (state.phase == Phase.AIRBORNE and state.climb_issued
                    and state.departure_climb_angels):
                levels.add(state.departure_climb_angels * 1000)
            if (state.phase == Phase.INBOUND and not state.descend_issued
                    and state.descend_step_ft > DESCENT_INTERMEDIATE_FT):
                levels.add(state.descend_step_ft)
        return levels

    def _descent_step(self, callsign: str, pilot: PilotState,
                      step_ft: int, altitude_ft: float) -> str:
        """Clear an arrival down to an altitude on the way.

        A step over terrain takes the next free thousand when another flight
        has that level, as long as it is still a descent.
        """
        if step_ft > DESCENT_INTERMEDIATE_FT:
            taken = self._levels_in_use(callsign)
            top = min(altitude_ft, pilot.descend_step_ft or altitude_ft)
            step_ft = next((level for level in range(step_ft, int(top), 1000)
                            if level not in taken), step_ft)
        pilot.descend_intermediate = True
        pilot.descend_step_ft = step_ft
        return self._say("control_descend_step_terrain"
                         if step_ft > DESCENT_INTERMEDIATE_FT
                         else "control_descend_step", callsign,
                         altitude=f"{step_ft} feet")

    def _final_descent(self, callsign: str, pilot: PilotState,
                       ground_ft: int) -> str:
        """Clear an arrival down to pattern altitude."""
        pilot.descend_issued = True
        # `descend_readback` tracks the most recent clearance: a readback of
        # the earlier step must not count for this one.
        pilot.descend_readback = False
        return self._say("control_descend_terrain"
                         if ground_ft > FINAL_DESCENT_MAX_GROUND_FT
                         else "control_descend", callsign)

    def _descend_reply(self, callsign: str, pilot: PilotState,
                       track: AircraftTrack | None) -> str:
        """Issue the arrival descent based on distance to the assigned gate.

        Beyond `DESCENT_INTERMEDIATE_NM`, Control steps the arrival down to
        5000 ft. At or within that distance, issue 1500 ft directly, even if
        the aircraft has not reached 5000 ft. This avoids issuing the two
        instructions close together. A separate monitor backs up the final
        descent at `DESCENT_FINAL_NM` if the voice exchange is missed. Without
        a live position we issue the final descent, matching the documented
        Master Arms example.

        High ground on the way to the gate raises the 5000 ft step, and keeps
        the step in place of 1500 ft until the ground ahead allows that.
        """
        gate = pilot.entry_gate or self._pick_entry_gate(track, None, pilot)
        distance = self._distance_to_gate(track, gate)
        ground = self._arrival_ground(track, gate)
        step = max(DESCENT_INTERMEDIATE_FT, self._above_ground(ground))
        intermediate_due = (distance is not None
                            and (distance > DESCENT_INTERMEDIATE_NM
                                 or (ground > FINAL_DESCENT_MAX_GROUND_FT
                                     and distance > DESCENT_LATEST_NM)))
        # Never clear an aircraft to descend to an altitude it has already
        # reached. Treat the 5000 ft step as satisfied when the live track is
        # already at or below it, while leaving the final descent armed for
        # the entry area.
        if (track is not None
                and track.alt_ft <= step
                and intermediate_due):
            pilot.descend_intermediate = True
            pilot.descend_step_ft = pilot.descend_step_ft or step
            pilot.descend_readback = True
            if track.alt_ft <= PATTERN_ALT_FT:
                # The final target is already met too; don't issue a climb or
                # wait for a descent readback that cannot be required.
                pilot.descend_issued = True
            return ""
        if intermediate_due:
            if pilot.descend_intermediate:
                # Already stepped down; this is the readback. Stay silent — the
                # next instruction (the final descent) follows once closer and
                # lower, so the controller does not acknowledge (see
                # check_arrival_descent).
                pilot.descend_readback = True
                return ""
            return self._descent_step(
                callsign, pilot, step, track.alt_ft if track else 0)
        if track is not None and track.alt_ft <= PATTERN_ALT_FT:
            pilot.descend_issued = True
            pilot.descend_readback = True
            return ""
        return self._final_descent(callsign, pilot, ground)

    def check_departure_handoff(self, callsign: str,
                                track: AircraftTrack | None) -> str | None:
        """Push a departure to Control after it crosses an outbound gate arc.

        Tower initiates the Control handoff when radar shows the flight passing
        an outbound exit arc. A pilot report is not needed to trigger it. If
        the pilot passes a different configured departure gate, hand off there
        and coach the deviation.
        """
        pilot = self._pilot(callsign)
        if (pilot.phase != Phase.TAKEOFF or pilot.departure_handoff_announced
                or track is None or self.airfield is None):
            return None
        current_bearing, current_range = bearing_distance(
            self.airfield.ctr.center_lat, self.airfield.ctr.center_lon,
            track.lat, track.lon)
        previous_range = pilot.departure_previous_range_nm
        previous_bearing = pilot.departure_previous_bearing_deg
        pilot.departure_previous_range_nm = current_range
        pilot.departure_previous_bearing_deg = current_bearing
        if self.airfield.is_over_runway(track.lat, track.lon):
            return None
        gates = self.airfield.departure_gates(self.runway)
        passed_gate = next((gate for gate in gates
                            if (self.airfield.gate_arc_crossed_outbound(
                                    previous_range, previous_bearing,
                                    track.lat, track.lon, gate)
                                if (previous_range is not None
                                    and previous_bearing is not None) else
                                self.airfield.gate_arc_passed_outbound(
                                    track.lat, track.lon, gate))), None)
        if passed_gate is None:
            # Crossed the arc beside its corridor and joined it further out.
            passed_gate = next((gate for gate in gates
                                if self.airfield.gate_arc_passed_outbound(
                                    track.lat, track.lon, gate)), None)
        if passed_gate is None:
            fallback = self.airfield.departure_climb_fallback_geometry(
                self.runway)
            if (fallback is None
                    or current_range < fallback["radius_nm"]):
                return None
            # No modeled exit was used. The outer fallback still gives the
            # flight a Tower-to-Control handoff before climb is issued.
            pilot.departure_handoff_gate = ""
        else:
            pilot.departure_handoff_gate = passed_gate
        pilot.departure_handoff_zone_seen = False
        pilot.departure_handoff_announced = True
        # Crossing the departure exit makes the flight physically airborne,
        # even though its checked-in radio agency remains Tower until it calls
        # Control. These are separate pieces of state.
        pilot.phase = Phase.AIRBORNE
        pilot.pending_handoff_to = Controller.CONTROL.value
        note = self._exit_deviation_note(pilot, passed_gate)
        pilot.departure_previous_range_nm = None
        pilot.departure_previous_bearing_deg = None
        return self._contact_control(callsign, pilot, note)

    def _exit_deviation_note(self, pilot: PilotState,
                             passed_gate: str | AircraftTrack | None) -> str:
        """Coach only when the aircraft actually leaves through another gate."""
        if isinstance(passed_gate, AircraftTrack):
            track = passed_gate
            passed_gate = None
            if self.airfield is not None:
                passed_gate = next((gate for gate in
                                    self.airfield.departure_gates(self.runway)
                                    if self.airfield.gate_arc_passed_outbound(
                                        track.lat, track.lon, gate)), None)
        if passed_gate is None:
            return ""
        if not pilot.exit_gate or passed_gate == pilot.exit_gate:
            return ""
        return self._say("exit_deviation", pilot.callsign,
                         assigned_gate=self._exit_label(pilot.exit_gate)) + " "

    def check_departure_climb(self, callsign: str,
                              track: AircraftTrack | None) -> str | None:
        """Climb after check-in or a deliberately late radar fallback.

        A missed check-in gets a local fallback when radar observes the flight
        leave the existing Tower handoff zone for its assigned exit. A wrong
        or missed exit waits for the outer fallback circle. Fires once.
        """
        pilot = self._pilot(callsign)
        if (pilot.phase != Phase.AIRBORNE or pilot.climb_issued or track is None
                or self.airfield is None):
            return None
        if pilot.control_checkin_received:
            if self._inside_ctr(track):
                return None
            return self._issue_departure_climb(callsign, pilot)

        fallback = self.airfield.departure_climb_fallback_geometry(
            self.runway)
        fallback_radius = (fallback["radius_nm"] if fallback
                           else float("inf"))
        assigned_exit = pilot.exit_gate
        correct_exit = (pilot.departure_handoff_gate
                        and pilot.departure_handoff_gate == assigned_exit)
        if correct_exit:
            inside_handoff_zone = self.airfield.in_arrival_handoff_zone(
                track.lat, track.lon, assigned_exit)
            if inside_handoff_zone:
                pilot.departure_handoff_zone_seen = True
                return None
            if not pilot.departure_handoff_zone_seen:
                # If radar skipped over the whole zone between samples, the
                # outer fallback circle remains the backstop.
                if self.airfield.ctr.distance_nm(
                        track.lat, track.lon) < fallback_radius:
                    return None
        elif self.airfield.ctr.distance_nm(
                track.lat, track.lon) < fallback_radius:
            return None
        # Mark the inferred check-in so the ordinary assigned-Angels Stingray
        # handoff can still follow this radar-issued climb.
        pilot.control_checkin_received = True
        return self._issue_departure_climb(callsign, pilot)

    def _issue_departure_climb(self, callsign: str,
                               pilot: PilotState) -> str:
        """Assign and issue this departure's one-time climb target."""
        if pilot.departure_climb_angels is None:
            ground = self._ground_beyond(
                pilot.departure_handoff_gate or pilot.exit_gate,
                CLIMB_GROUND_RANGE_NM)
            level = max(self._next_departure_climb_angels,
                        self._above_ground(ground) // 1000)
            taken = self._levels_in_use(callsign)
            while level * 1000 in taken and level < DEPARTURE_CLIMB_ANGELS_MAX:
                level += 1
            pilot.departure_climb_angels = level
            # Go on from the level given, so the next departure gets another.
            self._next_departure_climb_angels = level + 1
            if self._next_departure_climb_angels > DEPARTURE_CLIMB_ANGELS_MAX:
                self._next_departure_climb_angels = DEPARTURE_CLIMB_ANGELS_MIN
        pilot.climb_issued = True
        return self._say("control_climb", callsign,
                         angels=pilot.departure_climb_angels)

    def check_stingray_handoff(self, callsign: str,
                               track: AircraftTrack | None) -> str | None:
        """Push a climbed departure to Stingray at its assigned Angels level.

        The trainer's round-robin target (12–18) is stored per flight. Keep the
        handoff threshold tied to that assignment so one flight's climb cannot
        trigger another flight's push. Fires once.
        """
        pilot = self._pilot(callsign)
        if (pilot.phase != Phase.AIRBORNE or not pilot.control_checkin_received
                or not pilot.climb_issued
                or pilot.stingray_handoff_announced or track is None):
            return None
        if self._inside_ctr(track):
            return None
        target_angels = (pilot.departure_climb_angels
                         or DEFAULT_DEPARTURE_CLIMB_ANGELS)
        if track.alt_ft < target_angels * 1000 - ANGELS_HANDOFF_SLOP_FT:
            return None
        pilot.stingray_handoff_announced = True
        pilot.pending_handoff_to = Controller.STINGRAY.value
        return self._say("contact_stingray", callsign)

    def _request_stingray_training_task(
            self, callsign: str, pilot: PilotState,
            track: AircraftTrack | None) -> str:
        """Assign an opt-in training point in the configured annulus."""
        # No earlier call is required: Stingray sees the flight on radar, and
        # asking for work is a check-in. After an RTB it is a change of mind.
        if not self._join_tactical(pilot, track):
            return self._say("stingray_training_not_ready", callsign)
        self._resume_tactical(pilot)
        # Assignment uses the configured zone and Bullseye, not the pilot's
        # current position. A live track is only needed to monitor completion.
        if (self.airfield is None or self.bullseye is None
                or not self.airfield.has_stingray_training_zone):
            return self._say("stingray_training_unavailable", callsign)
        active = next((task for task in reversed(pilot.stingray_training_tasks)
                       if not task["completed"] and not task["abandoned"]),
                      None)
        if active is not None:
            bearing, distance = bearing_distance(
                self.bullseye[0], self.bullseye[1],
                active["target_lat"], active["target_lon"])
            return self._say(
                "stingray_training_active", callsign,
                bearing=self._format_cockpit_bearing(bearing),
                range=f"{distance:.0f}", angels=active["angels"])
        target = self.airfield.random_stingray_training_target()
        if target is None:
            return self._say("stingray_training_unavailable", callsign)
        ground = self.terrain.highest(*target, radius_nm=5.0) or 0
        angels = max(pilot.departure_climb_angels
                     or DEFAULT_DEPARTURE_CLIMB_ANGELS,
                     self._above_ground(ground) // 1000)
        bearing, distance = bearing_distance(
            self.bullseye[0], self.bullseye[1], target[0], target[1])
        task = {
            "task_id": len(pilot.stingray_training_tasks) + 1,
            "target_lat": target[0],
            "target_lon": target[1],
            "angels": angels,
            "radius_nm": self.airfield.stingray_training_target_radius_nm,
            "altitude_tolerance_ft":
                self.airfield.stingray_training_altitude_tolerance_ft,
            "assigned_at": time.time(),
            "completed": False,
            "completed_at": None,
            "abandoned": False,
            "inside_samples": 0,
            "altitude_cue_sent": False,
            "readback_complete": False,
            "readback_fails": 0,
            "bearing": self._format_cockpit_bearing(bearing),
            "range": f"{distance:.0f}",
        }
        pilot.stingray_training_tasks.append(task)
        reply = self._say(
            "stingray_training_task", callsign,
            bearing=self._format_cockpit_bearing(bearing),
            range=f"{distance:.0f}", angels=angels)
        task["readback_clearance"] = reply
        pilot.last_clearance = reply
        pilot.readback_replay = reply
        return reply

    @staticmethod
    def _task_figures(low: str, task: dict) -> str:
        """A readback of `task` with its position as the task gives it, where
        speech recognition ran the same figures together."""
        normalized = re.sub(r"\bbooth\b", "Bulls", low,
                            flags=re.IGNORECASE)
        # Whisper can fuse "Bulls" into "both" after a fluent "proceed"
        # readback. Other number/altitude slips are normalized at input.
        normalized = re.sub(r"\bproceed\s+both\b", "proceed to Bulls",
                            normalized, flags=re.IGNORECASE)
        bearing = task["bearing"]
        distance = task["range"]
        normalized = re.sub(
            # Whisper sometimes renders the spoken "for" as a digit 4 and
            # glues it between the three-digit bearing and range.
            rf"\b{re.escape(bearing)}(?:4)?{re.escape(distance)}\b",
            f"Bulls {bearing} range {distance}", normalized,
            flags=re.IGNORECASE)
        # Whisper can split the same fusion at a pause after dropping the
        # bearing's leading zero: "Bulls 46, 453" for "Bulls 046 for 53".
        # Consume the leading 4 only when the remaining digits exactly match
        # this task's expected range.
        spoken_bearing = bearing.lstrip("0") or "0"
        normalized = re.sub(
            rf"\b(?:bulls?|bull'?s?eye)\s+0?{re.escape(spoken_bearing)}"
            rf"\s*[, ]+\s*4{re.escape(distance)}\b",
            f"Bulls {bearing} for {distance}", normalized,
            flags=re.IGNORECASE)
        # The general STT number decoder treats "for" as a possible spoken
        # four between adjacent figures. Here it is the Bulls-range preposition.
        normalized = re.sub(
            rf"\b(?:bulls?|bull'?s?eye)\s+{re.escape(bearing)}\s+for\s+"
            rf"{re.escape(distance)}\b",
            f"Bulls {bearing} range {distance}", normalized,
            flags=re.IGNORECASE)
        return normalized

    def _stingray_training_readback(self, callsign: str, pilot: PilotState,
                                    task: dict, low: str) -> str:
        """Check a pilot's readback of the currently assigned task order."""
        clearance = task.get("readback_clearance", "")
        normalized = self._task_figures(low, task)
        pilot.last_readback = True
        pilot.readback_replay = clearance
        item = self._readback_item(normalized, clearance)
        right = self._right_in_task(normalized, task)
        if item is not None and task.get("read_back"):
            # What was right before does not have to be said again.
            missing = [part for part in self._task_parts(task) if part not in right]
            item = self._join_readback_items(missing) if missing else None
        task["read_back"] = right
        if item is None:
            pilot.readback_pending = False
            task["readback_fails"] = 0
            task["readback_complete"] = True
            return self._say("readback_correct", callsign,
                             agency=self.stingray_short)
        task["readback_fails"] = task.get("readback_fails", 0) + 1
        exhausted = task["readback_fails"] > self.readback_retries
        reply = self._readback_failure_reply(
            callsign, item, Controller.STINGRAY, task["readback_fails"])
        if exhausted:
            task["readback_complete"] = True
            task["readback_fails"] = 0
            task["readback_let_go_at"] = time.time()
            pilot.readback_pending = False
        return reply

    @staticmethod
    def _task_parts(task: dict) -> dict[str, str]:
        """What to read back of a task: how we name it, and how it is said."""
        return {f"Bulls {task['bearing']}": f"Bulls {task['bearing']}",
                f"Bulls range {task['range']}": f"for {task['range']}",
                f"Angels {task['angels']}": f"Angels {task['angels']}"}

    def _right_in_task(self, low: str, task: dict) -> list[str]:
        """The parts of a task that were read back right, now or before."""
        return [name for name, said in self._task_parts(task).items()
                if name in task.get("read_back", ())
                or self._readback_item(low, said) is None]

    def _late_task_readback(self, callsign: str, task: dict,
                            low: str) -> str | None:
        """The rest of a readback, after "no further readback needed". None for
        another call: a position report has none of the figures of the task."""
        since = time.time() - task.get("readback_let_go_at", 0.0)
        if (not 0 <= since <= LATE_READBACK_S
                or re.search(r"\b(?:marking|request\w*|say again)\b", low)):
            return None
        said = self._task_figures(low, task)
        if not self._right_in_task(said, {**task, "read_back": ()}):
            return None
        task["read_back"] = self._right_in_task(said, task)
        if len(task["read_back"]) < len(self._task_parts(task)):
            return ""
        task["readback_let_go_at"] = 0.0
        return self._say("readback_correct", callsign,
                         agency=self.stingray_short)

    @staticmethod
    def _abandon_stingray_training_task(pilot: PilotState) -> None:
        """Stop monitoring an unfinished task while keeping its debrief mark."""
        task = next((item for item in reversed(pilot.stingray_training_tasks)
                     if not item["completed"] and not item["abandoned"]),
                    None)
        if task is not None:
            task["abandoned"] = True
            task["abandoned_at"] = time.time()

    def _cancel_stingray_training_task(self, callsign: str,
                                       pilot: PilotState) -> str:
        """Cancel the active optional task without leaving the Stingray leg."""
        active = next((task for task in reversed(
            pilot.stingray_training_tasks)
            if not task["completed"] and not task["abandoned"]), None)
        if active is None:
            return self._say("stingray_training_no_active", callsign)
        self._abandon_stingray_training_task(pilot)
        return self._say("stingray_training_cancelled", callsign)

    def check_stingray_training_task(self, callsign: str,
                                    track: AircraftTrack | None
                                    ) -> str | None:
        """Complete an assigned task after stable entry into its 3D cylinder."""
        pilot = self._pilot(callsign)
        if (pilot.phase != Phase.STINGRAY or pilot.rtb_requested
                or pilot.with_tanker or track is None):
            return None
        task = next((item for item in reversed(pilot.stingray_training_tasks)
                     if not item["completed"] and not item["abandoned"]),
                    None)
        if task is None:
            return None
        _, distance = bearing_distance(
            task["target_lat"], task["target_lon"], track.lat, track.lon)
        horizontal_inside = distance <= task["radius_nm"]
        target_altitude = task["angels"] * 1000
        altitude_error = track.alt_ft - target_altitude
        inside = (horizontal_inside
                  and abs(altitude_error) <= task["altitude_tolerance_ft"])
        if not inside:
            task["inside_samples"] = 0
            if (horizontal_inside
                    and not task.get("altitude_cue_sent", False)):
                task["altitude_cue_sent"] = True
                return self._say(
                    "stingray_training_altitude", callsign,
                    direction="above" if altitude_error > 0 else "below",
                    angels=task["angels"])
            return None
        task["inside_samples"] += 1
        if task["inside_samples"] < STINGRAY_TRAINING_INSIDE_SAMPLES:
            return None
        task["completed"] = True
        task["completed_at"] = time.time()
        return self._say("stingray_training_complete", callsign)

    def check_stingray_rtb_handoff(self, callsign: str,
                                   track: AircraftTrack | None) -> str | None:
        """One delayed Stingray-to-Control push after an RTB call.

        The MA SOP gives a broad 25–80 NM window. A single midpoint trigger
        avoids repeated pushes when a flight orbits. Wait briefly after RTB so
        the acknowledgement and frequency change are not back-to-back; pilots
        can request Control at any time if they missed the push.
        """
        pilot = self._pilot(callsign)
        if (pilot.phase != Phase.STINGRAY or not pilot.rtb_requested
                or pilot.with_tanker or pilot.rtb_control_handoff_announced
                or pilot.pending_handoff_to == Controller.CONTROL.value
                or track is None):
            return None
        if track.distance_nm > RTB_CONTROL_HANDOFF_NM:
            return None
        if time.monotonic() < pilot.rtb_control_handoff_not_before:
            return None
        pilot.rtb_control_handoff_announced = True
        pilot.pending_handoff_to = Controller.CONTROL.value
        return self._say("stingray_contact_control", callsign)

    def check_arrival_tower_handoff(self, callsign: str,
                                    track: AircraftTrack | None) -> str | None:
        """Push arrivals in the assigned gate lead-in zone; keep late fallbacks.

        This is a spatial handoff: neither the final descent transmission nor
        its readback can block the handoff. The lead-in zone is armed only after
        Control assigns an entry. Crossing the entry arc and entering the CTR
        remain fallbacks so missed routing/dialogs cannot strand the flight.
        """
        pilot = self._pilot(callsign)
        if (pilot.phase != Phase.INBOUND
                or pilot.checked_in_at != Controller.CONTROL.value
                or pilot.tower_handoff_announced
                or pilot.pending_handoff_to == Controller.TOWER.value
                or track is None or self.airfield is None):
            return None
        gate = pilot.entry_gate or self._pick_entry_gate(track, None, pilot)
        position = self.airfield.gate_arc_position(track.lat, track.lon, gate)
        previous_range = pilot.arrival_previous_range_nm
        previous_bearing = pilot.arrival_previous_bearing_deg
        pilot.arrival_previous_range_nm = position[1] if position else None
        pilot.arrival_previous_bearing_deg = position[0] if position else None

        gate_name = gate.split()[-1]
        gate_pos = self.airfield.gates.get(gate_name)
        lead_zone = False
        if gate_pos is not None:
            to_gate_bearing, gate_range = bearing_distance(
                track.lat, track.lon, gate_pos[0], gate_pos[1])
            previous_gate_range = pilot.arrival_previous_gate_range_nm
            pilot.arrival_previous_gate_range_nm = gate_range
            closing_on_gate = bool(
                previous_gate_range is not None
                and gate_range < previous_gate_range - 0.02)
            heading_to_gate = abs(
                (track.heading - to_gate_bearing + 180) % 360 - 180) <= 90
            moving_toward_gate = closing_on_gate or (
                track.speed_kt > 20 and heading_to_gate)
            lead_zone = bool(
                pilot.arrival_join_issued
                and moving_toward_gate
                and self.airfield.in_arrival_handoff_zone(
                    track.lat, track.lon, gate,
                    angle_deg=(self.airfield
                               .arrival_tower_handoff_zone_angle_deg),
                    radius_nm=(self.airfield
                               .arrival_tower_handoff_zone_radius_nm)))
        else:
            pilot.arrival_previous_gate_range_nm = None

        crossed_arc = bool(
            position
            and self.airfield.in_gate_arc_sector(
                track.lat, track.lon, gate, GATE_ARC_HALF_ANGLE_DEG)
            and (position[1] <= position[2]
                 or (previous_range is not None
                     and previous_bearing is not None
                     and self.airfield.gate_arc_crossed_inbound(
                         previous_range, previous_bearing,
                         track.lat, track.lon, gate))))
        ctr_fallback = self.airfield.ctr.contains_horizontal(
            track.lat, track.lon)
        if not lead_zone and not crossed_arc and not ctr_fallback:
            return None
        pilot.tower_handoff_announced = True
        pilot.pending_handoff_to = Controller.TOWER.value
        pilot.arrival_previous_range_nm = None
        pilot.arrival_previous_bearing_deg = None
        pilot.arrival_previous_gate_range_nm = None
        # Over high ground the last descent may still be waiting.
        if (track.alt_ft > PATTERN_ALT_FT and pilot.descend_step_ft
                and not pilot.descend_issued
                and self._arrival_ground(track, gate)
                > FINAL_DESCENT_MAX_GROUND_FT):
            pilot.descend_issued = True
            return self._say("contact_tower_terrain", callsign)
        return self._say("contact_tower_from_control", callsign)

    def check_arrival_descent(self, callsign: str,
                              track: AircraftTrack | None) -> str | None:
        """Issue the final arrival descent at the distance backstop.

        Control normally steps arrivals down through 5000 ft via the voice
        exchange. The 15 NM gate distance is an independent safety net: it
        still issues the 1500 ft instruction if the pilot missed the earlier
        step-down, its readback, or never descended to 5000 ft. The Tower
        handoff zone is closer to the entry, so this gives Control a chance to
        make the call before transferring the aircraft. Fires once.

        Over high ground 1500 ft waits for the terrain, down to
        `DESCENT_LATEST_NM`, and the flight is stepped down behind the peaks.
        """
        pilot = self._pilot(callsign)
        if (pilot.phase != Phase.INBOUND
                or pilot.pending_handoff_to == Controller.TOWER.value
                or pilot.descend_issued
                or (pilot.arrival_join_issued
                    and not pilot.arrival_join_readback_complete)):
            return None
        if (pilot.rtb_requested and not pilot.arrival_join_issued
                and pilot.checked_in_at == Controller.CONTROL.value):
            # The turn always goes before the descent. Let them say where they
            # are first; if they do not, radar knows (debrief 2026-12-25).
            if self._may_still_report(callsign):
                return None
            return self._join_after_rtb(callsign, pilot, track)
        if pilot.arrival_join_readback_timed_out:
            # The final no-readback reminder releases the serial voice flow.
            # Run the same distance-based descent step the successful join
            # readback would have triggered (5000 ft when far out, 1500 ft
            # when already inside the intermediate gate).
            pilot.arrival_join_readback_timed_out = False
            reply = self._descend_reply(callsign, pilot, track)
            return reply or None
        gate = pilot.entry_gate or self._pick_entry_gate(track, None, pilot)
        distance = self._distance_to_gate(track, gate)
        ground = self._arrival_ground(track, gate)
        if (distance is not None and distance > DESCENT_LATEST_NM
                and ground > FINAL_DESCENT_MAX_GROUND_FT):
            step = max(DESCENT_INTERMEDIATE_FT, self._above_ground(ground))
            due = (distance > DESCENT_NEXT_STEP_NM
                   and step <= pilot.descend_step_ft - DESCENT_NEXT_STEP_FT
                   if pilot.descend_intermediate
                   else distance <= DESCENT_FINAL_NM)
            if due and track.alt_ft > step:
                return self._descent_step(callsign, pilot, step, track.alt_ft)
            return None
        if distance is not None and distance <= DESCENT_FINAL_NM:
            if track is not None and track.alt_ft <= PATTERN_ALT_FT:
                # Already at/below the final target: mark it satisfied without
                # transmitting a descent clearance that would imply a climb.
                pilot.descend_issued = True
                pilot.descend_readback = True
                return None
            return self._final_descent(callsign, pilot, ground)
        return None

    def check_descent_handoff(self, callsign: str,
                              track: AircraftTrack | None) -> str | None:
        """Compatibility entry point for the CTR-driven arrival handoff."""
        return self.check_arrival_tower_handoff(callsign, track)

    def _spoken_parking(self, low: str) -> str | None:
        """Parking area named in the transmission, e.g. 'ramp/apron north'."""
        if self.airfield is None:
            return None
        for area in self.airfield.parking_areas:
            name = area.lower()
            aliases = [name]
            if name.startswith("ramp "):
                aliases.append("apron " + name.removeprefix("ramp "))
            if any(re.search(rf"\b{re.escape(alias)}\b", low)
                   for alias in aliases):
                return area
        return None

    def _help(self, callsign: str, pilot: PilotState,
              controller: Controller | None = None,
              track: AircraftTrack | None = None) -> str:
        """A short, state-aware hint for a pilot who is unsure what to do next.

        Triggered by "<callsign> help". The hint depends on the pilot's current
        phase, so it always tells them the *next* call to make. `controller` is
        the agency they are talking to, used to pick the right Phase.AIRBORNE
        hint: a departure who checks in with Control is already on Control's
        frequency, so "contact Control on channel 8" would send them in a
        circle (debrief 2026-10-22).

        `track` is the pilot's live position, used by the Stingray hint to state
        the *actual* bullseye bearing/range — so a pilot can check their numbers
        before calling them out.
        """
        key = {
            Phase.IDLE: "help_idle",
            Phase.CLEARANCE: "help_clearance",
            Phase.TAXI: "help_taxi",
            Phase.HOLDING: "help_holding",
            Phase.LINEUP: "help_lineup",
            Phase.TAKEOFF: "help_departure",
            Phase.AIRBORNE: "help_airborne",
            Phase.STINGRAY: "help_stingray",
            Phase.INBOUND: "help_inbound",
            Phase.LANDING: "help_landing",
        }.get(pilot.phase, "help_idle")
        if pilot.phase == Phase.AIRBORNE and controller == Controller.CONTROL:
            # Already with Control: the next step is the Stingray push at this
            # flight's assigned climb level, or the inbound call when returning.
            key = "help_airborne_on_control"
        elif pilot.phase == Phase.IDLE and controller == Controller.STINGRAY:
            # An air-start on Stingray: the idle hint ("contact Ground for
            # clearance and taxi") is actively wrong here, so give the tactical
            # leg instead.
            key = "help_stingray"
        fields: dict[str, object] = {
            "gate": pilot.exit_gate or "Exit East",
            "angels": (pilot.departure_climb_angels
                       or DEFAULT_DEPARTURE_CLIMB_ANGELS),
        }
        if key == "help_stingray":
            # State the real bullseye so the pilot can check their numbers
            # before calling them out. Without a bullseye (or a live position)
            # fall back to the generic example, so the hint never reads
            # "you are —".
            bullseye = self._bullseye_hint(track)
            if bullseye:
                fields["bullseye"] = bullseye
            else:
                key = "help_stingray_nobullseye"
        hint = self._say(key, callsign, **fields)
        # Always remind the pilot of the escape hatches, so they can never get
        # stuck in a wrong state during training.
        return f"{hint} {self._say('help_escape', callsign)}"

    def _bullseye_hint(self, track: AircraftTrack | None) -> str:
        """The pilot's current bullseye position, for the help hint.

        "bullseye 065 for 40, angels 15" — the exact call they should make.
        Empty when the mission has no bullseye or we have no live position, so
        the hint simply omits it rather than stating a wrong number.
        """
        if self.bullseye is None or track is None:
            return ""
        bearing, distance = bearing_distance(
            self.bullseye[0], self.bullseye[1], track.lat, track.lon)
        return (f"bullseye {self._format_cockpit_bearing(bearing)} for "
                f"{distance:.0f}, "
                f"angels {track.alt_ft / 1000.0:.0f}")

    def _directions(self, callsign: str, low: str,
                    track: AircraftTrack | None,
                    controller: Controller,
                    pilot: PilotState | None = None) -> str:
        """Bearing/distance to a named gate (or the field) from the pilot's
        live position. A trainer aid to help find the CTR entry/exit points."""
        agency = self._agency(controller)
        if track is None or self.airfield is None:
            return self._say("directions_unknown", callsign, agency=agency)
        # Which gate? Prefer one named in the call, else the gate the pilot is
        # cleared to (or the best entry for the runway) — so a request for
        # "directions to the field" points at the entry that sets up the landing.
        gate = self._spoken_gate(low)
        if gate is None and pilot is not None and pilot.entry_gate:
            gate = pilot.entry_gate
        if gate is None:
            gate = self._pick_entry_gate(track, low, pilot)
        if gate is None:
            # no gates configured: give directions to the field itself
            bearing, distance = bearing_distance(
                track.lat, track.lon, self.airfield.ctr.center_lat,
                self.airfield.ctr.center_lon)
            return self._say("directions_field", callsign, agency=agency,
                             airfield=self.airfield.name,
                             bearing=f"{bearing:03.0f}", distance=f"{distance:.0f}")
        name = gate.split()[-1]  # "Entry East" -> "East"
        target = self.airfield.gates.get(name)
        if target is None:
            return self._say("directions_unknown", callsign, agency=agency)
        bearing, distance = bearing_distance(track.lat, track.lon,
                                             target[0], target[1])
        return self._say("directions_gate", callsign, agency=agency, gate=gate,
                         bearing=f"{bearing:03.0f}", distance=f"{distance:.0f}")

    def _vectors(self, callsign: str, low: str,
                 track: AircraftTrack | None,
                 controller: Controller) -> str:
        """An approach vector: "fly heading X, vectors for runway Y".

        Real ATC phraseology (e.g. "090 for 25"). The heading is the bearing to
        a point on the extended centreline, so the pilot can intercept the
        approach. A trainer aid.
        """
        agency = self._agency(controller)
        if track is None or self.airfield is None:
            return self._say("directions_unknown", callsign, agency=agency)
        # Runway named in the call (e.g. "vectors for runway 25"), else active.
        runway = self.runway
        match = re.search(r"\b(?:runway\s*)?(\d{2})\b", low)
        if match and match.group(1) in self.airfield.runways:
            runway = match.group(1)
        heading = self.airfield.vector_heading(track.lat, track.lon, runway)
        if heading is None:
            return self._say("directions_unknown", callsign, agency=agency)
        pilot = self._pilot(callsign)
        pilot.vector_heading = self._format_cockpit_bearing(heading)
        pilot.vector_runway = runway
        return self._say("vectors", callsign, agency=agency,
                          heading=pilot.vector_heading,
                          vector_runway=runway)

    def working_controller(self, callsign: str) -> Controller:
        """Last agency this pilot talked to; Tower if they have never checked in.

        Unsolicited calls (CTR warning, go-around, TopGun sting) must go on that
        working frequency: this trainer has no Guard, and a Tower-only call
        never reaches a pilot still on Control.
        """
        last = (self._pilot(callsign).last_controller or "").lower()
        for ctrl in Controller:
            if ctrl.value == last:
                return ctrl
        return Controller.TOWER

    def on_ctr_event(self, callsign: str, event: CtrEvent,
                     track: AircraftTrack) -> str | None:
        """React to a CTR boundary crossing. Returns a warning to broadcast,
        or None if no action is needed."""
        pilot = self._pilot(callsign)
        if (event == CtrEvent.ENTERED and not pilot.cleared_inbound
                and not pilot.altitude_warned
                and not (pilot.departure_handoff_announced
                         and pilot.phase == Phase.AIRBORNE)
                and pilot.phase != Phase.STINGRAY
                # The lead calls inbound for the whole flight.
                and not any(member.cleared_inbound for member in map(
                    self._pilot, self._flight_members(callsign)))):
            agency = self._agency(self.working_controller(callsign))
            return self._say("ctr_warning", callsign, agency=agency)
        return None

    def _watch_approach(self, pilot: PilotState,
                        track: AircraftTrack) -> None:
        """One clearance is for one approach. Who touched and flies again, or
        came low down the final and flies away, has used it, also without a
        word. The next approach gets a new one."""
        if (pilot.phase not in (Phase.INBOUND, Phase.LANDING)
                or not (pilot.cleared_landing or pilot.touch_and_go_pending)
                or pilot.landing_rollout_seen):
            return
        if self.airfield.in_pattern_turn(track.lat, track.lon, self.runway):
            pilot.radar_pattern_seen = pilot.pattern_flown = True
        above = track.alt_ft - self.airfield.elevation_ft
        if self.airfield.runway_occupied([track], on_runway=True,
                                         max_alt_ft_agl=100.0):
            pilot.touch_and_go_seen = True
            return
        if (above < LOW_FINAL_FT and self._straight_miles(track) < 2.0
                and (pilot.radar_pattern_seen or not pilot.break_cleared)
                and self.airfield.is_established_final(
                    track.lat, track.lon, track.heading, self.runway)):
            pilot.low_final_seen = True
            return
        if above < 200 or not (pilot.touch_and_go_seen
                               or pilot.low_final_seen
                               and self._flies_away(track)):
            return
        touched, asked = pilot.touch_and_go_seen, pilot.touch_and_go_pending
        self._send_around(pilot)
        self._discard_clearance(pilot)
        pilot.readback_reminder_expected = ""
        pilot.readback_reminder_deadline = None
        pilot.go_around_issued = False  # nobody told them to
        pilot.wants_touch_and_go = asked and not touched
        if not asked:
            pilot.flew_away_at = time.monotonic()

    def _flies_away(self, track: AircraftTrack) -> bool:
        """After a low final: over the middle of the runway and still in the
        air, or turned around before it."""
        runway = self.airfield.runway_heading(self.runway)
        if abs((track.heading - runway + 180) % 360 - 180) > 90:
            return True
        bearing, miles = bearing_distance(
            *self.airfield.runway_threshold(self.runway), track.lat, track.lon)
        return miles * math.cos(math.radians(bearing - runway)) > (
            self.airfield.runway_length_nm(self.runway) or 1.6) / 2

    def check_flew_away(self, callsign: str) -> str | None:
        """Tell a pilot who broke off without a word where to go. An
        instruction and not a question, so nobody has to answer. The lead gets
        it for the flight; a wingman only when the lead does not fly along."""
        pilot = self._pilot(callsign)
        if (not pilot.flew_away_at or time.monotonic() - pilot.flew_away_at
                < FLEW_AWAY_WAIT_S):
            return None
        lead = self.pilots.get(self._flies_as_wingman(callsign))
        if lead and lead.phase in (Phase.INBOUND, Phase.LANDING):
            if lead.cleared_landing or lead.touch_and_go_pending:
                return None  # wait and see what the lead does
            pilot.flew_away_at = 0.0
            return None
        pilot.flew_away_at = 0.0
        if (pilot.phase != Phase.INBOUND or self._nameless(callsign)
                or not self._formations.flying(callsign)):
            return None
        pilot.told_to_rejoin_at = time.monotonic()
        return self._say("rejoin_circuit", callsign)

    def check_landing_clearance(self, callsign: str,
                                track: AircraftTrack | None,
                                traffic: list | None = None,
                                speaker: str = "") -> str | None:
        """Issue the landing clearance by radar, unprompted, once established.

        The overhead break (and the pilot's pattern calls) are STATUS
        information, not a clearance request: Tower watches the aircraft and
        clears it to land once it has rolled out of the turn and is
        established on final (inside the tight final cone, outside the pattern
        turn slices — see `Airfield.is_established_final`). This mirrors how
        the takeoff clearance works (`check_lineup`): the pilot's calls arm
        the flow, the radar delivers the clearance.

        Fires once per approach. A pending approved touch-and-go suppresses
        this full-stop clearance until the pilot reports airborne/on-the-go;
        the next circuit then re-arms normally. Without a live track we do
        nothing — the pilot's "on final" call remains the fallback path.

        The phase gate accepts both arrival phases: INBOUND (straight-in or
        radar arrival) and LANDING (post-OHB — the break clearance puts the
        pilot in Landing while they fly the pattern, but `cleared_landing` is
        still false until this issues the actual clearance).

        **Only for the OHB flow** (`pilot.break_cleared`): the radar may clear
        an aircraft that Tower has sent into the pattern once it rolls out.
        A straight-in arrival also sits on the extended centreline — often
        already inside the cone at the handoff (debrief 2026-10-18 19:21:08:
        "cleared to land" fired 13 s after the handoff, 12 NM out at Entry
        West, before the break) — but that arrival has not been given the
        pattern, so its clearance still comes from the SOP "on final" call.

        And the radar must have **seen the turn**: the clearance requires
        `radar_pattern_seen` — the aircraft was observed inside a pattern turn
        slice since the break clearance. A spoken report is not radar evidence.
        Being pointed at the runway is not
        enough (debrief 2026-10-18 20:49:55: the RWIS report at 8 NM put the
        aircraft on the centreline, and the clearance fired 1 s later, before
        the break). The slices are the radar evidence that the OHB happened.
        """
        pilot = self._pilot(callsign)
        if track and self.airfield:
            self._watch_approach(pilot, track)
        if (track is None or self.airfield is None
                or pilot.touch_and_go_pending
                or pilot.phase not in (Phase.INBOUND, Phase.LANDING)
                or not pilot.break_cleared or pilot.cleared_landing):
            return None
        # Radar observation: note slice passage while the aircraft flies the
        # pattern (checked every tick, before the established-final test —
        # the slices and the final cone do not overlap, so a single tick
        # cannot be both).
        if self.airfield.in_pattern_turn(track.lat, track.lon, self.runway):
            pilot.pattern_flown = True
            pilot.radar_pattern_seen = True
            return None
        if not pilot.radar_pattern_seen:
            return None
        if not self.airfield.is_established_final(track.lat, track.lon,
                                                  track.heading, self.runway):
            return None
        # Timing window: give the pilot the chance to SAY "on final" first
        # (the SOP call). The radar clearance is the backstop, not the
        # opener: it fires once the aircraft is inside RADAR_CLEAR_NM —
        # close enough that staying silent any longer would leave them
        # un-cleared on short final — but well before that they had room
        # to make the call and get the clearance from the voice path.
        if track.distance_nm > RADAR_CLEAR_NM or self._too_high_to_land(track):
            return None
        if self._lead_gets_the_call(pilot):
            return None
        reason, number = self._runway_traffic(traffic, callsign, speaker,
                                              "land", track)
        if reason:
            # Tell them once; check_runway_clear clears them when it is free,
            # and check_final sends them around when it is too late.
            if pilot.awaiting_landing:
                return None
            reply = self._continue_approach(callsign, pilot, reason, number)
            lead = self.pilots.get(self._flies_as_wingman(callsign))
            if pilot.go_around_circuit and lead and lead.awaiting_landing:
                return None  # the lead heard it, for both
        else:
            reply = self._issue_landing_clearance(callsign, pilot)
        return None if self._nameless(callsign) else reply

    def _issue_landing_clearance(self, callsign: str,
                                 pilot: PilotState) -> str:
        """Advance the pilot to Landing and speak the landing clearance.

        Shared by the radar path (`check_landing_clearance`) and the voice
        path ("on final"). Marks same-flight wingmen as covered: the Master
        Arms landing clearance is valid for the whole flight.
        """
        in_circuit, touch = pilot.go_around_circuit, pilot.wants_touch_and_go
        self._forget_touch_and_go(pilot)
        pilot.phase = Phase.LANDING
        pilot.go_around_circuit = pilot.touch_and_go_pending = touch
        pilot.touch_and_go_at = time.monotonic()
        pilot.cleared_landing = not touch
        pilot.landing_clearance_readback_received = False
        pilot.already_cleared_landing_reminder_sent = False
        pilot.landing_runway = self.runway
        pilot.landing_rollout_seen = False
        pilot.landing_exit_instruction_announced = False
        pilot.landing_exit_readback_feedback_sent = False
        pilot.landing_exit_side = ""
        pilot.landing_handoff_announced = False
        pilot.awaiting_landing = False
        pilot.landing_ready_announced = False
        if in_circuit:
            flight = self._join_up(callsign, touch)
        elif touch and self._flies_as_wingman(callsign):
            flight = ""  # what a wingman asks for is for them alone
        else:
            self._cover_arrival(callsign, landing=True, touch=touch)
            flight = self._formation_prefix(pilot)
        return self._say("touch_and_go_approved" if touch else "cleared_land",
                         callsign, flight=flight)

    def _already_cleared_landing_reminder(self, callsign: str,
                                          pilot: PilotState,
                                          traffic: list | None,
                                          speaker: str) -> str:
        """Remind once when a cleared pilot reports final again."""
        if self._runway_busy(traffic, exclude=speaker, flight=callsign):
            return self._say("continue_approach", callsign)
        if pilot.already_cleared_landing_reminder_sent:
            return ""
        pilot.already_cleared_landing_reminder_sent = True
        return self._say("already_cleared_landing", callsign,
                         landing_runway=pilot.landing_runway or self.runway)

    def _called_seconds_ago(self, callsign: str) -> float:
        return time.monotonic() - self._called_at.get(callsign, -1e9)

    def _watch(self, callsign: str) -> deviations.Watch:
        return self._watched.setdefault(callsign, deviations.Watch())

    def _too_high_to_land(self, track: AircraftTrack) -> bool:
        above, miles = (track.alt_ft - self.airfield.elevation_ft,
                        self._straight_miles(track))
        return miles < 3 and above > 1000 * miles + 1000

    def check_deviation(self, callsign: str,
                        track: AircraftTrack | None) -> str | None:
        """Tell a pilot who does something else than cleared (deviations.py).

        Not in the same breath as another call; it can wait a few seconds.
        """
        pilot = self._pilot(callsign)
        if track is None or self.airfield is None:
            return None
        if self._called_seconds_ago(callsign) < DEVIATION_WAIT_S:
            return None
        found = deviations.find(self, pilot, track, self._watch(callsign),
                                time.monotonic())
        if not found or self.topgun_armed(callsign):
            return None
        key, fields = found
        return self._say(key, callsign, agency=self._agency(
            self.working_controller(callsign)), **fields)

    def check_final(self, callsign: str, on_final: bool,
                    runway_occupied: bool,
                    traffic: list | None = None) -> str | None:
        """Runway-occupancy check for an aircraft on final approach.

        Returns a go-around call, or None. Only fires once per approach (until
        the aircraft is no longer on final).
        """
        pilot = self._pilot(callsign)
        if not on_final:
            pilot.go_around_issued = False
            return None
        # Runway traffic must not send an inbound aircraft around merely
        # because it lies in the broad final corridor. Wait until the pilot
        # reports the break or radar has seen the aircraft enter the pattern.
        if (pilot.phase not in (Phase.INBOUND, Phase.LANDING)
                or not pilot.break_cleared or not pilot.pattern_flown):
            return None
        if runway_occupied and not pilot.go_around_issued:
            lead = self._on_the_wing(callsign)
            if lead and (pilot.led or pilot.go_around_circuit
                         and not self._pilot(lead).go_around_issued):
                return None  # the lead gets the call, for both
            wings = self._split_flight(callsign)
            flight = f"{len(wings) + 1}-ship " if wings else ""
            self._send_around(pilot)
            key = ("go_around_traffic" if self._traffic_on_runway(traffic)
                   else "go_around")
            return self._say(key, callsign, flight=flight)
        return None

    def _on_the_wing(self, callsign: str) -> str:
        """The lead whose wing this pilot is on, close enough to land with
        them, or ""."""
        lead = self._flies_as_wingman(callsign)
        return lead if lead and self._formations.together(
            callsign, lead, formation.ON_WING_NM) else ""

    def _split_flight(self, callsign: str) -> list[str]:
        """This pilot goes around. The wingmen beside them go with them, and
        are returned; the others of the flight are on their own from here."""
        pilot, wings = self._pilot(callsign), []
        if not pilot.led:
            for name in self._flight_members(callsign):
                wing = self.pilots.get(name)
                if wing is None or name == callsign or wing.phase not in (
                        Phase.INBOUND, Phase.LANDING):
                    continue
                if ((wing.led or wing.go_around_circuit)
                        and self._on_the_wing(name) == callsign):
                    wings.append(name)
                    self._send_around(wing)
                else:
                    wing.led, wing.alone = False, True
        return wings

    @staticmethod
    def _send_around(pilot: PilotState) -> None:
        pilot.go_around_issued = True
        pilot.awaiting_landing = False
        pilot.phase = Phase.INBOUND
        pilot.cleared_landing = False
        pilot.landing_clearance_readback_received = False
        pilot.pattern_flown = False
        pilot.radar_pattern_seen = False
        pilot.break_cleared = True  # radar clears them on the next final
        pilot.go_around_circuit = True
        wants = pilot.wants_touch_and_go or pilot.touch_and_go_pending
        AtcBrain._forget_touch_and_go(pilot)
        pilot.wants_touch_and_go = wants
        pilot.led, pilot.alone = False, True  # until the next clearance
        pilot.landing_handoff_announced = False
        pilot.landing_exit_instruction_announced = False
        pilot.landing_exit_readback_feedback_sent = False
        pilot.landing_rollout_seen = False
        pilot.landing_runway = ""
        pilot.landing_exit_side = ""

    @staticmethod
    def _forget_touch_and_go(pilot: PilotState) -> None:
        pilot.touch_and_go_pending = pilot.touch_and_go_seen = False
        pilot.wants_touch_and_go = pilot.low_final_seen = False
        pilot.flew_away_at = 0.0

    def _traffic_on_runway(self, traffic: list | None = None) -> bool:
        """True if any tracked unit is actually on the runway corridor.

        Uses the same geometry as sequencing (`runway_occupied`), so the
        go-around reason matches what blocked the landing. `traffic` is the
        live unit list from the caller; empty means unknown, and the generic
        "runway is occupied" wording is used.
        """
        if self.airfield is None or not traffic:
            return False
        return self.airfield.runway_occupied(traffic)

    def check_altitude(self, callsign: str, track: AircraftTrack) -> str | None:
        """Warn a pilot who has climbed above the CTR ceiling while still in a
        Tower phase (i.e. has not been handed to Control).

        Fires once per excursion (re-arms when back below the ceiling). Pilots
        already talking to Control (Airborne/Inbound/Landing) are exempt — they
        are cleared above the CTR.
        """
        pilot = self._pilot(callsign)
        if self.airfield is None:
            return None
        ctr = self.airfield.ctr
        above = (track.alt_ft > ctr.ceiling_ft_msl
                 and ctr.contains_horizontal(track.lat, track.lon))
        if not above:
            pilot.altitude_warned = False
            return None
        # Only warn pilots still under Tower/Ground control (not handed off).
        if (pilot.control_checkin_received
                or pilot.phase in (Phase.STINGRAY, Phase.INBOUND,
                                   Phase.LANDING)):
            return None
        if self._flies_as_wingman(callsign):
            return None  # the lead was cleared up there
        if pilot.altitude_warned:
            return None
        pilot.altitude_warned = True
        return self._say("altitude_bust", callsign,
                         altitude=round(ctr.ceiling_ft_agl))

    def check_incursion(self, callsign: str, on_runway: bool) -> str | None:
        """Warn a pilot who is on the runway without a takeoff/landing clearance.

        Fires once per incursion (re-arms when off the runway), but only after
        the aircraft has stayed on the runway across several polls: a pilot
        taxiing forward to line up after the "contact Tower" handoff often
        clips the runway pavement while still in the Holding phase, and a real
        tower does not yell "vacate immediately" at them for that.
        A pilot in the Departure or Landing phase is legitimately on the runway. So is a pilot
        in **Lineup** — "line up and wait" *explicitly* puts them on the runway,
        so warning them to "vacate immediately" would be wrong (and did, before
        this was added). A pilot in **Holding** gets more time — the
        Ground->Tower handoff fires while the pilot is still at the holding
        point, and taxiing forward from there to line up clips the runway
        pavement without ever being an incursion (debrief 2026-10-18
        12:51:21) — unless Tower has told them to hold short.
        """
        pilot = self._pilot(callsign)
        if not on_runway:
            pilot.incursion_warned = False
            pilot.incursion_streak = 0
            return None
        # A pilot in Departure or Landing is legitimately on the runway. So is
        # one in Lineup ("line up and wait" puts them there) and one in
        # **Airborne** — a departing aircraft climbing out over the runway
        # corridor is not an incursion (this fired a false "vacate immediately"
        # right after takeoff, once the pilot called "airborne").
        # A pilot who was CLEARED TO LAND is also legitimate: the Tower->Ground
        # handoff fires at touchdown (phase becomes Taxi while still rolling
        # out), which otherwise looked like an uncleared incursion. Scoped to
        # Landing/Taxi so it does not persist into a later departure.
        if pilot.phase in (Phase.LINEUP, Phase.TAKEOFF,
                           Phase.AIRBORNE, Phase.LANDING) or (
                pilot.cleared_landing
                and pilot.phase in (Phase.LANDING, Phase.TAXI)):
            return None
        # A flight lines up, takes off and lands on the clearance of its lead.
        if any(member.phase in (Phase.LINEUP, Phase.TAKEOFF)
               or member.cleared_landing
               for member in map(self._pilot, self._flight_members(callsign))):
            return None
        # The lead can be with Control before the last wingman rolls.
        if self.takeoff_covered(pilot):
            return None
        if pilot.incursion_warned:
            return None
        # A touch-and-go rolls fast, and is gone before they could vacate.
        seen = self._formations.seen.get(callsign)
        if (seen and getattr(seen.unit, "speed_kt", 0.0) > 80
                and (pilot.wants_touch_and_go or time.monotonic()
                     - pilot.liftoff_reported_at < 30)):
            return None
        pilot.incursion_streak += 1
        if pilot.incursion_streak < (
                INCURSION_POLLS_HOLDING if pilot.phase == Phase.HOLDING
                and not pilot.awaiting_takeoff else INCURSION_POLLS):
            return None
        pilot.incursion_warned = True
        return self._say("runway_incursion", callsign)

    def check_runway_clear(self, callsign: str,
                           runway_occupied: bool) -> str | None:
        """Call a held pilot back, unprompted, once the runway clears.

        Real ATC does not leave a pilot hanging after "hold short, runway
        occupied" — it calls them back when able. This issues the *real* next
        clearance: "line up and wait runway X" for a departure, or "cleared to
        land" for an arrival. (Controllers deliver the clearance itself; there
        is no standard "the runway is now clear" phrase.) Fires once, so an idle
        pilot is not spammed, and re-arms when they are held again.
        """
        pilot = self._pilot(callsign)
        if runway_occupied:
            return None
        if (pilot.awaiting_takeoff and not pilot.takeoff_ready_announced
                and pilot.phase in (Phase.HOLDING, Phase.LINEUP)):
            pilot.takeoff_ready_announced = True
            return self._line_up(callsign, pilot)
        if (pilot.awaiting_landing and not pilot.landing_ready_announced
                and pilot.phase == Phase.INBOUND
                and not self._lead_gets_the_call(pilot)):
            reply = self._issue_landing_clearance(callsign, pilot)
            pilot.landing_ready_announced = True
            return None if self._nameless(callsign) else reply
        return None

    def check_lineup(self, callsign: str, track: AircraftTrack | None,
                     traffic: list | None = None,
                     player: str = "") -> str | None:
        """Issue the takeoff clearance once the pilot is actually lined up.

        After "line up and wait" the pilot reads it back, but the takeoff
        clearance must not follow until they have taxied onto the runway and are
        lined up (at the threshold, pointing down the runway, stationary). The
        monitor calls this each tick; it fires once, then the phase is Departure.
        While other traffic is on the runway it waits.
        """
        pilot = self._pilot(callsign)
        if (pilot.phase != Phase.LINEUP or track is None
                or self.airfield is None):
            return None
        if not pilot.lineup_readback:
            return self._line_up_expired(callsign, pilot, track, traffic,
                                         player)
        if not self.airfield.is_lined_up(
                track.lat, track.lon, track.heading, self.runway,
                speed_kt=getattr(track, "speed_kt", None)):
            return self._line_up_expired(callsign, pilot, track, traffic,
                                         player)
        if self._runway_traffic(traffic, callsign, player, "takeoff")[0]:
            return None
        pilot.lineup_readback = False
        pilot.phase = Phase.TAKEOFF
        return self._takeoff_clearance(callsign, pilot)

    def check_landing_handoff(self, callsign: str, on_runway: bool,
                              rollout: bool = False) -> str | None:
        """Give Tower's exit instruction at rollout, then hand off when clear.

        The rollout latch is set only after touchdown and low speed, so a
        touch-and-go cannot be mistaken for runway vacating. The later handoff
        depends on runway state, never on whether the pilot read back the exit.
        """
        pilot = self._pilot(callsign)
        if rollout and on_runway and pilot.phase == Phase.LANDING \
                and pilot.touch_and_go_pending:
            # They stay after all: a landing from here on.
            self._forget_touch_and_go(pilot)
            pilot.cleared_landing, pilot.go_around_circuit = True, False
            pilot.landing_runway = self.runway
        if rollout and on_runway and pilot.phase == Phase.LANDING \
                and pilot.cleared_landing:
            pilot.landing_rollout_seen = True
            if pilot.led and self._lead_flies_on(pilot):
                pilot.led, pilot.alone = False, True
            pilot.led = pilot.led or self._nameless(callsign)
            if pilot.led:
                return None  # the lead gets the exit, the flight follows
            if not pilot.landing_exit_instruction_announced:
                pilot.landing_exit_instruction_announced = True
                side = (self.airfield.landing_exit_side(
                    pilot.landing_runway or self.runway, pilot.origin_ramp)
                    if self.airfield is not None else None)
                if side:
                    pilot.landing_exit_side = side
                    reply = self._say("vacate_runway", callsign, side=side)
                    pilot.last_clearance = reply
                    pilot.readback_fails = 0
                    return reply
            return None

        if not on_runway and pilot.landing_rollout_seen \
                and pilot.phase == Phase.LANDING and pilot.cleared_landing \
                and not pilot.landing_handoff_announced:
            pilot.landing_handoff_announced = True
            pilot.phase = Phase.TAXI
            if pilot.led:
                pilot.led = False
                return None
            pilot.pending_handoff_to = Controller.GROUND.value
            return self._say("contact_ground", callsign)

        # A false runway sample before a low-speed rollout means the aircraft
        # is still approaching or has gone around; do not carry stale landing
        # state into the next circuit. Once rollout was seen, the false sample
        # above is the intended runway-vacated transition.
        if (not on_runway and not pilot.landing_rollout_seen
                and pilot.phase in (Phase.INBOUND, Phase.LANDING)):
            pilot.landing_handoff_announced = False
            pilot.landing_exit_instruction_announced = False
        return None
