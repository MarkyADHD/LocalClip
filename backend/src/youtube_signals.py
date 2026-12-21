"""What viewers of a YouTube video reacted to: the live chat replay of a past stream, and YouTube's "most replayed" graph.
Both come through yt-dlp and feed the clip selection the way Twitch chat does."""

import json
import logging
import statistics
import tempfile
import time
from pathlib import Path
from typing import Iterable, List, Tuple

from .config import get_config
from .repositories.edit_transaction import TaskCancelled
from .twitch import chat_lines, timestamp_label
from .utils.async_helpers import raise_if_cancelled
from .youtube_utils import _build_info_options, get_youtube_video_id

logger = logging.getLogger(__name__)

# YouTube hands out the replay page by page. A busy, very long stream stops here with the chat it has.
CHAT_SECONDS = 600


def parse_live_chat(lines: Iterable[str]) -> List[Tuple[float, str]]:
    """(second, text) for each viewer message in yt-dlp's live chat file (one JSON action per line)."""
    out = []
    for line in lines:
        try:
            replay = json.loads(line)["replayChatItemAction"]
            at = int(replay["videoOffsetTimeMsec"]) / 1000
            actions = replay["actions"]
        except (ValueError, KeyError, TypeError):  # a half-written last line, or an action that is not a message
            continue
        if at <= 0:  # the waiting room before the stream: hundreds of messages, all at second 0
            continue
        for action in actions:
            item = (action.get("addChatItemAction") or {}).get("item") or {}
            message = item.get("liveChatTextMessageRenderer") or item.get("liveChatPaidMessageRenderer") or {}
            text = ""
            for run in (message.get("message") or {}).get("runs") or []:
                emoji = run.get("emoji") or {}
                # A channel's own emoji has no character, only a name such as :kekw:
                text += run.get("text") or ((emoji.get("shortcuts") or [""])[0] if emoji.get("isCustomEmoji") else emoji.get("emojiId", ""))
            if text:
                out.append((at, text[:200]))
    return out


def replay_peaks(heatmap: List[dict], limit: int = 8) -> List[Tuple[float, float]]:
    """(start, end) of the parts viewers went back to most. The graph is 100 equal slices, 0 to 1; it always starts
    high because everyone sees the beginning, so the opening never counts."""
    marks = [(m["start_time"], m["end_time"], m["value"]) for m in heatmap]
    if len(marks) < 10:
        return []
    usual = statistics.median(value for _, _, value in marks)
    skip = max(3, len(marks) // 25)
    peaks = [
        (value, start, end)
        for i, (start, end, value) in enumerate(marks)
        if i >= skip
        and value >= usual + 0.25
        and value >= marks[i - 1][2]
        and (i + 1 == len(marks) or value > marks[i + 1][2])
    ]
    return sorted((start, end) for _, start, end in sorted(peaks, reverse=True)[:limit])


def _fetch(video_id: str) -> dict:
    """{"heatmap": [...], "messages": [[second, text], ...]}, kept beside the video so a resume doesn't fetch it again."""
    import yt_dlp

    temp_dir = Path(get_config().temp_dir)
    cache = temp_dir / f"{video_id}.viewers.json"
    try:
        return json.loads(cache.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    deadline = time.monotonic() + CHAT_SECONDS

    def stop_when_late(_progress):
        raise_if_cancelled()
        if time.monotonic() > deadline:
            raise yt_dlp.utils.DownloadCancelled("chat replay is taking too long")

    messages: List[Tuple[float, str]] = []
    options = {**_build_info_options(), "ignore_no_formats_error": True, "noprogress": True, "progress_hooks": [stop_when_late]}
    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False)
        chat = next(iter((info.get("subtitles") or {}).get("live_chat") or []), None)
        # A stream still on air has a chat that never ends.
        if chat and chat.get("protocol") == "youtube_live_chat_replay":
            # ignore_cleanup_errors: stopped half-way, yt-dlp may still hold the file open, which Windows won't delete.
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
                try:
                    ydl.dl(str(Path(folder) / "chat.json"), {**chat, "http_headers": info.get("http_headers")}, subtitle=True)
                except TaskCancelled:
                    raise
                except Exception as exc:  # what arrived so far still counts
                    logger.warning("YouTube chat replay stopped early: %s", exc)
                for path in Path(folder).glob("chat.json*"):
                    if path.name in ("chat.json", "chat.json.part"):
                        with path.open(encoding="utf-8") as lines:
                            messages = parse_live_chat(lines)
    found = {"heatmap": info.get("heatmap") or [], "messages": messages}
    try:
        temp_dir.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(found), encoding="utf-8")
    except OSError:
        pass
    return found


def youtube_signal_lines(url: str, duration: float) -> List[str]:
    """Signal lines for the LLM prompt. Any failure just means the AI picks without them."""
    video_id = get_youtube_video_id(url)
    if not video_id or not duration:
        return []
    try:
        found = _fetch(video_id)
        peaks = replay_peaks(found["heatmap"])
        logger.info("YouTube: %s chat messages, %s most replayed parts", len(found["messages"]), len(peaks))
        return chat_lines(found["messages"], duration, "YouTube") + [
            # In a long video a slice is minutes wide: too vague to become a clip by itself (that takes a score of 4).
            f"- [{timestamp_label(a)} - {timestamp_label(b)}] score={4.0 if b - a <= 30 else 3.0}: "
            "most replayed part of the video (viewers went back to watch this again)"
            for a, b in peaks
        ]
    except TaskCancelled:
        raise
    except Exception as exc:
        logger.warning("YouTube viewer signals failed: %s", exc)
        return []
