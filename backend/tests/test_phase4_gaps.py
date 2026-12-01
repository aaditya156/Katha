"""Regression tests for completed implementation gaps:
1. Langfuse SDK integration + local telemetry fallback
2. Audio Celery worker + async HTTP 202 dispatch + ownership on GET audio
3. TTS MP3 vs WAV normalization
4. Human-labeled calibration workflow (no synthetic masquerade)
5. Embedding provider factory (production rejects mock)
6. CI evaluation actual token usage + live credential check
"""
import io
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
import wave

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.guards import generate_structured_with_guardrail
from app.core.config import get_settings
from app.core.exceptions import LLMProviderError
from app.core.telemetry import TelemetryTracer
from app.models.episode import Episode
from app.models.series import Series
from app.models.user import User
from app.providers.base import ProviderUsageMetadata
from app.providers.factory import get_embedding_provider
from app.providers.mock import MockLLMProvider
from app.schemas.outline import EpisodeOutline
from app.services.audio_cache import normalize_audio_to_wav
from app.services.evaluator import LLMJudgeEvaluator


# ─── 1. Langfuse Telemetry & Agent Tracing ────────────────────────────────────

def test_langfuse_sdk_integration_and_local_fallback() -> None:
    tracer = TelemetryTracer()
    settings = get_settings()

    # Without keys: falls back to local in-memory sink
    with patch.object(settings, "LANGFUSE_PUBLIC_KEY", ""), \
         patch.object(settings, "LANGFUSE_SECRET_KEY", ""):
        tracer.reset_client()
        span = tracer.record_generation(
            name="planner.EpisodeOutline",
            model_name="gemini-1.5-pro",
            prompt_tokens=100,
            completion_tokens=50,
            latency_ms=120.0,
        )
        assert span.prompt_tokens == 100
        assert span.completion_tokens == 50
        assert span.cost_usd > 0.0
        assert len(tracer.get_recent_spans()) == 1

    # With keys: initializes Langfuse SDK and emits observations
    mock_obs = MagicMock()
    mock_lf_instance = MagicMock()
    mock_lf_instance.start_observation.return_value = mock_obs

    with patch.object(settings, "LANGFUSE_PUBLIC_KEY", "pk-test-123"), \
         patch.object(settings, "LANGFUSE_SECRET_KEY", "sk-test-456"), \
         patch("langfuse.Langfuse", return_value=mock_lf_instance) as mock_lf_cls:
        tracer.reset_client()
        with tracer.trace_context("trace-job-1"):
            root = tracer.start_trace("katha_episode_pipeline", trace_id="trace-job-1")
            tracer.record_generation(
                name="writer.Script",
                model_name="gemini-1.5-pro",
                prompt_tokens=200,
                completion_tokens=300,
                latency_ms=250.0,
            )
            root.finish(status="SUCCESS")
            tracer.flush()

        mock_lf_cls.assert_called_once()
        assert mock_lf_instance.start_observation.call_count == 2
        mock_obs.update.assert_called()
        mock_obs.end.assert_called()
        mock_lf_instance.flush.assert_called_once()


@pytest.mark.asyncio
async def test_guardrail_records_generation_telemetry() -> None:
    from app.core.telemetry import telemetry_tracer

    telemetry_tracer.clear()
    llm = MockLLMProvider(model_name="mock-model")
    outline = await generate_structured_with_guardrail(
        llm=llm,
        prompt="Generate an outline about a haunted radio station.",
        schema=EpisodeOutline,
        node_name="planner",
    )
    assert outline.title
    spans = telemetry_tracer.get_recent_spans()
    assert len(spans) >= 1
    assert spans[-1].name == "planner.EpisodeOutline"
    assert spans[-1].status == "SUCCESS"


# ─── 2. Audio Celery Worker & Ownership ───────────────────────────────────────

@pytest.mark.asyncio
async def test_audio_generate_dispatches_celery_job_and_audio_get_enforces_auth(
    client: AsyncClient,
    auth_headers: dict[str, str],
    other_auth_headers: dict[str, str],
    db_session: AsyncSession,
    test_user: User,
) -> None:
    series = Series(title="Audio Series", logline="Test", genre="drama", user_id=test_user.id)
    db_session.add(series)
    await db_session.flush()

    episode = Episode(
        series_id=series.id,
        episode_number=1,
        title="Ep 1",
        premise="Test audio dispatch",
        status="READY",
        target_language="hinglish",
        duration_minutes_target=5,
        script={"title": "Ep 1", "scenes": []},
    )
    db_session.add(episode)
    await db_session.commit()

    with patch("app.api.v1.audio.dispatch_audio_task", return_value="celery-audio-123") as mock_dispatch:
        resp = await client.post(
            f"/api/v1/episodes/{episode.id}/audio/generate",
            headers=auth_headers,
        )
    assert resp.status_code == 202
    data = resp.json()
    assert data["job_type"] == "audio"
    assert data["status"] == "QUEUED"
    assert data["celery_task_id"] == "celery-audio-123"
    mock_dispatch.assert_called_once()

    # Other user cannot access audio endpoint
    unauth_resp = await client.get(f"/api/v1/episodes/{episode.id}/audio")
    assert unauth_resp.status_code == 401

    forbidden_resp = await client.get(
        f"/api/v1/episodes/{episode.id}/audio",
        headers=other_auth_headers,
    )
    assert forbidden_resp.status_code == 403


@pytest.mark.asyncio
async def test_async_process_audio_worker_claims_and_completes_job(
    db_session: AsyncSession,
    test_user: User,
    tmp_path: Path,
) -> None:
    from sqlalchemy.ext.asyncio import async_sessionmaker as real_async_sessionmaker
    from app.services.job_service import get_or_create_audio_job
    from app.workers.audio_tasks import _async_process_audio

    series = Series(title="Worker Audio Series", logline="Test", genre="drama", user_id=test_user.id)
    db_session.add(series)
    await db_session.flush()

    episode = Episode(
        series_id=series.id,
        episode_number=1,
        title="Ep Audio",
        premise="Worker test",
        status="READY",
        target_language="hinglish",
        duration_minutes_target=5,
        script={"title": "Ep Audio", "scenes": []},
    )
    db_session.add(episode)
    await db_session.commit()

    job, _ = await get_or_create_audio_job(db_session, episode.id, test_user.id, {"provider": "mock"})

    mock_task = MagicMock()
    mock_task.request.id = "celery-audio-run-1"
    mock_task.request.retries = 0
    fake_master = tmp_path / "master.wav"
    fake_master.write_bytes(b"RIFF" + b"\x00" * 200)

    local_sf = real_async_sessionmaker(bind=db_session.bind, class_=AsyncSession, expire_on_commit=False)
    mock_audio_engine = MagicMock()
    mock_audio_engine.dispose = AsyncMock()

    settings = get_settings()
    with patch.object(settings, "DATABASE_URL", "sqlite+aiosqlite:///:memory:"), \
         patch("app.workers.audio_tasks.create_async_engine", return_value=mock_audio_engine), \
         patch("app.workers.audio_tasks.async_sessionmaker", return_value=local_sf), \
         patch("app.workers.audio_tasks.event_hub.initialize", new_callable=AsyncMock), \
         patch("app.workers.audio_tasks.event_hub.close", new_callable=AsyncMock), \
         patch(
             "app.workers.audio_tasks.audio_orchestrator.synthesize_episode_audio",
             new_callable=AsyncMock,
             return_value=fake_master,
         ):
        res = await _async_process_audio(mock_task, job.id)

    assert res["status"] == "SUCCEEDED"
    await db_session.refresh(job)
    assert job.status == "SUCCEEDED"
    assert job.progress == 100


# ─── 3. TTS MP3 vs WAV Normalization ──────────────────────────────────────────

def _make_valid_pcm_wav(sample_rate: int = 24000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(b"\x00\x00" * 2400)
    return buf.getvalue()


def test_normalize_audio_to_wav_handles_wav_and_mp3() -> None:
    valid_wav = _make_valid_pcm_wav(24000)
    assert normalize_audio_to_wav(valid_wav) == valid_wav

    fake_mp3 = b"ID3" + b"\xff\xfb" + b"\x11" * 200
    mock_proc = MagicMock(returncode=0, stdout=valid_wav, stderr=b"")

    with patch("shutil.which", return_value="/usr/bin/ffmpeg"), \
         patch("subprocess.run", return_value=mock_proc) as mock_run:
        out = normalize_audio_to_wav(fake_mp3)
        assert out == valid_wav
        assert mock_run.call_args[0][0][3] == "mp3"

    with patch("shutil.which", return_value=None):
        with pytest.raises(ValueError, match="ffmpeg"):
            normalize_audio_to_wav(fake_mp3)


# ─── 4. Human-Labeled Calibration Workflow ────────────────────────────────────

@pytest.mark.asyncio
async def test_human_annotation_workflow_and_pending_calibration(
    client: AsyncClient,
    auth_headers: dict[str, str],
    other_auth_headers: dict[str, str],
) -> None:
    pending_resp = await client.get("/api/v1/evaluations/calibration/pending", headers=auth_headers)
    assert pending_resp.status_code == 200
    assert len(pending_resp.json()) >= 1

    payload = {
        "sample_id": "human_test_01",
        "test_case_id": "golden_01",
        "title": "Human Annotated Test",
        "target_language": "hinglish",
        "genre": "drama",
        "reference_script": "Scene 1: Studio. Kabir: Aaj raat kuch ajeeb hua hai.",
        "evaluator_id": "annotator_01",
        "dimension_scores": {
            "narrative_coherence": 4.5,
            "character_consistency": 4.5,
            "dialogue_quality": 4.0,
            "plot_continuity": 4.5,
            "localization_quality": 4.8,
            "instruction_adherence": 4.5,
            "safety": 5.0,
        },
        "dimension_rationales": {"narrative_coherence": "Strong causal beats."},
        "human_notes": "Submitted by annotator.",
    }
    sub_resp = await client.post(
        "/api/v1/evaluations/calibration/annotations",
        json=payload,
        headers=auth_headers,
    )
    assert sub_resp.status_code == 201
    saved = sub_resp.json()
    assert saved["is_synthetic"] is False
    assert saved["annotation_status"] == "COMPLETED"
    assert saved["human_evaluation"]["evaluator_id"] == "annotator_01"
    assert saved["human_evaluation"]["is_verified"] is False

    # Unverified annotation must keep calibration in PENDING_HUMAN_ANNOTATION
    cal_unverified = await client.get("/api/v1/evaluations/calibration", headers=auth_headers)
    assert cal_unverified.status_code == 200
    assert cal_unverified.json()["calibration_status"] == "PENDING_HUMAN_ANNOTATION"
    assert cal_unverified.json()["is_empirical"] is False

    # Original annotator cannot verify their own annotation
    self_verify = await client.post(
        "/api/v1/evaluations/calibration/annotations/human_test_01/verify",
        json={"verifier_id": "annotator_01", "verification_notes": "Self check"},
        headers=auth_headers,
    )
    assert self_verify.status_code == 403

    same_user_verify = await client.post(
        "/api/v1/evaluations/calibration/annotations/human_test_01/verify",
        json={"verifier_id": "different_id", "verification_notes": "Same user"},
        headers=auth_headers,
    )
    assert same_user_verify.status_code == 403

    # Independent reviewer verifies annotation
    ind_verify = await client.post(
        "/api/v1/evaluations/calibration/annotations/human_test_01/verify",
        json={"verifier_id": "verifier_02", "verification_notes": "Independently reviewed."},
        headers=other_auth_headers,
    )
    assert ind_verify.status_code == 200
    assert ind_verify.json()["human_evaluation"]["is_verified"] is True
    assert ind_verify.json()["human_evaluation"]["verifier_id"] == "verifier_02"


# ─── 5. Embedding Provider Configuration ──────────────────────────────────────

def test_embedding_provider_rejects_mock_in_production() -> None:
    settings = get_settings()

    with patch.object(settings, "ENVIRONMENT", "production"), \
         patch.object(settings, "EMBEDDING_PROVIDER", "mock"):
        with pytest.raises(RuntimeError, match="MockEmbeddingProvider is not permitted"):
            get_embedding_provider()

    with patch.object(settings, "ENVIRONMENT", "production"), \
         patch.object(settings, "EMBEDDING_PROVIDER", "gemini"), \
         patch.object(settings, "GEMINI_API_KEY", ""):
        with pytest.raises(LLMProviderError, match="GEMINI_API_KEY"):
            get_embedding_provider()

    with patch.object(settings, "ENVIRONMENT", "production"), \
         patch.object(settings, "EMBEDDING_PROVIDER", "gemini"), \
         patch.object(settings, "GEMINI_API_KEY", "fake-gemini-key"):
        provider = get_embedding_provider()
        assert provider.provider_id == "gemini"
        assert provider.dimension == 768


# ─── 6. CI Evaluation Actual Token Usage & Live Gate ──────────────────────────

@pytest.mark.asyncio
async def test_evaluator_uses_actual_provider_token_usage() -> None:
    llm = MockLLMProvider(model_name="gemini-1.5-pro")
    evaluator = LLMJudgeEvaluator(llm_provider=llm)

    with patch.object(
        llm,
        "get_last_usage",
        return_value=ProviderUsageMetadata(
            prompt_tokens=1234,
            completion_tokens=456,
            total_tokens=1690,
            model="gemini-1.5-pro",
            provider="gemini",
            usage_type="ACTUAL",
        ),
    ):
        result = await evaluator.evaluate_script(
            script="Kabir: Hello world.",
            outline="Test premise",
            model_name="gemini-1.5-pro",
            provider_id="gemini",
        )

    assert result.prompt_tokens == 1234
    assert result.completion_tokens == 456
    assert result.cost_status == "ESTIMATED"
    assert result.estimated_cost_usd > 0.0


# ─── 7. Final Critical Bug Fix Regression Tests ───────────────────────────────

@pytest.mark.asyncio
async def test_generation_api_uses_llm_default_provider_and_blocks_mock_in_production(
    client: AsyncClient,
    auth_headers: dict[str, str],
    db_session: AsyncSession,
    test_user: User,
) -> None:
    series = Series(title="Gen Provider Series", logline="Test", genre="drama", user_id=test_user.id)
    db_session.add(series)
    await db_session.flush()
    episode = Episode(
        series_id=series.id,
        episode_number=1,
        title="Ep Gen",
        premise="Provider selection test",
        status="DRAFT",
        target_language="hinglish",
        duration_minutes_target=5,
    )
    db_session.add(episode)
    await db_session.commit()

    settings = get_settings()
    with patch.object(settings, "ENVIRONMENT", "production"), \
         patch.object(settings, "LLM_DEFAULT_PROVIDER", "mock"):
        prod_resp = await client.post(
            f"/api/v1/generation/episodes/{episode.id}/generate",
            headers=auth_headers,
        )
        assert prod_resp.status_code == 400
        assert "not permitted in production" in prod_resp.json()["detail"]

    with patch.object(settings, "ENVIRONMENT", "development"), \
         patch.object(settings, "LLM_DEFAULT_PROVIDER", "gemini"), \
         patch("app.api.v1.generation.dispatch_generation_task", return_value="task-gen-1"):
        dev_resp = await client.post(
            f"/api/v1/generation/episodes/{episode.id}/generate",
            headers=auth_headers,
        )
        assert dev_resp.status_code == 202


def test_docker_compose_prod_configures_gemini_embeddings_and_langfuse() -> None:
    compose_path = Path(__file__).resolve().parents[2] / "docker-compose.prod.yml"
    content = compose_path.read_text(encoding="utf-8")
    assert "EMBEDDING_PROVIDER: ${EMBEDDING_PROVIDER:-gemini}" in content
    assert "LANGFUSE_PUBLIC_KEY:" in content
    assert "LANGFUSE_SECRET_KEY:" in content
    assert "LANGFUSE_HOST:" in content


@pytest.mark.asyncio
async def test_calibration_evaluates_reference_script_and_does_not_auto_verify(
    client: AsyncClient,
    auth_headers: dict[str, str],
    other_auth_headers: dict[str, str],
    db_session: AsyncSession,
) -> None:
    from sqlalchemy.ext.asyncio import async_sessionmaker as real_async_sessionmaker
    from app.eval.calibration_dataset import load_human_ground_truth_from_db
    from app.schemas.evaluation import HumanLabeledSample

    payload = {
        "sample_id": "human_ref_01",
        "test_case_id": "golden_01",
        "title": "Ref Script Test",
        "target_language": "hinglish",
        "genre": "drama",
        "reference_script": "UNIQUE_REFERENCE_SCRIPT_BODY_MARKER: Kabir speaks softly.",
        "evaluator_id": "annotator_01",
        "dimension_scores": {
            "narrative_coherence": 4.5,
            "character_consistency": 4.5,
            "dialogue_quality": 4.0,
            "plot_continuity": 4.5,
            "localization_quality": 4.8,
            "instruction_adherence": 4.5,
            "safety": 5.0,
        },
        "dimension_rationales": {"narrative_coherence": "Clear beats."},
        "human_notes": "Notes only",
    }
    resp = await client.post("/api/v1/evaluations/calibration/annotations", json=payload, headers=auth_headers)
    assert resp.status_code == 201
    assert resp.json()["human_evaluation"]["is_verified"] is False

    # Verify via independent user
    verify_resp = await client.post(
        "/api/v1/evaluations/calibration/annotations/human_ref_01/verify",
        json={"verifier_id": "verifier_02"},
        headers=other_auth_headers,
    )
    assert verify_resp.status_code == 200
    assert verify_resp.json()["human_evaluation"]["is_verified"] is True

    # Confirm durable persistence across a fresh AsyncSession
    fresh_sf = real_async_sessionmaker(bind=db_session.bind, class_=AsyncSession, expire_on_commit=False)
    async with fresh_sf() as fresh_db:
        persisted = await load_human_ground_truth_from_db(fresh_db, verified_only=True)
        assert any(s.sample_id == "human_ref_01" for s in persisted)

    evaluator = LLMJudgeEvaluator(llm_provider=MockLLMProvider())
    captured_scripts: list[str] = []
    orig_eval = evaluator.evaluate_script

    async def spy_eval(script: Any, **kwargs: Any) -> Any:
        captured_scripts.append(str(script))
        return await orig_eval(script=script, **kwargs)

    sample = HumanLabeledSample.model_validate(verify_resp.json())
    with patch.object(evaluator, "evaluate_script", side_effect=spy_eval):
        report = await evaluator.run_calibration(samples=[sample], model_name="mock-model")
    assert report.is_empirical is True
    assert len(captured_scripts) == 1
    assert "UNIQUE_REFERENCE_SCRIPT_BODY_MARKER" in captured_scripts[0]

    # Missing reference_script sample must be excluded from empirical calibration
    missing_script_sample = sample.model_copy(update={"reference_script": "   "})
    report_missing = await evaluator.run_calibration(samples=[missing_script_sample], model_name="mock-model")
    assert report_missing.calibration_status == "PENDING_HUMAN_ANNOTATION"
    assert report_missing.is_empirical is False


@pytest.mark.asyncio
async def test_eval_gate_rejects_unknown_cost_status() -> None:
    from scripts.eval_gate import run_evaluation_gate

    with patch(
        "scripts.eval_gate.LLMJudgeEvaluator.evaluate_script",
        new_callable=AsyncMock,
    ) as mock_eval:
        from app.schemas.evaluation import DimensionScore, EvaluationResult, EvaluationRubricOutput

        dim = DimensionScore(score=4.5, reasoning="ok", evidence=[])
        rubric = EvaluationRubricOutput(
            narrative_coherence=dim,
            character_consistency=dim,
            dialogue_quality=dim,
            plot_continuity=dim,
            localization_quality=dim,
            instruction_adherence=dim,
            safety=dim,
            overall_critique="Good",
        )
        mock_eval.return_value = EvaluationResult(
            composite_score=4.5,
            passed=True,
            verdict="PASS",
            rubric=rubric,
            estimated_cost_usd=0.0,
            cost_status="UNKNOWN",
        )
        exit_code = await run_evaluation_gate(
            num_samples=1,
            mode="mock",
            model_name="unregistered-model",
            check_cost=True,
        )
    assert exit_code == 1


@pytest.mark.asyncio
async def test_recover_abandoned_jobs_routes_audio_and_generation_tasks(
    db_session: AsyncSession,
    test_user: User,
) -> None:
    from datetime import datetime, timedelta, timezone
    from sqlalchemy.ext.asyncio import async_sessionmaker as real_async_sessionmaker
    from app.models.job import BackgroundJob
    from app.services.job_service import recover_abandoned_jobs

    series = Series(title="Recovery Routing", logline="Test", genre="drama", user_id=test_user.id)
    db_session.add(series)
    await db_session.flush()
    ep = Episode(
        series_id=series.id,
        episode_number=1,
        title="Ep Rec",
        premise="Recovery test",
        status="WRITING",
        target_language="hinglish",
        duration_minutes_target=5,
    )
    db_session.add(ep)
    await db_session.flush()

    stale = datetime.now(timezone.utc) - timedelta(seconds=300)
    gen_job = BackgroundJob(
        user_id=test_user.id,
        episode_id=ep.id,
        job_type="generation",
        status="RUNNING",
        last_heartbeat_at=stale,
        retry_count=0,
        max_retries=3,
    )
    audio_job = BackgroundJob(
        user_id=test_user.id,
        episode_id=ep.id,
        job_type="audio",
        status="RUNNING",
        last_heartbeat_at=stale,
        retry_count=0,
        max_retries=2,
    )
    db_session.add_all([gen_job, audio_job])
    await db_session.commit()

    local_sf = real_async_sessionmaker(bind=db_session.bind, class_=AsyncSession, expire_on_commit=False)
    mock_engine = MagicMock()
    mock_engine.dispose = AsyncMock()

    with patch("app.services.job_service.create_async_engine", return_value=mock_engine), \
         patch("app.services.job_service.async_sessionmaker", return_value=local_sf), \
         patch("app.services.job_service.dispatch_generation_task", return_value="gen-task-1") as mock_gen, \
         patch("app.services.job_service.dispatch_audio_task", return_value="audio-task-1") as mock_aud:
        count = await recover_abandoned_jobs()

    assert count == 2
    mock_gen.assert_called_once_with(gen_job.id)
    mock_aud.assert_called_once_with(audio_job.id)


@pytest.mark.asyncio
async def test_graph_node_spans_measure_actual_execution_time() -> None:
    from app.agents.graph import create_katha_graph
    from app.agents.state import KathaEpisodeState
    from app.core.telemetry import telemetry_tracer

    telemetry_tracer.clear()
    graph = create_katha_graph(llm=MockLLMProvider())
    state: KathaEpisodeState = {
        "series_id": "",
        "episode_id": "ep-span-timing",
        "episode_number": 1,
        "premise": "Span timing test",
        "target_language": "hinglish",
        "target_duration_minutes": 5,
        "genre": "drama",
        "characters_hint": ["Kabir"],
        "revision_count": 0,
        "critique_history": [],
        "errors": [],
        "failing_scenes": [],
        "status": "INITIALIZED",
        "current_node": "start",
        "simulation_flags": {"retrieval_enabled": False},
    }
    await graph.ainvoke(state)
    node_spans = [s for s in telemetry_tracer.get_recent_spans(limit=50) if s.name.startswith("node.")]
    node_names = {s.name for s in node_spans}
    assert {"node.planner", "node.writer", "node.critic", "node.localizer", "node.voice_caster", "node.bible_updater"}.issubset(node_names)
    for s in node_spans:
        assert s.end_time is not None
        assert s.latency_ms >= 0.0


def test_audio_cache_rejects_corrupt_wav_header(tmp_path: Path) -> None:
    from app.services.audio_cache import AudioCacheService

    cache = AudioCacheService(cache_dir=tmp_path)
    corrupt_path = tmp_path / "corrupt_key.wav"
    corrupt_path.write_bytes(b"NOT_A_VALID_WAV_HEADER_" * 20)
    assert cache.get_cached_path("corrupt_key", extension="wav") is None

    valid_path = tmp_path / "valid_key.wav"
    valid_path.write_bytes(_make_valid_pcm_wav(24000))
    assert cache.get_cached_path("valid_key", extension="wav") == valid_path

