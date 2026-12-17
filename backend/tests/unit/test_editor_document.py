import json
import shutil
import subprocess
from pathlib import Path

import pytest
from pydantic import ValidationError

from src.editor_document import (
    EditDocument,
    RevisionConflict,
    caption_groups,
    editor_dir,
    layout_filter,
    mapped_words,
    output_size,
    render_document,
    save_document,
)


def document(**changes):
    return EditDocument.model_validate(
        {
            "segments": [
                {"id": "a", "start": 0.25, "end": 1.25},
                {"id": "b", "start": 1.5, "end": 2},
            ],
            "words": [
                {"id": "w", "start": 0.5, "end": 1, "text": "Hello", "highlight": True}
            ],
            **changes,
        }
    )


def test_revisions_protect_other_tabs_and_original(tmp_path):
    draft = document()
    saved = save_document(tmp_path, draft, 0, 2)
    assert saved["revision"] == 1
    with pytest.raises(RevisionConflict):
        save_document(tmp_path, document(muted=True), 0, 2)
    assert json.loads((tmp_path / "draft.json").read_text()) == saved
    assert save_document(tmp_path, document(muted=True), 1, 2)["revision"] == 2


@pytest.mark.parametrize(
    "change",
    [
        {"volume": float("nan")},
        {"volume": float("inf")},
        {"framing": {"x": -1}},
        {"captions": {"font": "../../secret"}},
        {"segments": []},
        {"segments": [{"id": "a", "start": 1, "end": 0.5}]},
        {"words": [{"id": "a", "start": 1, "end": 1, "text": "bad"}]},
        {"effects": {"blur": 1000}},
    ],
)
def test_rejects_unrenderable_edits(change):
    with pytest.raises(ValidationError):
        document(**change)


def test_source_bounds_and_duplicate_ids_are_validated():
    with pytest.raises(ValueError):
        document().validate_duration(1)
    with pytest.raises(ValueError):
        document(
            segments=[
                {"id": "a", "start": 0, "end": 1},
                {"id": "a", "start": 1, "end": 2},
            ]
        ).validate_duration(2)


def test_reordered_cuts_project_caption_timing():
    doc = document(
        segments=[
            {"id": "b", "start": 0.75, "end": 1.5},
            {"id": "a", "start": 0, "end": 0.75},
        ]
    )
    words = mapped_words(doc)
    assert [(w["start"], w["end"]) for w in words] == [(0, 0.25), (1.25, 1.5)]
    assert all(w["highlight"] for w in words)
    assert len(caption_groups(words, 4)) == 2
    assert output_size(doc, 1920, 1080) == (1080, 1920)
    assert editor_dir("/tmp", "../task", "../clip", "../file").parent == Path(
        "/tmp/editor"
    )


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg required")
@pytest.mark.parametrize("audio", [True, False])
def test_real_render_preserves_cuts_dimensions_and_audio(tmp_path, audio):
    args = [
        "ffmpeg",
        "-v",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=320x180:rate=24:duration=2",
    ]
    if audio:
        args += ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=2"]
    args += ["-c:v", "libx264", "-pix_fmt", "yuv420p"]
    if audio:
        args += ["-c:a", "aac"]
    subprocess.run(
        args + [str(tmp_path / "clean.mp4")], check=True, capture_output=True
    )
    doc = document(
        framing={"aspect": "original", "fit": "cover", "zoom": 1.2, "x": 0.2},
        muted=True,
    )
    render_document(tmp_path, "a" * 32, doc, "tiktok")
    output = tmp_path / f"export-{'a' * 32}.mp4"
    probe = json.loads(
        subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_streams",
                "-show_format",
                "-of",
                "json",
                str(output),
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    )
    video = next(s for s in probe["streams"] if s["codec_type"] == "video")
    assert (video["width"], video["height"]) == (320, 180)
    assert float(probe["format"]["duration"]) == pytest.approx(1.5, abs=0.1)
    assert any(s["codec_type"] == "audio" for s in probe["streams"]) == audio
    if audio:
        import numpy as np

        pcm = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(output),
                "-f",
                "f32le",
                "-ac",
                "1",
                "-",
            ],
            capture_output=True,
            check=True,
        ).stdout
        assert float(np.max(np.abs(np.frombuffer(pcm, dtype="float32")))) < 0.001


def test_cancelled_render_does_not_publish_output(tmp_path):
    from src.editor_document import run_render

    job_id = "b" * 32
    (tmp_path / f"cancel-{job_id}").touch()
    with pytest.raises(InterruptedError):
        run_render(["sleep", "10"], tmp_path, job_id, 1)


def _pcm(path, rate=8000):
    import numpy as np

    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-f", "f32le", "-ac", "1", "-ar", str(rate), "-"],
        capture_output=True, check=True,
    ).stdout
    return np.frombuffer(raw, dtype="float32")


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg required")
def test_bleep_beeps_only_over_the_word_and_stars_the_caption(tmp_path):
    from src.editor_document import censor, write_ass

    assert censor("fucking,") == "f******,"
    # A silent clip, so any sound in the export is the bleep tone.
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24:duration=3",
         "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-shortest", "-c:v", "libx264",
         "-pix_fmt", "yuv420p", "-c:a", "aac", str(tmp_path / "clean.mp4")],
        check=True, capture_output=True,
    )
    doc = document(
        segments=[{"id": "a", "start": 0, "end": 3}],
        words=[{"id": "w", "start": 1, "end": 1.5, "text": "shit", "bleep": True}],
    )
    write_ass(tmp_path / "c.ass", doc, 1080, 1920)
    assert "s***" in (tmp_path / "c.ass").read_text() and "shit" not in (tmp_path / "c.ass").read_text()
    render_document(tmp_path, "b" * 32, doc, "tiktok")
    pcm = _pcm(tmp_path / f"export-{'b' * 32}.mp4")
    assert abs(pcm[int(1.1 * 8000):int(1.4 * 8000)]).max() > 0.05
    assert abs(pcm[: int(0.8 * 8000)]).max() < 0.01 and abs(pcm[int(1.8 * 8000):]).max() < 0.01



def test_spoken_word_and_title_reach_the_captions(tmp_path):
    from src.editor_document import write_ass

    doc = document(
        segments=[{"id": "a", "start": 0, "end": 2}],
        words=[
            {"id": "1", "start": 0, "end": 0.4, "text": "oh"},
            {"id": "2", "start": 0.5, "end": 1, "text": "no"},
        ],
        captions={"active": True, "uppercase": True, "accent": "#00FF00"},
        title="Wait for it",
        titleSeconds=1.5,
    )
    write_ass(tmp_path / "c.ass", doc, 1080, 1920)
    events = [
        line for line in (tmp_path / "c.ass").read_text().splitlines() if line.startswith("Dialogue: 1")
    ]
    assert len(events) == 3 and "WAIT" in events[0]
    assert "0:00:00.00,0:00:01.50" in events[0]  # the title leaves after titleSeconds
    green = "{\\c&H0000FF00&}"
    # Each word is lit while it is spoken, and until the next one starts.
    assert green + "OH" in events[1] and green + "NO" not in events[1]
    assert "0:00:00.00,0:00:00.50" in events[1]
    assert green + "NO" in events[2] and green + "OH" not in events[2]


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is required")
@pytest.mark.parametrize("layout", ["crop", "cam_top", "cam_bottom", "floating"])
@pytest.mark.parametrize("fit", ["cover", "contain", "square cam"])
def test_every_layout_renders_at_the_output_size(tmp_path, layout, fit):
    framing = {"layout": layout, "fit": fit, "zoom": 1.3, "x": 0.2}
    if fit == "square cam":
        framing.update(fit="cover", camShape=True, cam={"x": 0.8, "y": 0.6, "w": 0.2, "h": 0.4})
    doc = document(framing=framing)
    out = tmp_path / "out.png"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1280x720:duration=0.1",
         "-filter_complex", "[0:v]null[video];" + layout_filter(doc.framing, 1280, 720, 1080, 1920),
         "-map", "[framed]", "-frames:v", "1", str(out)],
        check=True,
    )
    size = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=width,height", "-of", "csv=p=0", str(out)],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert size == "1080,1920"


def test_render_log_is_closed_before_delete_and_honours_shared_cancel(
    tmp_path, monkeypatch
):
    """Windows cannot delete an open file, which broke every montage."""
    from pathlib import Path
    from src.editor_document import run_render

    opened = []
    real_open, real_unlink = Path.open, Path.unlink

    def tracking_open(self, *args, **kwargs):
        handle = real_open(self, *args, **kwargs)
        opened.append((self, handle))
        return handle

    def windows_unlink(self, *args, **kwargs):
        assert all(h.closed for p, h in opened if p == self), f"{self} is still open"
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", tracking_open)
    monkeypatch.setattr(Path, "unlink", windows_unlink)
    job_id = "b" * 32
    work = tmp_path / "work"
    work.mkdir()
    run_render(["true"], work, job_id, 1)
    assert not (work / f"log-{job_id}.txt").exists()

    shared_cancel = tmp_path / f"cancel-{job_id}"
    shared_cancel.touch()
    with pytest.raises(InterruptedError):
        run_render(["sleep", "10"], work, job_id, 1, shared_cancel)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg required")
def test_slow_motion_punch_in_and_voice_cleanup_render(tmp_path):
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24:duration=2",
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=2",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(tmp_path / "clean.mp4")],
        check=True, capture_output=True,
    )
    doc = document(
        segments=[
            {"id": "a", "start": 0.25, "end": 1.25},
            {"id": "replay", "start": 0.25, "end": 1.25, "speed": 0.5},
        ],
        punches=[{"id": "p", "start": 0.75, "end": 1.25}],
        blurs=[{"id": "v", "label": "Vape", "start": 0.3, "end": 1.0, "boxes": [{"t": 0.3, "x": 0.1, "y": 0.6, "w": 0.1, "h": 0.2}]}],
        cleanVoice=True,
        gameVolume=0.2,
    )
    # Voice separation needs a model download; stand two stems in for it.
    for name in ("voice.wav", "game.wav"):
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=300:sample_rate=44100:duration=2",
             "-ac", "2", str(tmp_path / name)],
            check=True,
        )
    # The word plays once at full speed, then again at half speed in the replay.
    assert [(w["start"], w["end"]) for w in mapped_words(doc)] == [(0.25, 0.75), (1.5, 2.5)]
    assert doc.duration == 3
    render_document(tmp_path, "c" * 32, doc, "tiktok")
    streams = json.loads(
        subprocess.run(
            ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(tmp_path / f"export-{'c' * 32}.mp4")],
            capture_output=True, text=True, check=True,
        ).stdout
    )["streams"]
    assert {s["codec_type"] for s in streams} == {"video", "audio"}
    assert all(abs(float(s["duration"]) - 3) < 0.1 for s in streams)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg required")
@pytest.mark.parametrize("layout", ["cam_top", "floating"])
def test_sharpened_facecam_is_cut_with_the_video(tmp_path, monkeypatch, layout):
    """Real-ESRGAN is stood in for by a plain 2x scale; the export must lay the upscaled cam out."""
    from src.media import upscale

    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=2",
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=2",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(tmp_path / "clean.mp4")],
        check=True, capture_output=True,
    )
    calls = []

    def fake(source, output, crop, fps, tick):
        calls.append(crop)
        tick(1, 2)
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-i", str(source), "-vf", f"crop={crop},scale=iw*2:ih*2", "-an", str(output)],
            check=True,
        )

    monkeypatch.setattr(upscale, "upscale_video", fake)
    doc = document(
        segments=[{"id": "a", "start": 0.25, "end": 1.25}, {"id": "b", "start": 0.5, "end": 1, "speed": 0.5}],
        framing={"layout": layout, "sharpCam": True},
        blurs=[{"id": "v", "label": "Vape", "start": 0.3, "end": 1.0, "boxes": [{"t": 0.3, "x": 0.1, "y": 0.6, "w": 0.1, "h": 0.2}]}],  # inside the facecam: blurred in both pictures
        gameVolume=0.5,
    )
    for name in ("voice.wav", "game.wav"):  # stand-ins for the separated stems
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=300:sample_rate=44100:duration=2",
             "-ac", "2", str(tmp_path / name)],
            check=True,
        )
    render_document(tmp_path, "e" * 32, doc, "tiktok")
    render_document(tmp_path, "f" * 32, doc, "tiktok")  # the second export reuses the upscaled cam
    assert len(calls) == 1
    video = json.loads(
        subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v", "-show_streams", "-of", "json",
             str(tmp_path / f"export-{'f' * 32}.mp4")],
            capture_output=True, text=True, check=True,
        ).stdout
    )["streams"][0]
    assert (video["width"], video["height"]) == (1080, 1920) and abs(float(video["duration"]) - 2) < 0.1


def _caption_events(tmp_path, **captions):
    from src.editor_document import write_ass

    doc = document(
        segments=[{"id": "a", "start": 0, "end": 2}],
        words=[
            {"id": "1", "start": 0, "end": 0.4, "text": "oh"},
            {"id": "2", "start": 0.5, "end": 1, "text": "no"},
        ],
        captions=captions,
        title="Wait",
    )
    write_ass(tmp_path / "c.ass", doc, 1080, 1920)
    return [line for line in (tmp_path / "c.ass").read_text().splitlines() if line.startswith("Dialogue: 1")]


def test_caption_entrance_animates_each_caption_once_and_never_the_title(tmp_path):
    title, first, second = _caption_events(tmp_path, active=True, animation="pop", background=False)
    assert "\\t(" not in title and "\\fscx" not in title
    assert "\\fscx60\\fscy60\\t(0,90,\\fscx112\\fscy112)\\t(90,150,\\fscx100\\fscy100)" in first
    assert "\\fscx" not in second  # same caption, next spoken word: already on screen

    assert "\\fad(150,0)" in _caption_events(tmp_path, animation="fade")[1]
    slide = _caption_events(tmp_path, animation="slide", y=0.5)[1]
    # 0.2 px up: Poppins' line box sits that much lower in libass than in the canvas.
    assert "\\move(540.00,1017.38,540.00,959.78,0,150)" in slide and "\\pos" not in slide
    assert "\\pos(540.00," in _caption_events(tmp_path)[1] and "\\fad" not in _caption_events(tmp_path)[1]
    with pytest.raises(ValidationError):
        document(captions={"animation": "spin"})


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is required")
def test_libass_draws_a_popping_caption_small_then_full_size(tmp_path):
    """The preview trusts libass to honour the pop tags; count lit pixels at the start and after it."""
    _caption_events(tmp_path, animation="pop", background=False, outline=0)

    def lit(at: float) -> int:
        frame = subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=black:s=270x480:r=50:d=1", "-vf",
             f"subtitles={tmp_path / 'c.ass'},crop=270:300:0:180", "-ss", str(at), "-frames:v", "1",
             "-f", "rawvideo", "-pix_fmt", "gray", "-"],
            capture_output=True, check=True,
        ).stdout
        return sum(1 for value in frame if value > 128)

    start, settled = lit(0.0), lit(0.3)
    assert settled > 0 and start < settled * 0.6, (start, settled)


def test_a_square_cam_keeps_its_shape_only_when_asked():
    from src.editor_document import cam_crop

    square = {"layout": "cam_top", "cam": {"x": 0.8, "y": 0.6, "w": 0.18, "h": 0.32}}
    # 230x230 of a 1280x720 frame: grown to the 1080x768 pane's shape unless camShape is on.
    assert cam_crop(document(framing=square).framing, 1280, 720, 1080, 1920) == "324:230:956:432"
    assert cam_crop(document(framing={**square, "camShape": True}).framing, 1280, 720, 1080, 1920) == "230:230:1024:432"
    # A wide cam fills the pane either way.
    wide = {"layout": "cam_top", "camShape": True, "cam": {"x": 0, "y": 0, "w": 0.3, "h": 0.3}}
    assert cam_crop(document(framing=wide).framing, 1280, 720, 1080, 1920) == "384:272:0:0"


def test_captions_wrap_and_space_lines_like_the_preview(tmp_path):
    """drawWords in render.ts: greedy wrap at 84% of the width, lines 1.2 em apart, a 1.2 em box per line."""
    from src.editor_document import write_ass

    words = [{"id": str(i), "start": i * 0.1, "end": i * 0.1 + 0.1, "text": t} for i, t in enumerate(
        ["Supercalifragilistic", "expialidocious", "wow", "chat"])]
    doc = document(segments=[{"id": "a", "start": 0, "end": 1}], words=words,
                   captions={"size": 70, "uppercase": True, "y": 0.5, "background": True})
    write_ass(tmp_path / "c.ass", doc, 1080, 1920)
    lines = (tmp_path / "c.ass").read_text().splitlines()
    assert "WrapStyle: 2" in lines  # libass must not wrap again
    assert "Kerning: yes" in lines  # libass leaves kerning off unless asked; the canvas kerns
    text = [line.split("}", 1)[1] for line in lines if line.startswith("Dialogue: 1")]
    assert [t.replace("{\\c&H00FFFFFF&}", "") for t in text] == ["SUPERCALIFRAGILISTIC", "EXPIALIDOCIOUS WOW", "CHAT"]
    ys = [float(line.split("\\pos(540.00,")[1].split(")")[0]) for line in lines if line.startswith("Dialogue: 1")]
    assert ys[1] - ys[0] == pytest.approx(84) and ys[2] - ys[1] == pytest.approx(84)  # 1.2 * 70
    boxes = [line for line in lines if line.startswith("Dialogue: 0")]
    assert len(boxes) == 3 and all(b.endswith(" 0 84") for b in boxes)


def test_a_segment_trimmed_to_one_frame_saves():
    """The timeline clamps a trim to end - 0.04; 0.103 - 0.04 in floats is a hair under 0.04."""
    from src.editor_document import Segment

    assert Segment(id="a", start=0.103 - 0.04, end=0.103).length == pytest.approx(0.04)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is required")
def test_effects_match_the_css_filter_of_the_preview(tmp_path):
    """Pixels from Chromium's canvas with filter "brightness(130%) contrast(70%) saturate(180%) hue-rotate(60deg)"."""
    from src.editor_document import Effects, effects_filter

    fx = effects_filter(Effects(brightness=130, contrast=70, saturation=180, hue=60), 1080)
    # Pure red, yellow, white and mid grey in; what the canvas drew out.
    colours = {(255, 0, 0): (112, 65, 0), (255, 255, 0): (36, 255, 91), (255, 255, 255): (216, 216, 216), (128, 128, 128): (154, 154, 154)}
    for (r, g, b), want in colours.items():
        out = subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color=c=0x{r:02x}{g:02x}{b:02x}:s=2x2",
             "-vf", f"format=rgb24,{fx},format=rgb24", "-frames:v", "1", "-f", "rawvideo", "-"],
            capture_output=True, check=True,
        ).stdout
        assert all(abs(x - y) <= 3 for x, y in zip(out[:3], want)), ((r, g, b), tuple(out[:3]), want)


def test_a_backslash_in_a_caption_shows_once_and_never_starts_a_tag():
    from src.media.captions import escape_ass_text

    # libass prints "\\" as two backslashes and reads "\N" as a line break.
    assert escape_ass_text("back\\slash").replace("\u2060", "") == "back\\slash"
    assert "\\N" not in escape_ass_text("a\\Nb") and "\\h" not in escape_ass_text("\\h")
    assert escape_ass_text("{lol}") == "\\{lol\\}"


def test_a_facecam_box_dragged_to_its_smallest_saves():
    """inspector.tsx moves an edge to x1 - MIN_CAM; 0.176 - (0.176 - 0.05) is 0.04999999999999999."""
    from src.editor_document import Region

    assert Region(x=0.176 - 0.05, w=0.176 - (0.176 - 0.05)).w == pytest.approx(0.05)
