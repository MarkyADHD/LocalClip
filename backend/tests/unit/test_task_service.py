import asyncio
from src.services import clip_service as clip_service_module
from datetime import datetime, timezone
from contextlib import nullcontext
import hashlib
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.config import Config
from src.ai import TRANSCRIPT_ANALYSIS_CACHE_VERSION
from src.services import task_service as task_service_module
from src.services.task_service import TaskService


@pytest.mark.asyncio
async def test_create_task_with_source_creates_queued_task(monkeypatch):
    service = TaskService(db=AsyncMock())
    service.task_repo.user_exists = AsyncMock(return_value=True)
    service.source_repo.create_source = AsyncMock(return_value="source-1")
    service.task_repo.create_task = AsyncMock(return_value="task-1")
    monkeypatch.setattr(
        service.video_service,
        "determine_source_type",
        lambda _url: "youtube",
    )
    service.video_service.get_video_title = AsyncMock(return_value="Seeded title")

    task_id = await service.create_task_with_source(
        user_id="user-1",
        url="https://www.youtube.com/watch?v=demo",
    )

    assert task_id == "task-1"
    service.task_repo.create_task.assert_awaited_once()

@pytest.mark.asyncio
async def test_create_task_with_source_requires_existing_user():
    service = TaskService(db=AsyncMock())
    service.task_repo.user_exists = AsyncMock(return_value=False)

    with pytest.raises(ValueError):
        await service.create_task_with_source(
            user_id="missing-user",
            url="https://example.com/video.mp4",
        )


def build_clip_result() -> dict:
    return {
        "filename": "clip-1.mp4",
        "path": "/tmp/clip-1.mp4",
        "start_time": "00:00",
        "end_time": "00:10",
        "duration": 10.0,
        "text": "Hook text",
        "relevance_score": 0.95,
        "reasoning": "Strong hook",
    }


def build_task_service() -> TaskService:
    config = Config()
    config.app_base_url = "http://localhost:3107"
    config.aws_region = "us-east-1"
    config.aws_access_key_id = "AKIATEST"
    config.aws_secret_access_key = "secret-test"
    config.ses_from_email = "LocalClip <noreply@example.com>"
    service = TaskService(db=AsyncMock(), config=config)
    service._processing_transaction = lambda _task_id: nullcontext()
    service._task_run_guard = lambda _task_id: nullcontext()
    service.task_repo.get_task_by_id = AsyncMock(return_value={"status": "queued"})
    service.cache_repo.get_cache = AsyncMock(return_value=None)
    service.cache_repo.upsert_cache = AsyncMock()
    service.task_repo.update_task_runtime_metadata = AsyncMock()
    service.task_repo.update_task_status = AsyncMock()
    service.task_repo.update_task_clips = AsyncMock()
    service.task_repo.get_task_notification_context = AsyncMock(return_value=None)
    service.clip_repo.delete_clips_by_task = AsyncMock(return_value=0)
    service.clip_repo.create_clip = AsyncMock(return_value="clip-1")
    service.video_service.create_single_clip = AsyncMock(return_value=build_clip_result())
    service.video_service.apply_single_transition = AsyncMock(
        side_effect=lambda _prev_clip_path, clip_info, _index, _clips_output_dir: clip_info
    )
    service.video_service.process_video_complete = AsyncMock(
        return_value={
            "clips": [build_clip_result()],
            "segments_to_render": [{"start": 0, "end": 10}],
            "video_path": "/tmp/source.mp4",
            "segments": [],
            "summary": None,
            "key_topics": [],
            "transcript": "Transcript",
            "analysis_json": "{}",
        }
    )
    return service


def test_cache_key_includes_analysis_prompt_version():
    url = "https://www.youtube.com/watch?v=demo"
    cache_key = TaskService._build_cache_key(
        url,
        "youtube",
        "fast",
    )
    expected = hashlib.sha256(
        f"youtube|fast|{TRANSCRIPT_ANALYSIS_CACHE_VERSION}|{url}".encode("utf-8")
    ).hexdigest()

    assert cache_key == expected


@pytest.mark.asyncio
async def test_update_clip_captions_passes_stored_task_style(isolated_clip_edits, monkeypatch, tmp_path):
    config = Config()
    config.temp_dir = str(tmp_path)
    service = TaskService(db=AsyncMock(), config=config)
    input_path = tmp_path / "clip.mp4"
    input_path.write_bytes(b"clip")
    output_path = tmp_path / "clips" / "edited.mp4"
    output_path.parent.mkdir()
    clip = {
        "id": "clip-1",
        "task_id": "task-1",
        "file_path": str(input_path),
        "start_time": "00:10",
        "end_time": "00:12",
        "duration": 2.0,
        "hook_title": "Keep this headline style",
    }
    service.clip_repo.get_clip_by_id = AsyncMock(
        side_effect=[clip, {**clip, "file_path": str(output_path)}]
    )
    service.clip_repo.update_clip = AsyncMock()
    service.task_repo.get_task_by_id = AsyncMock(
        return_value={
            "id": "task-1",
            "source_url": "upload://source.mp4",
            "source_type": "upload",
            "processing_mode": "quality",
            "font_family": "Inter",
            "font_size": 48,
            "font_color": "#123456",
            "caption_template": "minimal",
        }
    )
    service.cache_repo.get_cache = AsyncMock(
        return_value={"video_path": str(tmp_path / "source.mp4")}
    )
    captured = {}

    def fake_overlay(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return output_path

    monkeypatch.setattr(clip_service_module, "overlay_custom_captions", fake_overlay)
    (tmp_path / "source.mp4").write_bytes(b"source")
    service._load_task_source_settings = AsyncMock(return_value={"output_format": "original"})
    rendered = []
    def fake_render(*args, **kwargs):
        rendered.append((args, kwargs))
        args[3].write_bytes(b"clean")
        return True
    monkeypatch.setattr(clip_service_module, "create_optimized_clip", fake_render)

    await service.update_clip_captions(
        "task-1", "clip-1", "edited caption", "middle", ["edited"]
    )

    assert captured["kwargs"] == {
        "font_family": "Inter",
        "font_size": 48,
        "font_color": "#123456",
        "caption_template": "minimal",
        "transcript_video_path": tmp_path / "source.mp4",
        "source_ranges": [(10.0, 12.0)],
        "position_y": None,
    }
    assert captured["args"][0].name == "clean.mp4"
    assert rendered[0][0][0] == tmp_path / "source.mp4"
    assert rendered[0][1]["add_subtitles"] is False
    assert rendered[0][1]["extend_to_sentence"] is False
    assert rendered[0][1]["hook_title"] == "Keep this headline style"
    assert rendered[0][1]["font_family"] == "Inter"
    assert rendered[0][1]["font_size"] == 48
    assert rendered[0][1]["font_color"] == "#123456"
    assert rendered[0][1]["caption_template"] == "minimal"


@pytest.mark.asyncio
async def test_process_task_fails_when_no_clip_segments_are_selected():
    service = build_task_service()
    service.video_service.process_video_complete = AsyncMock(
        return_value={
            "clips": [],
            "segments_to_render": [],
            "video_path": "/tmp/source.mp4",
            "segments": [],
            "summary": None,
            "key_topics": [],
            "transcript": "Transcript",
            "analysis_json": '{"most_relevant_segments":[]}',
        }
    )

    with pytest.raises(ValueError, match="No usable clip segments"):
        await service.process_task(
            task_id="task-1",
            url="https://www.youtube.com/watch?v=demo",
            source_type="youtube",
        )

    service.cache_repo.upsert_cache.assert_awaited_once()
    assert service.cache_repo.upsert_cache.await_args.kwargs["analysis_json"] is None
    service.task_repo.update_task_status.assert_any_await(
        service.db,
        "task-1",
        "error",
        progress=0,
        progress_message="No usable clip segments were selected for this video.",
        expected_statuses=["queued", "processing"],
    )
    service.clip_repo.create_clip.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_task_uses_scale_youtube_duration_allowance(monkeypatch):
    service = build_task_service()
    service.config.max_video_duration = 5400
    service.config.scale_youtube_max_video_duration = 10800

    class FakeBillingService:
        def __init__(self, *_args, **_kwargs):
            pass

        async def get_usage_summary(self, _user_id):
            return {"plan": "scale", "subscription_status": "active"}

    monkeypatch.setattr(task_service_module, "BillingService", FakeBillingService)

    await service.process_task(
        task_id="task-1",
        url="https://www.youtube.com/watch?v=demo",
        source_type="youtube",
        user_id="scale-user",
    )

    assert (
        service.video_service.process_video_complete.await_args.kwargs[
            "max_video_duration"
        ]
        == 10800
    )


@pytest.mark.asyncio
async def test_process_task_sends_completion_email_when_enabled(monkeypatch):
    service = build_task_service()
    service.task_repo.get_task_notification_context = AsyncMock(
        return_value={
            "notify_on_completion": True,
            "completion_notification_sent_at": None,
            "source_title": "Demo video",
            "user_email": "user@example.com",
            "user_name": "Demo User",
            "user_first_name": "Demo",
        }
    )
    service.task_repo.mark_completion_notification_sent = AsyncMock(return_value=True)
    send_task_completed_email = AsyncMock(return_value={"id": "email-1"})

    class FakeTaskCompletionEmailService:
        def __init__(self, config):
            self.config = config

        @property
        def is_configured(self) -> bool:
            return True

        async def send_task_completed_email(self, **kwargs):
            return await send_task_completed_email(**kwargs)

    monkeypatch.setattr(
        task_service_module,
        "TaskCompletionEmailService",
        FakeTaskCompletionEmailService,
    )

    result = await service.process_task(
        task_id="task-1",
        url="https://www.youtube.com/watch?v=demo",
        source_type="youtube",
    )

    assert result["clips_count"] == 1
    send_task_completed_email.assert_awaited_once()
    service.task_repo.mark_completion_notification_sent.assert_awaited_once_with(
        service.db, "task-1"
    )


@pytest.mark.asyncio
async def test_process_task_skips_completion_email_when_disabled(monkeypatch):
    service = build_task_service()
    service.task_repo.get_task_notification_context = AsyncMock(
        return_value={
            "notify_on_completion": False,
            "completion_notification_sent_at": None,
            "source_title": "Demo video",
            "user_email": "user@example.com",
            "user_name": "Demo User",
            "user_first_name": "Demo",
        }
    )
    service.task_repo.mark_completion_notification_sent = AsyncMock(return_value=True)
    send_task_completed_email = AsyncMock()

    class FakeTaskCompletionEmailService:
        def __init__(self, config):
            self.config = config

        @property
        def is_configured(self) -> bool:
            return True

        async def send_task_completed_email(self, **kwargs):
            return await send_task_completed_email(**kwargs)

    monkeypatch.setattr(
        task_service_module,
        "TaskCompletionEmailService",
        FakeTaskCompletionEmailService,
    )

    await service.process_task(
        task_id="task-1",
        url="https://www.youtube.com/watch?v=demo",
        source_type="youtube",
    )

    send_task_completed_email.assert_not_awaited()
    service.task_repo.mark_completion_notification_sent.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_task_keeps_generated_clips_standalone():
    service = build_task_service()
    service.task_repo.get_task_notification_context = AsyncMock(
        return_value={
            "notify_on_completion": False,
            "completion_notification_sent_at": None,
            "source_title": "Demo video",
            "user_email": "user@example.com",
            "user_name": "Demo User",
            "user_first_name": "Demo",
        }
    )
    service.video_service.create_single_clip = AsyncMock(
        side_effect=[
            {
                **build_clip_result(),
                "filename": "clip-1.mp4",
                "path": "/tmp/clip-1.mp4",
                "duration": 10.0,
            },
            {
                **build_clip_result(),
                "filename": "clip-2.mp4",
                "path": "/tmp/clip-2.mp4",
                "start_time": "00:10",
                "end_time": "00:20",
                "duration": 10.0,
            },
        ]
    )
    service.video_service.process_video_complete = AsyncMock(
        return_value={
            "clips": [build_clip_result(), build_clip_result()],
            "segments_to_render": [
                {"start_time": "00:00", "end_time": "00:10"},
                {"start_time": "00:10", "end_time": "00:20"},
            ],
            "video_path": "/tmp/source.mp4",
            "segments": [],
            "summary": None,
            "key_topics": [],
            "transcript": "Transcript",
            "analysis_json": "{}",
        }
    )

    result = await service.process_task(
        task_id="task-1",
        url="https://www.youtube.com/watch?v=demo",
        source_type="youtube",
    )

    assert result["clips_count"] == 2
    service.video_service.apply_single_transition.assert_not_awaited()
    saved_paths = [
        call.kwargs["file_path"]
        for call in service.clip_repo.create_clip.await_args_list
    ]
    assert saved_paths == ["/tmp/clip-1.mp4", "/tmp/clip-2.mp4"]


@pytest.mark.asyncio
async def test_process_task_clears_existing_clips_before_rendering():
    service = build_task_service()
    service.task_repo.get_task_notification_context = AsyncMock(
        return_value={
            "notify_on_completion": False,
            "completion_notification_sent_at": None,
            "source_title": "Demo video",
            "user_email": "user@example.com",
            "user_name": "Demo User",
            "user_first_name": "Demo",
        }
    )

    await service.process_task(
        task_id="task-1",
        url="https://www.youtube.com/watch?v=demo",
        source_type="youtube",
    )

    service.clip_repo.delete_clips_by_task.assert_awaited_once_with(service.db, "task-1")
    assert any(
        call.args == (service.db, "task-1", [])
        for call in service.task_repo.update_task_clips.await_args_list
    )


@pytest.mark.asyncio
async def test_process_task_ignores_completion_email_failures(monkeypatch):
    service = build_task_service()
    service.task_repo.get_task_notification_context = AsyncMock(
        return_value={
            "notify_on_completion": True,
            "completion_notification_sent_at": None,
            "source_title": "Demo video",
            "user_email": "user@example.com",
            "user_name": "Demo User",
            "user_first_name": "Demo",
        }
    )
    service.task_repo.mark_completion_notification_sent = AsyncMock(return_value=True)
    send_task_completed_email = AsyncMock(side_effect=RuntimeError("email failed"))

    class FakeTaskCompletionEmailService:
        def __init__(self, config):
            self.config = config

        @property
        def is_configured(self) -> bool:
            return True

        async def send_task_completed_email(self, **kwargs):
            return await send_task_completed_email(**kwargs)

    monkeypatch.setattr(
        task_service_module,
        "TaskCompletionEmailService",
        FakeTaskCompletionEmailService,
    )

    result = await service.process_task(
        task_id="task-1",
        url="https://www.youtube.com/watch?v=demo",
        source_type="youtube",
    )

    assert result["clips_count"] == 1
    send_task_completed_email.assert_awaited_once()
    service.task_repo.mark_completion_notification_sent.assert_not_awaited()
    assert any(
        call.kwargs.get("completed_at") is not None
        for call in service.task_repo.update_task_runtime_metadata.await_args_list
    )


@pytest.mark.asyncio
async def test_process_task_skips_completion_email_when_already_sent(monkeypatch):
    service = build_task_service()
    service.task_repo.get_task_notification_context = AsyncMock(
        return_value={
            "notify_on_completion": True,
            "completion_notification_sent_at": datetime.now(timezone.utc),
            "source_title": "Demo video",
            "user_email": "user@example.com",
            "user_name": "Demo User",
            "user_first_name": "Demo",
        }
    )
    service.task_repo.mark_completion_notification_sent = AsyncMock(return_value=True)
    send_task_completed_email = AsyncMock()

    class FakeTaskCompletionEmailService:
        def __init__(self, config):
            self.config = config

        @property
        def is_configured(self) -> bool:
            return True

        async def send_task_completed_email(self, **kwargs):
            return await send_task_completed_email(**kwargs)

    monkeypatch.setattr(
        task_service_module,
        "TaskCompletionEmailService",
        FakeTaskCompletionEmailService,
    )

    await service.process_task(
        task_id="task-1",
        url="https://www.youtube.com/watch?v=demo",
        source_type="youtube",
    )

    send_task_completed_email.assert_not_awaited()
    service.task_repo.mark_completion_notification_sent.assert_not_awaited()


@pytest.mark.asyncio
async def test_processing_rolls_back_failed_write_before_recording_error():
    service = build_task_service()
    transaction_failed = False

    async def fail_insert(*args, **kwargs):
        nonlocal transaction_failed
        transaction_failed = True
        raise RuntimeError("clip insert failed")

    async def rollback():
        nonlocal transaction_failed
        transaction_failed = False

    async def check_status(*args, **kwargs):
        assert not transaction_failed, "Cannot write status in an aborted transaction"

    service.clip_repo.create_clip.side_effect = fail_insert
    service.db.rollback.side_effect = rollback
    service.task_repo.update_task_status.side_effect = check_status
    with pytest.raises(RuntimeError, match="clip insert failed"):
        await service.process_task(task_id="task-1", url="upload://test.mp4", source_type="upload", user_id="user-1")
    service.db.rollback.assert_awaited_once()
    assert service.task_repo.update_task_status.await_args.args[2] == "error"



@pytest.mark.asyncio
async def test_merge_rejects_duplicate_ids_before_modifying_clips(isolated_clip_edits):
    service = build_task_service()
    service.clip_repo.get_clip_by_id = AsyncMock()
    service.clip_repo.delete_clip = AsyncMock()
    with pytest.raises(ValueError, match="distinct"):
        await service.merge_clips("task-1", ["clip-1", "clip-1"])
    service.clip_repo.get_clip_by_id.assert_not_awaited()
    service.clip_repo.delete_clip.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_task_fails_when_every_clip_render_fails(tmp_path):
    service = build_task_service()
    service.config.temp_dir = str(tmp_path)
    service.video_service.create_single_clip = AsyncMock(return_value=None)
    callback = AsyncMock()

    with pytest.raises(ValueError, match="No clips could be rendered"):
        await service.process_task(
            task_id="task-1",
            url="upload://source.mp4",
            source_type="video_url",
            progress_callback=callback,
        )

    service.clip_repo.create_clip.assert_not_awaited()
    service.task_repo.get_task_notification_context.assert_not_awaited()
    assert not any(
        call.args[2] == "completed"
        for call in service.task_repo.update_task_status.await_args_list
    )
    assert not any(call.args[2] == "completed" for call in callback.await_args_list)
    callback.assert_any_await(0, "No clips could be rendered. Please try again.", "error")
    service.task_repo.update_task_status.assert_any_await(
        service.db, "task-1", "error", progress=0,
        progress_message="No clips could be rendered. Please try again.",
        expected_statuses=["queued", "processing"],
    )


@pytest.mark.asyncio
async def test_process_task_keeps_successful_output_when_one_render_fails(tmp_path):
    service = build_task_service()
    service.config.temp_dir = str(tmp_path)
    service.video_service.process_video_complete.return_value["segments_to_render"] *= 2
    service.video_service.create_single_clip = AsyncMock(
        side_effect=[None, build_clip_result()]
    )

    result = await service.process_task(
        task_id="task-1", url="upload://source.mp4", source_type="video_url"
    )

    assert result["clips_count"] == 1
    service.clip_repo.create_clip.assert_awaited_once()
    service.task_repo.update_task_status.assert_any_await(
        service.db, "task-1", "completed", progress=100,
        progress_message="Complete!", expected_statuses=["processing"],
    )


@pytest.mark.asyncio
async def test_failure_notification_error_preserves_render_failure(tmp_path):
    service = build_task_service()
    service.config.temp_dir = str(tmp_path)
    service.video_service.create_single_clip = AsyncMock(return_value=None)

    async def notify(progress, message, status):
        if status == "error":
            raise RuntimeError("Redis unavailable")

    with pytest.raises(ValueError, match="No clips could be rendered"):
        await service.process_task(
            task_id="task-1", url="upload://source.mp4", source_type="video_url",
            progress_callback=notify,
        )

    assert service.task_repo.update_task_status.await_args.args[2] == "error"


@pytest.mark.asyncio
@pytest.mark.parametrize("job_exists,redis_error,expected_status", [
    (True, False, "queued"), (False, True, "queued"), (False, False, "error"),
])
async def test_old_queued_task_keeps_reservation_while_job_exists_or_redis_unknown(
    monkeypatch, job_exists, redis_error, expected_status
):
    from datetime import timedelta
    from types import SimpleNamespace
    service = TaskService(db=AsyncMock())
    now = datetime.now(timezone.utc)
    task = {"id": "queued-task", "status": "queued", "created_at": now - timedelta(hours=1)}
    service.task_repo.get_task_by_id = AsyncMock(side_effect=[task, {**task, "status": "error"}])
    service.task_repo.update_task_status = AsyncMock()
    service.clip_repo.get_clips_by_task = AsyncMock(return_value=[])
    service._load_task_source_settings = AsyncMock(return_value={})
    service.task_repo.load_source_metadata = AsyncMock(return_value={"processing_job_id": "job-1"})
    pool = SimpleNamespace(exists=AsyncMock(
        return_value=job_exists, side_effect=RuntimeError("Redis down") if redis_error else None
    ))
    monkeypatch.setattr(task_service_module.JobQueue, "get_pool", AsyncMock(return_value=pool))
    result = await service.get_task_with_clips(task["id"])
    assert result["status"] == expected_status
    if expected_status == "queued":
        service.task_repo.update_task_status.assert_not_awaited()
    else:
        assert service.task_repo.update_task_status.await_args.kwargs["expected_statuses"] == ["queued"]


@pytest.mark.asyncio
@pytest.mark.parametrize("age_hours,missing", [(1, False), (25, True)])
async def test_legacy_queue_reservations_keep_full_arq_retention_window(age_hours, missing):
    from datetime import timedelta
    service = TaskService(db=AsyncMock())
    service.task_repo.load_source_metadata = AsyncMock(return_value={})
    task = {"id": "legacy", "created_at": datetime.now(timezone.utc) - timedelta(hours=age_hours)}
    assert await service._queued_job_is_missing(task) is missing


@pytest.mark.asyncio
async def test_clips_render_two_at_a_time_but_save_in_order(tmp_path):
    service = build_task_service()
    service.config.temp_dir = str(tmp_path)
    service.video_service.process_video_complete.return_value["segments_to_render"] = [
        {"start": i, "end": i + 10} for i in range(4)
    ]
    running, peak = 0, 0

    async def render(_video, _segment, index, *_args):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.05 if index == 0 else 0.01)  # the first clip finishes last
        running -= 1
        return {**build_clip_result(), "path": str(tmp_path / f"clip-{index}.mp4"), "start_time": f"00:0{index}"}

    service.video_service.create_single_clip = render
    service.clip_repo.create_clip = AsyncMock(side_effect=lambda *_a, **kw: f"id-{kw['clip_order']}")

    result = await service.process_task(task_id="task-1", url="upload://source.mp4", source_type="video_url")

    assert result["clips_count"] == 4
    assert peak == 2
    saved = [call.kwargs["start_time"] for call in service.clip_repo.create_clip.await_args_list]
    assert saved == ["00:00", "00:01", "00:02", "00:03"]


@pytest.mark.asyncio
async def test_cancel_mid_render_removes_unsaved_clip_files(tmp_path):
    service = build_task_service()
    service.config.temp_dir = str(tmp_path)
    clips_dir = tmp_path / "clips"
    service.video_service.process_video_complete.return_value["segments_to_render"] = [
        {"start": i, "end": i + 10} for i in range(3)
    ]
    cancelled = False

    async def render(_video, _segment, index, *_args):
        nonlocal cancelled
        await asyncio.sleep(0.01 if index == 0 else 0.05)
        path = clips_dir / f"clip-{index}.mp4"
        path.write_bytes(b"x")
        cancelled = True  # the user cancels while clip 2 is still rendering
        return {**build_clip_result(), "path": str(path)}

    async def should_cancel():
        return cancelled

    service.video_service.create_single_clip = render

    with pytest.raises(Exception):
        await service.process_task(
            task_id="task-1", url="upload://source.mp4", source_type="video_url", should_cancel=should_cancel
        )

    await asyncio.sleep(0.1)  # any render left running would write its file now
    assert list(clips_dir.glob("*.mp4")) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("vod_shared", [False, True])
async def test_delete_task_removes_its_files_but_keeps_a_shared_vod(tmp_path, vod_shared):
    from unittest.mock import MagicMock, patch

    service = build_task_service()
    service.config.temp_dir = str(tmp_path)
    clip = tmp_path / "clips" / "clip_1.mp4"
    vod = tmp_path / "twitch" / "123.mp4"
    other_vod = tmp_path / "twitch" / "1234.mp4"
    sidecars = [vod.with_name("123.transcription.mp3"), vod.with_name("123.transcript_cache.json")]
    for path in [clip, clip.with_suffix(".source_map.json"), vod, other_vod, *sidecars]:
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"x")
    service.task_repo.get_task_by_id = AsyncMock(
        return_value={"status": "completed", "source_url": "https://www.twitch.tv/videos/123"}
    )
    service.clip_repo.get_clips_by_task = AsyncMock(return_value=[{"file_path": str(clip)}])
    service.task_repo.delete_task = AsyncMock()
    service.db.info = {}
    service.db.execute = AsyncMock(return_value=MagicMock(first=lambda: (1,) if vod_shared else None))

    with patch("src.services.video_service.get_config", return_value=service.config):
        await service.delete_task("task-1")

    assert not clip.exists() and not clip.with_suffix(".source_map.json").exists()
    assert other_vod.exists()
    assert all(path.exists() == vod_shared for path in [vod, *sidecars])


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", [False, True])
async def test_delete_source_video_keeps_clips_and_transcript(tmp_path, busy):
    from unittest.mock import MagicMock, patch

    service = build_task_service()
    service.config.temp_dir = str(tmp_path)
    clip = tmp_path / "clips" / "clip_1.mp4"
    vod = tmp_path / "twitch" / "123.mp4"
    audio = vod.with_name("123.transcription.mp3")
    kept = [clip, vod.with_name("123.transcript_cache.json"), tmp_path / "twitch" / "1234.mp4"]
    for path in [vod, audio, *kept]:
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"xx")
    service.task_repo.get_task_by_id = AsyncMock(
        return_value={"status": "completed", "source_url": "https://www.twitch.tv/videos/123"}
    )
    service.db.info = {}
    service.db.execute = AsyncMock(return_value=MagicMock(first=lambda: (1,) if busy else None))

    with patch("src.services.video_service.get_config", return_value=service.config):
        if busy:
            with pytest.raises(ValueError):
                await service.delete_source_video("task-1")
        else:
            assert await service.delete_source_video("task-1") == 4

    assert vod.exists() == audio.exists() == busy
    assert all(path.exists() for path in kept)


@pytest.mark.asyncio
async def test_old_stream_downloads_are_deleted_unless_recent_or_in_use(tmp_path):
    import os
    import time
    from unittest.mock import patch

    config = Config()
    config.temp_dir = str(tmp_path)
    config.source_keep_days = 3
    old = time.time() - 4 * 86400
    files = {}
    for name in ["old.mp4", "old.transcription.mp3", "old.transcript_cache.json", "busy.mp4", "new.mp4"]:
        files[name] = tmp_path / "twitch" / name
        files[name].parent.mkdir(exist_ok=True)
        files[name].write_bytes(b"xx")
        if not name.startswith("new"):
            os.utime(files[name], (old, old))
    upload = tmp_path / "uploads" / "mine.mp4"
    upload.parent.mkdir()
    upload.write_bytes(b"xx")
    os.utime(upload, (old, old))
    db = AsyncMock()
    db.execute.return_value = [("https://www.twitch.tv/videos/busy",), ("https://youtu.be/x",)]

    with patch("src.services.video_service.get_config", return_value=config), patch(
        "src.services.video_service.get_stream_source",
        lambda url: ("twitch", url.rsplit("/", 1)[1]) if "twitch" in url else None,
    ):
        assert await task_service_module.delete_old_stream_downloads(db, config) == 4
        config.source_keep_days = 0
        os.utime(files["new.mp4"], (old, old))
        assert await task_service_module.delete_old_stream_downloads(db, config) == 0

    assert sorted(p.name for p in files.values() if p.exists()) == [
        "busy.mp4", "new.mp4", "old.transcript_cache.json"]
    assert upload.exists()


def _search_again_service():
    service = build_task_service()
    service.clip_repo.get_clips_by_task = AsyncMock(return_value=[
        {"id": "old-1", "clip_order": 1, "start_time": "01:00", "end_time": "01:40"},
        {"id": "old-3", "clip_order": 3, "start_time": "1:02:00", "end_time": "1:02:30"},
    ])
    service.clip_repo.get_clip_by_id = AsyncMock(return_value=None)
    service.task_repo.load_source_metadata = AsyncMock(
        return_value={"excluded_ranges": [[500, 530]]}  # a clip deleted after an earlier search
    )
    service.task_repo.save_source_metadata = AsyncMock()
    return service


@pytest.mark.asyncio
async def test_search_again_keeps_clips_and_skips_moments_already_found(tmp_path):
    service = _search_again_service()
    service.config.temp_dir = str(tmp_path)
    service.clip_repo.create_clip = AsyncMock(return_value="new-1")

    await service.process_task(
        task_id="task-1", url="upload://source.mp4", source_type="video_url", find_more=True
    )

    exclude = [(60, 100), (500, 530), (3720, 3750)]
    assert service.video_service.process_video_complete.await_args.kwargs["exclude_ranges"] == exclude
    service.task_repo.save_source_metadata.assert_any_await(
        service.db, "task-1", {"excluded_ranges": exclude}
    )
    service.clip_repo.delete_clips_by_task.assert_not_awaited()
    service.cache_repo.upsert_cache.assert_not_awaited()
    assert service.clip_repo.create_clip.await_args.kwargs["clip_order"] == 4
    service.task_repo.update_task_clips.assert_awaited_with(
        service.db, "task-1", ["old-1", "old-3", "new-1"]
    )


@pytest.mark.asyncio
async def test_search_again_that_finds_nothing_leaves_the_task_completed(tmp_path):
    service = _search_again_service()
    service.config.temp_dir = str(tmp_path)
    service.video_service.process_video_complete = AsyncMock(
        side_effect=ValueError("No new clips found")
    )
    callback = AsyncMock()

    result = await service.process_task(
        task_id="task-1", url="upload://source.mp4", source_type="video_url",
        find_more=True, progress_callback=callback,
    )

    assert result["clips_count"] == 0
    service.task_repo.update_task_status.assert_awaited_with(
        service.db, "task-1", "completed", progress=100,
        progress_message="No new clips found", expected_statuses=["queued", "processing"],
    )
    assert not any(c.args[2] == "error" for c in service.task_repo.update_task_status.await_args_list)
    callback.assert_awaited_with(100, "No new clips found", "completed")


@pytest.mark.asyncio
async def test_a_picked_range_is_passed_to_the_pipeline_and_cleared_afterwards(tmp_path):
    service = _search_again_service()
    service.config.temp_dir = str(tmp_path)
    service.clip_repo.create_clip = AsyncMock(return_value="new-1")
    service.task_repo.load_source_metadata = AsyncMock(return_value={"manual_range": [5985, 6021]})

    await service.process_task(
        task_id="task-1", url="upload://source.mp4", source_type="video_url", find_more=True
    )

    assert service.video_service.process_video_complete.await_args.kwargs["manual_range"] == (5985, 6021)
    service.task_repo.save_source_metadata.assert_any_await(
        service.db, "task-1", {"find_more": False, "manual_range": None}
    )


@pytest.mark.asyncio
async def test_long_form_builds_a_project_instead_of_clips(tmp_path, monkeypatch):
    service = _search_again_service()
    service.config.temp_dir = str(tmp_path)
    service.task_repo.load_source_metadata = AsyncMock(return_value={"long_form": 20})
    service.task_repo.get_task_by_id = AsyncMock(return_value={"status": "processing", "source_title": "GTA day 3"})
    service.cache_repo.get_cache = AsyncMock(return_value={"analysis_json": "clip picks"})
    scenes = [{"start": 0, "end": 300, "title": "Heist", "score": 80}, {"start": 900, "end": 1080, "title": "Chase", "score": 75}]
    service.video_service.process_video_complete = AsyncMock(
        return_value={"scenes": scenes, "video_path": str(tmp_path / "vod.mp4"), "transcript": "T"}
    )
    built = MagicMock(return_value=("p" * 32, "a" * 12, tmp_path / "linked.mp4"))
    monkeypatch.setattr("src.highlights.build_project", built)
    queued = AsyncMock()
    monkeypatch.setattr("src.services.task_service.JobQueue.enqueue_job", queued)

    result = await service.process_task(task_id="task-1", url="upload://vod.mp4", source_type="video_url", user_id="me")

    assert service.video_service.process_video_complete.await_args.kwargs["long_form"] == 20
    assert built.call_args.args == (str(tmp_path), "me", "GTA day 3", tmp_path / "vod.mp4", [], scenes, None)
    queued.assert_awaited_once_with("prepare_asset", "p" * 32, "a" * 12)
    service.task_repo.save_source_metadata.assert_any_await(service.db, "task-1", {"project_id": "p" * 32})
    assert service.cache_repo.upsert_cache.await_args.kwargs["analysis_json"] == "clip picks"
    service.clip_repo.create_clip.assert_not_awaited()
    service.task_repo.update_task_status.assert_awaited_with(
        service.db, "task-1", "completed", progress=100,
        progress_message="2 scenes, 8 min. Open it in the video editor to tweak and export.",
        expected_statuses=["processing"],
    )
    assert result["project_id"] == "p" * 32


@pytest.mark.asyncio
async def test_orphan_clip_files_are_deleted_after_a_day(tmp_path, monkeypatch):
    import os
    import time

    config = Config()
    config.temp_dir = str(tmp_path)
    clips = tmp_path / "clips"
    clips.mkdir()
    old = time.time() - 2 * 86400
    for name in ["used.mp4", "used.source_map.json", "gone.mp4", "gone.source_map.json", "rendering.mp4"]:
        (clips / name).write_bytes(b"xx")
        if name != "rendering.mp4":
            os.utime(clips / name, (old, old))
    db = AsyncMock()
    db.execute.return_value = [(str(clips / "used.mp4"),)]
    # Render folders left in TEMP by closing LocalClip mid-render; a running render's stays.
    system_temp = tmp_path / "system-temp"
    for name in ["localclip_render_old", "localclip_render_running", "someone_else"]:
        (system_temp / name).mkdir(parents=True)
        (system_temp / name / "source.mp4").write_bytes(b"xxx")
        if name != "localclip_render_running":
            os.utime(system_temp / name, (old, old))
    monkeypatch.setattr(task_service_module.tempfile, "gettempdir", lambda: str(system_temp))

    assert await task_service_module.delete_orphan_clip_files(db, config) == 2 + 3
    assert sorted(p.name for p in clips.iterdir()) == ["rendering.mp4", "used.mp4", "used.source_map.json"]
    assert sorted(p.name for p in system_temp.iterdir()) == ["localclip_render_running", "someone_else"]


@pytest.mark.asyncio
async def test_clip_studio_files_of_deleted_clips_are_deleted_after_a_day(tmp_path):
    import os
    import time

    from src.editor_document import editor_dir

    config = Config()
    config.temp_dir = str(tmp_path)
    old = time.time() - 2 * 86400
    kept, gone, fresh = (editor_dir(str(tmp_path), "t", c, "clip.mp4") for c in ("kept", "gone", "fresh"))
    for folder in (kept, gone, fresh):
        (folder / "exports").mkdir(parents=True)
        (folder / "exports" / "export.mp4").write_bytes(b"xxx")
        (folder / "clean.mp4").write_bytes(b"xx")
        if folder is not fresh:
            os.utime(folder, (old, old))
    db = AsyncMock()
    db.execute.return_value = [("t", "kept", "clip.mp4")]

    assert await task_service_module.delete_orphan_editor_files(db, config) == 5
    assert kept.exists() and fresh.exists() and not gone.exists()
