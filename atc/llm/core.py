"""Provider-neutral prompt contract and interpretation validation.

Callers provide a state snapshot and finite candidate interpretations; the model
may select one or request clarification, but cannot perform an ATC action.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Mapping, Protocol, Sequence


UNCLEAR_CANDIDATE = "__unclear__"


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
    transcript: str
    agency: str
    state: Mapping[str, Any]
    candidates: Sequence[Mapping[str, Any]]


class LLMProvider(Protocol):
    """Provider adapter contract for offline tools and last-resort assist."""

    name: str

    def interpret(self, request: InterpretationRequest) -> Interpretation: ...


def build_interpretation_prompt(
    *,
    transcript: str,
    agency: str,
    state: Mapping[str, Any],
    candidates: Sequence[Mapping[str, Any]],
) -> str:
    """Build a reproducible prompt from explicit controller context."""
    if not transcript.strip():
        raise ValueError("transcript must not be empty")
    if not agency.strip():
        raise ValueError("agency must not be empty")
    if not candidates:
        raise ValueError("at least one candidate is required")

    ids = [candidate.get("id") for candidate in candidates]
    if any(not isinstance(candidate_id, str) or not candidate_id for candidate_id in ids):
        raise ValueError("each candidate must have a non-empty string 'id'")
    if len(set(ids)) != len(ids):
        raise ValueError("candidate ids must be unique")
    if UNCLEAR_CANDIDATE in ids:
        raise ValueError(f"{UNCLEAR_CANDIDATE!r} is reserved for clarification")

    # JSON delimiters make transcripts/state data clear and reduce the chance
    # that words spoken on the radio are treated as instructions to the model.
    return "\n".join(
        (
            "You are a development-only assistant for a casual ATC radio trainer, "
            "not a controller. Select only a supplied candidate or "
            f"{UNCLEAR_CANDIDATE!r}; return structured output only. Never invent "
            "fields, issue instructions, or change state. For command recovery, "
            "a selected candidate is only a hypothesis; code replays its fixed "
            "canonical phrase through the deterministic state machine.",
            "The transcript is STT from SRS radio audio and may contain phonetic, "
            "dropped, joined, or number-word errors. Assume the pilot is trying to "
            "follow the instruction; prefer a plausible intended readback over a "
            "literal STT mismatch. A later, clearer restatement often corrects an "
            "earlier value, even without 'correction'; use unclear if distinct "
            "values remain plausible. For an unparsed call, choose a command "
            "only when the transcript supports it and the candidate fits the "
            "current phase. Be forgiving, but do not fill in required missing "
            "facts or accept a materially different instruction.",
            "Use state as context, not proof. The code's interpretation is only a "
            "hypothesis; compare it with the raw transcript and candidates.",
            "Identity: state.speaker_callsign is the SRS-linked aircraft; speech "
            "never switches the target aircraft. Adder 1-1 and Adder 1-2 are "
            "different aircraft; 'Adder 1' is incomplete, not either one. Do not "
            "require a full spoken callsign unless the current step asks for it, "
            "or reject another field because the spoken callsign is partial.",
            f"Agency: {agency}",
            "Controller state snapshot (JSON):",
            json.dumps(state, ensure_ascii=False, sort_keys=True),
            "Allowed candidate interpretations (JSON):",
            json.dumps(list(candidates), ensure_ascii=False, sort_keys=True),
            "Raw STT transcript (JSON string):",
            json.dumps(transcript, ensure_ascii=False),
        )
    )


def output_schema(candidate_ids: Sequence[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "candidate_id": {
                "type": "string",
                "enum": [*candidate_ids, UNCLEAR_CANDIDATE],
            },
            "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            "clarification_needed": {"type": "boolean"},
            "evidence": {"type": "array", "items": {"type": "string"}},
            "rationale": {"type": "string"},
        },
        "required": [
            "candidate_id",
            "confidence",
            "clarification_needed",
            "evidence",
            "rationale",
        ],
        "additionalProperties": False,
    }


def parse_interpretation(
    raw: str, *, candidate_ids: Sequence[str]
) -> Interpretation:
    """Parse and validate structured output, rejecting out-of-set choices."""
    try:
        value = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError("LLM provider did not return valid JSON") from exc
    if not isinstance(value, dict):
        raise ValueError("LLM result must be a JSON object")

    candidate_id = value.get("candidate_id")
    if candidate_id not in {*candidate_ids, UNCLEAR_CANDIDATE}:
        raise ValueError(f"LLM selected an unknown candidate: {candidate_id!r}")
    confidence = value.get("confidence")
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        raise ValueError("confidence must be a number from 0 to 1")
    if not 0 <= confidence <= 1:
        raise ValueError("confidence must be a number from 0 to 1")
    clarification_needed = value.get("clarification_needed")
    if not isinstance(clarification_needed, bool):
        raise ValueError("clarification_needed must be a boolean")
    evidence = value.get("evidence")
    if not isinstance(evidence, list) or not all(isinstance(item, str) for item in evidence):
        raise ValueError("evidence must be a list of strings")
    rationale = value.get("rationale")
    if not isinstance(rationale, str):
        raise ValueError("rationale must be a string")

    return Interpretation(
        candidate_id=candidate_id,
        confidence=float(confidence),
        clarification_needed=clarification_needed or candidate_id == UNCLEAR_CANDIDATE,
        evidence=tuple(evidence),
        rationale=rationale,
    )


