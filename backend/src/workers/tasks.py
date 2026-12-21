"""
Worker tasks - background jobs processed by arq workers.
"""

import asyncio
import logging
import threading
from time import monotonic
from typing import Dict, Any, Optional
import json
from arq import Retry
from ..repositories.task_run_guard import TaskRunBusy
from ..utils.async_helpers import cancel_event

from ..observability import configure_logging, set_trace_id

configure_logging()

logger = logging.getLogger(__name__)


async def process_video_task(
    ctx: Dict[str, Any],
    task_id: str,
    url: str,
    source_type: str,
    user_id: str,
    font_family: Optional[str] = None,
    font_size: Optional[int] = None,
    font_color: Optional[str] = None,
    caption_template: str = "default",
    processing_mode: str = "fast",
    output_format: str = "vertical",
    add_subtitles: bool = True,
    cleanup_settings: Dict[str, Any] | None = None,
    find_more: bool = False,
) -> Dict[str, Any]:
    """
    Background worker task to process a video.

    Args:
        ctx: arq context (provides Redis connection and other utilities)
        task_id: Task ID to update
        url: Video URL or file path
        source_type: "youtube" or "upload"
        user_id: User ID who created the task
        font_family: Font family for subtitles
        font_size: Font size for subtitles
        font_color: Font color for subtitles

    Returns:
        Dict with processing results
    """
    from ..database import AsyncSessionLocal
    from ..runtime_settings import load_runtime_settings_cache
    from ..notify import run_ended
    from ..services.task_service import TaskService
    from ..workers.progress import ProgressTracker

    set_trace_id(f"task-{task_id}")
    logger.info(f"Worker processing task {task_id}")

    # Create progress tracker
    progress = ProgressTracker(ctx["redis"], task_id)

    started = monotonic()

    async with AsyncSessionLocal() as db:
        await load_runtime_settings_cache(db)
        task_service = TaskService(db)

        try:
            # Progress callback
            async def update_progress(
                percent: int, message: str, status: str = "processing"
            ):
                await progress.update(percent, message, status)
                logger.info(f"Task {task_id}: {percent}% - {message}")

            async def should_cancel() -> bool:
                cancelled = await ctx["redis"].get(f"task_cancel:{task_id}")
                return bool(cancelled)

            async def clip_ready_callback(
                clip_index: int, total_clips: int, clip_data: dict
            ):
                await progress.clip_ready(clip_index, total_clips, clip_data)

            # Threads (ffmpeg, Whisper) can't await Redis: a watcher turns the cancel flag into an Event they check.
            cancelled = threading.Event()
            token = cancel_event.set(cancelled)

            async def watch_cancel():
                while not cancelled.is_set():
                    await asyncio.sleep(1)
                    if await should_cancel():
                        cancelled.set()

            watcher = asyncio.create_task(watch_cancel())
            try:
                result = await task_service.process_task(
                    task_id=task_id,
                    url=url,
                    source_type=source_type,
                    user_id=user_id,
                    font_family=font_family,
                    font_size=font_size,
                    font_color=font_color,
                    caption_template=caption_template,
                    processing_mode=processing_mode,
                    output_format=output_format,
                    add_subtitles=add_subtitles,
                    progress_callback=update_progress,
                    should_cancel=should_cancel,
                    clip_ready_callback=clip_ready_callback,
                    cleanup_settings=cleanup_settings,
                    find_more=find_more,
                    job_id=ctx.get("job_id"),
                )
            finally:
                watcher.cancel()
                cancel_event.reset(token)

            logger.info(f"Task {task_id} completed successfully")
            await run_ended(db, task_id, monotonic() - started, result)
            return result

        except TaskRunBusy:
            # A resume request may still own the guard while publishing this job.
            # Retry without rewriting task state or creating a dead-letter entry.
            raise Retry(defer=2)
        except Exception as e:
            logger.error(f"Task {task_id} failed: {e}", exc_info=True)
            try:
                job_try = int(ctx.get("job_try", 1))
                max_tries = int(getattr(WorkerSettings, "max_tries", 3))
                if job_try >= max_tries:
                    payload = {
                        "task_id": task_id,
                        "error": str(e),
                        "tries": job_try,
                    }
                    await ctx["redis"].set(
                        f"dead_letter:{task_id}", json.dumps(payload)
                    )
                    await ctx["redis"].sadd("tasks:dead_letter", task_id)
                    await progress.error("Task failed permanently after retries")
            except Exception:
                logger.exception("Failed to persist dead-letter payload")
            await run_ended(db, task_id, monotonic() - started)
            # Error will be caught by arq and task status will be updated
            raise

from ..services.editor_service import prepare_editor, export_editor, combine_editor, recaption_editor
from ..services.project_service import prepare_asset, transcribe_asset, export_project, remove_music

async def cleanup_old_sources(ctx: Dict[str, Any]) -> int:
    """Free disk space: drop Twitch/Kick downloads older than SOURCE_KEEP_DAYS, and clip, clip-studio and upload files nothing uses."""
    from ..config import get_config
    from ..database import AsyncSessionLocal
    from ..services.task_service import (
        delete_old_stream_downloads, delete_orphan_clip_files, delete_orphan_editor_files, delete_orphan_uploads,
    )

    async with AsyncSessionLocal() as db:
        return (
            await delete_old_stream_downloads(db, get_config())
            + await delete_orphan_clip_files(db, get_config())
            + await delete_orphan_editor_files(db, get_config())
            + await delete_orphan_uploads(db, get_config())
        )


INTERRUPTED_MESSAGE = "LocalClip was closed before this finished."


async def mark_interrupted_tasks(ctx: Dict[str, Any]) -> None:
    """A task still "processing" when the worker starts was cut off when LocalClip closed: its job is gone, so
    without this it would say "processing" for two days. A generation becomes resumable; a search keeps its clips.

    ponytail: assumes one worker per database (the app's own setup); a second worker would flag the first's runs.
    """
    from sqlalchemy import text

    from ..database import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        result = await db.execute(text(
            "UPDATE tasks SET updated_at = NOW(),"
            " status = CASE WHEN (source_metadata->>'find_more')::boolean THEN 'completed' ELSE 'error' END,"
            " progress = CASE WHEN (source_metadata->>'find_more')::boolean THEN 100 ELSE 0 END,"
            " progress_message = CASE WHEN (source_metadata->>'find_more')::boolean"
            "   THEN :message || ' Press Find more clips to search again.' ELSE :message END,"
            " source_metadata = COALESCE(source_metadata, '{}'::jsonb) || '{\"find_more\": false, \"manual_range\": null}'::jsonb"
            " WHERE status = 'processing'"
        ), {"message": INTERRUPTED_MESSAGE})
        await db.commit()
        if result.rowcount:
            logger.warning("Marked %d interrupted task(s)", result.rowcount)


# Worker configuration for arq
class WorkerSettings:
    """Configuration for arq worker."""

    from ..config import Config
    from arq.connections import RedisSettings

    config = Config()

    # Functions to run
    functions = [
        process_video_task, prepare_editor, export_editor, combine_editor, recaption_editor,
        prepare_asset, transcribe_asset, export_project, remove_music,
    ]
    queue_name = "localclip_tasks"
    on_startup = mark_interrupted_tasks
    health_check_interval = 30

    # Redis settings from environment
    redis_settings = RedisSettings(
        host=config.redis_host, port=config.redis_port, password=config.redis_password, database=0
    )

    # Retry settings
    max_tries = 3  # Retry failed jobs up to 3 times
    job_timeout = 172800  # 48 hours: a 24 h stream takes hours to transcribe, analyse and render

    # Worker pool settings
    max_jobs = 4  # Process up to 4 jobs simultaneously
    from arq import cron

    # Hourly, and when the app starts (it is rarely open at any fixed hour).
    cron_jobs = [cron(cleanup_old_sources, minute=0, run_at_startup=True)]
