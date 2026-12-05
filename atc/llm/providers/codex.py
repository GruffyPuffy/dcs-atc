"""Codex SDK provider for the shared ATC interpretation contract."""

from __future__ import annotations

import tempfile
import time
from dataclasses import replace
from typing import Any, Sequence

from ..core import (
    Interpretation,
    InterpretationRequest,
    build_interpretation_prompt,
    output_schema,
    parse_interpretation,
)


CODEX_CREDIT_RATES_PER_MILLION = {
    "gpt-6-luna": {"input": 2.5, "cached_input": 0.25, "output": 12.5},
    "gpt-6-sol": {"input": 50.0, "cached_input": 5.0, "output": 250.0},
}


def summarize_codex_usage(model: str, usage: Any) -> dict[str, Any] | None:
    """Normalize token usage; estimate credits where a rate card is known."""
    breakdown = getattr(usage, "last", None) if usage is not None else None
    if breakdown is None:
        return None
    input_tokens = int(breakdown.input_tokens)
    cached_input_tokens = int(breakdown.cached_input_tokens)
    output_tokens = int(breakdown.output_tokens)
    rates = CODEX_CREDIT_RATES_PER_MILLION.get(model)
    estimated = None
    if rates:
        estimated = round(
            (max(0, input_tokens - cached_input_tokens) * rates["input"]
             + cached_input_tokens * rates["cached_input"]
             + output_tokens * rates["output"]) / 1_000_000,
            8,
        )
    return {
        "input_tokens": input_tokens,
        "uncached_input_tokens": max(0, input_tokens - cached_input_tokens),
        "cached_input_tokens": cached_input_tokens,
        "output_tokens": output_tokens,
        "reasoning_output_tokens": int(breakdown.reasoning_output_tokens),
        "total_tokens": int(breakdown.total_tokens),
        "estimated_codex_credits": estimated,
        "estimate_basis": "standard-speed rate card; not actual subscription deduction",
    }


def require_available_model(model: str, available_model_ids: Sequence[str]) -> None:
    if not isinstance(model, str) or not model.strip():
        raise ValueError("Set an explicit Codex model before making a request")
    if model not in available_model_ids:
        raise ValueError(
            f"Codex model {model!r} is not in the available model list; "
            "no prompt request was sent"
        )


class CodexProvider:
    name = "codex"

    def __init__(self, *, model: str):
        if not isinstance(model, str) or not model.strip():
            raise ValueError("model must be explicit; refusing to use Codex default")
        try:
            from openai_codex import ApprovalMode, Codex, Sandbox
        except ImportError as exc:
            raise RuntimeError(
                "Codex support is optional; install with `uv sync --group codex`."
            ) from exc
        self._codex = Codex()
        self._approval = ApprovalMode.deny_all
        self._sandbox = Sandbox.read_only
        self.model = model

    def close(self) -> None:
        self._codex.close()

    def __enter__(self) -> CodexProvider:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def account(self) -> Any:
        return self._codex.account()

    def login(self) -> bool:
        login = self._codex.login_chatgpt_device_code()
        print(f"Open {login.verification_url} and enter code {login.user_code}")
        return bool(login.wait().success)

    def interpret(self, request: InterpretationRequest) -> Interpretation:
        models = self._codex.models()
        require_available_model(self.model, [entry.id for entry in models.data])
        prompt = build_interpretation_prompt(
            transcript=request.transcript,
            agency=request.agency,
            state=request.state,
            candidates=request.candidates,
        )
        ids = [str(candidate["id"]) for candidate in request.candidates]
        thread = self._codex.thread_start(
            approval_mode=self._approval,
            sandbox=self._sandbox,
            cwd=tempfile.gettempdir(),
            ephemeral=True,
            model=self.model,
        )
        started = time.perf_counter()
        result = thread.run(
            prompt,
            approval_mode=self._approval,
            sandbox=self._sandbox,
            model=self.model,
            output_schema=output_schema(ids),
        )
        elapsed_ms = (time.perf_counter() - started) * 1000
        if not result.final_response:
            raise RuntimeError("Codex completed without a final response")
        parsed = parse_interpretation(result.final_response, candidate_ids=ids)
        return replace(
            parsed,
            provider=self.name,
            model=self.model,
            model_call_ms=round(elapsed_ms, 1),
            usage=summarize_codex_usage(self.model, getattr(result, "usage", None)),
        )
