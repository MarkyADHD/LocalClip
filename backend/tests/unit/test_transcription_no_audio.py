import shutil
import subprocess

import pytest

from src.media.transcription import _decode_audio_chunk


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_video_without_sound_gets_a_plain_error(tmp_path):
    video = tmp_path / "silent.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=64x64:d=1", "-c:v", "libx264", str(video)], check=True)
    with pytest.raises(ValueError, match="no sound"):
        _decode_audio_chunk(video, 0)
