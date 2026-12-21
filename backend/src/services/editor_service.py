"""Background preparation and rendering for the clip studio."""

from pathlib import Path
import json
import subprocess
import uuid

from ..editor_document import (
    CaptionStyle,
    EditDocument,
    atomic_json,
    editor_dir,
    editor_lock,
    render_document,
)
from ..utils.async_helpers import run_in_thread


def opening_captions(task: dict, position_y: float | None = None) -> dict:
    """The editor's caption style for a clip as it was generated, so opening it does not change how it looks."""
    from typing import get_args
    from ..caption_templates import get_template
    from ..editor_document import _em_scale
    from ..font_registry import find_font_path
    from ..media.captions import get_safe_vertical_position, get_scaled_font_size

    template = get_template(task.get("caption_template") or "default")
    shared = template.get("editor")
    # The older templates have no style of their own here: the nearest one (no pill, glow or emoji).
    look = shared or {
        "font": template["font_family"],
        "color": template["font_color"],
        "accent": template["highlight_color"],
        "background": template["background"],
        "uppercase": template["uppercase"],
        "outline": 0 if template["background"] else min(12, round(100 * template["stroke_width"] / 26)),
        "active": template["animation"] == "karaoke",
        "animation": "fade" if template["animation"] == "fade" else "pop",
        "wordsPerLine": template["max_words_per_line"],
    }
    fonts = get_args(CaptionStyle.model_fields["font"].annotation)
    font = task.get("font_family") if task.get("font_family") in fonts else look["font"]
    y = position_y or template["position_y"]
    size = {}
    if task.get("font_size") or not shared:
        path = find_font_path(font)
        line = get_scaled_font_size(int(task.get("font_size") or template["font_size"]), 1080)
        size = {"size": max(20, min(100, round(line / (_em_scale(path) if path else 1))))}
        if not shared:  # the generation centres these a little above their position
            y = get_safe_vertical_position(1920, int(line * 1.5), y) / 1920
    return {**look, "font": font, "color": task.get("font_color") or look["color"], "y": max(0.1, min(0.9, y)), **size}


def read_state(directory: Path):
    path = directory / "asset.json"
    if not path.exists():
        return {"status": "unprepared"}
    state = json.loads(path.read_text())
    if state.get("status") == "ready":
        state["draft"] = json.loads((directory / "draft.json").read_text())
        state["original"] = json.loads((directory / "original.json").read_text())
        # Drafts saved before a field existed get its default.
        for document in (state["draft"]["document"], state["original"]):
            document.update(EditDocument.model_validate(document).model_dump())
    return state


def make_assets(directory: Path):
    import numpy as np

    source = directory / "clean.mp4"
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_streams",
            "-show_format",
            "-of",
            "json",
            str(source),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    metadata = json.loads(probe.stdout)
    video = next(
        stream for stream in metadata["streams"] if stream["codec_type"] == "video"
    )
    numerator, denominator = video.get("avg_frame_rate", "30/1").split("/")
    fps = float(numerator) / max(1, float(denominator))
    duration = float(metadata["format"]["duration"])
    audio = any(stream["codec_type"] == "audio" for stream in metadata["streams"])
    waveform = []
    if audio:
        samples = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(source),
                "-vn",
                "-ac",
                "1",
                "-ar",
                "8000",
                "-f",
                "f32le",
                "-",
            ],
            capture_output=True,
            check=True,
        )
        values = np.frombuffer(samples.stdout, dtype="float32")
        waveform = [
            round(float(np.max(np.abs(chunk))), 4) if len(chunk) else 0
            for chunk in np.array_split(values, 160)
        ]
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-i",
            str(source),
            "-vf",
            f"fps={12 / duration},scale=160:90:force_original_aspect_ratio=decrease,pad=160:90:(ow-iw)/2:(oh-ih)/2,tile=12x1",
            "-frames:v",
            "1",
            str(directory / "thumbnails.jpg"),
        ],
        capture_output=True,
        check=True,
    )
    return {
        "status": "ready",
        "width": video["width"],
        "height": video["height"],
        "fps": fps or 30,
        "duration": duration,
        "hasAudio": audio,
        "waveform": waveform,
    }


async def prepare_editor(ctx, task_id: str, clip_id: str, filename: str):
    from ..database import AsyncSessionLocal
    from .task_service import TaskService
    from ..config import get_config
    from ..video_utils import (
        create_optimized_clip,
        load_cached_transcript_data,
        get_words_for_keep_ranges,
    )
    from ..clip_editor import _caption_words_with_timings
    from ..clip_source_map import load_clip_caption_settings
    from ..caption_templates import get_template
    from ..emoji_captions import annotate_caption_words
    from ..media.captions import emoji_rendering_supported
    from ..media.stream_layouts import FULLSCREEN_CAM_WIDTH, detect_facecam, pad_face
    from ..media.diarization import assign_speakers, label_speakers
    from ..media.auto_blur import find_clip_blurs

    directory = editor_dir(get_config().temp_dir, task_id, clip_id, filename)
    downloaded_source = None
    source_url = None
    try:
        async with AsyncSessionLocal() as db:
            service = TaskService(db)
            clip = await service.clip_repo.get_clip_by_id(db, clip_id)
            task = await service.task_repo.get_task_by_id(db, task_id)
            if (
                not task
                or not clip
                or clip["task_id"] != task_id
                or clip["filename"] != filename
            ):
                raise ValueError("The original clip changed. Reopen the editor.")
            ranges = service._get_clip_source_ranges(clip)
            source_url, source_type = task.get("source_url"), task.get("source_type")
            mode = task.get("processing_mode") or service.config.default_processing_mode
            cache = await service.cache_repo.get_cache(
                db, service._build_cache_key(source_url, source_type, mode)
            )
            source = (
                Path(cache["video_path"]) if cache and cache.get("video_path") else None
            )
            source_settings = await service._load_task_source_settings(task_id)
            caption_settings = load_clip_caption_settings(Path(clip["file_path"])) or {}
            await db.close()
            if not source or not source.exists():
                if source_type == "youtube":
                    downloaded = await service.video_service.download_video(source_url)
                    source = Path(downloaded) if downloaded else None
                    downloaded_source = source
                else:
                    source = service.video_service.resolve_local_video_path(source_url)
            if not source or not source.exists():
                raise ValueError(
                    "The original source is unavailable. Restore the source file to edit this clip."
                )
            directory.mkdir(parents=True, exist_ok=True)
            clean = directory / "clean.mp4"
            rendered = await run_in_thread(
                create_optimized_clip,
                source,
                ranges[0][0],
                ranges[-1][1],
                clean,
                add_subtitles=False,
                output_format="original",
                keep_ranges=ranges,
                hook_title=None,
                extend_to_sentence=False,
                auto_blur=False,  # blurs go in the draft instead, where a wrong one can be removed
            )
            if not rendered:
                raise ValueError("Could not prepare the original video")
            metadata = await run_in_thread(make_assets, directory)
            try:
                face = await run_in_thread(detect_facecam, clean)
            except Exception:  # no detector or unreadable frames: the box can be drawn by hand
                face = None
            # A face this wide is a full-screen camera, not an overlay to cut out.
            cam = pad_face(face) if face and face[2] <= FULLSCREEN_CAM_WIDTH else None
            transcript = load_cached_transcript_data(source)
            timed = get_words_for_keep_ranges(transcript, ranges) if transcript else []
            words = _caption_words_with_timings(
                (clip.get("text") or "").split(), timed, metadata["duration"]
            )
            if not any(w.get("speaker") for w in words):
                speakers = await run_in_thread(label_speakers, clean, words)
            else:  # the transcript already says who spoke (AssemblyAI letters)
                speakers = assign_speakers(
                    words, [(w["start"], w["end"], w.get("speaker")) for w in words]
                )
            duration = metadata["duration"]
            blurs = await run_in_thread(find_clip_blurs, clean, source, ranges)
            template = get_template(task.get("caption_template") or "default")
            _, key_words = annotate_caption_words(
                words,
                enable_emoji=bool(template["emoji"]) and emoji_rendering_supported(),
            )
            initial = (
                EditDocument.model_validate(
                    {
                        "segments": [{"id": "original", "start": 0, "end": duration}],
                        "framing": {
                            "aspect": "original"
                            if source_settings.get("output_format") == "original"
                            else "vertical",
                            # Open with the stream template the clip was generated with.
                            "layout": {
                                "facecam_top": "cam_top",
                                "gameplay_top": "cam_bottom",
                                "floating_cam": "floating",
                            }.get(source_settings.get("output_format"), "crop")
                            if cam
                            else "crop",
                            **({"cam": dict(zip("xywh", cam))} if cam else {}),
                        },
                        "captions": {
                            **opening_captions(task, caption_settings.get("position_y")),
                            "enabled": source_settings.get("add_subtitles", True),
                        },
                        "blurs": [
                            {**b, "end": min(b["end"], duration)} for b in blurs if b["start"] < duration
                        ],
                        "words": [
                            {
                                "id": f"word-{i}",
                                "start": max(0, min(w["start"], duration - 0.01)),
                                "end": max(0.01, min(w["end"], duration)),
                                "text": w["text"][:120],
                                "speaker": speakers[i],
                                "highlight": i in key_words,
                            }
                            for i, w in enumerate(words)
                            if w["start"] < duration and w["end"] > 0
                        ],
                    }
                )
                .validate_duration(duration)
                .model_dump()
            )
            with editor_lock(directory):
                if not (directory / "draft.json").exists():
                    atomic_json(
                        directory / "draft.json", {"revision": 0, "document": initial}
                    )
                    atomic_json(directory / "original.json", initial)
                atomic_json(directory / "asset.json", metadata)
    except Exception:
        import logging

        logging.getLogger(__name__).exception("Editor preparation failed")
        atomic_json(
            directory / "asset.json",
            {
                "status": "failed",
                "error": "Could not prepare the source video. Check that the source is available, then retry.",
            },
        )
    finally:
        if downloaded_source is not None:
            service._cleanup_source_video(downloaded_source, "youtube", source_url)


def fresh_words(directory: Path) -> list[dict]:
    """Whisper the editor's clip again: caption words on its timeline, with speakers."""
    from .project_service import transcribe
    from ..media.diarization import label_speakers

    clean = directory / "clean.mp4"
    duration = json.loads((directory / "asset.json").read_text())["duration"]
    transcribe(str(clean), directory)
    transcript = directory / "transcript.json"
    raw = json.loads(transcript.read_text())["words"]
    transcript.unlink(missing_ok=True)
    words = [
        {"start": max(0, min(w["s"], duration - 0.01)), "end": max(0.01, min(w["e"], duration)), "text": w["t"][:120]}
        for w in raw
        if w["s"] < duration
    ]
    speakers = label_speakers(clean, words)
    return [{"id": f"word-{uuid.uuid4().hex[:12]}", **w, "highlight": False, "speaker": s} for w, s in zip(words, speakers)]


async def recaption_editor(ctx, task_id: str, clip_id: str, filename: str):
    from ..config import get_config

    directory = editor_dir(get_config().temp_dir, task_id, clip_id, filename)
    try:
        words = await run_in_thread(fresh_words, directory)
        atomic_json(directory / "captions.json", {"status": "ready", "words": words})
    except Exception:
        import logging

        logging.getLogger(__name__).exception("Editor caption regeneration failed")
        atomic_json(
            directory / "captions.json",
            {"status": "failed", "error": "Could not transcribe this clip. Try again."},
        )


async def export_editor(ctx, task_id: str, clip_id: str, filename: str, job_id: str):
    from ..config import get_config
    from ..database import AsyncSessionLocal
    from .task_service import TaskService

    directory = editor_dir(get_config().temp_dir, task_id, clip_id, filename)
    try:
        async with AsyncSessionLocal() as db:
            service = TaskService(db)
            clip = await service.clip_repo.get_clip_by_id(db, clip_id)
            if not clip or clip["task_id"] != task_id:
                raise ValueError("Clip no longer exists")
        payload = json.loads((directory / f"request-{job_id}.json").read_text())
        if (directory / f"cancel-{job_id}").exists():
            raise InterruptedError()
        document = EditDocument.model_validate(payload["document"])
        await run_in_thread(
            render_document, directory, job_id, document, payload["preset"]
        )
        atomic_json(
            directory / f"job-{job_id}.json", {"status": "completed", "progress": 100}
        )
    except InterruptedError:
        atomic_json(
            directory / f"job-{job_id}.json", {"status": "cancelled", "progress": 0}
        )
    except Exception:
        import logging

        logging.getLogger(__name__).exception("Editor export failed")
        atomic_json(
            directory / f"job-{job_id}.json",
            {
                "status": "failed",
                "error": "Export failed. Your draft is safe; retry the export.",
                "progress": 0,
            },
        )


async def combine_editor(ctx, task_id: str, clip_id: str, filename: str, job_id: str):
    """Create a new clip from draft cuts, keeping every input clip and its draft."""
    import shutil
    import tempfile
    from ..config import get_config
    from ..database import AsyncSessionLocal
    from ..repositories.edit_transaction import task_edit_transaction
    from ..clip_source_map import save_clip_source_ranges, slice_source_ranges
    from ..editor_document import mapped_words, run_render
    from .task_service import TaskService

    directory = editor_dir(get_config().temp_dir, task_id, clip_id, filename)
    try:
        payload = json.loads((directory / f"request-{job_id}.json").read_text())
        entries = payload["inputs"]
        commands, filters, joins, all_words, all_blurs, ranges = ["ffmpeg", "-y"], [], [], [], [], []
        cursor = 0.0
        width, height = entries[0]["state"]["width"], entries[0]["state"]["height"]
        scale = min(1, 1920 / max(width, height))
        width, height = int(width * scale) // 2 * 2, int(height * scale) // 2 * 2
        fps = min(60, round(entries[0]["state"].get("fps") or 30))
        for i, entry in enumerate(entries):
            source_dir = editor_dir(
                get_config().temp_dir, task_id, entry["id"], entry["filename"]
            )
            commands += ["-i", str(source_dir / "clean.mp4")]
            document = EditDocument.model_validate(entry["document"])
            # The combined clip is a new plain source: slow motion and punch-ins are not carried over.
            document.segments = [s.model_copy(update={"speed": 1}) for s in document.segments]
            all_words += [
                {
                    **w,
                    "id": uuid.uuid4().hex,
                    "start": w["start"] + cursor,
                    "end": w["end"] + cursor,
                }
                for w in mapped_words(document)
            ]
            for j, segment in enumerate(document.segments):
                key = f"{i}_{j}"
                filters.append(
                    f"[{i}:v]trim=start={segment.start}:end={segment.end},setpts=PTS-STARTPTS,scale={width}:{height}:force_original_aspect_ratio=decrease,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps}[v{key}]"
                )
                if entry["state"]["hasAudio"]:
                    filters.append(
                        f"[{i}:a]atrim=start={segment.start}:end={segment.end},asetpts=PTS-STARTPTS,aresample=48000,aformat=channel_layouts=stereo[a{key}]"
                    )
                else:
                    filters.append(
                        f"anullsrc=r=48000:cl=stereo,atrim=duration={segment.end - segment.start}[a{key}]"
                    )
                joins += [f"[v{key}][a{key}]"]
                shift = cursor - segment.start
                all_blurs += [
                    {
                        **b.model_dump(),
                        "id": uuid.uuid4().hex,
                        "start": max(b.start, segment.start) + shift,
                        "end": min(b.end, segment.end) + shift,
                        "boxes": [{**x.model_dump(), "t": max(0.0, x.t + shift)} for x in b.boxes],
                    }
                    for b in document.blurs
                    if min(b.end, segment.end) > max(b.start, segment.start)
                ]
                cursor += segment.end - segment.start
                ranges += slice_source_ranges(
                    entry["ranges"], segment.start, segment.end
                )
        filters.append("".join(joins) + f"concat=n={len(joins)}:v=1:a=1[v][a]")
        initial = {
            **entries[0]["document"],
            "segments": [{"id": "combined", "start": 0, "end": cursor}],
            "words": all_words,
            "blurs": all_blurs,
            "punches": [],
        }
        document = EditDocument.model_validate(initial).validate_duration(cursor)
        with tempfile.TemporaryDirectory(prefix="combine_", dir=directory) as temp:
            work = Path(temp)
            # Cancellation/progress files share the parent job for both render passes.
            commands += [
                "-filter_complex",
                ";".join(filters),
                "-map",
                "[v]",
                "-map",
                "[a]",
                "-c:v",
                "libx264",
                "-preset",
                "fast",
                "-crf",
                "18",
                "-c:a",
                "aac",
                "-movflags",
                "+faststart",
                str(work / "clean.mp4"),
            ]
            await run_in_thread(run_render, commands, directory, job_id, cursor)
            if (directory / f"cancel-{job_id}").exists():
                raise InterruptedError()
            # The second pass renders in the work folder but shares the job's cancel file
            # (no symlink: Windows needs admin rights to create one).
            await run_in_thread(
                render_document,
                work,
                job_id,
                document,
                "tiktok",
                directory / f"cancel-{job_id}",
            )
            new_filename = f"combined_{uuid.uuid4().hex}.mp4"
            clip_path = Path(get_config().temp_dir) / "clips" / new_filename
            clip_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(work / f"export-{job_id}.mp4", clip_path)
            save_clip_source_ranges(clip_path, ranges)
            metadata = await run_in_thread(make_assets, work)
            async with AsyncSessionLocal() as db:
                service = TaskService(db)
                async with task_edit_transaction(db, task_id):
                    clips = await service.clip_repo.get_clips_by_task(db, task_id)
                    if not all(
                        any(
                            c["id"] == entry["id"]
                            and c["filename"] == entry["filename"]
                            for c in clips
                        )
                        for entry in entries
                    ):
                        raise ValueError("An input clip changed while combining")
                    new_id = await service.clip_repo.create_clip(
                        db,
                        task_id,
                        new_filename,
                        str(clip_path),
                        "00:00",
                        service._seconds_to_mmss(cursor),
                        cursor,
                        " ".join(w["text"] for w in all_words),
                        0,
                        "Combined in the clip editor",
                        max(c["clip_order"] for c in clips) + 1,
                    )
                    destination = editor_dir(
                        get_config().temp_dir, task_id, new_id, new_filename
                    )
                    destination.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(work / "clean.mp4", destination / "clean.mp4")
                    shutil.copy2(
                        work / "thumbnails.jpg", destination / "thumbnails.jpg"
                    )
                    atomic_json(
                        destination / "draft.json",
                        {"revision": 0, "document": document.model_dump()},
                    )
                    atomic_json(destination / "original.json", document.model_dump())
                    atomic_json(destination / "asset.json", metadata)
                    await service.clip_repo.reorder_task_clips(db, task_id)
            shutil.copy2(clip_path, directory / f"export-{job_id}.mp4")
        atomic_json(
            directory / f"job-{job_id}.json",
            {"status": "completed", "progress": 100, "clip_id": new_id},
        )
    except InterruptedError:
        atomic_json(
            directory / f"job-{job_id}.json", {"status": "cancelled", "progress": 0}
        )
    except Exception:
        import logging

        logging.getLogger(__name__).exception("Combining editor drafts failed")
        atomic_json(
            directory / f"job-{job_id}.json",
            {
                "status": "failed",
                "progress": 0,
                "error": "Could not combine drafts. The original clips are unchanged.",
            },
        )
