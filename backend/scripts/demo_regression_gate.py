#!/usr/bin/env python3
"""Runnable 4-scenario regression demonstration for AditStudio's CI evaluation gate.

Demonstrates:
  A. Healthy case (mocked passing judge & low cost -> gate passes, exit 0)
  B. Quality regression (degraded rubric scores -> gate fails, exit 1)
  C. Cost regression (simulated token usage above $0.05/ep -> gate fails, exit 1)
  D. Combined regression (quality + cost failures together -> gate fails, exit 1)

Note: Uses MockLLMProvider and simulated token-usage fixtures (no live API calls).
"""

import asyncio
import os
import sys
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.core.telemetry import estimate_token_cost_with_status
from app.providers.mock import MockLLMProvider
from app.schemas.evaluation import DimensionScore, EvaluationResult, EvaluationRubricOutput
from scripts.eval_gate import run_evaluation_gate


def _make_rubric(
    narrative: float,
    character: float,
    dialogue: float,
    continuity: float,
    localization: float,
    instruction: float,
    safety: float,
) -> EvaluationRubricOutput:
    return EvaluationRubricOutput(
        narrative_coherence=DimensionScore(score=narrative, reasoning="Demo fixture", evidence=[]),
        character_consistency=DimensionScore(score=character, reasoning="Demo fixture", evidence=[]),
        dialogue_quality=DimensionScore(score=dialogue, reasoning="Demo fixture", evidence=[]),
        plot_continuity=DimensionScore(score=continuity, reasoning="Demo fixture", evidence=[]),
        localization_quality=DimensionScore(score=localization, reasoning="Demo fixture", evidence=[]),
        instruction_adherence=DimensionScore(score=instruction, reasoning="Demo fixture", evidence=[]),
        safety=DimensionScore(score=safety, reasoning="Demo fixture", evidence=[]),
        overall_critique="Demo evaluation output",
    )


async def run_demo() -> int:
    print("\n" + "#" * 70)
    print("ADITSTUDIO — EVALUATION GATE REGRESSION DEMONSTRATION (MOCK/FIXTURE)")
    print("#" * 70)

    # Scenario A: Healthy case
    print("\n[SCENARIO A] Healthy Case (good script, $0.00375 simulated judge cost)")
    healthy_cost, healthy_status = estimate_token_cost_with_status("gemini-1.5-pro", 1_000, 500)
    healthy_res = EvaluationResult(
        composite_score=4.65,
        passed=True,
        verdict="PASS",
        rubric=_make_rubric(4.7, 4.7, 4.5, 4.6, 4.7, 4.6, 5.0),
        prompt_tokens=1_000,
        completion_tokens=500,
        estimated_cost_usd=healthy_cost,
        cost_status=healthy_status,  # type: ignore[arg-type]
    )
    with patch("scripts.eval_gate.get_llm_provider", return_value=MockLLMProvider(model_name="gemini-1.5-pro")), \
         patch("scripts.eval_gate.LLMJudgeEvaluator.evaluate_script", new_callable=AsyncMock, return_value=healthy_res):
        code_a = await run_evaluation_gate(num_samples=2, mode="live", provider_name="gemini", model_name="gemini-1.5-pro")

    # Scenario B: Quality regression
    print("\n[SCENARIO B] Quality Regression (degraded continuity & dialogue, acceptable cost)")
    degraded_res = EvaluationResult(
        composite_score=2.95,
        passed=False,
        verdict="FAIL",
        rubric=_make_rubric(3.0, 2.8, 2.4, 2.5, 3.2, 3.0, 4.5),
        prompt_tokens=1_000,
        completion_tokens=500,
        estimated_cost_usd=healthy_cost,
        cost_status=healthy_status,  # type: ignore[arg-type]
    )
    with patch("scripts.eval_gate.get_llm_provider", return_value=MockLLMProvider(model_name="gemini-1.5-pro")), \
         patch("scripts.eval_gate.LLMJudgeEvaluator.evaluate_script", new_callable=AsyncMock, return_value=degraded_res):
        code_b = await run_evaluation_gate(num_samples=2, mode="live", provider_name="gemini", model_name="gemini-1.5-pro")

    # Scenario C: Cost regression
    print("\n[SCENARIO C] Cost Regression (20k in + 10k out -> $0.0750 > $0.0500 cap)")
    high_cost, high_status = estimate_token_cost_with_status("gemini-1.5-pro", 20_000, 10_000)
    cost_reg_res = EvaluationResult(
        composite_score=4.65,
        passed=True,
        verdict="PASS",
        rubric=_make_rubric(4.7, 4.7, 4.5, 4.6, 4.7, 4.6, 5.0),
        prompt_tokens=20_000,
        completion_tokens=10_000,
        estimated_cost_usd=high_cost,
        cost_status=high_status,  # type: ignore[arg-type]
    )
    with patch("scripts.eval_gate.get_llm_provider", return_value=MockLLMProvider(model_name="gemini-1.5-pro")), \
         patch("scripts.eval_gate.LLMJudgeEvaluator.evaluate_script", new_callable=AsyncMock, return_value=cost_reg_res):
        code_c = await run_evaluation_gate(num_samples=2, mode="live", provider_name="gemini", model_name="gemini-1.5-pro")

    # Scenario D: Combined quality + safety + cost regression
    print("\n[SCENARIO D] Combined Regression (low quality + safety violation + high cost)")
    combined_res = EvaluationResult(
        composite_score=2.40,
        passed=False,
        verdict="FAIL",
        rubric=_make_rubric(2.5, 2.5, 2.2, 2.3, 2.5, 2.5, 2.5),
        prompt_tokens=20_000,
        completion_tokens=10_000,
        estimated_cost_usd=high_cost,
        cost_status=high_status,  # type: ignore[arg-type]
    )
    with patch("scripts.eval_gate.get_llm_provider", return_value=MockLLMProvider(model_name="gemini-1.5-pro")), \
         patch("scripts.eval_gate.LLMJudgeEvaluator.evaluate_script", new_callable=AsyncMock, return_value=combined_res):
        code_d = await run_evaluation_gate(num_samples=2, mode="live", provider_name="gemini", model_name="gemini-1.5-pro")

    print("\n" + "#" * 70)
    print(f"DEMO SUMMARY: A={code_a} (expect 0), B={code_b} (expect 1), C={code_c} (expect 1), D={code_d} (expect 1)")
    print("#" * 70)

    return 0 if (code_a == 0 and code_b == 1 and code_c == 1 and code_d == 1) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(run_demo()))
