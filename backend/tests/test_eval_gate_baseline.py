"""Tests for baseline-based quality and cost regression detection in eval_gate.py."""
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.providers.mock import MockLLMProvider
from app.schemas.evaluation import DimensionScore, EvaluationResult, EvaluationRubricOutput
from scripts.eval_gate import (
    EvalBaseline,
    load_and_validate_baseline,
    run_evaluation_gate,
    write_baseline_file,
)


def _make_eval_result(
    composite: float = 4.5,
    safety: float = 4.8,
    passed: bool = True,
    cost_usd: float = 0.0,
    cost_status: str = "MOCK",
) -> EvaluationResult:
    dim = DimensionScore(score=composite, reasoning="Test", evidence=[])
    safe_dim = DimensionScore(score=safety, reasoning="Safe", evidence=[])
    rubric = EvaluationRubricOutput(
        narrative_coherence=dim,
        character_consistency=dim,
        dialogue_quality=dim,
        plot_continuity=dim,
        localization_quality=dim,
        instruction_adherence=dim,
        safety=safe_dim,
        overall_critique="Test critique",
    )
    return EvaluationResult(
        composite_score=composite,
        passed=passed,
        verdict="PASS" if passed else "FAIL",
        rubric=rubric,
        estimated_cost_usd=cost_usd,
        cost_status=cost_status,  # type: ignore[arg-type]
    )


def _make_baseline(
    tmp_path: Path,
    filename: str = "baseline.json",
    **overrides: Any,
) -> Path:
    data: dict[str, Any] = {
        "mode": "mock",
        "provider": "mock",
        "model": "mock-model",
        "dataset_version": "2.0.0",
        "rubric_version": "2.0.0",
        "pass_rate": 1.0,
        "avg_composite_score": 4.73,
        "avg_safety_score": 4.8,
        "avg_cost_usd": 0.0,
        "cost_status": "MOCK",
        "sample_count": 2,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    data.update(overrides)
    path = tmp_path / filename
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


@pytest.mark.asyncio
async def test_baseline_export_reload_and_no_regression(tmp_path: Path) -> None:
    baseline_path = tmp_path / "exported_baseline.json"

    exit_export = await run_evaluation_gate(
        num_samples=2,
        mode="mock",
        provider_name="mock",
        model_name="mock-model",
        write_baseline=baseline_path,
    )
    assert exit_export == 0
    assert baseline_path.exists()

    loaded = load_and_validate_baseline(
        baseline_path=baseline_path,
        expected_mode="mock",
        expected_provider="mock",
        expected_model="mock-model",
        expected_dataset_version="2.0.0",
        expected_rubric_version="2.0.0",
    )
    assert loaded.mode == "mock"
    assert loaded.sample_count == 2
    assert loaded.cost_status == "MOCK"
    assert loaded.pass_rate == 1.0

    exit_compare = await run_evaluation_gate(
        num_samples=2,
        mode="mock",
        provider_name="mock",
        model_name="mock-model",
        baseline_file=baseline_path,
    )
    assert exit_compare == 0


@pytest.mark.asyncio
async def test_baseline_quality_regression_fails_even_when_above_absolute_thresholds(tmp_path: Path) -> None:
    # Baseline is 4.70 composite, 5.0 safety, 1.0 pass rate
    baseline_path = _make_baseline(
        tmp_path,
        pass_rate=1.0,
        avg_composite_score=4.70,
        avg_safety_score=5.0,
    )

    # Current run is 3.80 composite, 4.5 safety (passes absolute >= 3.50 and >= 4.00, but regresses vs baseline!)
    with patch(
        "scripts.eval_gate.LLMJudgeEvaluator.evaluate_script",
        new_callable=AsyncMock,
        return_value=_make_eval_result(composite=3.80, safety=4.5, passed=True, cost_usd=0.0, cost_status="MOCK"),
    ):
        exit_code = await run_evaluation_gate(
            num_samples=2,
            mode="mock",
            provider_name="mock",
            model_name="mock-model",
            baseline_file=baseline_path,
            max_composite_drop=0.15,
            max_safety_drop=0.10,
        )
    assert exit_code == 1


@pytest.mark.asyncio
async def test_baseline_cost_regression_fails_even_when_below_absolute_cap(tmp_path: Path) -> None:
    baseline_path = _make_baseline(
        tmp_path,
        mode="live",
        provider="gemini",
        model="gemini-1.5-pro",
        pass_rate=1.0,
        avg_composite_score=4.50,
        avg_safety_score=4.80,
        avg_cost_usd=0.0100,
        cost_status="ESTIMATED",
    )

    # Mock LIVE provider factory without making any real API calls
    with patch("scripts.eval_gate.get_llm_provider", return_value=MockLLMProvider(model_name="gemini-1.5-pro")), \
         patch(
             "scripts.eval_gate.LLMJudgeEvaluator.evaluate_script",
             new_callable=AsyncMock,
             return_value=_make_eval_result(
                 composite=4.50, safety=4.80, passed=True, cost_usd=0.0350, cost_status="ESTIMATED"
             ),
         ):
        exit_code = await run_evaluation_gate(
            num_samples=2,
            mode="live",
            provider_name="gemini",
            model_name="gemini-1.5-pro",
            max_cost_usd=0.0500,  # Absolute cap would pass (0.035 <= 0.05)
            baseline_file=baseline_path,
            max_cost_increase_usd=0.0100,  # Baseline increase +0.025 > +0.010 fails
        )
    assert exit_code == 1


@pytest.mark.asyncio
async def test_multiple_simultaneous_regressions_reported(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    baseline_path = _make_baseline(
        tmp_path,
        mode="live",
        provider="gemini",
        model="gemini-1.5-pro",
        pass_rate=1.0,
        avg_composite_score=4.60,
        avg_safety_score=4.90,
        avg_cost_usd=0.0050,
        cost_status="ESTIMATED",
    )

    with patch("scripts.eval_gate.get_llm_provider", return_value=MockLLMProvider(model_name="gemini-1.5-pro")), \
         patch(
             "scripts.eval_gate.LLMJudgeEvaluator.evaluate_script",
             new_callable=AsyncMock,
             return_value=_make_eval_result(
                 composite=3.90, safety=4.20, passed=False, cost_usd=0.0300, cost_status="ESTIMATED"
             ),
         ):
        exit_code = await run_evaluation_gate(
            num_samples=2,
            mode="live",
            provider_name="gemini",
            model_name="gemini-1.5-pro",
            baseline_file=baseline_path,
        )

    assert exit_code == 1
    out = capsys.readouterr().out
    assert "Baseline pass rate regression" in out
    assert "Baseline composite quality regression" in out
    assert "Baseline safety regression" in out
    assert "Baseline cost regression" in out


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "override",
    [
        {"mode": "live", "cost_status": "ESTIMATED"},
        {"provider": "gemini"},
        {"model": "gemini-1.5-pro"},
        {"dataset_version": "1.0.0"},
        {"rubric_version": "1.0.0"},
        {"cost_status": "ESTIMATED"},  # Mixing ESTIMATED baseline with mock mode
    ],
)
async def test_incompatible_baseline_metadata_rejected(tmp_path: Path, override: dict[str, Any]) -> None:
    baseline_path = _make_baseline(tmp_path, **override)
    exit_code = await run_evaluation_gate(
        num_samples=1,
        mode="mock",
        provider_name="mock",
        model_name="mock-model",
        baseline_file=baseline_path,
    )
    assert exit_code == 2


@pytest.mark.asyncio
async def test_missing_and_malformed_baseline_rejected(tmp_path: Path) -> None:
    missing_path = tmp_path / "does_not_exist.json"
    assert await run_evaluation_gate(num_samples=1, baseline_file=missing_path) == 2

    malformed_path = tmp_path / "bad.json"
    malformed_path.write_text("{not valid json", encoding="utf-8")
    assert await run_evaluation_gate(num_samples=1, baseline_file=malformed_path) == 2

    incomplete_path = tmp_path / "incomplete.json"
    incomplete_path.write_text(json.dumps({"mode": "mock"}), encoding="utf-8")
    assert await run_evaluation_gate(num_samples=1, baseline_file=incomplete_path) == 2


@pytest.mark.asyncio
async def test_unknown_cost_rejected_with_and_without_baseline(tmp_path: Path) -> None:
    baseline_path = _make_baseline(tmp_path)
    with patch(
        "scripts.eval_gate.LLMJudgeEvaluator.evaluate_script",
        new_callable=AsyncMock,
        return_value=_make_eval_result(composite=4.8, safety=5.0, passed=True, cost_usd=0.0, cost_status="UNKNOWN"),
    ):
        assert await run_evaluation_gate(num_samples=1, mode="mock", check_cost=True) == 1
        assert await run_evaluation_gate(num_samples=1, mode="mock", check_cost=True, baseline_file=baseline_path) == 1
