"""What every yt-dlp download shares: progress for the processing screen, Cancel, a stall limit and plain-English errors."""

import contextvars
import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Callable, Optional

import yt_dlp
from yt_dlp.downloader import external

from .utils.async_helpers import raise_if_cancelled

STALL_SECONDS = 180

# Set while a generation downloads (video_service.py); called from the download thread with 0..1.
download_progress: contextvars.ContextVar[Optional[Callable[[float], None]]] = contextvars.ContextVar(
    "download_progress", default=None
)
# The stream ffmpeg is downloading in this thread: {"file": its -progress file, "duration": seconds, 0 if unknown}.
_stream: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar("stream_download", default=None)


class DownloadStalled(Exception):
    pass


def _report(fraction: float) -> None:
    callback = download_progress.get()
    if callback:
        callback(max(0.0, min(1.0, fraction)))


def progress_hook(status: dict) -> None:
    """For yt-dlp's progress_hooks: files it downloads itself (YouTube, clips)."""
    raise_if_cancelled()
    total = status.get("total_bytes") or status.get("total_bytes_estimate")
    if status.get("status") == "downloading" and total:
        _report((status.get("downloaded_bytes") or 0) / total)


def _seconds_written(progress_file: Path) -> float:
    """Seconds of video ffmpeg has written so far, from the end of its -progress file."""
    try:
        with progress_file.open("rb") as f:
            f.seek(max(0, progress_file.stat().st_size - 2000))
            times = re.findall(rb"out_time_us=(\d+)", f.read())
        return int(times[-1]) / 1e6 if times else 0.0
    except OSError:
        return 0.0


class _WatchedPopen(external.Popen):
    """yt-dlp gives a stream's playlist to ffmpeg and waits, however long that takes and even if nothing arrives.
    This wait reports progress and gives up on Cancel or a stall; yt-dlp kills ffmpeg when it raises."""

    def wait(self, timeout=None):
        stream = _stream.get()
        if timeout is not None or stream is None:
            return super().wait(timeout=timeout)
        written, moved_at = 0.0, time.monotonic()
        while True:
            try:
                return super().wait(timeout=1)
            except subprocess.TimeoutExpired:
                raise_if_cancelled()
            seconds = _seconds_written(stream["file"])
            if seconds > written:
                written, moved_at = seconds, time.monotonic()
                if stream["duration"]:
                    _report(written / stream["duration"])
            elif time.monotonic() - moved_at > STALL_SECONDS:
                raise DownloadStalled(
                    f"The download stopped: nothing arrived for {STALL_SECONDS // 60} minutes. "
                    "Check your internet connection, then press Resume."
                )


external.Popen = _WatchedPopen


def download_stream(url: str, **opts) -> float:
    """Download a Twitch/Kick VOD or clip; returns the length the site says it has (0 if it doesn't say)."""
    with tempfile.TemporaryDirectory(prefix="localclip_download_", ignore_cleanup_errors=True) as folder:
        stream = {"file": Path(folder) / "progress.txt", "duration": 0.0}

        def note_duration(info, *, incomplete=False):  # yt-dlp's match_filter: None means "download it"
            stream["duration"] = float(info.get("duration") or stream["duration"])

        token = _stream.set(stream)
        try:
            with yt_dlp.YoutubeDL({
                **opts,
                "match_filter": note_duration,
                "progress_hooks": [progress_hook],
                # Twitch serves fMP4 HLS that yt-dlp's native HLS downloader rejects; ffmpeg handles it.
                "external_downloader": {"m3u8": "ffmpeg"},
                "external_downloader_args": {
                    # ffmpeg skips a segment that fails once (a CDN hiccup) and still exits 0, so the VOD was kept
                    # with seconds missing. Retrying the segment fixes the usual brief failure.
                    "ffmpeg_i": ["-seg_max_retry", "10"],
                    "ffmpeg_o": ["-progress", str(stream["file"])],
                },
            }) as ydl:
                ydl.download([url])
        finally:
            _stream.reset(token)
        return stream["duration"]


# (what yt-dlp says, what to tell the user). First match wins.
_ERRORS = (
    (r"subscriber-only|members-only|join this channel", "This video is only for the channel's subscribers or members, so LocalClip can't download it. "
     "Download it yourself and upload the file, or pick another video."),
    (r"does not exist|no longer available|has been removed|video unavailable|not available anymore|HTTP Error 404|account .*terminated",
     "This video is gone: it was deleted, or the link is wrong."),
    (r"private video|is private", "This video is private, so LocalClip can't download it."),
    (r"not a bot|confirm your age|sign in to|login required|logged in", "The site wants a login before it lets this video be downloaded. "
     "Download it yourself and upload the file instead."),
    (r"in your country|geo.?restrict|your location", "This video is blocked in your country."),
    (r"live event will begin|premieres in|is upcoming", "This video hasn't started yet. Try again when it's over."),
    (r"no space left|errno 28|not enough space", "Your disk is full. Free some space, then press Resume."),
    (r"getaddrinfo|name resolution|resolve host|timed out|connection (?:reset|refused|aborted)|network is unreachable|winerror 100|incompleteread",
     "The download failed because of the internet connection. Check it, then press Resume."),
    (r"HTTP Error (?:429|5\d\d)", "The site is busy or refusing downloads right now. Wait a few minutes, then press Resume."),
)


def plain_error(exc: object) -> str:
    """yt-dlp's error without its colours, id prefix and "please report this issue on GitHub", in words that help."""
    text = re.sub(r"\x1b\[[\d;]*m", "", str(exc)).strip()
    for pattern, message in _ERRORS:
        if re.search(pattern, text, re.I):
            return message
    text = re.sub(r"^ERROR:\s*", "", text)
    text = re.sub(r"^\[[^\]]+\]\s*(?:[\w-]+:\s*)?", "", text)
    text = re.split(r"[;.]?\s*please report this issue", text, flags=re.I)[0].strip()
    return f"The download failed: {text or 'no reason given'}"
