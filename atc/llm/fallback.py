"""The requests a language model may recognise in a call we did not understand."""

from __future__ import annotations

from typing import Any

from .core import REPORT_CHOICE

REPORT = REPORT_CHOICE["id"]

# What a pilot can ask for, per agency and phase ("" = every phase). Each one
# has a fixed phrase, which takes the ordinary way through the brain with all
# its state, position and traffic checks.
_REQUESTS: dict[str, tuple[tuple[tuple[str, ...], str, str, str], ...]] = {
    "ground": (
        (("Idle",), "request_clearance",
         "wants the departure clearance, or to get going",
         "request clearance"),
        (("Clearance",), "request_taxi",
         "wants to taxi or move to the runway", "request taxi"),
        (("Taxi",), "holding_short",
         "is at the runway, wants to take off or to talk to Tower",
         "holding short runway {runway}"),
    ),
    "tower": (
        (("Holding",), "ready_for_departure",
         "is ready for departure or wants to take off",
         "ready for departure"),
        (("Landing",), "go_around",
         "breaks off the landing and goes around", "going around"),
    ),
    "control": (
        (("Airborne", "Inbound"), "request_vector_home",
         "wants a heading to the airfield", "request vectors"),
        (("Airborne",), "return_to_land",
         "wants to come back and land", "RTB"),
        (("Airborne",), "contact_stingray",
         "wants to go to Stingray or to the training area",
         "request Stingray"),
    ),
    "stingray": (
        (("",), "request_picture",
         "wants to know where the enemy aircraft are", "request picture"),
        (("",), "request_bogey_dope",
         "wants bearing and range to the nearest enemy", "request bogey dope"),
        (("",), "request_training_task",
         "wants a training task or something to do", "request training task"),
        (("",), "request_tanker",
         "wants to find the tanker or to refuel", "request vector to tanker"),
        (("",), "request_vector_home",
         "asks for the direction to the airfield, but is not going home yet",
         "request vector to home plate"),
        (("",), "request_own_position",
         "wants to know their own position", "where am I"),
        (("",), "request_rtb",
         "wants to go home now, or is low on fuel", "request RTB"),
    ),
}

# Questions that any pilot may ask at any time (questions.py). Stingray has its
# own answers about traffic and position, above.
_QUESTIONS = (
    ("ask_weather", "asks about the weather, wind, pressure or altimeter",
     "request weather", ()),
    ("ask_traffic", "asks about other aircraft in the air near them",
     "request traffic information", ("stingray",)),
    ("ask_landing_number", "asks how many are ahead or their turn to land",
     "what number am I for landing", ("ground", "stingray")),
    ("ask_runway_occupied", "asks if someone is on the runway",
     "is there any traffic on the runway", ("control", "stingray")),
    ("ask_position", "asks where they are or how far away",
     "where am I", ("stingray",)),
    ("ask_safe_altitude", "asks how low they can fly or about high terrain",
     "what is the minimum safe altitude", ("ground",)),
)


def command_fallback_candidates(agency: str, phase: str, callsign: str,
                                pilot: Any, runway: str = ""
                                ) -> list[dict[str, str]]:
    """The choices for one unparsed call.

    The model cannot provide command text or values, only one of these ids.
    """
    choices = [
        (request_id, description, f"{callsign}, {phrase.format(runway=runway)}")
        for phases, request_id, description, phrase in _REQUESTS.get(agency, ())
        if phases == ("",) or phase in phases]
    choices += [(request_id, description, f"{callsign}, {phrase}")
                for request_id, description, phrase, without in _QUESTIONS
                if agency not in without]
    # ``last_reply`` can be a prompt such as "advise when ready for clearance";
    # only a clearance stored in its dedicated field is safe to repeat here.
    if pilot.last_clearance:
        choices.append(("repeat_last_clearance",
                        "wants to hear the last clearance again",
                        f"{callsign}, say again last clearance"))
    choices.append(("trainer_help", "does not know what to do or say next",
                    f"Trainer, {callsign}, help"))
    # Nothing to replay: it is acknowledged with "roger".
    choices.append((REPORT, REPORT_CHOICE["description"], ""))
    return [{"id": request_id, "description": description,
             "canonical_phrase": phrase}
            for request_id, description, phrase in choices]
