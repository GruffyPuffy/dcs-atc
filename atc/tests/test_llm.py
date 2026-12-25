import json
from types import SimpleNamespace

import pytest

from llm.core import (
    Interpretation,
    READBACK_INCOMPLETE,
    READBACK_MATCHES,
    UNCLEAR_CANDIDATE,
    build_question,
    parse_answer,
    readback_items,
)
from llm.fallback import command_fallback_candidates
from llm.providers.codex import CodexProvider, require_available_model, summarize_codex_usage
from llm import InterpretationRequest, LLMSettings
from llm.runtime import TimedProvider


CLEARANCE = "Colt 1-1, Ground, after departure Exit West, 1500 ft or below."
VOCABULARY = {"gate": ["North", "South", "East", "West"],
              "runway": ["07", "25"],
              "taxiway": ["Echo", "Sierra Echo", "Whiskey Sierra"],
              "ramp": ["Ramp North", "Ramp East"]}


def _readback(text="exit rest fifteen hundred", clearance=CLEARANCE):
    return InterpretationRequest(
        text, "ground", {"phase": "Clearance"},
        expected_clearance=clearance, vocabulary=VOCABULARY)


def _request(text="time to go", ids=("request_taxi", "report")):
    return InterpretationRequest(
        text, "ground", {"secret": "radar"},
        [{"id": value, "description": f"about {value}"} for value in ids])


def test_readback_question_does_not_give_the_answer_away():
    question = build_question(_readback())

    assert "exit rest fifteen hundred" in question.prompt
    now = question.prompt.split("Now:")[1]
    assert "West" not in now and "1500 ft" not in now
    assert "Clearance" not in question.prompt
    # Every gate is offered in the same order, whatever was assigned.
    assert question.schema["properties"]["gate"]["enum"] == [
        "East", "North", "South", "West", "not said"]


@pytest.mark.parametrize(("clearance", "items"), [
    (CLEARANCE, {"gate": "West", "altitude": "1500"}),
    ("Colt 1-1, Ground, cleared taxi Sierra Echo and hold short runway 25.",
     {"runway": "25", "taxiway": "Sierra Echo"}),
    ("Colt 1-1, Ground, cleared taxi to Ramp East via Whiskey Sierra.",
     {"ramp": "Ramp East", "taxiway": "Whiskey Sierra"}),
    ("Colt 1-1, Control, descend and maintain 5000 feet, turn right heading "
     "062 to join via Entry East.",
     {"gate": "East", "altitude": "5000", "turn": "right", "heading": "062"}),
    # A position is not one of the items, so this one is never judged.
    ("Colt 1-1, Stingray, proceed to Bulls 047 for 36, Angels 15.", {}),
    ("Colt 1-1, Tower, good day.", {}),
])
def test_readback_items(clearance, items):
    assert readback_items(clearance, VOCABULARY) == items


@pytest.mark.parametrize(("answer", "result"), [
    ({"gate": "West", "altitude": "1500"}, READBACK_MATCHES),
    ({"gate": "West", "altitude": "1,500 feet"}, READBACK_MATCHES),
    ({"gate": "East", "altitude": "1500"}, READBACK_INCOMPLETE),
    ({"gate": "West", "altitude": "2500"}, READBACK_INCOMPLETE),
    ({"gate": "West", "altitude": "not said"}, READBACK_INCOMPLETE),
])
def test_code_and_not_the_model_judges_a_readback(answer, result):
    assert parse_answer(json.dumps(answer), _readback()).candidate_id == result


def test_request_question_has_the_choices_but_not_the_state():
    question = build_question(_request())

    assert "request_taxi: about request_taxi" in question.prompt
    assert "radar" not in question.prompt + question.system
    assert question.schema["properties"]["choice"]["enum"] == [
        "request_taxi", "report", "none"]


def test_request_answer_is_one_of_the_choices_or_unclear():
    chosen = parse_answer('{"wants": "taxi", "choice": "request_taxi"}',
                          _request())
    assert chosen.candidate_id == "request_taxi"
    assert not chosen.clarification_needed

    unclear = parse_answer('{"wants": "?", "choice": "none"}', _request())
    assert unclear.candidate_id == UNCLEAR_CANDIDATE
    assert unclear.clarification_needed


@pytest.mark.parametrize("request_", [
    _request(ids=("same", "same")), _request(ids=()), _request(ids=("none",)),
    _request(text=" "), _readback(clearance="Colt 1-1, Tower, good day."),
])
def test_unusable_questions_are_refused(request_):
    with pytest.raises(ValueError):
        build_question(request_)


@pytest.mark.parametrize(("raw", "request_"), [
    ("nonsense", _request()), ("[]", _request()),
    ('{"wants": "x", "choice": "launch"}', _request()),
    ('{"choice": "report"}', _request()),
    ('{"gate": "West"}', _readback()),
])
def test_invalid_model_output_is_refused(raw, request_):
    with pytest.raises(ValueError):
        parse_answer(raw, request_)


@pytest.mark.parametrize(("agency", "phase", "expected"), [
    ("ground", "Idle", "request_clearance"),
    ("ground", "Clearance", "request_taxi"),
    ("ground", "Taxi", "holding_short"),
    ("tower", "Holding", "ready_for_departure"),
    ("control", "Airborne", "contact_stingray"),
    # Every service can be asked for at any time.
    ("stingray", "Airborne", "request_tanker"),
    ("stingray", "Stingray", "request_picture"),
])
def test_choices_fit_the_agency_and_the_phase(agency, phase, expected):
    pilot = SimpleNamespace(last_clearance="")
    ids = [choice["id"] for choice in command_fallback_candidates(
        agency, phase, "Colt 1-1", pilot, "25")]
    assert expected in ids
    assert {"trainer_help", "report"} <= set(ids)
    assert "repeat_last_clearance" not in ids
    assert ("ready_for_departure" in ids) == (phase == "Holding")


def test_model_must_be_explicit_and_in_catalog_before_request():
    require_available_model("gpt-6-luna", ["gpt-6-luna", "test-model"])

    with pytest.raises(ValueError, match="explicit"):
        require_available_model("", ["gpt-6-luna"])
    with pytest.raises(ValueError, match="no prompt request was sent"):
        require_available_model("gpt-6-lunaa", ["gpt-6-luna"])


def test_codex_usage_reports_tokens_and_estimated_credits():
    from types import SimpleNamespace

    usage = SimpleNamespace(
        last=SimpleNamespace(
            input_tokens=100_000,
            cached_input_tokens=20_000,
            output_tokens=2_000,
            reasoning_output_tokens=500,
            total_tokens=102_000,
        )
    )

    summary = summarize_codex_usage("gpt-6-luna", usage)

    assert summary["uncached_input_tokens"] == 80_000
    assert summary["input_tokens"] == 100_000
    assert summary["cached_input_tokens"] == 20_000
    assert summary["output_tokens"] == 2_000
    assert summary["reasoning_output_tokens"] == 500
    assert summary["total_tokens"] == 102_000
    assert summary["estimated_codex_credits"] == 0.23
    assert summarize_codex_usage("unknown-model", usage)["estimated_codex_credits"] is None


def test_helper_uses_ephemeral_read_only_thread_and_schema(monkeypatch):
    import sys
    import types

    calls = {}

    class FakeThread:
        def run(self, prompt, **kwargs):
            calls["prompt"] = prompt
            calls["run_kwargs"] = kwargs
            return types.SimpleNamespace(
                final_response=json.dumps(
                    {"wants": "altitude", "choice": "alt_1000"})
            )

    class FakeCodex:
        def __init__(self, config):
            calls["overrides"] = config.config_overrides

        def thread_start(self, **kwargs):
            calls["thread_kwargs"] = kwargs
            return FakeThread()

        def models(self):
            calls["lookups"] = calls.get("lookups", 0) + 1
            return types.SimpleNamespace(
                data=[types.SimpleNamespace(id="test-model")]
            )

        def close(self):
            calls["closed"] = True

    monkeypatch.setitem(
        sys.modules,
        "openai_codex",
        types.SimpleNamespace(
            ApprovalMode=types.SimpleNamespace(deny_all="deny_all"),
            Codex=FakeCodex,
            CodexConfig=types.SimpleNamespace,
            Sandbox=types.SimpleNamespace(read_only="read_only"),
        ),
    )

    with CodexProvider(model="test-model") as helper:
        for _ in range(2):
            result = helper.interpret(InterpretationRequest(
                transcript="one thousand feet",
                agency="Control",
                state={"expecting": "check-in"},
                candidates=[{"id": "alt_1000",
                             "description": "Altitude 1,000"}],
            ))

    assert result.candidate_id == "alt_1000"
    assert result.model_call_ms >= 0
    assert result.usage is None
    assert calls["thread_kwargs"]["ephemeral"] is True
    assert calls["thread_kwargs"]["sandbox"] == "read_only"
    assert calls["thread_kwargs"]["approval_mode"] == "deny_all"
    assert calls["thread_kwargs"]["model"] == "test-model"
    assert calls["run_kwargs"]["model"] == "test-model"
    assert calls["run_kwargs"]["output_schema"]["properties"]["choice"]["enum"] == [
        "alt_1000",
        "none",
    ]
    assert calls["run_kwargs"]["effort"] == "low"
    assert "speech recognition" in calls["thread_kwargs"]["base_instructions"]
    assert "features.shell_tool=false" in calls["overrides"]
    # The model list is only looked up before the first request.
    assert calls["lookups"] == 1
    assert calls["closed"]


def test_llm_settings_default_off_and_no_model_call_configured():
    settings = LLMSettings.from_env({})
    assert not settings.enabled
    assert settings.provider == "codex"
    assert settings.model is None
    assert not settings.debug_notice


def test_llm_settings_requires_explicit_model_when_enabled():
    with pytest.raises(ValueError, match="ATC_LLM_MODEL"):
        LLMSettings.from_env({"ATC_LLM_ASSIST": "1"})


def test_llm_settings_rejects_unknown_provider_even_when_disabled():
    with pytest.raises(ValueError, match="Unsupported LLM provider"):
        LLMSettings.from_env({"ATC_LLM_PROVIDER": "surprise"})


def test_llm_settings_accepts_explicit_provider_model_and_timeout():
    settings = LLMSettings.from_env({
        "ATC_LLM_ASSIST": "true",
        "ATC_LLM_PROVIDER": "codex",
        "ATC_LLM_MODEL": "gpt-6-luna",
        "ATC_LLM_TIMEOUT": "2.5",
        "ATC_LLM_API_KEY": "secret-test-token",
        "ATC_LLM_DEBUG": "1",
    })
    assert settings.enabled and settings.model == "gpt-6-luna"
    assert settings.debug_notice
    assert settings.timeout_seconds == 2.5
    assert settings.api_key == "secret-test-token"
    assert "secret-test-token" not in repr(settings)


def test_timed_provider_returns_result():
    result = Interpretation("readback_matches", 0.95, False, (), "matches")

    class FakeProvider:
        def interpret(self, _request):
            return result

    assert TimedProvider(FakeProvider(), 1).interpret(
        InterpretationRequest("words", "Ground", {}, [{"id": "x"}])
    ) == result


def test_timed_provider_fails_closed_after_timeout():
    import time

    class SlowProvider:
        def interpret(self, _request):
            time.sleep(0.05)
            return Interpretation("x", 1, False, (), "")

    timed = TimedProvider(SlowProvider(), 0.001)
    request = InterpretationRequest("words", "Ground", {}, [{"id": "x"}])
    with pytest.raises(TimeoutError):
        timed.interpret(request)
    # A timed-out provider cannot cause concurrent billable calls.
    with pytest.raises(TimeoutError, match="previous LLM request"):
        timed.interpret(request)
