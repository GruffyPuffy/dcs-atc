"""What we ask a language model, and how its answer is judged.

The model never decides anything about the flight. There are two questions:

* Readback: "which gate, runway, altitude ... did the pilot say?" The model
  does not get to see the clearance, so it cannot be led by it. This code
  compares the answer with the clearance.
* Request: "which of these things does the pilot ask for, if any?" The chosen
  one is replayed as a fixed phrase through the normal state machine.

Both prompts are short on purpose: a small, narrow question is answered better,
faster and cheaper than a description of the whole situation.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, Sequence


UNCLEAR_CANDIDATE = "__unclear__"
READBACK_MATCHES = "readback_matches"
READBACK_INCOMPLETE = "readback_incomplete"
NOT_SAID = "not said"


@dataclass(frozen=True)
class Interpretation:
    """A constrained model selection; never an ATC state transition."""

    candidate_id: str
    confidence: float
    clarification_needed: bool
    evidence: tuple[str, ...]
    rationale: str
    provider: str = ""
    model: str = ""
    model_call_ms: float = 0.0
    usage: dict[str, Any] | None = None


@dataclass(frozen=True)
class InterpretationRequest:
    """One question. A readback question is one with `expected_clearance`.

    `state` is recorded in the debrief and never sent to the model.
    `vocabulary` lists the names a readback item can have at this airfield:
    {"gate": [...], "runway": [...], "taxiway": [...], "ramp": [...]}.
    """

    transcript: str
    agency: str
    state: Mapping[str, Any]
    candidates: Sequence[Mapping[str, Any]] = ()
    expected_clearance: str = ""
    vocabulary: Mapping[str, Sequence[str]] = field(default_factory=dict)


@dataclass(frozen=True)
class Question:
    """What is sent to a provider: instructions, prompt and answer schema."""

    system: str
    prompt: str
    schema: dict[str, Any]


class LLMProvider(Protocol):
    """Provider adapter contract for offline tools and last-resort assist."""

    name: str

    def interpret(self, request: InterpretationRequest) -> Interpretation: ...


# ---------- readback ----------

_ITEM_HELP = {
    "gate": "the exit or entry gate",
    "runway": "the runway number (two five = 25, zero seven = 07)",
    "taxiway": "the taxi route",
    "ramp": "the parking ramp",
    "altitude": "the altitude in feet, digits only (fifteen hundred = 1500, "
                "five thousand = 5000)",
    "angels": "the altitude in angels, digits only (angels one five = 15)",
    "turn": "the turn direction",
    "heading": "the heading, three digits (zero nine zero = 090)",
    "qnh": "the QNH pressure, digits only",
    "channel": "the radio channel, digits only",
}
_READBACK_SYSTEM = (
    "You write down what a pilot said on the radio. The text is from speech "
    "recognition, so words may be misheard: use the word that sounds most "
    'like it ("rest" = West, "whisky see era" = Whiskey Sierra). In numbers '
    '"to" = two, "for" = four, "tree" = three. Write only what is in the '
    f'text. If an item is not in the text, write "{NOT_SAID}". Never guess. '
    "The callsign at the end is not an item.")
_READBACK_EXAMPLES = (
    ("Exit nor, two thousand feet, Ford one two",
     {"gate": "North", "altitude": "2000"}),
    ("two thousand or below, Ford one two",
     {"gate": NOT_SAID, "altitude": "2000"}),
)


def readback_items(clearance: str,
                   vocabulary: Mapping[str, Sequence[str]] | None = None
                   ) -> dict[str, str]:
    """The items of a clearance that a pilot must read back.

    Empty if the clearance has figures that are not one of these items, such
    as a Bulls position: a readback of it could not be judged completely.
    """
    # Without the address: "Colt 1-1, Ground, " holds figures of its own.
    text = re.sub(r"^\s*[^,]*\d[^,]*,\s*(?:\w+,\s*)?", "", clearance or "")
    ramps = "|".join(re.escape(ramp) for ramp in sorted(
        (vocabulary or {}).get("ramp", ()), key=len, reverse=True))
    patterns = {
        "gate": r"\b(?:Exit|Entry) (\w+)",
        "runway": r"\brunway (\d\d)\b",
        "ramp": rf"\btaxi to ({ramps or r'Ramp \w+'})\b",
        "taxiway": r"\b(?:taxi(?! to\b)|via(?= [\w ]+(?:[.,]|$)))"
                   r" ([A-Z]\w+(?: [A-Z]\w+)*)",
        "altitude": r"\b(\d{3,5}) (?:ft|feet)\b",
        "angels": r"\bAngels (\d+)",
        "turn": r"\bturn (left|right) heading",
        "heading": r"\bheading (\d{3})\b",
        "qnh": r"\bQNH (\d+(?:\.\d+)?)",
        "channel": r"\bchannel (\d+)",
    }
    items = {}
    rest = text
    for key, pattern in patterns.items():
        match = re.search(pattern, text)
        if match:
            items[key] = match.group(1)
            rest = rest.replace(match.group(1), "")
    if re.search(r"\d", rest):
        return {}
    if "gate" in items and items.get("taxiway", "").startswith(
            ("Entry", "Exit")):
        del items["taxiway"]  # "to join via Entry East"
    return items


def _readback_schema(items: Mapping[str, str],
                     vocabulary: Mapping[str, Sequence[str]]) -> dict[str, Any]:
    def values(key: str) -> dict[str, Any]:
        names = (["left", "right"] if key == "turn"
                 else list(vocabulary.get(key, ())))
        if not names:
            return {"type": "string"}
        # Sorted, so that the assigned value does not stand out.
        return {"type": "string",
                "enum": [*sorted({*names, items[key]}), NOT_SAID]}

    return {"type": "object",
            "properties": {key: values(key) for key in items},
            "required": list(items),
            "additionalProperties": False}


def _readback_question(request: InterpretationRequest) -> Question:
    items = readback_items(request.expected_clearance, request.vocabulary)
    if not items:
        raise ValueError("the clearance has nothing to read back")

    def listed(keys: Sequence[str]) -> str:
        return "Items:\n" + "\n".join(
            f"- {key}: {_ITEM_HELP[key]}" for key in keys)

    parts = [f"Example:\n{listed(list(answer))}\nText: {json.dumps(text)}\n"
             f"Answer: {json.dumps(answer)}"
             for text, answer in _READBACK_EXAMPLES]
    parts.append(f"Now:\n{listed(list(items))}\nText: "
                 + json.dumps(request.transcript, ensure_ascii=False))
    return Question(_READBACK_SYSTEM, "\n\n".join(parts),
                    _readback_schema(items, request.vocabulary))


def _same_item(key: str, said: str, expected: str) -> bool:
    if expected[0].isdigit():
        figures = re.sub(r"\D", "", said)
        wanted = re.sub(r"\D", "", expected)
        return bool(figures) and int(figures) == int(wanted)
    return said.strip().casefold() == expected.casefold()


def _judge_readback(answer: Mapping[str, Any],
                    request: InterpretationRequest) -> Interpretation:
    items = readback_items(request.expected_clearance, request.vocabulary)
    if any(not isinstance(answer.get(key), str) for key in items):
        raise ValueError("LLM result does not name every readback item")
    wrong = [key for key, expected in items.items()
             if not _same_item(key, answer[key], expected)]
    return Interpretation(
        candidate_id=READBACK_INCOMPLETE if wrong else READBACK_MATCHES,
        confidence=1.0, clarification_needed=False,
        evidence=tuple(f"{key}: {answer[key]}" for key in items),
        rationale=("missing or different: " + ", ".join(wrong) if wrong
                   else "every item was read back"))


# ---------- request ----------

_REQUEST_SYSTEM = (
    "A pilot in a radio trainer said something the computer did not "
    "understand. The text is from speech recognition, so words may be "
    "misheard. Pilots may say it in their own words: choose what they mean. "
    "Choose a request only if the pilot asks for it or clearly wants it. "
    "Reports, answers and remarks are \"report\". Half sentences, noise and "
    "text without a clear meaning are \"none\". First write in a few words "
    "what the pilot wants, then choose.")
REPORT_CHOICE = {
    "id": "report",
    "description": "tells something and asks for nothing: a position, an "
                   "altitude, an answer, a remark, thanks"}
_EXAMPLE_CHOICES = (
    {"id": "repeat_last_clearance",
     "description": "wants to hear the last clearance again"},
    {"id": "trainer_help",
     "description": "does not know what to do or say next"},
    REPORT_CHOICE,
)
_REQUEST_EXAMPLES = (
    ("Ford one two, passing two thousand feet", "reports altitude", "report"),
    ("yes, affirm, Ford one two", "confirms something", "report"),
    ("Ford one two, requesting", "sentence is cut off", "none"),
    ("sorry, what was that again", "asks to repeat", "repeat_last_clearance"),
)


def _check_candidates(candidates: Sequence[Mapping[str, Any]]) -> list[str]:
    if not candidates:
        raise ValueError("at least one candidate is required")
    ids = [candidate.get("id") for candidate in candidates]
    if any(not isinstance(value, str) or not value for value in ids):
        raise ValueError("each candidate must have a non-empty string 'id'")
    if len(set(ids)) != len(ids):
        raise ValueError("candidate ids must be unique")
    if {UNCLEAR_CANDIDATE, "none"} & set(ids):
        raise ValueError("'none' is reserved for an unclear call")
    return [str(value) for value in ids]


def _request_question(request: InterpretationRequest) -> Question:
    ids = _check_candidates(request.candidates)

    def asked(text: str, choices: Sequence[Mapping[str, Any]]) -> str:
        return ("Choices:\n" + "\n".join(
            f"- {choice['id']}: "
            + str(choice.get("description") or choice.get("meaning", ""))
            for choice in choices)
            + "\n- none: unclear, cut off or something else\nText: "
            + json.dumps(text, ensure_ascii=False))

    parts = [f"Example:\n{asked(text, _EXAMPLE_CHOICES)}\nAnswer: "
             + json.dumps({"wants": wants, "choice": choice})
             for text, wants, choice in _REQUEST_EXAMPLES]
    parts.append("Now:\n" + asked(request.transcript, request.candidates))
    return Question(_REQUEST_SYSTEM, "\n\n".join(parts), {
        "type": "object",
        "properties": {"wants": {"type": "string"},
                       "choice": {"type": "string", "enum": [*ids, "none"]}},
        "required": ["wants", "choice"],
        "additionalProperties": False})


def _judge_request(answer: Mapping[str, Any],
                   request: InterpretationRequest) -> Interpretation:
    choice, wants = answer.get("choice"), answer.get("wants")
    if choice not in {*_check_candidates(request.candidates), "none"}:
        raise ValueError(f"LLM selected an unknown candidate: {choice!r}")
    if not isinstance(wants, str):
        raise ValueError("'wants' must be a string")
    unclear = choice == "none"
    return Interpretation(
        candidate_id=UNCLEAR_CANDIDATE if unclear else str(choice),
        confidence=0.0 if unclear else 1.0,
        clarification_needed=unclear, evidence=(), rationale=wants)


# ---------- both ----------

def build_question(request: InterpretationRequest) -> Question:
    """The complete question for one call; raises ValueError if unusable."""
    if not request.transcript.strip():
        raise ValueError("transcript must not be empty")
    return (_readback_question(request) if request.expected_clearance
            else _request_question(request))


def parse_answer(raw: str, request: InterpretationRequest) -> Interpretation:
    """Validate the model's answer and judge it, rejecting anything odd."""
    try:
        answer = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError("LLM provider did not return valid JSON") from exc
    if not isinstance(answer, dict):
        raise ValueError("LLM result must be a JSON object")
    return (_judge_readback(answer, request) if request.expected_clearance
            else _judge_request(answer, request))
