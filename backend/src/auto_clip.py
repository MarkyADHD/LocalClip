"""Auto-clip: when a stream of the logged-in Twitch user ends, clip its VOD without pasting a link.

Off by default (My Twitch > "Clip my new streams"). It runs in the backend while LocalClip is open; a stream that ended
while it was closed is picked up at the next start. One generation at a time, never beside another one.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Optional

from sqlalchemy import text

from . import twitch
from .config import get_config

logger = logging.getLogger(__name__)

CHECK_EVERY = 300  # seconds
MIN_SECONDS = 300  # a shorter VOD is a test stream or a dropped connection
LONGEST_STREAM = timedelta(hours=48)  # Twitch's own limit


def _file() -> Path:
    return Path(get_config().temp_dir) / "auto_clip.json"


def load() -> dict:
    try:
        state = json.loads(_file().read_text())
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(**changes) -> None:
    path = _file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({**load(), **changes}))


def vod_seconds(duration: str) -> int:
    """Twitch's "3h8m33s" in seconds."""
    return sum(int(n) * {"h": 3600, "m": 60, "s": 1}[unit] for n, unit in re.findall(r"(\d+)([hms])", duration or ""))


def finished_streams(vods: List[dict], live_stream_id: Optional[str]) -> List[dict]:
    """Past broadcasts that are complete: not the one on air, whose VOD already exists and is still growing."""
    return [v for v in vods if v["type"] == "archive" and not (live_stream_id and v.get("stream_id") == live_stream_id)]


def new_streams(vods: List[dict], state: dict) -> List[dict]:
    """The finished streams still to clip, newest first. ``seen`` holds the ones from before the switch was turned on
    and the ones already queued; the date keeps an older VOD that moves up the list later from counting as new."""
    since = datetime.fromisoformat(state["since"]) - LONGEST_STREAM
    return [
        v for v in vods
        if v["id"] not in state["seen"]
        and vod_seconds(v["duration"]) >= MIN_SECONDS
        and datetime.fromisoformat(v["created_at"].replace("Z", "+00:00")) >= since
    ]


async def _finished_streams() -> Optional[List[dict]]:
    """None when not logged in to Twitch."""
    # Before the list: a stream that ends in between is on the list as finished, never as half a VOD.
    live = await twitch.live_stream_id()
    listing = await twitch.list_my_vods()
    return finished_streams(listing["vods"], live) if listing["logged_in"] else None


async def set_enabled(enabled: bool, user_id: str) -> None:
    if not enabled:
        _save(enabled=False)
        return
    vods = await _finished_streams()
    if vods is None:
        raise twitch.TwitchLoginError("Log in with Twitch first")
    _save(enabled=True, user_id=user_id, since=datetime.now(timezone.utc).isoformat(), seen=[v["id"] for v in vods])


async def _last_look(db, user_id: str) -> dict:
    """The options of the user's last clips, as a create-task request. Their clip request was about that video, so it stays."""
    row = (await db.execute(text(
        "SELECT font_family, font_size, font_color, caption_template, include_broll, processing_mode, source_metadata"
        " FROM tasks WHERE user_id = :user_id AND source_metadata->>'long_form' IS NULL AND source_metadata ? 'output_format'"
        " ORDER BY created_at DESC LIMIT 1"
    ), {"user_id": user_id})).mappings().first()
    if not row:
        return {"output_format": "facecam_top"}  # the home screen's default
    meta = row["source_metadata"]
    return {
        "font_options": {key: row[key] for key in ("font_family", "font_size", "font_color")},
        "caption_template": row["caption_template"],
        "include_broll": row["include_broll"],
        "processing_mode": row["processing_mode"],
        **{key: meta[key] for key in (
            "output_format", "add_subtitles", "cut_long_pauses", "pause_threshold_ms", "remove_filler_words", "filtered_words",
        ) if key in meta},
    }


async def check(queue_adapter) -> Optional[str]:
    """Queue the newest finished stream that has not been clipped. Returns its task id, or None when there is nothing to do."""
    from .api.routes.tasks import queue_new_task
    from .database import AsyncSessionLocal

    state = load()
    if not state.get("enabled"):
        return None
    async with AsyncSessionLocal() as db:
        # A task queued for a day lost its job when LocalClip closed; it must not hold this up for good.
        busy = await db.execute(text(
            "SELECT 1 FROM tasks WHERE status = 'processing'"
            " OR (status = 'queued' AND updated_at > NOW() - INTERVAL '1 day') LIMIT 1"
        ))
        if busy.first():
            return None
        for vod in new_streams(await _finished_streams() or [], state):
            if not load().get("enabled"):  # turned off while Twitch was answering
                return None
            clipped_by_hand = await db.execute(
                text("SELECT 1 FROM sources WHERE url ~ :link LIMIT 1"), {"link": rf"twitch\.tv/.*videos?/{vod['id']}(\D|$)"}
            )
            result = None
            if not clipped_by_hand.first():
                look = await _last_look(db, state["user_id"])
                result = await queue_new_task(
                    {**look, "source": {"url": vod["url"], "title": vod["title"]}}, state["user_id"], db, queue_adapter
                )
            # After queueing, so a stream that could not be queued is tried again. One that fails later is not:
            # it shows its error in the library once instead of coming back every 5 minutes.
            _save(seen=[*load()["seen"], vod["id"]])
            if not result:
                continue
            logger.info("Auto-clip queued VOD %s as task %s", vod["id"], result["task_id"])
            return result["task_id"]
    return None


async def watch(queue_adapter) -> None:
    """Runs as long as the backend does. A failed check (offline, Twitch down) waits for the next one."""
    while True:
        try:
            await check(queue_adapter)
        except Exception as exc:
            logger.warning("Auto-clip check failed: %r", exc)
        await asyncio.sleep(CHECK_EVERY)
