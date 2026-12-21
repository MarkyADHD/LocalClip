"""The chat replay of a Kick VOD, through the public address kick.com itself uses (no login). It feeds the clip selection
the way Twitch chat does."""

import contextvars
import json
import logging
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import List, Tuple

from .config import get_config
from .repositories.edit_transaction import TaskCancelled
from .twitch import _ydl_opts, chat_lines, get_stream_source, is_stream_clip, keep_chat, kept_chat
from .utils.async_helpers import raise_if_cancelled

logger = logging.getLogger(__name__)

# A page is 25 messages and takes about half a second. A busy, very long stream stops here with the chat it has.
CHAT_SECONDS = 600
PART_SECONDS = 900  # the stream is fetched in parts this long, WORKERS at a time
WORKERS = 4


def _part(get_page, start: float, end: float, deadline: float) -> dict:
    """{message id: (unix second, text)} from start up to end. A page holds the messages before its cursor
    (unix microseconds), newest first, and the cursor of the page before it."""
    found, cursor = {}, int(end * 1e6)
    while cursor > start * 1e6 and time.monotonic() < deadline:
        for attempt in range(3):
            raise_if_cancelled()
            try:
                data = get_page(cursor)["data"]
                break
            except Exception:
                if attempt == 2:
                    raise
                time.sleep(2 * (attempt + 1))
        for message in data.get("messages") or []:
            at = datetime.fromisoformat(message["created_at"].replace("Z", "+00:00")).timestamp()
            if start <= at < end:
                text = re.sub(r"\[emote:\d+:([^\]]*)\]", r"\1 ", message.get("content") or "")
                found[message["id"]] = (at, text[:200])
        before = int(data.get("cursor") or 0)
        if not data.get("messages") or before >= cursor:
            break
        cursor = before
    return found


def fetch_kick_chat(url: str, duration: float) -> List[Tuple[float, str]]:
    """(second, text) for each chat message, kept beside the VOD like Twitch's."""
    import yt_dlp
    from yt_dlp.networking import Request
    from yt_dlp.networking.impersonate import ImpersonateTarget

    video_id = get_stream_source(url)[1]
    cache = Path(get_config().temp_dir) / "kick" / f"{video_id}.chat.json"
    kept = kept_chat(cache, duration)
    if kept is not None:
        return kept
    with yt_dlp.YoutubeDL(_ydl_opts(ignore_no_formats_error=True)) as ydl:
        info = ydl.extract_info(url, download=False)
        # Kick lists only a channel's latest VODs with their start, but the id (a version 7 UUID) opens with the same time.
        start = info.get("timestamp")
        if not start:
            vod = uuid.UUID(video_id)
            if vod.version != 7:
                raise ValueError("Kick doesn't say when this stream started")
            start = (vod.int >> 80) / 1000

        def get_page(cursor: int) -> dict:
            page = f"https://kick.com/api/v2/channels/{int(info['channel_id'])}/messages?cursor={cursor}"
            # Kick turns away anything that doesn't look like a browser.
            with ydl.urlopen(Request(page, extensions={"impersonate": ImpersonateTarget()})) as response:
                return json.loads(response.read())

        deadline = time.monotonic() + CHAT_SECONDS
        found = {}
        with ThreadPoolExecutor(WORKERS) as pool:
            # copy_context: Cancel reaches the threads too.
            parts = [
                pool.submit(contextvars.copy_context().run, _part, get_page, start + at,
                            start + min(at + PART_SECONDS, duration + 15), deadline)
                for at in range(0, int(duration) + 1, PART_SECONDS)
            ]
            try:
                for part in parts:
                    found.update(part.result())
            except BaseException:
                pool.shutdown(wait=False, cancel_futures=True)
                raise
    if time.monotonic() >= deadline:
        logger.warning("Kick chat replay stopped after %s s with %s messages", CHAT_SECONDS, len(found))
    messages = sorted((at - start, text) for at, text in found.values())
    keep_chat(cache, duration, messages)
    return messages


def kick_signal_lines(url: str, duration: float) -> List[str]:
    """Signal lines for the LLM prompt. Any failure just means the AI picks without them."""
    if not duration or is_stream_clip(url) or not get_stream_source(url):
        return []
    try:
        return chat_lines(fetch_kick_chat(url, duration), duration, "Kick")
    except TaskCancelled:
        raise
    except Exception as exc:
        logger.warning("Kick chat fetch failed: %s", exc)
        return []
