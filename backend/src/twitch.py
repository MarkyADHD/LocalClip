"""Twitch and Kick VODs and clips: download with yt-dlp, and Twitch chat replay as a clip signal."""

import asyncio
import contextlib
import json
import logging
import re
import statistics
import subprocess
import tempfile
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional, Tuple

import httpx
import numpy as np

from .config import get_config
from .downloads import download_stream, plain_error
from .repositories.edit_transaction import TaskCancelled
from .utils.async_helpers import raise_if_cancelled
from .media.timeline import spike_spans

logger = logging.getLogger(__name__)

SIGNAL_CANDIDATES_PER_HOUR = 2  # big signals no AI pick covers that the rerank also judges (ai.py)

TWITCH_VOD = re.compile(r"^https?://(?:www\.|m\.)?twitch\.tv/(?:[^/]+/)?videos?/(\d+)", re.I)
CHAT_EMOTES = re.compile(r"\b(LUL|KEKW|OMEGALUL|LMAO+|LOL+|Pog\w*|POGGERS|W+|L+|clip|monkaS|ICANT|Clap|EZ)\b|\?{2,}|(?-i:\b[a-z\d]+(?:KEKW|LULW?|OMEGALUL|Pog\w*)\b)|[😂🤣💀😭]+", re.I)


TWITCH_CLIP = re.compile(
    r"^https?://(?:clips\.twitch\.tv/(?:embed\?(?:[^#]*&)?clip=)?|(?:(?:www|go|m)\.)?twitch\.tv/(?:[^/]+/)?clip/)([\w-]+)",
    re.I,
)
KICK_CLIP = re.compile(r"^https?://(?:www\.)?kick\.com/[\w-]+(?:/clips/|/?\?(?:[^#]+&)?clip=)(clip_[\w-]+)", re.I)

# (site, pattern capturing the id). The id names the cached file, so every pattern keeps it to [\w-].
STREAM_SOURCES = (
    ("twitch", TWITCH_VOD),
    ("twitch", TWITCH_CLIP),
    ("kick", re.compile(r"^https?://(?:www\.)?kick\.com/[\w-]+/videos/([\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12})", re.I)),
    ("kick", KICK_CLIP),
)


def get_twitch_video_id(url: str) -> Optional[str]:
    """Numeric id of a Twitch VOD (the only kind with a chat replay)."""
    match = TWITCH_VOD.match((url or "").strip())
    return match.group(1) if match else None


def get_stream_source(url: str) -> Optional[Tuple[str, str]]:
    """(site, id) for a Twitch or Kick VOD or clip link, else None."""
    for site, pattern in STREAM_SOURCES:
        match = pattern.match((url or "").strip())
        if match:
            return site, match.group(1)
    return None


def is_stream_clip(url: str) -> bool:
    """A Twitch or Kick clip link (not a whole VOD): it is imported whole, without the AI search."""
    url = (url or "").strip()
    return bool(TWITCH_CLIP.match(url) or KICK_CLIP.match(url))


def _ydl_opts(**extra):
    return {"quiet": True, "no_warnings": True, "noprogress": True, **extra}


def get_twitch_title(url: str) -> str:
    import yt_dlp

    try:
        with yt_dlp.YoutubeDL(_ydl_opts()) as ydl:
            return ydl.extract_info(url, download=False).get("title") or "Stream VOD"
    except Exception as exc:
        logger.warning("Stream title lookup failed: %s", exc)
        return "Stream VOD"


def download_stream_video(url: str) -> Path:
    """Download a Twitch/Kick VOD or clip at its best quality (Source). Kept until its generation or the full video is deleted
    (or SOURCE_KEEP_DAYS pass), so a retry or "+30s" doesn't re-download hours of video."""
    import yt_dlp

    from .clip_editor import _ffprobe_duration

    source = get_stream_source(url)
    if not source:
        raise ValueError("Not a Twitch or Kick VOD or clip link")
    site, video_id = source
    out_dir = Path(get_config().temp_dir) / site
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"{video_id}.mp4"
    if target.exists() and target.stat().st_size > 0:
        return target
    try:
        expected = download_stream(url, **_ydl_opts(
            format="b/bv*+ba",
            outtmpl=str(out_dir / f"{video_id}.%(ext)s"),
            merge_output_format="mp4",
        ))
    except yt_dlp.utils.DownloadError as exc:
        raise RuntimeError(plain_error(exc)) from exc
    finally:
        # Cancelled or failed: ffmpeg can't carry on from a partial file, and it can be many GB.
        for part in out_dir.glob(f"{video_id}.*part"):
            with contextlib.suppress(OSError):
                part.unlink()
    if not target.exists():
        raise RuntimeError("Download finished but no MP4 was written")
    # When the connection drops for good, ffmpeg skips every segment left and still says it worked: that half VOD
    # would be kept and clipped as if it were the whole stream.
    got = _ffprobe_duration(target)
    if got < expected * 0.98 - 30:
        target.unlink()
        raise RuntimeError(
            f"Only {got / 60:.0f} of {expected / 60:.0f} minutes downloaded before the connection dropped. "
            "Check your internet connection, then press Resume."
        )
    return target


def kept_chat(cache: Path, duration: float) -> Optional[List[Tuple[float, str]]]:
    """The chat ``keep_chat`` saved, unless the VOD has grown since."""
    try:
        kept = json.loads(cache.read_text(encoding="utf-8"))
        if kept["duration"] >= duration - 60:
            return [tuple(m) for m in kept["messages"]]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def keep_chat(cache: Path, duration: float, messages: List[Tuple[float, str]]) -> None:
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({"duration": duration, "messages": messages}), encoding="utf-8")
    except OSError:
        pass


def fetch_chat(video_id: str, duration: float) -> List[Tuple[float, str]]:
    """Chat replay through Twitch's public web GQL (what twitch.tv uses; no login).
    Pages by time offset because cursor paging needs an integrity token.
    Kept beside the VOD (a few minutes to fetch for a long stream), so a resume or Find more doesn't fetch it again;
    a VOD that has grown since (still live then) is fetched again."""
    cache = Path(get_config().temp_dir) / "twitch" / f"{video_id}.chat.json"
    kept = kept_chat(cache, duration)
    if kept is not None:
        return kept
    out, seen, at = [], set(), 0.0
    while at <= duration:
        raise_if_cancelled()
        query = (
            f'query{{video(id:"{video_id}"){{comments(contentOffsetSeconds:{int(at)})'
            "{edges{node{id contentOffsetSeconds message{fragments{text}}}}}}}"
        )
        req = urllib.request.Request(
            "https://gql.twitch.tv/gql",
            data=json.dumps({"query": query}).encode(),
            headers={"Client-ID": "kimne78kx3ncx6brgo4mv6wki5h1ko", "Content-Type": "application/json"},
        )
        # A long stream takes thousands of pages: one dropped request used to throw all of its chat away.
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=30) as response:
                    data = json.loads(response.read())
                if data.get("errors"):
                    raise RuntimeError("Twitch chat: " + "; ".join(str(e.get("message")) for e in data["errors"]))
                break
            except (OSError, ValueError, RuntimeError):
                if attempt == 2:
                    raise
                time.sleep(2 * (attempt + 1))
        edges = ((((data.get("data") or {}).get("video") or {}).get("comments")) or {}).get("edges") or []
        if not edges:
            break
        last = at
        for edge in edges:
            node = edge.get("node") or {}
            offset = float(node.get("contentOffsetSeconds") or 0)
            last = max(last, offset)
            if node.get("id") in seen:
                continue
            seen.add(node.get("id"))
            text = "".join(f.get("text", "") for f in (node.get("message") or {}).get("fragments") or [])
            out.append((offset, text[:200]))
        at = last if last > at else at + 1
    keep_chat(cache, duration, out)
    return out


def chat_spikes(messages, duration: float, lag: float = 8.0, window: int = 300, z: float = 2.5):
    """[start, end, strength] where chat exploded: messages + emote bursts per second, smoothed, compared with a
    rolling 5-min median. Shifted back ~8 s because chat reacts after the moment."""
    n = int(duration) + 1
    rate = [0.0] * n
    for t, text in messages:
        i = int(t - lag)
        if 0 <= i < n:
            rate[i] += 1 + 2 * len(CHAT_EMOTES.findall(text))
    smooth = [sum(rate[max(0, i - 2):i + 3]) / 5 for i in range(n)]
    spikes = []
    for a, b in spike_spans(smooth, window=window, z=z, floor=0.5, min_value=1):
        start, end = int(a), int(b)
        usual = statistics.median(smooth[max(0, start - window // 2):end + window // 2])
        # Per square root: a chat of 10 messages a second wobbles by a few on its own, a chat of 1 doesn't.
        spikes.append([a, b, (max(smooth[start:end]) - usual) / (usual + 1) ** 0.5])
    return spikes


def quiet_chat_bursts(messages, gap: float = 20.0, before: float = 20.0):
    """For a slow chat, where ``chat_spikes`` never fires: (start, end, quotes) for each run of
    messages at most ``gap`` seconds apart that is 3 messages, or fewer with a reaction emote.
    The span starts ``before`` seconds ahead of the first message, where the moment was."""
    bursts, run = [], []
    for message in sorted(messages) + [(float("inf"), "")]:
        if run and message[0] - run[-1][0] > gap:
            if sum(1 + 2 * len(CHAT_EMOTES.findall(text)) for _, text in run) >= 3:
                quotes = [re.sub(r"[^\w ?!']", "", text)[:40].strip() for _, text in run[:3]]
                bursts.append((max(0.0, run[0][0] - before), run[-1][0], [q for q in quotes if q]))
            run = []
        run.append(message)
    return bursts


def timestamp_label(seconds: float) -> str:
    """Same format as transcript timestamps (MM:SS, or HH:MM:SS past an hour)."""
    s = max(0, int(seconds))
    return f"{s // 3600:02d}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60:02d}:{s % 60:02d}"


def chat_signal_lines(url: str, duration: float) -> List[str]:
    """Signal lines for the LLM prompt. Any failure (Twitch changed GQL, chat disabled) just means no chat hints."""
    video_id = get_twitch_video_id(url)
    if not video_id or not duration:
        return []
    try:
        messages = fetch_chat(video_id, duration)
    except TaskCancelled:
        raise
    except Exception as exc:
        logger.warning("Twitch chat fetch failed: %s", exc)
        return []
    return chat_lines(messages, duration, "Twitch")


def chat_lines(messages, duration: float, site: str) -> List[str]:
    """Signal lines for the moments viewers reacted to, from (second, text) chat messages."""
    # A stream opens with everyone saying hello, which is the biggest spike of a calm chat and never a clip.
    opening = 120 if duration > 3600 else 0
    spans = [spike for spike in chat_spikes(messages, duration) if spike[0] >= opening]
    # A busy chat has dozens of spikes. Marking the biggest tells the AI which ones matter.
    most = max(3, round(duration / 3600 * SIGNAL_CANDIDATES_PER_HOUR))
    big = {a for a, _, _ in sorted(spans, key=lambda spike: -spike[2])[:most]} if len(spans) > most else set()
    # Under a message every 20 s a spike is impossible, so a few viewers reacting together counts.
    bursts = quiet_chat_bursts(messages) if len(messages) < duration / 20 else []
    logger.info("%s chat: %s messages, %s spikes, %s small bursts", site, len(messages), len(spans), len(bursts))
    return [
        f"- [{timestamp_label(a)} - {timestamp_label(b)}] score={5.0 if a in big else 4.0}: {site} chat exploded here "
        f"({'one of the biggest reactions of the stream' if a in big else 'viewers reacted to this moment'})"
        for a, b, _ in spans
    ] + [
        f"- [{timestamp_label(a)} - {timestamp_label(b)}] score=3.0: viewers reacted in chat (quiet chat, so this stands out); "
        f"they wrote: {' / '.join(quotes)}"
        for a, b, quotes in bursts
    ]


# --- "Log in with Twitch": device code login (no client secret) and the user's own videos ---

TWITCH_ID = "https://id.twitch.tv/oauth2"
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
CLIP_SCOPES = "channel:manage:clips editor:manage:clips"
_pending_login: dict = {}  # the device code being approved; one login at a time is enough for a one-user app


class TwitchLoginError(Exception):
    pass


def _auth_file() -> Path:
    return Path(get_config().temp_dir) / "twitch_login.json"


def _client_id() -> str:
    client_id = get_config().twitch_client_id
    if not client_id:
        raise TwitchLoginError("Twitch login is not set up: TWITCH_CLIENT_ID is missing")
    return client_id


def _load_auth() -> Optional[dict]:
    try:
        return json.loads(_auth_file().read_text())
    except (OSError, ValueError):
        return None


def _save_auth(auth: dict) -> None:
    from .editor_document import atomic_json

    atomic_json(_auth_file(), auth)  # the backend and the worker both read it


async def _oauth(path: str, **form) -> httpx.Response:
    async with httpx.AsyncClient(timeout=15) as client:
        return await client.post(f"{TWITCH_ID}/{path}", data={"client_id": _client_id(), **form})


async def _helix(auth: dict, path: str, method: str = "GET", **params) -> httpx.Response:
    async with httpx.AsyncClient(timeout=15) as client:
        return await client.request(
            method,
            f"https://api.twitch.tv/helix/{path}",
            params=params,
            headers={"Client-Id": _client_id(), "Authorization": f"Bearer {auth['access_token']}"},
        )


async def start_twitch_login() -> dict:
    """Ask Twitch for a device code; the user approves it at the returned link."""
    # Public videos need no scopes; "Clip on Twitch" needs one of these (own channel, or a channel you edit).
    response = await _oauth("device", scopes=CLIP_SCOPES)
    if response.status_code != 200:
        raise TwitchLoginError(f"Twitch refused the login request: {response.text[:200]}")
    data = response.json()
    _pending_login.clear()
    _pending_login.update(device_code=data["device_code"])
    return {
        "user_code": data["user_code"],
        "verification_uri": data["verification_uri"],
        "interval": data.get("interval", 5),
        "expires_in": data.get("expires_in", 1800),
    }


async def poll_twitch_login() -> bool:
    """True once the user has approved the code (tokens saved), False while still waiting."""
    device_code = _pending_login.get("device_code")
    if not device_code:
        raise TwitchLoginError("No Twitch login in progress")
    response = await _oauth("token", scopes=CLIP_SCOPES, device_code=device_code, grant_type=DEVICE_GRANT)
    if response.status_code != 200:
        message = str(response.json().get("message", "")) if response.content else ""
        if "pending" in message or "slow_down" in message:
            return False
        _pending_login.clear()
        raise TwitchLoginError(f"Twitch login failed: {message or response.status_code}")
    tokens = response.json()
    auth = {"access_token": tokens["access_token"], "refresh_token": tokens.get("refresh_token"),
            "scopes": tokens.get("scope") or []}
    users = (await _helix(auth, "users")).json().get("data") or []
    if not users:
        raise TwitchLoginError("Twitch login worked but the account could not be read")
    auth.update(user_id=users[0]["id"], name=users[0].get("display_name") or users[0]["login"])
    _save_auth(auth)
    _pending_login.clear()
    return True


async def _refresh(auth: dict) -> Optional[dict]:
    if not auth.get("refresh_token"):
        return None
    response = await _oauth("token", grant_type="refresh_token", refresh_token=auth["refresh_token"])
    if response.status_code in (400, 401):
        # A refresh token works once, and the backend and the worker both refresh. The other one may have just
        # used it: wait for the login it saves before deciding this one is revoked or expired (log in again).
        for _ in range(4):
            saved = _load_auth()
            if saved and saved.get("refresh_token") != auth["refresh_token"]:
                auth.update(saved)
                return auth
            await asyncio.sleep(0.5)
        return None
    if response.status_code != 200:  # Twitch having a bad minute is no reason to throw the login away
        raise httpx.HTTPError(f"Twitch login refresh failed ({response.status_code})")
    tokens = response.json()
    # Public-client refresh tokens are single use: keep the new one.
    auth.update(access_token=tokens["access_token"], refresh_token=tokens.get("refresh_token"))
    _save_auth(auth)
    return auth


def vod_summary(video: dict) -> dict:
    return {
        "id": video["id"],
        "title": video.get("title") or "Untitled stream",
        "url": video.get("url") or f"https://www.twitch.tv/videos/{video['id']}",
        # Empty while a stream is still live or being processed.
        "thumbnail": (video.get("thumbnail_url") or "").replace("%{width}", "320").replace("%{height}", "180"),
        "duration": video.get("duration", ""),
        "created_at": video.get("created_at", ""),
        "type": video.get("type", "archive"),
        "stream_id": video.get("stream_id"),
    }


async def list_my_vods(after: Optional[str] = None) -> dict:
    """The logged-in user's past broadcasts, highlights and uploads, newest first."""
    auth = _load_auth()
    if not auth:
        return {"configured": bool(get_config().twitch_client_id), "logged_in": False}
    params = {"user_id": auth["user_id"], "first": 50, **({"after": after} if after else {})}
    response = await _helix(auth, "videos", **params)
    if response.status_code == 401:
        auth = await _refresh(auth)
        if not auth:  # revoked, or unused for 30 days
            twitch_logout_local()
            return {"configured": True, "logged_in": False}
        response = await _helix(auth, "videos", **params)
    if response.status_code != 200:
        raise TwitchLoginError(f"Twitch did not return your videos ({response.status_code})")
    body = response.json()
    return {
        "configured": True,
        "logged_in": True,
        "name": auth.get("name"),
        "vods": [vod_summary(video) for video in body.get("data", [])],
        "cursor": (body.get("pagination") or {}).get("cursor"),
    }


def twitch_logout_local() -> None:
    _auth_file().unlink(missing_ok=True)


async def twitch_logout() -> None:
    auth = _load_auth()
    twitch_logout_local()
    if auth:
        try:
            await _oauth("revoke", token=auth["access_token"])
        except (httpx.HTTPError, TwitchLoginError) as exc:
            logger.warning("Twitch token revoke failed: %s", exc)


# --- "Clip on Twitch": the same moment as a real Twitch clip on the VOD's channel (Helix Create Clip From VOD, open beta) ---

def vod_clip_window(start: float, end: float) -> Tuple[int, float]:
    """(vod_offset, duration) for Twitch: the clip ENDS at a whole-second vod_offset and lasts 5 to 60 s,
    so a longer LocalClip clip becomes its first minute."""
    offset = max(5, round(min(end, start + 60)))
    return offset, min(60.0, max(5.0, round(offset - start, 1)))


async def create_vod_clip(vod_id: str, start: float, end: float, title: str) -> dict:
    """Make a Twitch clip of start..end in the VOD. {"need_login": True} when the saved login cannot make clips."""
    auth = _load_auth()
    if not auth or not set(CLIP_SCOPES.split()) & set(auth.get("scopes") or []):
        return {"need_login": True}  # not logged in, or logged in before LocalClip asked for clip permission
    response = await _helix(auth, "videos", id=vod_id)
    if response.status_code == 401:
        auth = await _refresh(auth)
        if not auth:
            twitch_logout_local()
            return {"need_login": True}
        response = await _helix(auth, "videos", id=vod_id)
    videos = response.json().get("data") if response.status_code == 200 else None
    if not videos:
        raise TwitchLoginError("Twitch no longer has this video, so it cannot be clipped there")
    offset, duration = vod_clip_window(start, end)
    response = await _helix(
        auth, "videos/clips", "POST", broadcaster_id=videos[0]["user_id"], editor_id=auth["user_id"],
        vod_id=vod_id, vod_offset=offset, duration=duration, title=(title.strip() or "Clip")[:100],
    )
    body = response.json() if response.content else {}
    if response.status_code == 401:
        return {"need_login": True}
    if response.status_code != 202 or not body.get("data"):
        raise TwitchLoginError(f"Twitch did not make the clip: {body.get('message') or response.status_code}")
    clip_id = body["data"][0]["id"]
    # Twitch finishes the clip a few seconds after answering.
    return {"id": clip_id, "url": f"https://clips.twitch.tv/{clip_id}", "duration": duration}


# --- Twitch clips: the user's own clips to import, and the clips viewers made from a VOD being clipped ---

async def _helix_logged_in(path: str, **params) -> Optional[httpx.Response]:
    """GET with the saved login, refreshing it once. None when not logged in (or the login was revoked)."""
    auth = _load_auth()
    if not auth:
        return None
    response = await _helix(auth, path, **params)
    if response.status_code == 401:
        auth = await _refresh(auth)
        if not auth:
            twitch_logout_local()
            return None
        response = await _helix(auth, path, **params)
    return response


async def live_stream_id() -> Optional[str]:
    """Id of the stream the logged-in user has on air right now, else None."""
    auth = _load_auth()
    if not auth:
        return None
    response = await _helix_logged_in("streams", user_id=auth["user_id"])
    if response is None:
        return None
    if response.status_code != 200:
        raise TwitchLoginError(f"Twitch did not say whether you are live ({response.status_code})")
    streams = response.json().get("data") or []
    return streams[0]["id"] if streams else None


def clip_summary(clip: dict) -> dict:
    return {
        "id": clip["id"],
        "title": clip.get("title") or "Untitled clip",
        "url": clip.get("url") or f"https://clips.twitch.tv/{clip['id']}",
        "thumbnail": clip.get("thumbnail_url") or "",
        "duration": float(clip.get("duration") or 0),
        "created_at": clip.get("created_at", ""),
        "views": int(clip.get("view_count") or 0),
        "creator": clip.get("creator_name") or "",
    }


async def list_my_clips(after: Optional[str] = None) -> dict:
    """Clips of the logged-in user's channel, most viewed first."""
    auth = _load_auth()
    if not auth:
        return {"configured": bool(get_config().twitch_client_id), "logged_in": False}
    response = await _helix_logged_in("clips", broadcaster_id=auth["user_id"], first=50, **({"after": after} if after else {}))
    if response is None:
        return {"configured": True, "logged_in": False}
    if response.status_code != 200:
        raise TwitchLoginError(f"Twitch did not return your clips ({response.status_code})")
    body = response.json()
    return {
        "configured": True,
        "logged_in": True,
        "name": auth.get("name"),
        "clips": [clip_summary(clip) for clip in body.get("data", [])],
        "cursor": (body.get("pagination") or {}).get("cursor"),
    }


def pick_vod_clips(clips: List[dict], vod_id: str, vod_title: str = "", limit: int = 20) -> List[dict]:
    """The clips made from this VOD, most viewed first, one per moment (viewers often clip the same play
    several times): {start, end, title, creator, views}. A title that is just the stream's title is dropped."""
    found = sorted(
        (c for c in clips if c.get("video_id") == vod_id and c.get("vod_offset") is not None),
        key=lambda c: -int(c.get("view_count") or 0),
    )
    picked: List[dict] = []
    for clip in found:
        start = float(clip["vod_offset"])
        end = start + float(clip.get("duration") or 30)
        if any(min(end, p["end"]) - max(start, p["start"]) > (end - start) / 2 for p in picked):
            continue
        title = (clip.get("title") or "").strip()
        picked.append({
            "start": start, "end": end,
            "title": title if title and title != vod_title.strip() else None,
            "creator": clip.get("creator_name") or "",
            "views": int(clip.get("view_count") or 0),
            "url": clip.get("url") or f"https://clips.twitch.tv/{clip.get('id')}",
        })
        if len(picked) >= limit:
            break
    return picked


async def clips_from_vod(vod_id: str) -> List[dict]:
    """Twitch clips viewers made from this VOD, to add beside the AI's picks. [] without the Twitch login."""
    response = await _helix_logged_in("videos", id=vod_id)
    videos = response.json().get("data") if response is not None and response.status_code == 200 else None
    if not videos:
        return []
    vod = videos[0]
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    clips: List[dict] = []
    after = None
    for _ in range(10):  # ponytail: the channel's first 1000 clips since the stream started; page further if a channel needs it
        response = await _helix_logged_in(
            "clips", broadcaster_id=vod["user_id"], started_at=vod["created_at"], ended_at=now, first=100,
            **({"after": after} if after else {}),
        )
        if response is None or response.status_code != 200:
            if response is not None:
                logger.warning("Twitch clips list failed (%s): %s", response.status_code, response.text[:200])
            break
        body = response.json()
        clips += body.get("data") or []
        after = (body.get("pagination") or {}).get("cursor")
        if not after:
            break
    return pick_vod_clips(clips, vod_id, vod.get("title") or "")


# --- Lining a viewer's clip up with the VOD by its sound ---
# Helix's vod_offset is not always the clip's start: clips made from a VOD (Create Clip From VOD) report their END,
# so trusting it cut the minute after the clip. The clip's own sound says where it really is.

ALIGN_RATE = 2000  # Hz: plenty to line up voice and game sound


def _mono(path, start: float = 0.0, seconds: Optional[float] = None) -> np.ndarray:
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-ss", f"{max(0.0, start):.3f}", *(["-t", f"{seconds:.3f}"] if seconds else []),
         "-i", str(path), "-vn", "-f", "f32le", "-ac", "1", "-ar", str(ALIGN_RATE), "-"],
        capture_output=True, check=True,
    ).stdout
    return np.frombuffer(raw, np.float32)


def best_offset(window: np.ndarray, clip: np.ndarray) -> Tuple[int, float]:
    """(sample offset, score) of `clip` inside `window` by normalised cross-correlation; score 1 = the same sound."""
    n = len(window) + len(clip)
    corr = np.fft.irfft(np.fft.rfft(window, n) * np.conj(np.fft.rfft(clip, n)), n)[: len(window) - len(clip) + 1]
    energy = np.cumsum(np.concatenate(([0.0], window.astype(np.float64) ** 2)))
    local = np.sqrt(np.maximum(energy[len(clip):] - energy[: len(energy) - len(clip)], 1e-12))
    score = corr / (local * (np.linalg.norm(clip) + 1e-12))
    best = int(np.argmax(score))
    return best, float(score[best])


def align_vod_clip(vod_path, clip: dict, margin: float = 30.0) -> float:
    """The clip's real start in the VOD: its sound searched for around the reported offset (which may be its start
    or its end). Falls back to the reported start when the clip can't be downloaded or its sound isn't found."""
    guess, duration = clip["start"], clip["end"] - clip["start"]
    try:
        import yt_dlp

        with tempfile.TemporaryDirectory() as tmp:
            # The smallest version is enough: only its sound is used.
            with yt_dlp.YoutubeDL(_ydl_opts(format="worst", outtmpl=f"{tmp}/clip.%(ext)s")) as ydl:
                ydl.download([clip["url"]])
            clip_sound = _mono(next(Path(tmp).iterdir()))
        # The middle of the clip: Twitch clips can start or end a moment off the VOD's own cut.
        trim = int(min(2.0, duration / 6) * ALIGN_RATE)
        clip_sound = clip_sound[trim: len(clip_sound) - trim]
        window_start = max(0.0, guess - duration - margin)
        window = _mono(vod_path, window_start, 2 * duration + 2 * margin)
        if len(clip_sound) < ALIGN_RATE or len(window) <= len(clip_sound) or not clip_sound.any():
            return guess
        offset, score = best_offset(window, clip_sound)
        if score < 0.5:
            logger.info("Twitch clip %s: sound not found near %.0f s (score %.2f)", clip["url"], guess, score)
            return guess
        return window_start + (offset - trim) / ALIGN_RATE
    except Exception as exc:
        logger.warning("Could not line up Twitch clip %s: %s", clip.get("url"), exc)
        return guess
