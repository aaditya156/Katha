"""Celery audio worker: executes parallel TTS synthesis and FFmpeg assembly in the audio queue."""
import asyncio
from datetime import datetime, timedelta, timezone
import logging
import uuid
from typing import Any

from celery import Task
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.core.events import event_hub
from app.core.sanitizer import sanitize_error_message
from app.models.job import BackgroundJob
from app.providers.tts.base import BaseTTSProvider
from app.providers.tts.elevenlabs import ElevenLabsTTSProvider
from app.providers.tts.mock import MockTTSProvider
from app.providers.tts.sarvam import SarvamTTSProvider
from app.services.audio_orchestrator import audio_orchestrator
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)
settings = get_settings()


class AudioTask(Task):
    """Base task providing per-worker async event loop lifecycle."""

    abstract = True
    _loop: asyncio.AbstractEventLoop | None = None

    def get_loop(self) -> asyncio.AbstractEventLoop:
        if self._loop is None or self._loop.is_closed():
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
        return self._loop

    def run_async(self, coro: Any) -> Any:
        return self.get_loop().run_until_complete(coro)


def _resolve_tts_provider(provider_name: str | None) -> BaseTTSProvider:
    name = (provider_name or settings.TTS_DEFAULT_PROVIDER).lower()
    if name == "sarvam":
        return SarvamTTSProvider()
    if name == "elevenlabs":
        return ElevenLabsTTSProvider()
    return MockTTSProvider()


@celery_app.task(
    bind=True,
    base=AudioTask,
    name="app.workers.audio_tasks.process_audio",
    queue="audio",
    max_retries=2,
    default_retry_delay=15,
    acks_late=True,
)
def process_audio(self: "AudioTask", job_id: str) -> dict[str, Any]:
    """Execute parallel TTS synthesis and master audio assembly for an audio BackgroundJob."""
    return self.run_async(_async_process_audio(self, job_id))


async def _async_process_audio(task: "AudioTask", job_id: str) -> dict[str, Any]:
    """Async audio worker execution with atomic claiming, fencing, and Redis SSE."""
    engine = None
    session_factory = None
    episode_id = "unknown"
    max_retries = 2
    active_token: str | None = None

    try:
        engine = create_async_engine(settings.DATABASE_URL, pool_pre_ping=True)
        session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

        await event_hub.initialize()

        now = datetime.now(timezone.utc)
        current_attempt = task.request.retries
        worker_token = str(uuid.uuid4())
        lease_threshold = now - timedelta(seconds=settings.JOB_LEASE_TIMEOUT_SECONDS)

        claim_stmt = (
            update(BackgroundJob)
            .where(
                and_(
                    BackgroundJob.id == job_id,
                    or_(
                        and_(BackgroundJob.status == "QUEUED", BackgroundJob.retry_count == 0),
                        and_(BackgroundJob.status == "RETRYING", BackgroundJob.retry_count == current_attempt),
                        and_(
                            BackgroundJob.status == "RUNNING",
                            or_(
                                BackgroundJob.last_heartbeat_at.is_(None),
                                BackgroundJob.last_heartbeat_at < lease_threshold,
                            ),
                        ),
                    ),
                )
            )
            .values(
                status="RUNNING",
                celery_task_id=task.request.id or str(uuid.uuid4()),
                worker_token=worker_token,
                started_at=now,
                last_heartbeat_at=now,
                current_stage="synthesizing_audio",
                progress=10,
                dispatch_pending=0,
                updated_at=now,
            )
            .returning(
                BackgroundJob.id,
                BackgroundJob.episode_id,
                BackgroundJob.metadata_json,
                BackgroundJob.max_retries,
                BackgroundJob.worker_token,
            )
        )

        async with session_factory() as db:
            result = await db.execute(claim_stmt)
            claimed = result.first()
            await db.commit()

        if not claimed:
            async with session_factory() as db:
                existing = await db.scalar(select(BackgroundJob).where(BackgroundJob.id == job_id))
            if existing:
                logger.info(f"Audio job {job_id} not claimable (status={existing.status}); skipping.")
                return {"status": existing.status, "job_id": job_id, "skipped": True}
            logger.warning(f"Audio job {job_id} not found.")
            return {"status": "NOT_FOUND", "job_id": job_id}

        episode_id = claimed.episode_id
        meta = claimed.metadata_json or {}
        max_retries = claimed.max_retries if claimed.max_retries is not None else 2
        active_token = claimed.worker_token

        tts = _resolve_tts_provider(meta.get("provider"))
        master_path = await audio_orchestrator.synthesize_episode_audio(
            episode_id=episode_id,
            tts=tts,
            session_factory=session_factory,
        )

        now_finish = datetime.now(timezone.utc)
        async with session_factory() as db:
            final_res = await db.execute(
                update(BackgroundJob)
                .where(
                    and_(
                        BackgroundJob.id == job_id,
                        BackgroundJob.worker_token == active_token,
                    )
                )
                .values(
                    status="SUCCEEDED",
                    progress=100,
                    current_stage="completed",
                    finished_at=now_finish,
                    updated_at=now_finish,
                )
            )
            await db.commit()
            if final_res.rowcount == 0:
                logger.warning(f"Fencing violation on audio job {job_id}; aborting.")
                return {"status": "ABORTED_STALE_WORKER", "job_id": job_id}

        return {
            "status": "SUCCEEDED",
            "job_id": job_id,
            "episode_id": episode_id,
            "file_path": str(master_path),
            "audio_url": f"/api/v1/episodes/{episode_id}/audio",
        }

    except SoftTimeLimitExceeded as exc:
        safe_msg = sanitize_error_message("Audio task execution soft time limit exceeded.")
        await _handle_audio_failure(
            session_factory=session_factory,
            task=task,
            job_id=job_id,
            episode_id=episode_id,
            error_code="TIMEOUT",
            error_message=safe_msg,
            exc=exc,
            max_retries=max_retries,
            worker_token=active_token,
        )
        return {"status": "TIMEOUT", "job_id": job_id}

    except Exception as exc:
        if type(exc).__name__ == "Retry":
            raise
        if session_factory is not None:
            try:
                async with session_factory() as db:
                    chk = await db.scalar(select(BackgroundJob).where(BackgroundJob.id == job_id))
                    if chk and chk.status == "SUCCEEDED":
                        return {"status": "SUCCEEDED", "job_id": job_id, "episode_id": episode_id}
            except Exception:
                pass

        safe_msg = sanitize_error_message(exc)
        logger.error(f"Audio job {job_id} failed: {safe_msg}", exc_info=True)
        await _handle_audio_failure(
            session_factory=session_factory,
            task=task,
            job_id=job_id,
            episode_id=episode_id,
            error_code="AUDIO_PIPELINE_ERROR",
            error_message=safe_msg,
            exc=exc,
            max_retries=max_retries,
            worker_token=active_token,
        )
        return {"status": "FAILED", "job_id": job_id}

    finally:
        await event_hub.close()
        if engine is not None:
            await engine.dispose()


async def _handle_audio_failure(
    session_factory: async_sessionmaker[AsyncSession] | None,
    task: "AudioTask",
    job_id: str,
    episode_id: str,
    error_code: str,
    error_message: str,
    exc: Exception,
    max_retries: int,
    worker_token: str | None = None,
) -> None:
    current_retry = task.request.retries
    now = datetime.now(timezone.utc)
    temp_engine = None
    sf = session_factory
    if sf is None:
        temp_engine = create_async_engine(settings.DATABASE_URL, pool_pre_ping=True)
        sf = async_sessionmaker(temp_engine, class_=AsyncSession, expire_on_commit=False)

    try:
        token_clause = (
            or_(BackgroundJob.worker_token == worker_token, BackgroundJob.worker_token.is_(None))
            if worker_token is not None
            else True
        )
        if current_retry < max_retries:
            next_attempt = current_retry + 1
            async with sf() as db:
                await db.execute(
                    update(BackgroundJob)
                    .where(and_(BackgroundJob.id == job_id, BackgroundJob.status != "SUCCEEDED", token_clause))
                    .values(
                        status="RETRYING",
                        retry_count=next_attempt,
                        error_code=error_code,
                        error_message=error_message,
                        updated_at=now,
                    )
                )
                await db.commit()
            countdown = min(15 * (2 ** current_retry), 180)
            raise task.retry(exc=exc, countdown=countdown)
        else:
            async with sf() as db:
                await db.execute(
                    update(BackgroundJob)
                    .where(and_(BackgroundJob.id == job_id, BackgroundJob.status != "SUCCEEDED", token_clause))
                    .values(
                        status="FAILED",
                        retry_count=current_retry,
                        error_code="RETRIES_EXHAUSTED",
                        error_message=f"Exhausted {max_retries} retries: {error_message}",
                        finished_at=now,
                        updated_at=now,
                    )
                )
                await db.commit()
            raise exc
    finally:
        if temp_engine is not None:
            await temp_engine.dispose()
