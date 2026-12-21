import shutil
import subprocess

import pytest

from src.highlights import Mistake, Scene, build_project, find_retakes, ground_cuts, ground_scenes, join_windows, select_scenes, split_sentences
from src.project_document import ProjectDocument, read_json
from src.services.project_service import prepare_asset_files


def scene(start, end, score, title="x"):
    return {"start": start, "end": end, "score": score, "title": title}


def test_auto_keeps_good_scenes_in_stream_order_without_overlap():
    picked = select_scenes(
        [scene(600, 900, 80, "heist"), scene(0, 100, 30, "intro"), scene(100, 400, 65, "chase"), scene(890, 1000, 70)],
        0,
    )
    assert [(s["start"], s["end"]) for s in picked] == [(100, 400), (600, 900), (900, 1000)]
    # A scene ending a hair after the one it overlaps adds nothing, and a clip that short could not be built.
    assert len(select_scenes([scene(0, 100, 80), scene(50, 100.01, 70)], 0)) == 1


def test_set_length_takes_the_best_that_fit_and_never_fills_with_downtime():
    scenes = [scene(0, 300, 90), scene(300, 900, 85), scene(900, 1200, 70), scene(1200, 1800, 20)]
    assert [s["start"] for s in select_scenes(scenes, 10)] == [0, 900]  # 600 s budget (+10%), the 600 s scene does not fit
    assert [s["start"] for s in select_scenes(scenes, 60)] == [0, 300, 900]  # room left, but score 20 is downtime
    assert [s["start"] for s in select_scenes([scene(0, 100, 10)], 0)] == [0]  # the best one at least


def test_scenes_snap_out_to_whole_lines_with_room_around():
    lines = [
        {"start_seconds": 10, "end_seconds": 25},
        {"start_seconds": 25, "end_seconds": 50},
        {"start_seconds": 50, "end_seconds": 70},
    ]
    [grounded] = ground_scenes([Scene(start_time="00:30", end_time="00:55", title=" Big  robbery ", score=80)], lines, 60)
    assert (grounded["start"], grounded["end"], grounded["title"]) == (24.0, 60, "Big robbery")
    assert ground_scenes([Scene(start_time="nope", end_time="00:55", title="x", score=80)], lines, 0) == []


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is not installed")
def test_build_project_lays_scenes_out_and_reuses_the_words(tmp_path):
    video = tmp_path / "twitch" / "123.mp4"
    video.parent.mkdir()
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x180:rate=60:duration=6",
         "-f", "lavfi", "-i", "sine=duration=6", "-shortest", "-pix_fmt", "yuv420p", str(video)],
        check=True,
    )
    words = [{"text": "hello", "start": 1000, "end": 1400}, {"text": " ", "start": 1500, "end": 1600}]
    project_id, asset_id, source = build_project(
        str(tmp_path), "me", "My stream", video, words, [scene(1, 3, 80, "Heist"), scene(4, 6, 70, "Chase")]
    )
    directory = tmp_path / "projects" / project_id
    assert source.parent == directory / "uploads" and source.samefile(video)  # survives the VOD clean-up
    document = ProjectDocument.model_validate(read_json(directory / "document.json")["document"])
    assert (document.width, document.height, document.fps, document.captions.enabled) == (320, 180, 60, False)
    assert [(c.start, c.duration, c.offset) for c in document.clips] == [(0, 2, 1), (2, 2, 4)]
    assert [(c.time, c.title) for c in document.chapters] == [(0, "Heist"), (2, "Chase")]
    assert read_json(directory / "project.json")["user_id"] == "me"

    folder = directory / "assets" / asset_id
    prepare_asset_files(directory, asset_id)  # no Whisper: the words came along
    meta = read_json(folder / "meta.json")
    assert (meta["status"], meta["transcript"]) == ("ready", "ready")
    assert read_json(folder / "transcript.json")["words"] == [{"s": 1.0, "e": 1.4, "t": "hello"}]


def say(text):
    """Words 0.3 s long and 0.1 s apart, in seconds; "|" is a 2 s pause."""
    words, t = [], 0.0
    for token in text.split(" "):
        if token == "|":
            t += 2
            continue
        words.append({"s": round(t, 3), "e": round(t + 0.3, 3), "t": token})
        t += 0.4
    return words


def test_sentences_end_at_punctuation_not_at_a_breath():
    words = say("First up, and | this is the one. Nope. That was")
    assert split_sentences(words) == [(0, 6), (7, 7), (8, 9)]


def test_clean_edit_cuts_marked_sentences_with_the_pause_after_and_long_pauses():
    words = say("Hi all. Rockstar fixed changes. Nope. | Rockstar fixed bugs. Hey chat. Bye now. | | Done.")
    sentences = split_sentences(words)  # 0 Hi all. 1 Rockstar fixed changes. 2 Nope. 3 Rockstar fixed bugs. 4 Hey chat. 5 Bye now. 6 Done.
    cuts = ground_cuts(
        [Mistake(first=1, last=2, reason="retake", keep=3), Mistake(first=4, last=4, reason="aside"),
         Mistake(first=5, last=5, reason="retake", keep=2)],  # keeps a take it cuts: ignored
        sentences, words, 30,
    )
    by_reason = [(c["reason"], c["start"], c["end"]) for c in cuts]
    r = lambda v: round(v, 3)  # noqa: E731
    # The retake runs from just before "Rockstar" to just before the kept "Rockstar", pause included.
    assert by_reason[0] == ("retake", r(words[2]["s"] - 0.05), r(words[6]["s"] - 0.15))
    assert by_reason[1] == ("ai", r(words[9]["s"] - 0.05), r(words[11]["s"] - 0.05))
    # The 4 s pause before "Done." keeps 0.25 s each side; the end of the video after the last word goes.
    assert by_reason[2] == ("silence", r(words[12]["e"] + 0.25), r(words[13]["s"] - 0.25))
    assert by_reason[3][0] == "silence" and by_reason[3][2] == 30
    assert len(cuts) == 4


def test_clean_edit_also_catches_word_for_word_retakes_the_ai_missed():
    words = say("bumpers falling off cars, bumpers falling off cars too easily.")
    cuts = ground_cuts([], split_sentences(words), words, 0)
    assert [(c["reason"], c["start"]) for c in cuts] == [("retake", 0)]
    texts = "we gotta we gotta max this out".split()
    assert find_retakes(texts, [(k * 0.4, k * 0.4 + 0.3) for k in range(len(texts))]) == [(0, 2)]
    texts = "oh my god oh my god oh my god we did it".split()
    assert find_retakes(texts, [(k * 0.4, k * 0.4 + 0.3) for k in range(len(texts))]) == []


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is not installed")
def test_build_project_for_a_clean_edit_plays_everything_but_the_cuts(tmp_path):
    video = tmp_path / "upload.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x180:rate=30:duration=6",
         "-f", "lavfi", "-i", "sine=duration=6", "-shortest", "-pix_fmt", "yuv420p", str(video)],
        check=True,
    )
    cuts = [{"start": 1.0, "end": 2.0, "reason": "retake"}, {"start": 4.0, "end": 4.5, "reason": "silence"}]
    project_id, asset_id, _ = build_project(str(tmp_path), "me", "Patch notes", video, [], [], cuts)
    document = ProjectDocument.model_validate(read_json(tmp_path / "projects" / project_id / "document.json")["document"])
    assert [(c.start, c.duration, c.offset) for c in document.clips] == [(0, 1, 0), (1, 2, 2), (3, 1.5, 4.5)]
    assert [(c.asset, c.start, c.end, c.reason) for c in document.cuts] == [(asset_id, 1, 2, "retake"), (asset_id, 4, 4.5, "silence")]
    assert document.chapters == []


def test_a_scene_running_over_a_window_end_stays_one_scene():
    scene = lambda start, end, title, score=80: {"start": start, "end": end, "title": title, "score": score}  # noqa: E731
    m = 60
    # The heist starts at 25 min and ends at 34; the second window only sees it from 30.
    joined = join_windows([
        (0, 40 * m, [scene(0, 25 * m, "Driving", 20), scene(25 * m, 34 * m, "Heist"), scene(34 * m, 40 * m, "Shop", 30)]),
        (30 * m, 70 * m, [scene(30 * m, 34 * m, "End of the heist"), scene(34 * m, 45 * m, "Shopping", 30)]),
    ])
    assert [(s["title"], s["start"] // m, s["end"] // m) for s in joined] == [
        ("Driving", 0, 25), ("Heist", 25, 34), ("Shopping", 34, 45)
    ]
    # A scene even longer than the overlap is put together from both windows.
    joined = join_windows([
        (0, 40 * m, [scene(28 * m, 40 * m, "Boss", 70)]),
        (30 * m, 70 * m, [scene(30 * m, 55 * m, "Boss fight", 90), scene(55 * m, 60 * m, "Loot", 50)]),
    ])
    assert [(s["title"], s["start"] // m, s["end"] // m, s["score"]) for s in joined] == [("Boss", 28, 55, 90), ("Loot", 55, 60, 50)]
    # The next window failed: nothing of this one is lost.
    assert len(join_windows([(0, 40 * m, [scene(35 * m, 39 * m, "Late")])])) == 1
