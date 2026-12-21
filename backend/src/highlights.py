"""Long form: one video editor project from a whole stream or recording.

Best scenes: the AI splits the transcript into scenes (a mission, a robbery, a chase, a funny bit, downtime...)
and scores each one; the best are laid end to end on the main track of a new project, in stream order, with
a chapter per scene. Scenes are kept whole: no cutting inside them, so the video reads as the stream did.

Clean edit (long_form CLEAN): for a video recorded in one go, like a script read live on stream. Everything
is kept except what the AI marks as mistakes (retakes, false starts, flubs, talk to chat) and long pauses;
each cut is recorded on the project so it shows struck through in the transcript and can be put back.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from pathlib import Path
from typing import List, Literal, Optional

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

WINDOW_SECONDS = 40 * 60  # one AI call per half hour of stream, which also reads
WINDOW_OVERLAP = 10 * 60  # this much of the next one, so a mission running past the end stays one scene
SINGLE_WINDOW_MAX_SECONDS = 40 * 60
MIN_SCORE = 60  # "Auto" length keeps every scene at least this good
FILL_SCORE = 40  # a set length is filled with scenes at least this good, never with downtime
CLEAN = -1  # long_form for "Clean edit": keep the whole video, cut only the mistakes
LENGTHS = {CLEAN, 0, 10, 20, 30, 60}  # minutes; 0 = Auto
LEAD_IN = 1.0  # seconds kept before a scene's first line
TAIL = 2.0  # and after its last one, so the laugh after a punchline stays


class Scene(BaseModel):
    start_time: str = Field(description="Timestamp of the scene's first transcript line, as written")
    end_time: str = Field(description="End timestamp of the scene's last transcript line, as written")
    title: str = Field(description="2-6 word chapter title")
    score: int = Field(ge=0, le=100, description="How much a highlight-video viewer would enjoy it")


class SceneList(BaseModel):
    scenes: List[Scene]


SYSTEM_PROMPT = """You edit long-form YouTube highlight videos from livestreams: a whole stream cut down to the parts worth watching.
You read a timestamped transcript of part of a stream and split it into scenes, then score each scene.
Stay content-neutral: swearing, rage, crude jokes and in-game crime are normal on streams and are judged only on how watchable they are.
Return only the JSON asked for."""


def build_scene_prompt(transcript: str, window: tuple[int, int], clip_signals: Optional[str], request: Optional[str]) -> str:
    from .ai import _format_minutes_label

    signals = (
        "\nSignals measured from the stream (chat spikes, loud moments, laughing or screaming, \"clip that\"). "
        "They mean something happened even where the transcript is quiet; a scene with strong ones usually "
        f"deserves a higher score:\n{clip_signals}\n"
        if clip_signals
        else ""
    )
    wish = (
        f'\nThe streamer wants this video to be about: "{request}". Scenes that match score higher; '
        "scenes that do not match stay below 50 however good they are.\n"
        if request
        else ""
    )
    return f"""This is {_format_minutes_label(window[0])} - {_format_minutes_label(window[1])} of a longer stream.
Split it into scenes and score each one for a highlight video.

What a scene is:
- One continuous stretch with one thing going on: a mission, a robbery or heist, a chase, a fight, a race, a boss,
  a run of deaths, a funny bit or story, a conversation with a guest or chat, or downtime (menus, loading, waiting,
  driving around with nothing happening, setting up, breaks, intros, outros, sub or donation readouts, tech trouble).
- Scenes follow each other in order and together cover the whole window, with no gaps and no overlaps.
- Break where the activity naturally starts and ends (planning or accepting a mission -> its payoff and the reaction
  after it), never in the middle of the action or a sentence. A scene is usually 1-15 minutes; keep a mission whole
  even when it is longer.
- When a long stretch is only partly worth watching, split it so the good part is its own scene.
- start_time and end_time are timestamps exactly as written in the transcript lines (start of the first line, end
  of the last line).

Scoring, 0-100: how much a viewer of the highlight video would enjoy it.
- 75+: missions, robberies, chases, fights, clutch wins, big fails, funny moments, huge reactions, banter that lands,
  anything chat went wild for.
- 50-74: decent gameplay with some energy or a good story, worth keeping if the video has room.
- Below 50: downtime as described above, repeated attempts with nothing new, talk that needs the rest of the stream
  to make sense.
- Lines marked "Speaker Other:" are usually the game (cutscenes, NPCs, radio). A cutscene alone is not a highlight,
  but it can set up a mission scene the streamer then plays.
Be honest: most of a stream is not highlight material.
{wish}{signals}
Each scene gets a 2-6 word chapter title in the transcript's language, plain text, naming what happens
("Jewelry store robbery", "Cops chase us into the river"), not a summary of the talk.

Return {{"scenes": [{{"start_time", "end_time", "title", "score"}}, ...]}} in time order.

Transcript:
{transcript}"""


async def pick_scenes(
    transcript: str, clip_signals: Optional[str], request: Optional[str], minutes: int, duration: float
) -> List[dict]:
    """The scenes to keep, in stream order: [{start, end, title, score}] in seconds."""
    from .ai import (
        ANALYSIS_WINDOW_CONCURRENCY,
        _filter_clip_signals_for_window,
        _parse_transcript_lines,
        _run_transcript_analysis,
        _split_llm_name,
        build_agent,
        split_transcript_into_windows,
    )
    from .config import get_config
    from .local_models import ensure_local_server

    config = get_config()
    provider = _split_llm_name(config.llm)[0]
    if provider in {"ollama", "local"}:
        await asyncio.to_thread(ensure_local_server, provider, config.resolve_ollama_base_url(), config.local_llm_base_url)
    agent = build_agent(SceneList, SYSTEM_PROMPT)
    windows = split_transcript_into_windows(transcript, WINDOW_SECONDS, WINDOW_OVERLAP, SINGLE_WINDOW_MAX_SECONDS)
    slots = asyncio.Semaphore(ANALYSIS_WINDOW_CONCURRENCY)

    async def run(window: dict) -> List[Scene]:
        async with slots:
            prompt = build_scene_prompt(
                window["transcript"],
                (window["start"], window["end"]),
                _filter_clip_signals_for_window(clip_signals, window["start"], window["end"]),
                request,
            )
            return (await _run_transcript_analysis(agent, prompt)).output.scenes

    results = await asyncio.gather(*(run(w) for w in windows), return_exceptions=True)
    errors = [r for r in results if isinstance(r, BaseException)]
    for error in errors:
        logger.warning("A long-form scene window failed: %s", error)
    if len(errors) == len(results):
        raise errors[0]
    lines = _parse_transcript_lines(transcript)
    scenes = join_windows(
        [
            (window["start"], window["end"], ground_scenes(result, lines, duration))
            for window, result in zip(windows, results)
            if not isinstance(result, BaseException)
        ]
    )
    logger.info("Long form: the AI found %d scenes in %d windows", len(scenes), len(windows))
    return select_scenes(scenes, minutes)


def ground_scenes(scenes: List[Scene], lines: List[dict], duration: float) -> List[dict]:
    """Seconds, snapped out to whole transcript lines, with a little room before and after."""
    from .ai import _parse_transcript_timestamp_seconds

    grounded = []
    for scene in scenes:
        try:
            start = _parse_transcript_timestamp_seconds(scene.start_time)
            end = _parse_transcript_timestamp_seconds(scene.end_time)
        except ValueError:
            continue
        inside = [line for line in lines if line["end_seconds"] > start and line["start_seconds"] < end]
        if inside:  # never start or end in the middle of a line
            start = min(start, inside[0]["start_seconds"])
            end = max(end, inside[-1]["end_seconds"])
        start, end = max(0.0, start - LEAD_IN), end + TAIL
        if duration:
            end = min(end, duration)
        if end - start >= 10:
            grounded.append({"start": start, "end": end, "title": " ".join(scene.title.split())[:120], "score": scene.score})
    return grounded


def join_windows(windows: List[tuple[float, float, List[dict]]]) -> List[dict]:
    """One scene list from windows (start, end, scenes) that overlap: each scene once, and whole when a window's end cut it."""
    joined: List[dict] = []
    for i, (start, _, scenes) in enumerate(windows):
        scenes = sorted(scenes, key=lambda s: s["start"])
        before = joined[-1] if joined else None
        if before and i and before["end"] > start:  # the scene that was under way when this window began
            cut_short = before["end"] >= windows[i - 1][1] - 5
            rest = []
            for scene in scenes:
                shared = min(scene["end"], before["end"]) - max(scene["start"], before["start"])
                if shared > (scene["end"] - scene["start"]) / 2:
                    continue
                if cut_short and shared > LEAD_IN + TAIL:
                    before.update(end=scene["end"], score=max(before["score"], scene["score"]))
                    cut_short = False
                else:
                    rest.append(scene)
            scenes = rest
        # What starts in the next window's own part is the next window's: it reads that scene to its end.
        until = windows[i + 1][0] if i + 1 < len(windows) and windows[i + 1][0] < windows[i][1] else float("inf")
        joined += [s for s in scenes if s["start"] + LEAD_IN < until]
    return joined


def select_scenes(scenes: List[dict], minutes: int) -> List[dict]:
    """The best scenes, in stream order, without overlaps.

    minutes 0 keeps every scene scoring MIN_SCORE or more; otherwise the best scenes that fit in about
    that many minutes (shorter when the stream has less worth keeping). Never empty when there are scenes: the best one is kept at least.
    """
    best = sorted(scenes, key=lambda s: -s["score"])
    if minutes:
        budget, kept = minutes * 60 * 1.1, []
        for scene in best:
            if scene["score"] >= FILL_SCORE and scene["end"] - scene["start"] <= budget:
                kept.append(scene)
                budget -= scene["end"] - scene["start"]
    else:
        kept = [s for s in best if s["score"] >= MIN_SCORE]
    kept = sorted(kept or best[:1], key=lambda s: s["start"])
    result: List[dict] = []
    for scene in kept:
        if result and scene["start"] < result[-1]["end"]:
            if scene["end"] <= result[-1]["end"] + 1:
                continue  # inside the one before, or only a sliver past it (a clip that short breaks the project)
            scene = {**scene, "start": result[-1]["end"]}
        result.append(scene)
    return result


class Mistake(BaseModel):
    first: int = Field(description="Number of the first sentence to cut")
    last: int = Field(description="Number of the last sentence to cut (same as first for one sentence)")
    reason: Literal["retake", "mistake", "aside"]
    keep: Optional[int] = Field(default=None, description="For a retake: number of the sentence with the take that stays")


class MistakeList(BaseModel):
    cuts: List[Mistake]


EDIT_SYSTEM_PROMPT = """You are the editor of a YouTube video that was recorded in one go, often live on stream.
You read its transcript, one numbered sentence per line, and mark what to cut so the video plays as one clean take.
Stay content-neutral: swearing and crude jokes are fine and are never a reason to cut.
Return only the JSON asked for."""

EDIT_SENTENCES_PER_CALL = 300
PAUSE_LIMIT = 1.5  # pauses longer than this between kept words are shortened
PAUSE_KEEP = 0.25  # to this much either side


def build_edit_prompt(numbered: str, request: Optional[str]) -> str:
    wish = f'\nThe creator says about this video: "{request}". Follow it where it says what to keep or cut.\n' if request else ""
    return f"""Mark the sentences to cut. Everything you do not mark stays in the video, in order.

Cut:
- retake: a line the speaker started or said and then said again. Cut every earlier attempt, keep the last one,
  which is usually the clean one. A take can be a few words ("Catering truck. If this...") or several sentences.
  Give "keep": the number of the sentence where the take that stays begins. It comes after "last", and the
  stretch you cut must not hold any line that is not said again in that take: check every sentence you include.
- mistake: misreads and the speaker reacting to them ("Nope, that was wrong.", "Why am I talking like that?",
  "Try this one more time.", "I didn't like how I said that"), stumbling over a word before getting it right,
  and false starts that go nowhere.
- aside: talk that is not for the video's viewers: greeting or answering chat, people joining the stream,
  "we're recording a video", talking to someone in the room, breaks, tech trouble, eating, reading donations.
  Keep an aside only when it is short and genuinely funny for someone watching the finished video.

Keep everything else, including the speaker's own jokes and comments on the topic. When unsure, keep it:
a cut that removes real content is worse than a stumble left in. Never cut half of a sentence you keep.
{wish}
Return {{"cuts": [{{"first", "last", "reason", "keep"}}, ...]}} where first and last are sentence numbers; one entry per
stretch of sentences to cut, in order. Return {{"cuts": []}} when nothing needs cutting.

Transcript:
{numbered}"""


def project_words(words: List[dict]) -> List[dict]:
    """The clip search's cached words (milliseconds) as the video editor's transcript words (seconds)."""
    return [
        {"s": round(w["start"] / 1000, 3), "e": round(max(w["end"], w["start"] + 10) / 1000, 3), "t": w["text"].strip()}
        for w in words
        if (w.get("text") or "").strip()
    ]


def split_sentences(words: List[dict]) -> List[tuple[int, int]]:
    """(first, last) word index of each sentence: up to . ? ! or ..., a pause of 5 s, or 40 words; a run of
    12+ words without punctuation (Whisper leaves some out) also ends at a pause of 0.5 s, so an aside inside
    it can be cut. Short pauses do not split otherwise: a take read with a breath in the middle must stay one
    sentence, or the AI can cut its first half along with the takes before it."""
    sentences, start = [], 0
    for i, word in enumerate(words):
        gap = words[i + 1]["s"] - word["e"] if i + 1 < len(words) else 0
        end = i + 1 == len(words) or word["t"].endswith((".", "?", "!", "...", "…")) or gap >= 5
        if end or i - start >= 39 or (i - start >= 11 and gap >= 0.5):
            sentences.append((start, i))
            start = i + 1
    return sentences


async def pick_cuts(words: List[dict], duration: float, request: Optional[str]) -> List[dict]:
    """The stretches of the source to cut for a clean edit: [{start, end, reason}] in seconds, in order."""
    from .ai import ANALYSIS_WINDOW_CONCURRENCY, _run_transcript_analysis, _split_llm_name, build_agent
    from .config import get_config
    from .local_models import ensure_local_server

    config = get_config()
    provider = _split_llm_name(config.llm)[0]
    if provider in {"ollama", "local"}:
        await asyncio.to_thread(ensure_local_server, provider, config.resolve_ollama_base_url(), config.local_llm_base_url)
    agent = build_agent(MistakeList, EDIT_SYSTEM_PROMPT)
    sentences = split_sentences(words)
    slots = asyncio.Semaphore(ANALYSIS_WINDOW_CONCURRENCY)

    async def run(first: int) -> List[Mistake]:
        lines = "\n".join(
            f"{n} [{_clock(words[a]['s'])}] " + " ".join(w["t"] for w in words[a : b + 1])
            for n, (a, b) in enumerate(sentences[first : first + EDIT_SENTENCES_PER_CALL], start=first)
        )
        async with slots:
            return (await _run_transcript_analysis(agent, build_edit_prompt(lines, request))).output.cuts

    starts = range(0, len(sentences), EDIT_SENTENCES_PER_CALL)
    results = await asyncio.gather(*(run(first) for first in starts), return_exceptions=True)
    errors = [r for r in results if isinstance(r, BaseException)]
    for error in errors:
        logger.warning("A clean edit window failed: %s", error)
    if results and len(errors) == len(results):
        raise errors[0]
    marks = [m for result in results if not isinstance(result, BaseException) for m in result]
    cuts = ground_cuts(marks, sentences, words, duration)
    logger.debug("Clean edit marks: %s", [(m.first, m.last, m.reason) for m in marks])
    logger.info("Clean edit: %d sentences, %d cuts from the AI, %d with pauses", len(sentences), len(marks), len(cuts))
    return cuts


def _clock(seconds: float) -> str:
    minutes, rest = divmod(int(seconds), 60)
    return f"{minutes:02d}:{rest:02d}"


def ground_cuts(marks: List[Mistake], sentences: List[tuple[int, int]], words: List[dict], duration: float) -> List[dict]:
    """Seconds to cut: each marked stretch from just before its first word to just before the next kept word
    (so the pause after a mistake goes with it), plus long pauses between kept words. Merged, in order."""
    cut = [False] * len(words)
    reason = [""] * len(words)
    for mark in marks:
        if not 0 <= mark.first <= mark.last < len(sentences):
            continue
        if mark.reason == "retake" and mark.keep is not None and mark.keep <= mark.last:
            continue  # the take it keeps would be cut too: the AI lost track, leave the stretch alone
        for i in range(sentences[mark.first][0], sentences[mark.last][1] + 1):
            cut[i], reason[i] = True, reason[i] or ("retake" if mark.reason == "retake" else "ai")
    # Lines said again word for word that the AI let through, found on what is left (findRetakes in the editor).
    kept_index = [i for i, c in enumerate(cut) if not c]
    for first, keep in find_retakes([words[i]["t"] for i in kept_index], [(words[i]["s"], words[i]["e"]) for i in kept_index]):
        for k in range(first, keep):
            cut[kept_index[k]], reason[kept_index[k]] = True, "retake"
    pad = lambda gap: min(0.15, max(0.0, gap / 2))  # noqa: E731
    ranges: List[dict] = []
    i = 0
    while i < len(words):
        if not cut[i]:
            i += 1
            continue
        j = i
        while j + 1 < len(words) and cut[j + 1]:
            j += 1
        before = words[i - 1]["e"] if i else 0.0
        start = words[i]["s"] - pad(words[i]["s"] - before)
        end = words[j + 1]["s"] - pad(words[j + 1]["s"] - words[j]["e"]) if j + 1 < len(words) else max(words[j]["e"] + 0.15, duration or 0)
        ranges.append({"start": start, "end": end, "reason": reason[i]})
        i = j + 1
    # Long pauses between kept words, and before the first and after the last one.
    kept = [w for w, c in zip(words, cut) if not c]
    edges = [(0.0, kept[0]["s"])] if kept else []
    edges += [(a["e"], b["s"]) for a, b in zip(kept, kept[1:])]
    if kept and duration:
        edges.append((kept[-1]["e"], duration))
    for a, b in edges:
        if b - a > PAUSE_LIMIT:
            ranges.append({"start": a + (PAUSE_KEEP if a else 0), "end": b - PAUSE_KEEP if b < duration or not duration else b, "reason": "silence"})
    ranges.sort(key=lambda r: r["start"])
    merged: List[dict] = []
    for r in ranges:
        r = {**r, "start": round(max(0.0, r["start"]), 3), "end": round(min(r["end"], duration) if duration else r["end"], 3)}
        if r["end"] - r["start"] < 0.05:
            continue
        if merged and r["start"] <= merged[-1]["end"] + 0.1:  # a sliver left between two cuts goes too
            merged[-1]["end"] = max(merged[-1]["end"], r["end"])
            if merged[-1]["reason"] == "silence":
                merged[-1]["reason"] = r["reason"]
        else:
            merged.append(r)
    return merged


def _lcs(a: List[str], b: List[str]) -> int:
    row = [0] * (len(b) + 1)
    for x in a:
        nxt = [0]
        for k, y in enumerate(b):
            nxt.append(row[k] + 1 if x == y else max(row[k + 1], nxt[k]))
        row = nxt
    return row[-1]


def _chant(tokens: List[str]) -> bool:
    return any(
        len(tokens) % p == 0 and all(t == tokens[k - p] for k, t in enumerate(tokens) if k >= p)
        for p in range(1, len(tokens) // 2 + 1)
    )


def find_retakes(texts: List[str], times: List[tuple[float, float]]) -> List[tuple[int, int]]:
    """(first, keep) word indexes of lines said again: words first..keep-1 are earlier takes. The same rules as
    findRetakes in frontend/src/lib/project/document.ts (keep the two in step): a restart within 30 s, no pause
    over 5 s, the same opening 2+ words, 70% of the take repeated in order; short repeats said whole on purpose
    ("Let's go. Let's go.") and chants are left alone."""
    tokens = ["".join(ch for ch in t.lower() if ch.isalnum() or ch in "' ").strip() for t in texts]
    found: List[list] = []
    i = 0
    while i < len(tokens):
        keep, nxt = -1, i + 1
        j = i + 1
        while j < len(tokens) and j - i <= 40 and times[j][0] - times[i][0] <= 30:
            if times[j][0] - times[j - 1][1] > 5:
                break
            if tokens[i] and tokens[j] == tokens[i]:
                m = 0
                while i + m < j and j + m < len(tokens) and tokens[i + m] == tokens[j + m]:
                    m += 1
                take = tokens[i:j]
                if m >= 2 and len(set(tokens[i : i + m])) >= 2 and _lcs(take, tokens[j : j + len(take) + 2]) >= 0.7 * len(take):
                    end = j
                    while m == len(take) and tokens[end : end + len(take)] == take:
                        end += len(take)
                    if _chant(take) or end - i >= 3 * len(take) or (m == len(take) and m <= 4 and texts[j - 1].endswith((".", "!", "?"))):
                        nxt = end - len(take)
                    else:
                        keep = j
                    break
            j += 1
        if keep < 0:
            i = nxt
            continue
        if found and found[-1][1] == i:
            found[-1][1] = keep
        else:
            found.append([i, keep])
        i = keep
    return [(a, b) for a, b in found]


def _keep_copy(video: Path, folder: Path) -> Path:
    """A second name for the stream inside the project, so the 3-day clean-up or "Delete full video"
    cannot take it out from under the edit. No space is used; falls back to the file itself."""
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"stream{video.suffix}"
    try:
        os.link(video, target)
        return target
    except OSError as error:
        logger.warning("Could not link the stream into the project (%s); using it in place", error)
        return video


def build_project(
    temp_dir: str, user_id: str, name: str, video: Path, words: List[dict], scenes: List[dict], cuts: Optional[List[dict]] = None
) -> tuple[str, str, Path]:
    """Writes a project with the stream as its one asset and the scenes on the main track; returns
    (project id, asset id, the stream file it uses). The asset still needs its preview files (prepare_asset).
    With `cuts` (a clean edit), `scenes` is ignored: the whole source plays minus the cuts, which are recorded."""
    from .editor_document import atomic_json
    from .project_document import Chapter, Clip, Cut, ProjectDocument, asset_dir, new_document, project_dir
    from .services.project_service import probe

    project_id = uuid.uuid4().hex
    directory = project_dir(temp_dir, project_id)
    (directory / "exports").mkdir(parents=True)
    asset_id = uuid.uuid4().hex[:12]
    folder = asset_dir(directory, asset_id)
    folder.mkdir(parents=True)
    source = _keep_copy(video, directory / "uploads")
    # The words the clip search already transcribed, so Whisper does not run over the stream again.
    atomic_json(folder / "transcript.json", {"language": None, "words": project_words(words)})
    atomic_json(folder / "meta.json", {"id": asset_id, "name": name[:200], "status": "preparing", "progress": 0, "kind": "video", "path": str(source)})

    info = probe(str(source))
    document = new_document()
    if info.get("width") and info.get("height"):  # like the editor: the first video sets the frame
        document.width = min(3840, round(info["width"] / 2) * 2)
        document.height = min(3840, round(info["height"] / 2) * 2)
        document.fps = min(60, max(1, round(info["fps"] * 1000) / 1000))
    document.captions.enabled = False  # a long video goes up with YouTube's own captions, not burned-in ones
    document.title = name[:200]
    if cuts is not None:
        duration = info.get("duration") or 0
        scenes, start = [], 0.0
        for cut in cuts:
            if cut["start"] - start >= 0.05:
                scenes.append({"start": start, "end": cut["start"], "title": ""})
            start = cut["end"]
        if duration - start >= 0.05:
            scenes.append({"start": start, "end": duration, "title": ""})
        document.cuts = [Cut(asset=asset_id, start=c["start"], end=c["end"], reason=c["reason"]) for c in cuts]
    at = 0.0
    for index, scene in enumerate(scenes):
        length = round(scene["end"] - scene["start"], 3)
        document.clips.append(Clip(id=f"scene{index}", track="v1", start=round(at, 3), duration=length, asset=asset_id, offset=round(scene["start"], 3)))
        if cuts is None:
            document.chapters.append(Chapter(time=round(at, 3), title=scene["title"] or f"Part {index + 1}"))
        at += length
    document = ProjectDocument.model_validate(document.model_dump())
    atomic_json(directory / "document.json", {"revision": 0, "document": document.model_dump()})
    # Written last: a project shows up in the list only once it is complete.
    atomic_json(directory / "project.json", {"id": project_id, "user_id": user_id, "name": name[:120] or "Highlights", "created_at": time.time()})
    return project_id, asset_id, source
