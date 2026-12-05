"""Runtime helpers for bounded, best-effort LLM calls."""

from __future__ import annotations

import threading
from typing import Any

from .core import Interpretation, InterpretationRequest, LLMProvider


class TimedProvider:
    """Bound the ATC worker wait while isolating a provider call in a daemon.

    The Codex SDK does not expose a per-turn cancellation timeout. If a call
    exceeds the configured wait, the radio worker falls back immediately. The
    in-flight daemon is allowed to finish, and a second model call is refused
    until it does, avoiding unbounded concurrent requests.
    """

    def __init__(self, provider: LLMProvider, timeout_seconds: float):
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        self.provider = provider
        self.timeout_seconds = timeout_seconds
        self._lock = threading.Lock()
        self._busy = False

    def interpret(self, request: InterpretationRequest) -> Interpretation:
        with self._lock:
            if self._busy:
                raise TimeoutError("a previous LLM request is still in flight")
            self._busy = True

        result: list[Any] = []

        def run() -> None:
            try:
                result.append(self.provider.interpret(request))
            except Exception as error:
                result.append(error)
            finally:
                with self._lock:
                    self._busy = False

        thread = threading.Thread(target=run, daemon=True, name="atc-llm")
        thread.start()
        thread.join(self.timeout_seconds)
        if thread.is_alive():
            raise TimeoutError(
                f"LLM request exceeded {self.timeout_seconds:g} second wait"
            )
        value = result[0]
        if isinstance(value, BaseException):
            raise value
        return value

