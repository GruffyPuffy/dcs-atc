"""Constrained command candidates for last-resort unparsed-call assist."""

from __future__ import annotations

from typing import Any


def command_fallback_candidates(agency: str, phase: str, callsign: str,
                               pilot: Any) -> list[dict[str, str]]:
    """Return only fixed, state-appropriate commands the brain can replay.

    The model cannot provide command text or values. It can select one of
    these candidates; the resulting fixed phrase still passes through
    ``AtcBrain.handle`` and all normal state/radar checks.
    """
    candidates: list[dict[str, str]] = []

    def add(candidate_id: str, description: str, phrase: str) -> None:
        candidates.append({
            "id": candidate_id,
            "description": description,
            "canonical_phrase": phrase,
        })

    # ``last_reply`` can be a prompt such as "advise when ready for clearance";
    # only a clearance stored in its dedicated field is safe to repeat here.
    if pilot.last_clearance:
        add("repeat_last_clearance",
            "The pilot asks to hear the last clearance again.",
            f"{callsign}, say again last clearance")
    add("trainer_help",
        "The pilot asks for a hint about the next expected step.",
        f"Trainer, {callsign}, help")

    if agency == "ground":
        if phase == "Idle":
            add("request_clearance",
                "The pilot is asking for departure clearance.",
                f"{callsign}, request clearance")
        elif phase == "Clearance":
            add("request_taxi",
                "The pilot is asking to taxi after receiving departure clearance.",
                f"{callsign}, request taxi")
    elif agency == "tower" and phase == "Holding":
        add("ready_for_departure",
            "The pilot reports ready for departure while holding short.",
            f"{callsign}, ready for departure")
    elif agency == "stingray" and phase == "Stingray":
        add("request_training_task",
            "The pilot requests an optional training task.",
            f"{callsign}, request training task")
        add("request_picture",
            "The pilot asks where the enemy aircraft are.",
            f"{callsign}, request picture")
        add("request_vector_home",
            "The pilot asks for a heading back to the airfield, without "
            "saying that they are returning now.",
            f"{callsign}, request vector to home plate")
        add("request_rtb",
            "The pilot requests to return to base.",
            f"{callsign}, request RTB")

    return candidates
