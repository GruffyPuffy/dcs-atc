"""Run archived interpretation cases against a selected LLM provider."""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import asdict
from pathlib import Path

from .core import InterpretationRequest
from .providers.codex import CodexProvider


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", choices=("codex",), default="codex")
    parser.add_argument("--model", required=True, help="explicit provider model ID")
    parser.add_argument("--login", action="store_true", help="authenticate with Codex")
    parser.add_argument(
        "--smoke-test", action="store_true",
        help="make one small request to verify Codex end to end",
    )
    parser.add_argument("input_json", nargs="?", type=Path)
    args = parser.parse_args()
    try:
        with CodexProvider(model=args.model) as provider:
            if args.login:
                if not provider.login():
                    print("Codex login did not complete", file=sys.stderr)
                    return 1
                print("Codex login complete")
                return 0
            if args.smoke_test:
                started = time.perf_counter()
                result = provider.interpret(InterpretationRequest(
                    transcript="Cleared taxi Sierra Echo and hold short runway 25, Adder 1-1.",
                    agency="Ground",
                    state={
                        "phase": "Taxi",
                        "speaker_callsign": "Adder 1-1",
                        "expected": "Taxi Sierra Echo and hold short runway 25",
                    },
                    candidates=[
                        {
                            "id": "readback_matches",
                            "meaning": "The pilot read back the assigned taxi route and hold short runway.",
                        },
                        {
                            "id": "readback_incomplete",
                            "meaning": "The readback omitted or materially changed the route or hold short instruction.",
                        },
                    ],
                ))
                print(json.dumps({
                    "ok": True,
                    "provider": result.provider,
                    "model": result.model,
                    "candidate_id": result.candidate_id,
                    "confidence": result.confidence,
                    "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
                    "usage": result.usage,
                }, ensure_ascii=False, indent=2))
                return 0
            if args.input_json is None:
                parser.error("provide input_json, --login, or --smoke-test")
            loaded = json.loads(args.input_json.read_text(encoding="utf-8"))
            cases = loaded if isinstance(loaded, list) else [loaded]
            output = []
            for case in cases:
                started = time.perf_counter()
                result = provider.interpret(InterpretationRequest(
                    transcript=case["transcript"],
                    agency=case["agency"],
                    state=case["state"],
                    candidates=case["candidates"],
                ))
                expected = case.get("expected_candidate_id")
                output.append({
                    "case": case.get("name"),
                    "expected_candidate_id": expected,
                    "match": result.candidate_id == expected if expected else None,
                    "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
                    "interpretation": asdict(result),
                })
            print(json.dumps({"provider": provider.name, "model": provider.model,
                              "results": output}, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(f"LLM prompt failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
