"""
Task service - orchestrates task creation and processing workflow.
"""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from typing import Dict, Any, Optional, Callable
import logging
from datetime import datetime
from pathlib import Path
import asyncio
import glob
import time
import shutil
import tempfile
import json
import hashlib
from time import perf_counter


from arq.constants import job_key_prefix, in_progress_key_prefix, expires_extra_ms
from ..workers.job_queue import JobQueue
from ..repositories.task_repository import TaskRepository
from ..repositories.source_repository import SourceRepository
from ..repositories.clip_repository import ClipRepository
from ..repositories.cache_repository import CacheRepository
from .video_service import VideoService
from ..twitch import get_twitch_title
from ..utils.async_helpers import run_in_thread
from .clip_service import ClipEditingMixin
from ..repositories.edit_transaction import serialized_task_edit, task_edit_transaction, TaskCancelled
from ..repositories.task_run_guard import exclusive_task_run, task_run_guard
from .billing_service import BillingService
from .task_completion_email_service import (
    TaskCompletionEmailService,
    TaskCompletionRecipient,
)
from ..config import Config, get_config
from ..youtube_utils import cleanup_downloaded_files, extract_video_id
from ..clip_cleanup import normalize_clip_cleanup_settings
from ..ai import TRANSCRIPT_ANALYSIS_CACHE_VERSION
from ..clip_source_map import load_clip_caption_settings
from ..media.timeline import parse_timestamp_to_seconds

logger = logging.getLogger(__name__)

# Clips rendered at the same time; more mostly fights over the CPU.
CLIP_RENDER_CONCURRENCY = 2
PROCESSING_CACHE_VERSION = "20260319_grounded_segments_v1"


def source_media_files(source: Path) -> list[Path]:
    """The source video and its transcription audio. The small transcript cache (.json) is not
    included, so captions and a later re-download don't need Whisper again."""
    return [
        p for p in source.parent.glob(f"{glob.escape(source.stem)}.*")
        if p.is_file() and p.suffix != ".json"
    ]


async def delete_old_stream_downloads(db: AsyncSession, config: Config) -> int:
    """Delete Twitch/Kick downloads older than SOURCE_KEEP_DAYS; returns the bytes freed.
    They can be downloaded again, so uploads (possibly the only copy) are left alone."""
    if config.source_keep_days <= 0:
        return 0
    rows = await db.execute(text(
        "SELECT DISTINCT s.url FROM tasks t JOIN sources s ON t.source_id = s.id "
        "WHERE t.status IN ('queued', 'processing')"
    ))
    busy = set()
    for (url,) in rows:
        try:
            busy.add(VideoService.resolve_local_video_path(url).resolve())
        except ValueError:
            pass
    cutoff = time.time() - config.source_keep_days * 86400
    freed = 0
    for site in ("twitch", "kick"):
        for video in (Path(config.temp_dir) / site).glob("*.mp4"):
            try:
                if video.resolve() in busy or video.stat().st_mtime > cutoff:
                    continue
                for path in source_media_files(video):
                    size = path.stat().st_size
                    path.unlink()
                    freed += size
                    logger.info("Removed old stream download %s", path.name)
            except OSError as e:  # e.g. still open in the editor on Windows; next run retries
                logger.warning("Could not remove %s: %s", video, e)
    return freed


ORPHAN_CLIP_AGE_SECONDS = 86400


async def delete_orphan_clip_files(db: AsyncSession, config: Config) -> int:
    """Delete rendered clip files no clip uses any more; returns the bytes freed.

    Deleting, trimming, extending, splitting, merging or regenerating clips replaces the rows but left
    the old files (tens of MB each) in the clips folder for good. A day's grace keeps renders that are
    not saved yet, and a file Windows still has open is retried on the next run.
    """
    rows = await db.execute(text("SELECT file_path FROM generated_clips WHERE file_path IS NOT NULL"))
    used = {Path(path).name for (path,) in rows}
    cutoff = time.time() - ORPHAN_CLIP_AGE_SECONDS
    freed = 0
    for clip in (Path(config.temp_dir) / "clips").glob("*.mp4"):
        try:
            if clip.name in used or clip.stat().st_mtime > cutoff:
                continue
            freed += clip.stat().st_size
            clip.unlink()
            clip.with_suffix(".source_map.json").unlink(missing_ok=True)
            logger.info("Removed unused clip file %s", clip.name)
        except OSError as e:
            logger.warning("Could not remove %s: %s", clip, e)
    # A render cut off by closing LocalClip leaves its work folder (a near-lossless cut, hundreds of MB) in TEMP.
    for folder in Path(tempfile.gettempdir()).glob("localclip_*"):
        try:
            if not folder.is_dir() or folder.stat().st_mtime > cutoff:
                continue
            files = [f for f in folder.rglob("*") if f.is_file()]
            size = sum(f.stat().st_size for f in files)
            shutil.rmtree(folder)
            freed += size
            logger.info("Removed leftover render folder %s", folder.name)
        except OSError as e:
            logger.warning("Could not remove %s: %s", folder, e)
    return freed


async def delete_orphan_uploads(db: AsyncSession, config: Config) -> int:
    """Delete uploaded videos no generation uses; returns the bytes freed.

    An upload whose generation never started, or that Windows still had open when its generation was deleted,
    stayed in the uploads folder for good (a stream recording can be 100 GB). A day's grace covers one being made.
    """
    rows = await db.execute(text("SELECT DISTINCT s.url FROM tasks t JOIN sources s ON t.source_id = s.id"))
    used = {Path(url).stem for (url,) in rows if url and url.startswith("upload://")}
    cutoff = time.time() - ORPHAN_CLIP_AGE_SECONDS
    freed = 0
    for path in (Path(config.temp_dir) / "uploads").glob("*"):
        try:
            # The name before the first dot: <upload>.mp4 and what is kept beside it (<upload>.transcript_cache.json).
            if path.name.split(".")[0] in used or not path.is_file() or path.stat().st_mtime > cutoff:
                continue
            size = path.stat().st_size
            path.unlink()
            freed += size
            logger.info("Removed unused upload %s", path.name)
        except OSError as e:
            logger.warning("Could not remove %s: %s", path, e)
    return freed


async def delete_orphan_editor_files(db: AsyncSession, config: Config) -> int:
    """Delete clip-studio folders (prepared preview, exports) of clips that are gone; returns the bytes freed.

    Each folder belongs to one task, clip and clip file (editor_dir), so deleting a generation or a clip,
    or re-rendering it, left its preview copy and every export in TEMP_DIR/editor for good.
    """
    import shutil

    from ..editor_document import editor_dir

    rows = await db.execute(text("SELECT task_id, id, filename FROM generated_clips"))
    used = {editor_dir(config.temp_dir, *row).name for row in rows}
    cutoff = time.time() - ORPHAN_CLIP_AGE_SECONDS
    freed = 0
    for folder in (Path(config.temp_dir) / "editor").glob("*"):
        try:
            if folder.name in used or not folder.is_dir() or folder.stat().st_mtime > cutoff:
                continue
            size = sum(f.stat().st_size for f in folder.rglob("*") if f.is_file())
            shutil.rmtree(folder)  # a file Windows still has open is retried on the next run
            freed += size
            logger.info("Removed the clip studio files of a deleted clip (%s)", folder.name[:12])
        except OSError as e:
            logger.warning("Could not remove %s: %s", folder, e)
    return freed


class TaskService(ClipEditingMixin):
    """Service for task workflow orchestration."""

    def __init__(self, db: AsyncSession, config: Config | None = None):
        self.db = db
        self.task_repo = TaskRepository()
        self.source_repo = SourceRepository()
        self.clip_repo = ClipRepository()
        self.cache_repo = CacheRepository()
        self.video_service = VideoService()
        self.config = config or get_config()

    @staticmethod
    def _build_cache_key(url: str, source_type: str, processing_mode: str) -> str:
        payload = (
            f"{source_type}|{processing_mode}|"
            f"{TRANSCRIPT_ANALYSIS_CACHE_VERSION}|{url.strip()}"
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def _is_stale_queued_task(self, task: Dict[str, Any]) -> bool:
        """Detect queued tasks that have likely stalled due to worker issues."""
        if task.get("status") != "queued":
            return False

        return self._task_age_seconds(task) >= self.config.queued_task_timeout_seconds

    async def _queued_job_is_missing(self, task: Dict[str, Any]) -> bool:
        """Confirm this reservation has no queued/running ARQ job, not worker health.

        A heartbeat gap cannot invalidate a healthy backlog. Redis outages leave
        reservations intact until job existence can be checked again.
        """
        metadata = await self.task_repo.load_source_metadata(self.db, task["id"])
        job_id = metadata.get("processing_job_id")
        if not job_id:
            # Old tasks predate tracked job IDs. Give their jobs the full ARQ
            # retention window instead of dropping them during a worker restart.
            return self._task_age_seconds(task) >= max(
                self.config.queued_task_timeout_seconds, expires_extra_ms / 1000
            )
        try:
            pool = await JobQueue.get_pool()
            return not bool(await pool.exists(
                job_key_prefix + job_id, in_progress_key_prefix + job_id
            ))
        except Exception:
            logger.exception("Could not verify queued job for task %s", task["id"])
            return False

    def _is_stale_processing_task(self, task: Dict[str, Any]) -> bool:
        """Detect processing tasks whose worker likely died mid-run.

        Recovers tasks stuck in "processing" (e.g. arq hard-killed the job past
        its timeout) so they don't stay "processing" forever. The configured
        timeout defaults well above arq's job_timeout, so a legitimately
        long-running job is never falsely swept into "error".
        """
        if task.get("status") != "processing":
            return False

        return (
            self._task_age_seconds(task)
            >= self.config.processing_task_timeout_seconds
        )

    @staticmethod
    def _task_age_seconds(task: Dict[str, Any]) -> float:
        """Seconds since the task's last update (or creation)."""
        created_at = task.get("created_at")
        updated_at = task.get("updated_at") or created_at

        if not created_at or not updated_at:
            return 0.0

        now = (
            datetime.now(updated_at.tzinfo)
            if getattr(updated_at, "tzinfo", None)
            else datetime.utcnow()
        )
        return (now - updated_at).total_seconds()

    @staticmethod
    def _cleanup_source_video(
        video_path: Optional[Path], source_type: str, url: str
    ) -> None:
        """Delete the downloaded source video + audio sidecar after a task.

        Generated clips and the tiny transcript-cache JSON are left in place.
        For YouTube sources, ``cleanup_downloaded_files`` removes downloaded
        media and partials but retains word timings. For uploads we remove the audio sidecar
        generated for transcription — the original upload is owned elsewhere.
        """
        if not video_path:
            return

        if source_type == "youtube":
            try:
                video_id = extract_video_id(url)
                if video_id:
                    cleanup_downloaded_files(video_id, source_path=video_path)
                    logger.info("Cleaned up YouTube source artifacts for %s", video_id)
                    return
            except Exception as e:
                logger.warning("Failed YouTube source cleanup: %s", e)

        # Fallback / upload path: at least drop the transcription audio sidecar
        # (e.g. "<stem>.transcription.mp3") next to the source file.
        try:
            sidecar = video_path.with_name(f"{video_path.stem}.transcription.mp3")
            if sidecar.exists():
                sidecar.unlink()
                logger.info("Removed transcription audio sidecar: %s", sidecar.name)
        except Exception as e:
            logger.warning("Failed to remove transcription sidecar: %s", e)

    async def create_task_with_source(
        self,
        user_id: str,
        url: str,
        title: Optional[str] = None,
        font_family: Optional[str] = None,
        font_size: Optional[int] = None,
        font_color: Optional[str] = None,
        caption_template: str = "default",
        include_broll: bool = False,
        processing_mode: str = "fast",
    ) -> str:
        """
        Create a new task with associated source.
        Returns the task ID.
        """
        # Validate user exists
        if not await self.task_repo.user_exists(self.db, user_id):
            raise ValueError(f"User {user_id} not found")

        # Determine source type
        source_type = self.video_service.determine_source_type(url)

        # Get or generate title
        if not title:
            if source_type == "youtube":
                title = await self.video_service.get_video_title(url)
            elif source_type in ("twitch", "kick"):
                title = await run_in_thread(get_twitch_title, url)
            else:
                title = "Uploaded Video"

        # Create source
        source_id = await self.source_repo.create_source(
            self.db, source_type=source_type, title=title, url=url
        )

        # Create task
        task_id = await self.task_repo.create_task(
            self.db,
            user_id=user_id,
            source_id=source_id,
            status="queued",  # Changed from "processing" to "queued"
            font_family=font_family,
            font_size=font_size,
            font_color=font_color,
            caption_template=caption_template,
            include_broll=include_broll,
            processing_mode=processing_mode,
        )

        logger.info(f"Created task {task_id} for user {user_id}")
        return task_id

    def _processing_transaction(self, task_id: str):
        return task_edit_transaction(self.db, task_id, processing=True)

    def _task_run_guard(self, task_id: str):
        return task_run_guard(self.db, task_id)

    @exclusive_task_run
    async def process_task(
        self,
        task_id: str,
        url: str,
        source_type: str,
        user_id: Optional[str] = None,
        font_family: Optional[str] = None,
        font_size: Optional[int] = None,
        font_color: Optional[str] = None,
        caption_template: str = "default",
        processing_mode: str = "fast",
        output_format: str = "vertical",
        add_subtitles: bool = True,
        progress_callback: Optional[Callable] = None,
        should_cancel: Optional[Callable] = None,
        clip_ready_callback: Optional[Callable] = None,
        cleanup_settings: Optional[Dict[str, Any]] = None,
        find_more: bool = False,
    ) -> Dict[str, Any]:
        """
        Process a task: download video, analyze, create clips.
        Returns processing results.

        find_more: search a finished task again. Its clips are kept, the new search
        skips the moments already clipped, and a failure leaves the task completed.
        """
        # Tracked so the downloaded source video can be cleaned up on both the
        # success and error paths; multi-GB YouTube downloads otherwise pile up
        # in temp/ until the disk fills and later tasks fail.
        video_path: Optional[Path] = None
        # Rendered clip files not yet saved to the database (removed on failure).
        pending_clip_paths: set[Path] = set()
        clips_output_dir = Path(self.config.temp_dir) / "clips"

        async def check_cancelled():
            if should_cancel and await should_cancel():
                raise TaskCancelled()

        try:
            await check_cancelled()
            logger.info(f"Starting processing for task {task_id}")
            started_at = datetime.utcnow()
            stage_timings: Dict[str, float] = {}
            cache_key = self._build_cache_key(url, source_type, processing_mode)

            cache_entry = await self.cache_repo.get_cache(self.db, cache_key)
            cached_transcript = (
                cache_entry.get("transcript_text") if cache_entry else None
            )
            cached_analysis_json = (
                cache_entry.get("analysis_json") if cache_entry else None
            )
            cache_hit = bool(cached_transcript and cached_analysis_json)

            await self.task_repo.update_task_runtime_metadata(
                self.db,
                task_id,
                started_at=started_at,
                cache_hit=cache_hit,
            )

            # Update status to processing
            started = await self.task_repo.update_task_status(
                self.db, task_id, "processing", progress=0,
                progress_message="Starting...",
                expected_statuses=["queued", "processing"],
            )
            if started is False:
                raise TaskCancelled()

            # Progress callback wrapper
            async def update_progress(
                progress: int, message: str, status: str = "processing"
            ):
                await check_cancelled()
                changed = await self.task_repo.update_task_status(
                    self.db, task_id, status, progress=progress,
                    progress_message=message, expected_statuses=["processing"],
                )
                if changed is False:
                    raise TaskCancelled()
                if progress_callback:
                    await progress_callback(progress, message, status)

            # Searching again: skip every moment this task has clipped before, including
            # clips deleted since (remembered in the task metadata).
            existing_clips: list[Dict[str, Any]] = []
            exclude_ranges: Optional[list[tuple[int, int]]] = None
            # (start, end) seconds picked in "Search the stream": clip that instead of searching.
            manual_range: Optional[tuple[int, int]] = None
            metadata = await self.task_repo.load_source_metadata(self.db, task_id)
            # The user's words on what to clip ("only the funny deaths").
            clip_request = str(metadata.get("clip_request") or "").strip() or None
            # Minutes for one long highlight video instead of clips (0 = as long as the good parts are).
            long_form = metadata.get("long_form") if isinstance(metadata.get("long_form"), int) else None
            if find_more:
                existing_clips = await self.clip_repo.get_clips_by_task(self.db, task_id)
                if metadata.get("manual_range"):
                    manual_range = (int(metadata["manual_range"][0]), int(metadata["manual_range"][1]))
                exclude_ranges = sorted(
                    {(int(r[0]), int(r[1])) for r in metadata.get("excluded_ranges") or []}
                    | {
                        (
                            int(parse_timestamp_to_seconds(clip["start_time"])),
                            int(parse_timestamp_to_seconds(clip["end_time"])),
                        )
                        for clip in existing_clips
                    }
                )
                await self.task_repo.save_source_metadata(
                    self.db, task_id, {"excluded_ranges": exclude_ranges}
                )

            # Process video with progress updates
            max_video_duration = self.config.max_video_duration
            if source_type == "youtube" and user_id:
                billing = await BillingService(self.db, self.config).get_usage_summary(
                    user_id
                )
                max_video_duration = self.config.max_youtube_video_duration_for_plan(
                    billing.get("plan"), billing.get("subscription_status")
                )

            pipeline_start = perf_counter()
            result = await self.video_service.process_video_complete(
                url=url,
                source_type=source_type,
                task_id=task_id,
                font_family=font_family,
                font_size=font_size,
                font_color=font_color,
                caption_template=caption_template,
                processing_mode=processing_mode,
                output_format=output_format,
                add_subtitles=add_subtitles,
                max_video_duration=max_video_duration,
                cached_transcript=cached_transcript,
                cached_analysis_json=cached_analysis_json,
                progress_callback=update_progress,
                should_cancel=should_cancel,
                exclude_ranges=exclude_ranges,
                manual_range=manual_range,
                clip_request=clip_request,
                long_form=long_form,
            )
            if long_form is not None:
                return await self._finish_long_form(task_id, user_id, url, cache_key, source_type, result, update_progress, progress_callback)
            stage_timings["pipeline_seconds"] = round(
                perf_counter() - pipeline_start, 3
            )

            normalized_cleanup_settings = normalize_clip_cleanup_settings(
                **(cleanup_settings or {})
            )

            # Render clips incrementally: render, save, notify one at a time
            segments_to_render = result.get("segments_to_render", [])
            if not segments_to_render:
                await self.cache_repo.upsert_cache(
                    self.db,
                    cache_key=cache_key,
                    source_url=url,
                    source_type=source_type,
                    video_path=result.get("video_path"),
                    transcript_text=result.get("transcript"),
                    analysis_json=None,
                )
                raise ValueError(
                    f'Nothing in this video matched "{clip_request}". Try a broader request.'
                    if clip_request
                    else "No usable clip segments were selected for this video."
                )

            if not find_more:  # the cache keeps the first search's picks
                await self.cache_repo.upsert_cache(
                    self.db,
                    cache_key=cache_key,
                    source_url=url,
                    source_type=source_type,
                    video_path=result.get("video_path"),
                    transcript_text=result.get("transcript"),
                    # A request's picks are not the video's best picks: keep those cached.
                    analysis_json=None if clip_request else result.get("analysis_json"),
                )

            video_path = Path(result["video_path"])
            total_clips = len(segments_to_render)
            clips_output_dir = Path(self.config.temp_dir) / "clips"
            clips_output_dir.mkdir(parents=True, exist_ok=True)

            # Retries and regenerations should replace earlier clip rows instead of
            # accumulating duplicates for the same task.
            if not find_more:
                async with self._processing_transaction(task_id):
                    await check_cancelled()
                    await self.clip_repo.delete_clips_by_task(self.db, task_id)
                    await self.task_repo.update_task_clips(self.db, task_id, [])

            clip_ids = [clip["id"] for clip in existing_clips]
            order_base = max((clip.get("clip_order") or 0 for clip in existing_clips), default=0)
            render_start = perf_counter()

            # Render a few clips at once (ffmpeg, face tracking and the GPU encoder
            # overlap well), but save and announce them in order.
            render_slots = asyncio.Semaphore(CLIP_RENDER_CONCURRENCY)

            async def render_clip(index: int, segment: Dict[str, Any]) -> Optional[Dict[str, Any]]:
                clip_info = await self.video_service.create_single_clip(
                    video_path,
                    segment,
                    index,
                    clips_output_dir,
                    font_family,
                    font_size,
                    font_color,
                    caption_template,
                    output_format,
                    add_subtitles,
                    normalized_cleanup_settings,
                )
                if clip_info:
                    pending_clip_paths.add(Path(clip_info["path"]))
                return clip_info

            # A render running in a thread can't be stopped midway; on cancel or
            # error we wait for it (shielded) so its file is cleaned up, not leaked.
            in_flight: list[asyncio.Future] = []

            async def render(index: int, segment: Dict[str, Any]) -> Optional[Dict[str, Any]]:
                async with render_slots:
                    await check_cancelled()
                    job = asyncio.ensure_future(render_clip(index, segment))
                    in_flight.append(job)
                    return await asyncio.shield(job)

            renders = [
                asyncio.create_task(render(i, segment))
                for i, segment in enumerate(segments_to_render)
            ]
            try:
                for i, render_task in enumerate(renders):
                    # Progress: 70-95% spread across clips
                    await update_progress(
                        70 + int(((i + 1) / total_clips) * 25),
                        f"Creating clip {i + 1}/{total_clips}...",
                    )
                    clip_info = await render_task
                    await check_cancelled()
                    if clip_info is None:
                        continue  # Skip failed clip

                    async with self._processing_transaction(task_id):
                        await check_cancelled()
                        # Save to DB immediately
                        clip_id = await self.clip_repo.create_clip(
                            self.db,
                            task_id=task_id,
                            filename=clip_info["filename"],
                            file_path=clip_info["path"],
                            start_time=clip_info["start_time"],
                            end_time=clip_info["end_time"],
                            duration=clip_info["duration"],
                            text=clip_info.get("text", ""),
                            relevance_score=clip_info.get("relevance_score", 0.0),
                            reasoning=clip_info.get("reasoning", ""),
                            clip_order=order_base + i + 1,
                            virality_score=clip_info.get("virality_score", 0),
                            hook_score=clip_info.get("hook_score", 0),
                            engagement_score=clip_info.get("engagement_score", 0),
                            value_score=clip_info.get("value_score", 0),
                            shareability_score=clip_info.get("shareability_score", 0),
                            hook_type=clip_info.get("hook_type"),
                            hook_title=clip_info.get("hook_title"),
                        )
                        if clip_info.get("hashtags"):
                            await self.clip_repo.set_clip_hashtags(
                                self.db, clip_id, clip_info["hashtags"]
                            )

                        # Update task's clip IDs array
                        await self.task_repo.update_task_clips(self.db, task_id, [*clip_ids, clip_id])

                        await check_cancelled()
                    pending_clip_paths.discard(Path(clip_info["path"]))
                    clip_ids.append(clip_id)

                    # Notify frontend via SSE
                    if clip_ready_callback:
                        clip_record = await self.clip_repo.get_clip_by_id(
                            self.db, clip_id
                        )
                        if clip_record:
                            await clip_ready_callback(i, total_clips, clip_record)

            finally:
                for pending in renders:
                    pending.cancel()
                await asyncio.gather(*renders, return_exceptions=True)
                await asyncio.gather(*in_flight, return_exceptions=True)


            stage_timings["render_seconds"] = round(
                perf_counter() - render_start, 3
            )

            if len(clip_ids) == len(existing_clips):
                raise ValueError("No clips could be rendered. Please try again.")

            # A cancellation committed after the final render must win over completion.
            await check_cancelled()
            completed = await self.task_repo.update_task_status(
                self.db,
                task_id,
                "completed",
                progress=100,
                progress_message="Complete!",
                expected_statuses=["processing"],
            )
            if completed is False:
                raise TaskCancelled()
            if find_more:
                await self.task_repo.save_source_metadata(self.db, task_id, {"find_more": False, "manual_range": None})

            if progress_callback:
                await progress_callback(100, "Complete!", "completed")

            await self.task_repo.update_task_runtime_metadata(
                self.db,
                task_id,
                completed_at=datetime.utcnow(),
                stage_timings_json=json.dumps(stage_timings),
                error_code="",
            )
            await self._send_completion_notification_if_needed(
                task_id=task_id,
                clips_count=len(clip_ids) - len(existing_clips),
            )

            logger.info(
                f"Task {task_id} completed successfully with {len(clip_ids)} clips"
            )

            self._cleanup_source_video(video_path, source_type, url)

            return {
                "task_id": task_id,
                "clips_count": len(clip_ids),
                "new_clips": len(clip_ids) - (len(existing_clips) if find_more else 0),
                "segments": result["segments"],
                "summary": result.get("summary"),
                "key_topics": result.get("key_topics"),
            }

        except Exception as e:
            logger.error(f"Error processing task {task_id}: {e}")
            # Clear failed writes before recording the terminal error state.
            await self.db.rollback()
            for pending_clip_path in pending_clip_paths - {video_path}:
                try:
                    if pending_clip_path.resolve().is_relative_to(clips_output_dir.resolve()):
                        pending_clip_path.unlink(missing_ok=True)
                        pending_clip_path.with_suffix(".source_map.json").unlink(missing_ok=True)
                except OSError:
                    logger.warning("Could not remove unfinished clip %s", pending_clip_path)
            self._cleanup_source_video(video_path, source_type, url)
            if find_more:
                # The task already has clips: keep it completed and say why nothing was added.
                message = "Search cancelled" if str(e) == "Task cancelled" else str(e)
                await self.task_repo.update_task_status(
                    self.db, task_id, "completed", progress=100, progress_message=message,
                    expected_statuses=["queued", "processing"],
                )
                await self.task_repo.save_source_metadata(self.db, task_id, {"find_more": False, "manual_range": None})
                if progress_callback:
                    try:
                        await progress_callback(100, message, "completed")
                    except Exception:
                        logger.exception("Could not publish search result for %s", task_id)
                return {"task_id": task_id, "clips_count": 0, "message": message}
            if str(e) == "Task cancelled":
                await self.task_repo.update_task_status(
                    self.db,
                    task_id,
                    "cancelled",
                    progress=0,
                    progress_message="Cancelled by user",
                    expected_statuses=["queued", "processing"],
                )
                raise
            failed = await self.task_repo.update_task_status(
                self.db, task_id, "error", progress=0, progress_message=str(e),
                expected_statuses=["queued", "processing"],
            )
            if failed is False:
                raise
            error_code = "task_error"
            message = str(e).lower()
            if "download" in message or "youtube" in message:
                error_code = "download_error"
            elif "analysis" in message:
                error_code = "analysis_error"
            elif "transcript" in message:
                error_code = "transcription_error"
            elif "cancelled" in message:
                error_code = "cancelled"

            await self.task_repo.update_task_runtime_metadata(
                self.db,
                task_id,
                completed_at=datetime.utcnow(),
                error_code=error_code,
            )
            if progress_callback:
                try:
                    await progress_callback(0, str(e), "error")
                except Exception:
                    logger.exception("Could not publish task failure for %s", task_id)
            raise

    async def _finish_long_form(
        self, task_id, user_id, url, cache_key, source_type, result, update_progress, progress_callback
    ) -> Dict[str, Any]:
        """Lays the picked scenes out as a video editor project and completes the task with a link to it."""
        from ..highlights import build_project
        from ..media.transcription import load_cached_transcript_data

        scenes, cuts = result["scenes"], result.get("cuts")
        if not scenes and cuts is None:
            raise ValueError("The AI found nothing worth keeping in this video.")
        await update_progress(90, "Building your video..." if cuts is not None else f"Building your video from {len(scenes)} scenes...")
        cached = await self.cache_repo.get_cache(self.db, cache_key)
        await self.cache_repo.upsert_cache(  # keeps the clip search's picks for this video
            self.db, cache_key=cache_key, source_url=url, source_type=source_type, video_path=result["video_path"],
            transcript_text=result["transcript"], analysis_json=(cached or {}).get("analysis_json"),
        )
        task = await self.task_repo.get_task_by_id(self.db, task_id) or {}
        video = Path(result["video_path"])
        project_id, asset_id, source = await run_in_thread(
            build_project, self.config.temp_dir, user_id or task.get("user_id"), task.get("source_title") or "Highlights",
            video, (load_cached_transcript_data(video) or {}).get("words") or [], scenes, cuts,
        )
        await self.task_repo.save_source_metadata(self.db, task_id, {"project_id": project_id})
        await JobQueue.enqueue_job("prepare_asset", project_id, asset_id)
        if cuts is not None:
            mistakes = sum(1 for c in cuts if c["reason"] != "silence")
            removed = sum(c["end"] - c["start"] for c in cuts)
            message = (
                f"Cut {mistakes} retakes and mistakes and {len(cuts) - mistakes} long pauses, {round(removed / 60)} min in all. "
                "Open it in the video editor to check the cuts and export."
            )
        else:
            kept = sum(s["end"] - s["start"] for s in scenes)
            message = f"{len(scenes)} scenes, {round(kept / 60)} min. Open it in the video editor to tweak and export."
        completed = await self.task_repo.update_task_status(
            self.db, task_id, "completed", progress=100, progress_message=message, expected_statuses=["processing"],
        )
        if completed is False:
            raise TaskCancelled()
        if progress_callback:
            await progress_callback(100, message, "completed")
        if source != video:  # the project has its own link to the stream, so the usual clean-up is safe
            self._cleanup_source_video(video, source_type, url)
        return {"task_id": task_id, "clips_count": 0, "project_id": project_id}

    async def _send_completion_notification_if_needed(
        self, *, task_id: str, clips_count: int
    ) -> None:
        context = await self.task_repo.get_task_notification_context(self.db, task_id)
        if not context:
            logger.warning("Task %s missing notification context; skipping email", task_id)
            return

        if not context.get("notify_on_completion"):
            return

        if context.get("completion_notification_sent_at"):
            logger.info(
                "Completion notification already sent for task %s; skipping", task_id
            )
            return

        user_email = context.get("user_email")
        if not user_email:
            logger.warning(
                "Task %s has notify_on_completion enabled but user email is missing",
                task_id,
            )
            return

        email_service = TaskCompletionEmailService(self.config)
        if not email_service.is_configured:
            logger.warning(
                "Skipping completion notification for task %s because Amazon SES is not configured",
                task_id,
            )
            return

        try:
            await email_service.send_task_completed_email(
                recipient=TaskCompletionRecipient(
                    email=user_email,
                    name=context.get("user_name"),
                    first_name=context.get("user_first_name"),
                ),
                task_id=task_id,
                source_title=context.get("source_title"),
                clips_count=clips_count,
            )
            stamped = await self.task_repo.mark_completion_notification_sent(
                self.db, task_id
            )
            if not stamped:
                logger.info(
                    "Completion notification stamp already existed for task %s",
                    task_id,
                )
        except Exception:
            logger.exception(
                "Failed to send completion notification for task %s",
                task_id,
            )

    async def get_task_with_clips(self, task_id: str) -> Optional[Dict[str, Any]]:
        """Get task details with all clips."""
        task = await self.task_repo.get_task_by_id(self.db, task_id)

        if not task:
            return None

        if self._is_stale_queued_task(task) and await self._queued_job_is_missing(task):
            timeout_seconds = self.config.queued_task_timeout_seconds
            logger.warning(
                f"Task {task_id} stuck in queued status for over {timeout_seconds}s; marking as error"
            )
            await self.task_repo.update_task_status(
                self.db,
                task_id,
                "error",
                progress=0,
                progress_message=(
                    "The queued job is no longer available. Please resume this generation."
                ),
                expected_statuses=["queued"],
            )
            task = await self.task_repo.get_task_by_id(self.db, task_id)
            if not task:
                return None

        if self._is_stale_processing_task(task):
            timeout_seconds = self.config.processing_task_timeout_seconds
            logger.warning(
                f"Task {task_id} stuck in processing status for over {timeout_seconds}s; marking as error"
            )
            await self.task_repo.update_task_status(
                self.db,
                task_id,
                "error",
                progress=0,
                progress_message=(
                    "Task stalled during processing (worker likely stopped or timed out). "
                    "Check the worker logs (docker-compose logs -f worker) and try again."
                ),
                expected_statuses=["processing"],
            )
            task = await self.task_repo.get_task_by_id(self.db, task_id)
            if not task:
                return None

        # Get clips
        clips = await self.clip_repo.get_clips_by_task(self.db, task_id)
        task["clips"] = [
            {
                **{key: value for key, value in clip.items() if key != "file_path"},
                "caption_settings": load_clip_caption_settings(Path(clip["file_path"])) if clip.get("file_path") else None,
            }
            for clip in clips
        ]
        task["clips_count"] = len(clips)
        task.update(await self._load_task_source_settings(task_id))
        task["source_bytes"] = sum(p.stat().st_size for p in self._source_files(task))

        return task

    def _source_files(self, task: Dict[str, Any]) -> list[Path]:
        """The downloaded or uploaded source video files of a task that are still on disk."""
        try:
            source = self.video_service.resolve_local_video_path(task.get("source_url") or "")
        except ValueError:
            return []  # YouTube downloads are already removed after processing
        temp_dir = Path(self.config.temp_dir).resolve()
        return [p for p in source_media_files(source) if p.resolve().is_relative_to(temp_dir)]

    @serialized_task_edit
    async def delete_source_video(self, task_id: str) -> int:
        """Delete only the source video of a task, keeping its clips; returns the bytes freed."""
        task = await self.task_repo.get_task_by_id(self.db, task_id) or {}
        busy = (
            await self.db.execute(
                text(
                    "SELECT 1 FROM tasks t JOIN sources s ON t.source_id = s.id "
                    "WHERE s.url = :url AND t.status IN ('queued', 'processing') LIMIT 1"
                ),
                {"url": task.get("source_url")},
            )
        ).first()
        if busy:
            raise ValueError("This video is still being clipped. Try again when it has finished.")
        freed = 0
        for path in self._source_files(task):
            try:
                size = path.stat().st_size
                path.unlink()
                freed += size
            except OSError as e:
                logger.warning("Could not remove %s: %s", path, e)
                raise ValueError(
                    "The video is in use right now (an edit or export is running). Try again in a minute."
                )
        logger.info("Deleted source video of task %s (%d bytes)", task_id, freed)
        return freed

    async def get_user_tasks(
        self, user_id: str, limit: int = 50
    ) -> list[Dict[str, Any]]:
        """Get all tasks for a user."""
        return await self.task_repo.get_user_tasks(self.db, user_id, limit)

    @serialized_task_edit
    async def delete_task(self, task_id: str) -> None:
        """Delete a task and all its associated clips."""
        task = await self.task_repo.get_task_by_id(self.db, task_id) or {}
        clips = await self.clip_repo.get_clips_by_task(self.db, task_id)
        url = task.get("source_url")
        # (A task that is still processing can't get here: the edit lock refuses it.)
        source_in_use = bool(
            url
            and (
                await self.db.execute(
                    text(
                        "SELECT 1 FROM tasks t JOIN sources s ON t.source_id = s.id "
                        "WHERE s.url = :url AND t.id != :task_id LIMIT 1"
                    ),
                    {"url": url, "task_id": task_id},
                )
            ).first()
        )

        # Delete all clips for this task
        await self.clip_repo.delete_clips_by_task(self.db, task_id)

        # Delete the task
        await self.task_repo.delete_task(self.db, task_id)

        # Free the disk too: a VOD is many GB and nothing else ever removed it.
        temp_dir = Path(self.config.temp_dir).resolve()
        doomed = []
        for clip in clips:
            if clip.get("file_path"):
                clip_path = Path(clip["file_path"])
                doomed += [clip_path, clip_path.with_suffix(".source_map.json")]
        if url and not source_in_use:
            try:
                source = self.video_service.resolve_local_video_path(url)
                # The VOD plus its transcription audio and transcript cache.
                doomed += source.parent.glob(f"{glob.escape(source.stem)}.*")
            except ValueError:
                pass  # YouTube downloads are already removed after processing
        for path in doomed:
            try:
                if path.resolve().is_relative_to(temp_dir):
                    path.unlink(missing_ok=True)
            except OSError as e:
                logger.warning("Could not remove %s: %s", path, e)

        logger.info(f"Deleted task {task_id} and all associated clips")


    async def get_performance_metrics(self) -> Dict[str, Any]:
        """Return aggregate processing performance metrics."""
        return await self.task_repo.get_performance_metrics(self.db)
