import asyncio
import http.server
import shutil
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from src import downloads, twitch
from src.clip_editor import _ffprobe_duration
from src.downloads import plain_error
from src.repositories.edit_transaction import TaskCancelled
from src.services.video_service import _with_download_progress
from src.utils.async_helpers import cancel_event, run_in_thread


@pytest.fixture
def stream(monkeypatch, tmp_path):
    """A 6 s "VOD" of 1 s segments; `handler.on_segment(name, request)` returning True means it answered itself."""
    if not shutil.which("ffmpeg"):
        pytest.skip("needs ffmpeg")
    hls = tmp_path / "hls"
    hls.mkdir()
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=64x64:rate=10", "-t", "6", "-g", "10",
                    "-c:v", "libx264", "-f", "hls", "-hls_time", "1", "-hls_playlist_type", "vod",
                    str(hls / "v.m3u8")], check=True)

    class Handler(http.server.SimpleHTTPRequestHandler):
        on_segment = staticmethod(lambda name, request: False)

        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(hls), **kwargs)

        def do_GET(self):
            if not (self.path.endswith(".ts") and Handler.on_segment(self.path[1:], self)):
                super().do_GET()

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(twitch, "get_config", lambda: SimpleNamespace(temp_dir=str(tmp_path)))
    monkeypatch.setattr(twitch, "get_stream_source", lambda url: ("twitch", "42"))
    # Twitch says how long a VOD is; a bare playlist doesn't.
    real = downloads.yt_dlp.YoutubeDL.process_info
    monkeypatch.setattr(downloads.yt_dlp.YoutubeDL, "process_info",
                        lambda self, info: real(self, {**info, "duration": Handler.duration}))
    Handler.duration = 6
    yield SimpleNamespace(url=f"http://127.0.0.1:{server.server_address[1]}/v.m3u8", handler=Handler, folder=tmp_path / "twitch")
    server.shutdown()


async def test_a_stream_download_reports_progress(stream):
    stream.handler.on_segment = staticmethod(lambda name, request: time.sleep(1.2))
    messages = []

    async def progress(percent, message, status):
        messages.append((percent, message))

    path = await _with_download_progress(run_in_thread(twitch.download_stream_video, stream.url), progress)
    assert path.stat().st_size and messages
    assert all(10 < percent <= 30 and message.startswith("Downloading video... ") for percent, message in messages)


def test_cancel_stops_a_stream_download(stream):
    stream.handler.on_segment = staticmethod(lambda name, request: time.sleep(20))
    event = threading.Event()
    token = cancel_event.set(event)
    threading.Timer(1, event.set).start()
    started = time.monotonic()
    try:
        with pytest.raises(TaskCancelled):
            twitch.download_stream_video(stream.url)
    finally:
        cancel_event.reset(token)
    assert time.monotonic() - started < 10
    assert not list(stream.folder.iterdir())  # no half file left either


def test_a_kick_vod_with_an_opening_from_another_server_downloads(stream, monkeypatch):
    """ffmpeg refuses a playlist whose first segments are on another server and have no file extension."""
    hls = stream.folder.parent / "hls"
    playlist = (hls / "v.m3u8").read_text()
    port = stream.url.split(":")[2].split("/")[0]
    header, first = playlist.split("#EXTINF", 1)
    for i in range(2):
        shutil.copy(hls / "v0.ts", hls / f"opening{i}")
    opening = "".join(f"#EXTINF:1.0,\nhttp://localhost:{port}/opening{i}\n" for i in range(2))
    (hls / "v.m3u8").write_text(f"{header}{opening}#EXT-X-DISCONTINUITY\n#EXTINF{first}")
    real = downloads.yt_dlp.YoutubeDL.process_info
    monkeypatch.setattr(downloads.yt_dlp.YoutubeDL, "process_info", lambda self, info: real(self, {**info, "extractor": "kick:vod"}))

    path = twitch.download_stream_video(stream.url)
    assert _ffprobe_duration(path) == pytest.approx(6, abs=0.3)  # without the opening's 2 s

    edited = downloads.without_opening((hls / "v.m3u8").read_text(), stream.url)
    assert "opening" not in edited
    assert edited.startswith("#EXTM3U") and edited.count("#EXTINF") == edited.count(".ts") == 6 and "#EXT-X-ENDLIST" in edited
    assert downloads.without_opening(playlist, stream.url) is None
    assert downloads.without_opening(edited.replace("#EXTINF", "#EXTINF:1,\nfile:///etc/passwd\n#EXTINF", 1), stream.url) is None


def test_a_download_that_gets_nothing_gives_up(stream, monkeypatch):
    monkeypatch.setattr(downloads, "STALL_SECONDS", 2)
    stream.handler.on_segment = staticmethod(lambda name, request: time.sleep(20))
    with pytest.raises(downloads.DownloadStalled, match="press Resume"):
        twitch.download_stream_video(stream.url)


def test_half_a_vod_is_not_kept(stream):
    """The connection drops for good: ffmpeg skips the rest and exits 0."""
    stream.handler.duration = 600
    with pytest.raises(RuntimeError, match="Only 0 of 10 minutes"):
        twitch.download_stream_video(stream.url)
    assert not (stream.folder / "42.mp4").exists()


@pytest.mark.parametrize("raw, says", [
    ("ERROR: [twitch:vod] v1: You must be logged into an account that has access to this subscriber-only content. Use --cookies", "subscribers"),
    ("\x1b[0;31mERROR:\x1b[0m [twitch:vod] v1: Video v1 does not exist", "deleted"),
    ("ERROR: [youtube] abc: Private video. Sign in if you've been granted access", "private"),
    ("ERROR: [youtube] abc: Sign in to confirm you’re not a bot. Use --cookies-from-browser", "login"),
    ("ERROR: unable to download video data: <urlopen error [Errno 11001] getaddrinfo failed>", "internet"),
])
def test_yt_dlp_errors_read_like_a_person_wrote_them(raw, says):
    assert says in plain_error(raw) and "ERROR" not in plain_error(raw)


def test_an_unknown_error_keeps_its_reason_without_the_noise():
    raw = "ERROR: [youtube] dQw4w9WgXcQ: Something odd; please report this issue on  https://github.com/yt-dlp/yt-dlp/issues"
    assert plain_error(raw) == "The download failed: Something odd"
