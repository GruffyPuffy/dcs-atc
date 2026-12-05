import json

import pytest

from llm.core import (
    Interpretation,
    UNCLEAR_CANDIDATE,
    build_interpretation_prompt,
    parse_interpretation,
)
from llm.providers.codex import CodexProvider, require_available_model, summarize_codex_usage
from llm import InterpretationRequest, LLMSettings
from llm.runtime import TimedProvider


def test_prompt_contains_state_candidates_and_raw_transcript():
    prompt = build_interpretation_prompt(
        transcript="Control, Adder one, at one thousand five, one thousand feet",
        agency="Control",
        state={"expecting": "departure check-in", "radar_contact": False},
        candidates=[
            {"id": "alt_1000", "description": "Altitude 1,000 feet"},
            {"id": "alt_1500", "description": "Altitude 1,500 feet"},
        ],
    )

    assert '"expecting": "departure check-in"' in prompt
    assert '"id": "alt_1000"' in prompt
    assert '"id": "alt_1500"' in prompt
    assert '"Control, Adder one, at one thousand five, one thousand feet"' in prompt
    assert UNCLEAR_CANDIDATE in prompt


def test_prompt_rejects_duplicate_candidate_ids():
    with pytest.raises(ValueError, match="unique"):
        build_interpretation_prompt(
            transcript="Adder one",
            agency="Ground",
            state={},
            candidates=[{"id": "checkin"}, {"id": "checkin"}],
        )


def test_parse_interpretation_accepts_only_supplied_candidate_or_unclear():
    parsed = parse_interpretation(
        json.dumps(
            {
                "candidate_id": "alt_1000",
                "confidence": 0.72,
                "clarification_needed": True,
                "evidence": ["one thousand feet"],
                "rationale": "The transcript contains two altitude-like phrases.",
            }
        ),
        candidate_ids=["alt_1000", "alt_1500"],
    )

    assert parsed.candidate_id == "alt_1000"
    assert parsed.confidence == 0.72
    assert parsed.clarification_needed
    assert parsed.evidence == ("one thousand feet",)


def test_parse_interpretation_forces_clarification_for_unclear_choice():
    parsed = parse_interpretation(
        json.dumps(
            {
                "candidate_id": UNCLEAR_CANDIDATE,
                "confidence": 0.2,
                "clarification_needed": False,
                "evidence": [],
                "rationale": "Candidates are indistinguishable.",
            }
        ),
        candidate_ids=["alt_1000"],
    )

    assert parsed.clarification_needed


@pytest.mark.parametrize(
    "candidate_id,confidence",
    [("invented", 0.9), ("alt_1000", 1.1), ("alt_1000", True)],
)
def test_parse_interpretation_rejects_invalid_model_output(candidate_id, confidence):
    raw = json.dumps(
        {
            "candidate_id": candidate_id,
            "confidence": confidence,
            "clarification_needed": False,
            "evidence": [],
            "rationale": "test",
        }
    )

    with pytest.raises(ValueError):
        parse_interpretation(raw, candidate_ids=["alt_1000"])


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
                    {
                        "candidate_id": "alt_1000",
                        "confidence": 0.8,
                        "clarification_needed": False,
                        "evidence": ["one thousand feet"],
                        "rationale": "Matches a candidate.",
                    }
                )
            )

    class FakeCodex:
        def __init__(self):
            calls["codex"] = self

        def thread_start(self, **kwargs):
            calls["thread_kwargs"] = kwargs
            return FakeThread()

        def models(self):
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
            Sandbox=types.SimpleNamespace(read_only="read_only"),
        ),
    )

    with CodexProvider(model="test-model") as helper:
        result = helper.interpret(InterpretationRequest(
            transcript="one thousand feet",
            agency="Control",
            state={"expecting": "check-in"},
            candidates=[{"id": "alt_1000", "description": "Altitude 1,000"}],
        ))

    assert result.candidate_id == "alt_1000"
    assert result.model_call_ms >= 0
    assert result.usage is None
    assert calls["thread_kwargs"]["ephemeral"] is True
    assert calls["thread_kwargs"]["sandbox"] == "read_only"
    assert calls["thread_kwargs"]["approval_mode"] == "deny_all"
    assert calls["thread_kwargs"]["model"] == "test-model"
    assert calls["run_kwargs"]["model"] == "test-model"
    assert calls["run_kwargs"]["output_schema"]["properties"]["candidate_id"]["enum"] == [
        "alt_1000",
        UNCLEAR_CANDIDATE,
    ]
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
