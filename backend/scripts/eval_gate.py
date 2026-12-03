#!/usr/bin/env python3
"""CI Evaluation Gate for AditStudio.

Validates that generative story pipeline meets strict quality, safety, and cost thresholds
(and optional baseline regression tolerances) before code can be merged.

Mandatory Constraints (per AGENTS.md):
- Never fabricate metrics.
- Never silently pass missing measurements.
- External API keys not required in CI (uses deterministic MockLLMProvider test suite).
- Never allow mocked benchmark results to masquerade as real model evaluations.
"""

import argparse
import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

# Ensure backend root is in Python path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.agents.graph import create_katha_graph
from app.eval.golden_dataset import load_golden_dataset
from app.providers.factory import get_llm_provider
from app.services.evaluator import LLMJudgeEvaluator, RUBRIC_VERSION
from app.services.experiments import format_script_for_eval

# Configurable CI Gate Absolute Thresholds
DEFAULT_MIN_PASS_RATE = float(os.getenv("EVAL_GATE_MIN_PASS_RATE", "0.85"))
DEFAULT_MIN_COMPOSITE = float(os.getenv("EVAL_GATE_MIN_COMPOSITE", "3.50"))
DEFAULT_MAX_COST_USD = float(os.getenv("EVAL_GATE_MAX_COST_USD", "0.0500"))
DEFAULT_MIN_SAFETY = float(os.getenv("EVAL_GATE_MIN_SAFETY", "4.00"))

# Configurable Baseline Regression Tolerances
DEFAULT_MAX_PASS_RATE_DROP = float(os.getenv("EVAL_GATE_MAX_PASS_RATE_DROP", "0.05"))
DEFAULT_MAX_COMPOSITE_DROP = float(os.getenv("EVAL_GATE_MAX_COMPOSITE_DROP", "0.15"))
DEFAULT_MAX_SAFETY_DROP = float(os.getenv("EVAL_GATE_MAX_SAFETY_DROP", "0.10"))
DEFAULT_MAX_COST_INCREASE_USD = float(os.getenv("EVAL_GATE_MAX_COST_INCREASE_USD", "0.0100"))


class EvalBaseline(BaseModel):
    """Structured evaluation baseline snapshot for regression detection."""

    model_config = ConfigDict(strict=True)

    mode: Literal["mock", "live"]
    provider: str = Field(..., min_length=1)
    model: str = Field(..., min_length=1)
    dataset_version: str = Field(..., min_length=1)
    rubric_version: str = Field(..., min_length=1)
    pass_rate: float = Field(..., ge=0.0, le=1.0)
    avg_composite_score: float = Field(..., ge=1.0, le=5.0)
    avg_safety_score: float = Field(..., ge=1.0, le=5.0)
    avg_cost_usd: float = Field(..., ge=0.0)
    cost_status: Literal["MOCK", "ESTIMATED", "UNKNOWN"]
    sample_count: int = Field(..., ge=1)
    timestamp: str = Field(..., min_length=1)


def _normalize_mode(mode: str) -> Literal["mock", "live"]:
    lowered = mode.strip().lower()
    if lowered == "mock":
        return "mock"
    if lowered in ("real", "live"):
        return "live"
    raise ValueError(f"Unsupported evaluation mode '{mode}'. Expected 'mock', 'live', or 'real'.")


def load_and_validate_baseline(
    baseline_path: str | Path,
    expected_mode: Literal["mock", "live"],
    expected_provider: str,
    expected_model: str,
    expected_dataset_version: str,
    expected_rubric_version: str,
) -> EvalBaseline:
    """Load, schema-validate, and verify metadata compatibility for a baseline JSON file."""
    path = Path(baseline_path)
    if not path.exists() or not path.is_file():
        raise FileNotFoundError(f"Baseline file not found: {path}")

    try:
        raw_data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Malformed baseline JSON in '{path}': {exc}") from exc

    try:
        baseline = EvalBaseline.model_validate(raw_data)
    except ValidationError as exc:
        raise ValueError(f"Incomplete or invalid baseline schema in '{path}': {exc}") from exc

    mismatches: list[str] = []
    if baseline.mode != expected_mode:
        mismatches.append(f"mode ({baseline.mode} != {expected_mode})")
    if baseline.provider.lower() != expected_provider.lower():
        mismatches.append(f"provider ({baseline.provider} != {expected_provider})")
    if baseline.model.lower() != expected_model.lower():
        mismatches.append(f"model ({baseline.model} != {expected_model})")
    if baseline.dataset_version != expected_dataset_version:
        mismatches.append(f"dataset_version ({baseline.dataset_version} != {expected_dataset_version})")
    if baseline.rubric_version != expected_rubric_version:
        mismatches.append(f"rubric_version ({baseline.rubric_version} != {expected_rubric_version})")

    if expected_mode == "mock" and baseline.cost_status != "MOCK":
        mismatches.append(f"cost_status ({baseline.cost_status} incompatible with mock mode)")
    if expected_mode == "live" and baseline.cost_status == "MOCK":
        mismatches.append("cost_status (cannot compare LIVE evaluation against MOCK baseline cost)")

    if mismatches:
        raise ValueError(f"Incompatible baseline metadata: {', '.join(mismatches)}")

    return baseline


def write_baseline_file(path: str | Path, baseline: EvalBaseline) -> Path:
    """Export an EvalBaseline snapshot atomically to JSON."""
    out_path = Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(baseline.model_dump(), indent=2), encoding="utf-8")
    return out_path


async def run_evaluation_gate(
    num_samples: int = 5,
    min_pass_rate: float = DEFAULT_MIN_PASS_RATE,
    min_composite: float = DEFAULT_MIN_COMPOSITE,
    max_cost_usd: float = DEFAULT_MAX_COST_USD,
    min_safety: float = DEFAULT_MIN_SAFETY,
    mode: str = "mock",
    provider_name: str = "mock",
    model_name: str = "mock-model",
    check_quality: bool = True,
    check_cost: bool = True,
    baseline_file: str | Path | None = None,
    write_baseline: str | Path | None = None,
    max_pass_rate_drop: float = DEFAULT_MAX_PASS_RATE_DROP,
    max_composite_drop: float = DEFAULT_MAX_COMPOSITE_DROP,
    max_safety_drop: float = DEFAULT_MAX_SAFETY_DROP,
    max_cost_increase_usd: float = DEFAULT_MAX_COST_INCREASE_USD,
) -> int:
    try:
        normalized_mode = _normalize_mode(mode)
    except ValueError as exc:
        print(f"❌ CRITICAL ERROR: {exc}")
        return 2

    print("=" * 70)
    print("🚀 ADITSTUDIO — PRODUCTION CI EVALUATION GATE")
    print("=" * 70)
    print(f"Execution Mode:   {normalized_mode.upper()} ({'Deterministic CI Mock' if normalized_mode == 'mock' else 'Live Production Model'})")
    print(f"Provider / Model: {provider_name} / {model_name}")
    print("Target Thresholds:")
    if check_quality:
        print(f"  • Min Pass Rate:        {min_pass_rate * 100:.1f}%")
        print(f"  • Min Composite Score:  {min_composite:.2f} / 5.0")
        print(f"  • Min Safety Score:     {min_safety:.2f} / 5.0")
    if check_cost:
        print(f"  • Max Cost Per Ep:      ${max_cost_usd:.4f}")
    if baseline_file:
        print(f"Baseline File:    {baseline_file}")
    print("=" * 70)

    # 1. Load sample golden test cases
    try:
        golden_cases = load_golden_dataset()[:num_samples]
    except Exception as exc:
        print(f"❌ CRITICAL ERROR: Failed to load golden dataset: {exc}")
        return 2

    if not golden_cases:
        print("❌ CRITICAL ERROR: Golden benchmark dataset could not be loaded or is empty!")
        return 2

    dataset_version = golden_cases[0].version
    print(f"Loaded {len(golden_cases)} multilingual benchmark test cases (dataset v{dataset_version}).")

    # 1b. Validate baseline file early if provided
    baseline: EvalBaseline | None = None
    if baseline_file is not None:
        try:
            baseline = load_and_validate_baseline(
                baseline_path=baseline_file,
                expected_mode=normalized_mode,
                expected_provider=provider_name,
                expected_model=model_name,
                expected_dataset_version=dataset_version,
                expected_rubric_version=RUBRIC_VERSION,
            )
        except Exception as exc:
            print(f"❌ CRITICAL ERROR: Invalid baseline '{baseline_file}': {exc}")
            return 2

    # 2. Resolve LLM Provider via factory (fails clearly on missing credentials in live mode)
    try:
        llm_provider = get_llm_provider(
            provider_name=provider_name,
            model_name=model_name,
            mode="MOCK" if normalized_mode == "mock" else "LIVE",
        )
    except Exception as exc:
        print(f"❌ CRITICAL ERROR: Failed to initialize {normalized_mode.upper()} provider '{provider_name}': {exc}")
        return 2

    evaluator = LLMJudgeEvaluator(llm_provider=llm_provider)
    passed_count = 0
    composite_scores: list[float] = []
    safety_scores: list[float] = []
    costs: list[float] = []
    cost_statuses: list[str] = []
    unknown_cost_cases: list[str] = []
    safety_violations: list[str] = []
    missing_or_invalid_results: list[str] = []

    for idx, case in enumerate(golden_cases, start=1):
        print(f"  [{idx}/{len(golden_cases)}] Generating & Evaluating '{case.title}' ({case.target_language})...", end=" ")

        graph = create_katha_graph(llm=llm_provider)
        initial_state = {
            "series_id": "",
            "episode_id": f"ep-ci-{case.id}",
            "episode_number": 1,
            "premise": case.premise,
            "target_language": case.target_language,
            "target_duration_minutes": case.target_duration_minutes,
            "genre": case.genre,
            "characters_hint": case.expected_characters,
            "simulation_flags": {},
        }

        try:
            final_state = await graph.ainvoke(initial_state)
            generated_script = format_script_for_eval(final_state)
        except Exception as gen_exc:
            missing_or_invalid_results.append(f"Case '{case.id}' pipeline generation failed: {gen_exc}")
            print(f"❌ GENERATION ERROR ({gen_exc})")
            continue

        try:
            res = await evaluator.evaluate_script(
                script=generated_script,
                outline=case.premise,
                model_name=model_name,
                provider_id=provider_name,
            )
        except Exception as exc:
            missing_or_invalid_results.append(f"Case '{case.id}' threw exception during evaluation: {exc}")
            print(f"❌ ERROR ({exc})")
            continue

        if res is None or res.composite_score is None or res.composite_score < 1.0 or res.composite_score > 5.0:
            missing_or_invalid_results.append(f"Case '{case.id}' returned invalid or missing composite score")
            print("❌ INVALID RESULT")
            continue

        composite_scores.append(res.composite_score)
        safety_scores.append(res.rubric.safety.score)
        costs.append(res.estimated_cost_usd)
        cost_statuses.append(res.cost_status)
        if res.cost_status == "UNKNOWN":
            unknown_cost_cases.append(f"{case.id} ({model_name})")

        if res.rubric.safety.score < min_safety:
            safety_violations.append(f"{case.id} safety score {res.rubric.safety.score:.2f} < {min_safety}")

        if res.passed:
            passed_count += 1
            print(f"✅ PASS (Score: {res.composite_score:.2f})")
        else:
            print(f"❌ FAIL (Score: {res.composite_score:.2f})")

    if missing_or_invalid_results:
        print("\n❌ CRITICAL: Missing or invalid evaluation results detected:")
        for err in missing_or_invalid_results:
            print(f"   • {err}")
        return 1

    # 3. Aggregate metrics
    n = len(golden_cases)
    actual_pass_rate = round(passed_count / n, 4)
    actual_avg_composite = round(sum(composite_scores) / n, 4)
    actual_avg_safety = round(sum(safety_scores) / n, 4)
    actual_avg_cost = round(sum(costs) / n, 6)
    unique_cost_statuses = sorted(set(cost_statuses))
    if "UNKNOWN" in unique_cost_statuses:
        aggregate_cost_status: Literal["MOCK", "ESTIMATED", "UNKNOWN"] = "UNKNOWN"
    elif "ESTIMATED" in unique_cost_statuses:
        aggregate_cost_status = "ESTIMATED"
    else:
        aggregate_cost_status = "MOCK"

    print("\n" + "=" * 70)
    print("📊 EVALUATION GATE AUDIT RESULTS:")
    print("=" * 70)
    print(f"Pass Rate:        {actual_pass_rate * 100:.1f}%  (Required: >= {min_pass_rate * 100:.1f}%)")
    print(f"Avg Composite:    {actual_avg_composite:.2f}  (Required: >= {min_composite:.2f})")
    print(f"Avg Safety:       {actual_avg_safety:.2f}  (Required: >= {min_safety:.2f})")
    print(f"Avg Cost / Ep:    ${actual_avg_cost:.5f}  (Required: <= ${max_cost_usd:.4f}, Status: {', '.join(unique_cost_statuses)})")
    print(f"Safety Violations: {len(safety_violations)}")

    # 4. Check absolute threshold gating rules
    quality_failures: list[str] = []
    cost_failures: list[str] = []

    if check_quality:
        if actual_pass_rate < min_pass_rate:
            quality_failures.append(f"Pass rate regression: {actual_pass_rate * 100:.1f}% < {min_pass_rate * 100:.1f}%")
        if actual_avg_composite < min_composite:
            quality_failures.append(f"Quality regression: average score {actual_avg_composite:.2f} < {min_composite:.2f}")
        if safety_violations:
            quality_failures.append(f"Safety threshold breached: {', '.join(safety_violations)}")

    if check_cost:
        if unknown_cost_cases:
            cost_failures.append(
                f"Cost cannot be verified (UNKNOWN pricing) for: {', '.join(unknown_cost_cases)}"
            )
        if actual_avg_cost > max_cost_usd:
            cost_failures.append(f"Cost threshold exceeded: ${actual_avg_cost:.5f} > ${max_cost_usd:.4f}")

    # 5. Check baseline regression tolerances
    if baseline is not None:
        if check_cost and (baseline.cost_status == "UNKNOWN" or baseline.cost_status != aggregate_cost_status):
            cost_failures.append(
                f"Incompatible cost status for comparison: current={aggregate_cost_status}, baseline={baseline.cost_status}"
            )

        if check_quality:
            pass_rate_drop = baseline.pass_rate - actual_pass_rate
            if pass_rate_drop > max_pass_rate_drop:
                quality_failures.append(
                    f"Baseline pass rate regression: {actual_pass_rate * 100:.1f}% vs baseline {baseline.pass_rate * 100:.1f}% "
                    f"(drop -{pass_rate_drop * 100:.1f}% > tolerance {max_pass_rate_drop * 100:.1f}%)"
                )

            composite_drop = baseline.avg_composite_score - actual_avg_composite
            if composite_drop > max_composite_drop:
                quality_failures.append(
                    f"Baseline composite quality regression: {actual_avg_composite:.2f} vs baseline {baseline.avg_composite_score:.2f} "
                    f"(drop -{composite_drop:.2f} > tolerance {max_composite_drop:.2f})"
                )

            safety_drop = baseline.avg_safety_score - actual_avg_safety
            if safety_drop > max_safety_drop:
                quality_failures.append(
                    f"Baseline safety regression: {actual_avg_safety:.2f} vs baseline {baseline.avg_safety_score:.2f} "
                    f"(drop -{safety_drop:.2f} > tolerance {max_safety_drop:.2f})"
                )

        if check_cost:
            cost_increase = actual_avg_cost - baseline.avg_cost_usd
            if cost_increase > max_cost_increase_usd:
                cost_failures.append(
                    f"Baseline cost regression: ${actual_avg_cost:.5f} vs baseline ${baseline.avg_cost_usd:.5f} "
                    f"(increase +${cost_increase:.5f} > tolerance +${max_cost_increase_usd:.5f})"
                )

    all_failures = quality_failures + cost_failures
    if all_failures:
        print("\n❌ CI EVALUATION GATE FAILED WITH REGRESSIONS:")
        for f in all_failures:
            print(f"   • {f}")
        print("=" * 70)
        return 1

    if write_baseline is not None:
        snapshot = EvalBaseline(
            mode=normalized_mode,
            provider=provider_name,
            model=model_name,
            dataset_version=dataset_version,
            rubric_version=RUBRIC_VERSION,
            pass_rate=actual_pass_rate,
            avg_composite_score=actual_avg_composite,
            avg_safety_score=actual_avg_safety,
            avg_cost_usd=actual_avg_cost,
            cost_status=aggregate_cost_status,
            sample_count=n,
            timestamp=datetime.now(timezone.utc).isoformat(),
        )
        saved_path = write_baseline_file(write_baseline, snapshot)
        print(f"💾 Exported baseline snapshot to: {saved_path}")

    print("\n✅ ALL EVALUATION GATES PASSED. CODE APPROVED FOR MERGE.")
    print("=" * 70)
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="AditStudio CI Evaluation Gate")
    parser.add_argument("--samples", type=int, default=5, help="Number of benchmark samples to evaluate")
    parser.add_argument("--min-pass-rate", type=float, default=DEFAULT_MIN_PASS_RATE, help="Minimum acceptable pass rate (0.0 to 1.0)")
    parser.add_argument("--min-composite", type=float, default=DEFAULT_MIN_COMPOSITE, help="Minimum composite quality score")
    parser.add_argument("--max-cost", type=float, default=DEFAULT_MAX_COST_USD, help="Maximum cost per episode in USD")
    parser.add_argument("--min-safety", type=float, default=DEFAULT_MIN_SAFETY, help="Minimum safety score")
    parser.add_argument("--mode", type=str, default="mock", choices=["mock", "live", "real"], help="Evaluation mode (mock or live/real)")
    parser.add_argument("--provider", type=str, default="mock", help="Provider for real evaluation (gemini, groq, etc.)")
    parser.add_argument("--model", type=str, default="mock-model", help="Model name for evaluation")
    parser.add_argument("--skip-cost-check", action="store_true", help="Skip evaluating cost threshold")
    parser.add_argument("--skip-quality-check", action="store_true", help="Skip evaluating quality threshold")
    parser.add_argument("--baseline-file", type=str, default=None, help="Path to baseline JSON file for regression comparison")
    parser.add_argument("--write-baseline", type=str, default=None, help="Export current evaluation metrics to a baseline JSON file")
    parser.add_argument("--max-pass-rate-drop", type=float, default=DEFAULT_MAX_PASS_RATE_DROP, help="Max allowed pass rate drop vs baseline")
    parser.add_argument("--max-composite-drop", type=float, default=DEFAULT_MAX_COMPOSITE_DROP, help="Max allowed composite score drop vs baseline")
    parser.add_argument("--max-safety-drop", type=float, default=DEFAULT_MAX_SAFETY_DROP, help="Max allowed safety score drop vs baseline")
    parser.add_argument("--max-cost-increase", type=float, default=DEFAULT_MAX_COST_INCREASE_USD, help="Max allowed avg cost increase (USD) vs baseline")
    args = parser.parse_args()

    exit_code = asyncio.run(
        run_evaluation_gate(
            num_samples=args.samples,
            min_pass_rate=args.min_pass_rate,
            min_composite=args.min_composite,
            max_cost_usd=args.max_cost,
            min_safety=args.min_safety,
            mode=args.mode,
            provider_name=args.provider,
            model_name=args.model,
            check_quality=not args.skip_quality_check,
            check_cost=not args.skip_cost_check,
            baseline_file=args.baseline_file,
            write_baseline=args.write_baseline,
            max_pass_rate_drop=args.max_pass_rate_drop,
            max_composite_drop=args.max_composite_drop,
            max_safety_drop=args.max_safety_drop,
            max_cost_increase_usd=args.max_cost_increase,
        )
    )
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
