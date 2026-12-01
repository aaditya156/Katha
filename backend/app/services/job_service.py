"""
BackgroundJob service: transactional outbox dispatch, concurrency safety and state management.

Guarantees:
  1. Concurrency-safe job creation: handles concurrent API requests via unique constraint and IntegrityError catch.
  2. Transactional outbox pattern: dispatch_pending=1 until Celery accepts task.
  3. Safe redispatch: only redispatches QUEUED jobs whose dispatch was never confirmed (celery_task_id is None).
  4. Sanitized error reporting: API never exposes secrets or stack traces.
"""
import logging
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select, and_, or_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker

from app.models.job import BackgroundJob
from app.core.exceptions import AuthorizationFailedException
from app.core.sanitizer import sanitize_error_message

logger = logging.getLogger(__name__)

ACTIVE_STATUSES = frozenset({"QUEUED", "RUNNING", "RETRYING"})


async def _get_or_create_job(
    db: AsyncSession,
    episode_id: str,
    user_id: str,
    job_type: str,
    metadata: dict[str, Any] | None = None,
) -> tuple[BackgroundJob, bool]:
    """
    Get existing active job for episode+job_type or create a new one in a concurrency-safe manner.
    Returns (job, is_new).
    """
    existing = await db.scalar(
        select(BackgroundJob).where(
            and_(
                BackgroundJob.episode_id == episode_id,
                BackgroundJob.job_type == job_type,
                BackgroundJob.status.in_(ACTIVE_STATUSES),
            )
        )
    )

    if existing:
        if existing.user_id != user_id:
            raise AuthorizationFailedException(f"Active {job_type} job belongs to another user.")
        logger.info(f"Reusing active {job_type} job {existing.id} for episode {episode_id}")
        return existing, False

    now = datetime.now(timezone.utc)
    job = BackgroundJob(
        id=str(uuid.uuid4()),
        user_id=user_id,
        episode_id=episode_id,
        job_type=job_type,
        status="QUEUED",
        progress=0,
        current_stage="queued",
        retry_count=0,
        max_retries=3,
        queued_at=now,
        dispatch_pending=1,
        metadata_json=metadata or {},
        created_at=now,
        updated_at=now,
    )
    db.add(job)
    try:
        await db.commit()
        await db.refresh(job)
        logger.info(f"Created {job_type} BackgroundJob {job.id} for episode {episode_id}")
        return job, True
    except IntegrityError:
        await db.rollback()
        concurrent_job = await db.scalar(
            select(BackgroundJob).where(
                and_(
                    BackgroundJob.episode_id == episode_id,
                    BackgroundJob.job_type == job_type,
                    BackgroundJob.status.in_(ACTIVE_STATUSES),
                )
            )
        )
        if concurrent_job:
            if concurrent_job.user_id != user_id:
                raise AuthorizationFailedException(f"Active {job_type} job belongs to another user.")
            logger.info(f"Resolved race: reusing concurrent active {job_type} job {concurrent_job.id}")
            return concurrent_job, False
        raise


async def get_or_create_generation_job(
    db: AsyncSession,
    episode_id: str,
    user_id: str,
    metadata: dict[str, Any] | None = None,
) -> tuple[BackgroundJob, bool]:
    """Get existing active generation job or create a new one."""
    return await _get_or_create_job(db, episode_id, user_id, "generation", metadata)


async def get_or_create_audio_job(
    db: AsyncSession,
    episode_id: str,
    user_id: str,
    metadata: dict[str, Any] | None = None,
) -> tuple[BackgroundJob, bool]:
    """Get existing active audio synthesis job or create a new one."""
    return await _get_or_create_job(db, episode_id, user_id, "audio", metadata)


def dispatch_generation_task(job_id: str) -> str:
    """Dispatch job to Celery generation queue. Returns the Celery task ID."""
    from app.workers.generation_tasks import run_generation
    result = run_generation.apply_async(args=[job_id], queue="generation")
    logger.info(f"Dispatched Celery task {result.id} for job {job_id}")
    return result.id


def dispatch_audio_task(job_id: str) -> str:
    """Dispatch job to Celery audio queue. Returns the Celery task ID."""
    from app.workers.audio_tasks import process_audio
    result = process_audio.apply_async(args=[job_id], queue="audio")
    logger.info(f"Dispatched Celery audio task {result.id} for job {job_id}")
    return result.id


async def update_celery_task_id(db: AsyncSession, job_id: str, celery_task_id: str) -> None:
    """Record Celery task ID and clear dispatch_pending flag to confirm dispatch."""
    job = await db.scalar(select(BackgroundJob).where(BackgroundJob.id == job_id))
    if job:
        job.celery_task_id = celery_task_id
        job.dispatch_pending = 0
        job.updated_at = datetime.now(timezone.utc)
        await db.commit()


async def redispatch_pending_jobs() -> int:
    """
    Recovery: redispatch genuinely un-dispatched QUEUED jobs (celery_task_id is None).
    Called on startup to recover from crash between DB commit and Celery broker dispatch.
    """
    from app.core.config import get_settings
    settings = get_settings()

    engine = create_async_engine(settings.DATABASE_URL, pool_pre_ping=True)
    sf = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    count = 0
    try:
        async with sf() as db:
            # Only pick up jobs that are QUEUED, marked pending, and NEVER received a celery_task_id
            pending = (await db.scalars(
                select(BackgroundJob).where(
                    and_(
                        BackgroundJob.status == "QUEUED",
                        BackgroundJob.dispatch_pending == 1,
                        BackgroundJob.celery_task_id.is_(None),
                    )
                )
            )).all()

            for job in pending:
                try:
                    task_id = (
                        dispatch_audio_task(job.id)
                        if job.job_type == "audio"
                        else dispatch_generation_task(job.id)
                    )
                    job.celery_task_id = task_id
                    job.dispatch_pending = 0
                    job.updated_at = datetime.now(timezone.utc)
                    await db.commit()
                    count += 1
                    logger.info(f"Redispatched genuinely pending job {job.id} -> Celery task {task_id}")
                except Exception as exc:
                    logger.error(f"Failed to redispatch job {job.id}: {exc}")
    except Exception as exc:
        logger.warning(f"Pending job redispatch skipped (broker or DB unavailable): {exc}")
    finally:
        await engine.dispose()
    return count


async def recover_abandoned_jobs() -> int:
    """
    Find abandoned RUNNING jobs whose heartbeat lease expired and recover them
    to RETRYING so they resume from checkpoint, or mark FAILED if retries exhausted.
    """
    from datetime import timedelta
    from app.core.config import get_settings
    settings = get_settings()

    engine = create_async_engine(settings.DATABASE_URL, pool_pre_ping=True)
    sf = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    recovered_count = 0
    now = datetime.now(timezone.utc)
    lease_threshold = now - timedelta(seconds=settings.JOB_LEASE_TIMEOUT_SECONDS)

    try:
        async with sf() as db:
            abandoned = (await db.scalars(
                select(BackgroundJob).where(
                    and_(
                        BackgroundJob.status == "RUNNING",
                        or_(
                            BackgroundJob.last_heartbeat_at.is_(None),
                            BackgroundJob.last_heartbeat_at < lease_threshold,
                        ),
                    )
                )
            )).all()

            for job in abandoned:
                if job.retry_count < job.max_retries:
                    job.status = "RETRYING"
                    job.current_stage = "abandoned_lease_recovered"
                    job.updated_at = now
                    await db.commit()
                    try:
                        task_id = (
                            dispatch_audio_task(job.id)
                            if job.job_type == "audio"
                            else dispatch_generation_task(job.id)
                        )
                        job.celery_task_id = task_id
                        job.updated_at = datetime.now(timezone.utc)
                        await db.commit()
                        recovered_count += 1
                        logger.info(f"Recovered and redispatched abandoned job {job.id}")
                    except Exception as e:
                        logger.warning(f"Failed to redispatch recovered job {job.id}: {e}")
                else:
                    job.status = "FAILED"
                    job.error_code = "LEASE_EXPIRED"
                    job.error_message = "Worker process crashed and lease expired with retries exhausted."
                    job.finished_at = now
                    job.updated_at = now
                    await db.commit()
    except Exception as exc:
        logger.warning(f"Abandoned job recovery skipped (DB unavailable): {exc}")
    finally:
        await engine.dispose()
    return recovered_count


def build_job_response(job: BackgroundJob) -> dict[str, Any]:
    """Safe API response dict — sanitized error message, no secrets, no stack traces."""
    safe_error = sanitize_error_message(job.error_message) if job.error_message else None
    return {
        "id": job.id,
        "episode_id": job.episode_id,
        "job_type": job.job_type,
        "status": job.status,
        "progress": job.progress,
        "current_stage": job.current_stage,
        "celery_task_id": job.celery_task_id,
        "retry_count": job.retry_count,
        "queued_at": job.queued_at.isoformat() if job.queued_at else None,
        "started_at": job.started_at.isoformat() if job.started_at else None,
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
        "error_message": safe_error,
        "error_code": job.error_code,
    }
