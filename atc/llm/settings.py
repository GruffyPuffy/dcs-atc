"""Environment-based configuration for optional LLM interpretation assist."""

from __future__ import annotations

import os
import math
from dataclasses import dataclass, field
from typing import Mapping


@dataclass(frozen=True)
class LLMSettings:
    enabled: bool = False
    debug_notice: bool = False
    provider: str = "codex"
    model: str | None = None
    timeout_seconds: float = 4.0
    api_key: str | None = field(default=None, repr=False)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> LLMSettings:
        values = os.environ if env is None else env
        enabled = values.get("ATC_LLM_ASSIST", "0").strip().lower() in {
            "1", "true", "yes", "on"
        }
        debug_notice = values.get("ATC_LLM_DEBUG", "0").strip().lower() in {
            "1", "true", "yes", "on"
        }
        provider = values.get("ATC_LLM_PROVIDER", "codex").strip().lower()
        model = values.get("ATC_LLM_MODEL", "").strip() or None
        api_key = values.get("ATC_LLM_API_KEY", "").strip() or None
        try:
            timeout = float(values.get("ATC_LLM_TIMEOUT", "4"))
        except ValueError as exc:
            raise ValueError("ATC_LLM_TIMEOUT must be a positive number") from exc
        settings = cls(enabled, debug_notice, provider, model, timeout, api_key)
        settings.validate()
        return settings

    def validate(self, *, supported_providers: tuple[str, ...] = ("codex",)) -> None:
        if self.provider not in supported_providers:
            raise ValueError(
                f"Unsupported LLM provider {self.provider!r}; supported: "
                f"{', '.join(supported_providers)}"
            )
        if not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise ValueError("LLM timeout must be positive")
        if self.enabled and not self.model:
            raise ValueError(
                "ATC_LLM_MODEL must be explicitly set when ATC_LLM_ASSIST is enabled"
            )

