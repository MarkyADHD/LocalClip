import threading
import time

import pytest

from src.media.ffmpeg import run_ffmpeg_command
from src.repositories.edit_transaction import TaskCancelled
from src.utils.async_helpers import cancel_event


def test_cancel_kills_a_running_ffmpeg_within_a_couple_of_seconds():
    cancelled = threading.Event()
    token = cancel_event.set(cancelled)
    try:
        threading.Timer(0.5, cancelled.set).start()
        started = time.monotonic()
        with pytest.raises(TaskCancelled):
            # 10 minutes of null audio to nowhere: runs far longer than the test without the cancel.
            run_ffmpeg_command(["ffmpeg", "-v", "error", "-re", "-f", "lavfi", "-i", "anullsrc", "-t", "600", "-f", "null", "-"])
        assert time.monotonic() - started < 5
        with pytest.raises(TaskCancelled):  # and nothing new starts
            run_ffmpeg_command(["ffmpeg", "-version"])
    finally:
        cancel_event.reset(token)
    assert run_ffmpeg_command(["ffmpeg", "-version"]).returncode == 0
