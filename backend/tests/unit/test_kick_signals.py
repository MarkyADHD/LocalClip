import io
import json
import threading
from datetime import datetime, timezone

import pytest
import yt_dlp

from src import kick_signals
from src.repositories.edit_transaction import TaskCancelled
from src.utils.async_helpers import cancel_event

VOD = "https://kick.com/n3on/videos/01a29039-9ea8-7e03-b2c4-f7211999dada"
START = datetime(2026, 12, 19, 21, 33, 45, tzinfo=timezone.utc).timestamp()


class FakeKick:
    """kick.com: the 25 messages before the cursor, newest first. No start time, as for a VOD off the channel's list."""

    def __init__(self, messages):
        self.messages, self.pages = messages, 0

    def __call__(self, _options):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def extract_info(self, _url, download):
        return {"channel_id": "1227772"}

    def urlopen(self, request):
        self.pages += 1
        if self.pages == 2:
            raise OSError("connection reset")
        cursor = int(request.url.rpartition("=")[2]) / 1e6 - START
        page = [m for m in reversed(self.messages) if m[0] < cursor][:25]
        return io.BytesIO(json.dumps({"data": {
            "cursor": str(int((START + page[-1][0]) * 1e6)) if page else "",
            "messages": [{
                "id": f"{at}-{text}", "content": text,
                "created_at": datetime.fromtimestamp(START + at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            } for at, text in page],
        }}).encode())


@pytest.fixture
def kick(monkeypatch, tmp_path):
    monkeypatch.setattr(kick_signals, "get_config", lambda: type("C", (), {"temp_dir": str(tmp_path)})())
    monkeypatch.setattr(kick_signals.time, "sleep", lambda s: None)
    # Before the stream, all through it (one message every 5 s) with a burst at 30:00, and after it.
    messages = sorted([(at, "hi") for at in range(-300, 4200, 5)] + [(1800 + i / 20, f"[emote:1:KEKW] {i}") for i in range(20)])
    fake = FakeKick([(int(at), text) for at, text in messages])
    monkeypatch.setattr(yt_dlp, "YoutubeDL", fake)
    return fake


def test_kick_chat_becomes_a_signal(kick):
    messages = kick_signals.fetch_kick_chat(VOD, 3600)
    # Every message of the stream once, the parts' edges included, and nothing from before or after it.
    assert [at for at, text in messages if text == "hi"] == list(range(0, 3615, 5))
    assert sum(text.startswith("KEKW") for _, text in messages) == 20

    pages = kick.pages
    lines = kick_signals.kick_signal_lines(VOD, 3600)
    assert kick.pages == pages  # kept beside the VOD
    assert len(lines) == 1 and lines[0].startswith("- [29:5") and "Kick chat exploded" in lines[0], lines


def test_kick_chat_stops_on_cancel_and_skips_clips(kick):
    assert kick_signals.kick_signal_lines("https://kick.com/n3on/clips/clip_01ABC", 60) == [] and kick.pages == 0
    event = threading.Event()
    event.set()
    token = cancel_event.set(event)
    try:
        with pytest.raises(TaskCancelled):
            kick_signals.kick_signal_lines(VOD, 3600)
    finally:
        cancel_event.reset(token)
    assert kick.pages == 0
