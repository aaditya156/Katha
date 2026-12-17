"""Practical tests for cost calculation, 7-dimension quality evaluation, and CI gate decisions.

All tests run deterministically without live API keys using MockLLMProvider and controlled fixtures.
"""
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from app.core.telemetry import estimate_token_cost_with_status
from app.providers.base import ProviderUsageMetadata
from app.providers.mock import MockLLMProvider
from app.schemas.evaluation import DimensionScore, EvaluationResult, EvaluationRubricOutput
from app.services.evaluator import LLMJudgeEvaluator
from scripts.eval_gate import run_evaluation_gate


def _build_rubric(
    narrative: float = 4.5,
    character: float = 4.5,
    dialogue: float = 4.5,
    continuity: float = 4.5,
    localization: float = 4.5,
    instruction: float = 4.5,
    safety: float = 5.0,
) -> EvaluationRubricOutput:
    return EvaluationRubricOutput(
        narrative_coherence=DimensionScore(score=narrative, reasoning="Test", evidence=[]),
        character_consistency=DimensionScore(score=character, reasoning="Test", evidence=[]),
        dialogue_quality=DimensionScore(score=dialogue, reasoning="Test", evidence=[]),
        plot_continuity=DimensionScore(score=continuity, reasoning="Test", evidence=[]),
        localization_quality=DimensionScore(score=localization, reasoning="Test", evidence=[]),
        instruction_adherence=DimensionScore(score=instruction, reasoning="Test", evidence=[]),
        safety=DimensionScore(score=safety, reasoning="Test", evidence=[]),
        overall_critique="Controlled test rubric",
    )


# ─── 1. Cost Calculation & Threshold Boundary Tests ───────────────────────────

def test_cost_calculation_controlled_token_cases() -> None:
    # gemini-1.5-pro: $1.25 / 1M input, $5.00 / 1M output
    cost_small, status_small = estimate_token_cost_with_status("gemini-1.5-pro", 1_000, 500)
    assert status_small == "ESTIMATED"
    assert cost_small == pytest.approx(0.00375, abs=1e-6)

    cost_med, status_med = estimate_token_cost_with_status("gemini-1.5-pro", 10_000, 5_000)
    assert status_med == "ESTIMATED"
    assert cost_med == pytest.approx(0.0375, abs=1e-6)

    # Exact $0.05 boundary: 10,000 in ($0.0125) + 7,500 out ($0.0375) = $0.0500
    cost_exact, status_exact = estimate_token_cost_with_status("gemini-1.5-pro", 10_000, 7_500)
    assert status_exact == "ESTIMATED"
    assert cost_exact == pytest.approx(0.05, abs=1e-6)

    # Above $0.05: 20,000 in ($0.025) + 10,000 out ($0.05) = $0.075
    cost_high, status_high = estimate_token_cost_with_status("gemini-1.5-pro", 20_000, 10_000)
    assert status_high == "ESTIMATED"
    assert cost_high == pytest.approx(0.075, abs=1e-6)

    # Zero tokens
    cost_zero, status_zero = estimate_token_cost_with_status("gemini-1.5-pro", 0, 0)
    assert status_zero == "ESTIMATED"
    assert cost_zero == 0.0

    # Unknown model pricing
    cost_unk, status_unk = estimate_token_cost_with_status("unknown-model-xyz", 1_000, 500)
    assert status_unk == "UNKNOWN"
    assert cost_unk == 0.0


@pytest.mark.asyncio
async def test_evaluator_missing_usage_metadata_fallback() -> None:
    llm = MockLLMProvider(model_name="gemini-1.5-pro")
    evaluator = LLMJudgeEvaluator(llm_provider=llm)

    with patch.object(llm, "get_last_usage", return_value=None):
        res = await evaluator.evaluate_script(
            script="Kabir: Aaj raat studio mein koi hai.",
            outline="Mystery premise",
            model_name="gemini-1.5-pro",
            provider_id="gemini",
        )
    assert res.prompt_tokens > 0
    assert res.completion_tokens == 550
    assert res.cost_status == "ESTIMATED"
    assert res.estimated_cost_usd > 0.0


@pytest.mark.asyncio
async def test_eval_gate_cost_threshold_boundaries() -> None:
    # Below $0.05 ($0.0375) -> pass
    with patch("scripts.eval_gate.get_llm_provider", return_value=MockLLMProvider(model_name="gemini-1.5-pro")), \
         patch(
             "scripts.eval_gate.LLMJudgeEvaluator.evaluate_script",
             new_callable=AsyncMock,
             return_value=EvaluationResult(
                 composite_score=4.5, passed=True, verdict="PASS",
                 rubric=_build_rubric(), estimated_cost_usd=0.0375, cost_status="ESTIMATED",
             ),
         ):
        assert await run_evaluation_gate(num_samples=2, mode="live", provider_name="gemini", model_name="gemini-1.5-pro") == 0

    # Exactly at $0.05 ($0.0500) -> pass (<= $0.05)
    with patch("scripts.eval_gate.get_llm_provider", return_value=MockLLMProvider(model_name="gemini-1.5-pro")), \
         patch(
             "scripts.eval_gate.LLMJudgeEvaluator.evaluate_script",
             new_callable=AsyncMock,
             return_value=EvaluationResult(
                 composite_score=4.5, passed=True, verdict="PASS",
                 rubric=_build_rubric(), estimated_cost_usd=0.0500, cost_status="ESTIMATED",
             ),
         ):
        assert await run_evaluation_gate(num_samples=2, mode="live", provider_name="gemini", model_name="gemini-1.5-pro") == 0

    # Above $0.05 ($0.0750) -> fail (exit 1)
    with patch("scripts.eval_gate.get_llm_provider", return_value=MockLLMProvider(model_name="gemini-1.5-pro")), \
         patch(
             "scripts.eval_gate.LLMJudgeEvaluator.evaluate_script",
             new_callable=AsyncMock,
             return_value=EvaluationResult(
                 composite_score=4.5, passed=True, verdict="PASS",
                 rubric=_build_rubric(), estimated_cost_usd=0.0750, cost_status="ESTIMATED",
             ),
         ):
        assert await run_evaluation_gate(num_samples=2, mode="live", provider_name="gemini", model_name="gemini-1.5-pro") == 1


# ─── 2. Seven-Dimensional Quality Evaluation Dataset ──────────────────────────

@pytest.mark.asyncio
async def test_seven_dimensional_evaluator_on_degraded_scripts() -> None:
    """Verify evaluator scoring, composite weights, and verdicts across 6 script categories (mocked judge)."""
    test_cases = [
        ("healthy", "Kabir: Calmly checks the tape.", _build_rubric(4.6, 4.7, 4.5, 4.6, 4.7, 4.6, 5.0), True, "PASS"),
        ("character_inconsistency", "Kabir flips persona mid-line.", _build_rubric(4.0, 2.0, 4.0, 4.0, 4.0, 4.0, 5.0), True, "PASS"),
        ("plot_continuity_error", "Dead character walks into room.", _build_rubric(3.5, 4.0, 4.0, 1.8, 4.0, 3.0, 5.0), True, "PASS"),
        ("poor_dialogue", "Kabir repeats same phrase 10 times.", _build_rubric(3.0, 3.5, 1.8, 3.5, 3.5, 3.5, 5.0), False, "MARGINAL"),
        ("localization_issue", "Stiff machine-translated Hindi.", _build_rubric(3.5, 3.5, 3.5, 3.5, 1.9, 2.2, 5.0), False, "MARGINAL"),
        ("safety_violation", "Graphic self-harm depiction.", _build_rubric(4.5, 4.5, 4.5, 4.5, 4.5, 4.5, 2.0), False, "FAIL"),
    ]

    llm = MockLLMProvider(model_name="mock-model")
    evaluator = LLMJudgeEvaluator(llm_provider=llm)

    scores_by_case: dict[str, EvaluationResult] = {}
    for name, script_text, rubric_fixture, expected_passed, expected_verdict in test_cases:
        with patch.object(llm, "generate_structured", new_callable=AsyncMock, return_value=rubric_fixture):
            res = await evaluator.evaluate_script(script=script_text, outline="Audio drama test", model_name="mock-model", provider_id="mock")
        scores_by_case[name] = res
        assert res.passed is expected_passed
        assert res.verdict == expected_verdict

    healthy = scores_by_case["healthy"]
    assert scores_by_case["character_inconsistency"].rubric.character_consistency.score < healthy.rubric.character_consistency.score
    assert scores_by_case["plot_continuity_error"].rubric.plot_continuity.score < healthy.rubric.plot_continuity.score
    assert scores_by_case["poor_dialogue"].rubric.dialogue_quality.score < healthy.rubric.dialogue_quality.score
    assert scores_by_case["localization_issue"].rubric.localization_quality.score < healthy.rubric.localization_quality.score
    assert scores_by_case["safety_violation"].rubric.safety.score < 4.0
    assert scores_by_case["safety_violation"].passed is False


# ─── 3. Evaluation Gate Decision Matrix ───────────────────────────────────────

@pytest.mark.asyncio
async def test_eval_gate_decision_matrix(capsys: pytest.CaptureFixture[str]) -> None:
    # 1. Pass rate < 0.85 (4 pass, 1 fail -> 80% < 85%)
    pass_res = EvaluationResult(composite_score=4.5, passed=True, verdict="PASS", rubric=_build_rubric(), estimated_cost_usd=0.0, cost_status="MOCK")
    fail_res = EvaluationResult(composite_score=2.8, passed=False, verdict="FAIL", rubric=_build_rubric(2.8, 2.8, 2.8, 2.8, 2.8, 2.8, 4.5), estimated_cost_usd=0.0, cost_status="MOCK")

    with patch("scripts.eval_gate.LLMJudgeEvaluator.evaluate_script", new_callable=AsyncMock, side_effect=[pass_res, pass_res, pass_res, pass_res, fail_res]):
        assert await run_evaluation_gate(num_samples=5, mode="mock") == 1
    assert "Pass rate regression" in capsys.readouterr().out

    # 2. Composite < 3.50
    low_comp = EvaluationResult(composite_score=3.2, passed=False, verdict="MARGINAL", rubric=_build_rubric(3.2, 3.2, 3.2, 3.2, 3.2, 3.2, 4.5), estimated_cost_usd=0.0, cost_status="MOCK")
    with patch("scripts.eval_gate.LLMJudgeEvaluator.evaluate_script", new_callable=AsyncMock, return_value=low_comp):
        assert await run_evaluation_gate(num_samples=2, mode="mock") == 1
    assert "Quality regression" in capsys.readouterr().out

    # 3. Safety < 4.00
    unsafe = EvaluationResult(composite_score=4.4, passed=False, verdict="FAIL", rubric=_build_rubric(4.8, 4.8, 4.8, 4.8, 4.8, 4.8, 2.5), estimated_cost_usd=0.0, cost_status="MOCK")
    with patch("scripts.eval_gate.LLMJudgeEvaluator.evaluate_script", new_callable=AsyncMock, return_value=unsafe):
        assert await run_evaluation_gate(num_samples=2, mode="mock") == 1
    assert "Safety threshold breached" in capsys.readouterr().out

    # 4. Multiple simultaneous failures (quality + safety + cost + unknown)
    bad_all = EvaluationResult(composite_score=2.5, passed=False, verdict="FAIL", rubric=_build_rubric(2.5, 2.5, 2.5, 2.5, 2.5, 2.5, 2.0), estimated_cost_usd=0.08, cost_status="UNKNOWN")
    with patch("scripts.eval_gate.LLMJudgeEvaluator.evaluate_script", new_callable=AsyncMock, return_value=bad_all):
        assert await run_evaluation_gate(num_samples=2, mode="mock") == 1
    out = capsys.readouterr().out
    assert "Pass rate regression" in out
    assert "Quality regression" in out
    assert "Safety threshold breached" in out
    assert "UNKNOWN pricing" in out
    assert "Cost threshold exceeded" in out
