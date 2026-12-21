import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from src.api.routes import media
from src.config import Config
from src.services.task_service import delete_orphan_uploads


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(media, "_get_authenticated_user_id", AsyncMock(return_value="u"))
    monkeypatch.setattr(media, "get_config", lambda: SimpleNamespace(temp_dir=str(tmp_path), max_video_upload_bytes=10**7))
    app = FastAPI()
    app.include_router(media.router)
    app.dependency_overrides[media.get_db] = lambda: None
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


async def test_an_upload_is_written_once_straight_to_its_place(client, tmp_path):
    video = os.urandom(9 * 1024 * 1024)  # more than two write buffers
    response = await client.post("/upload", params={"name": "Marky's día 😂.MKV"}, content=video)
    path = tmp_path / "uploads" / response.json()["video_path"].removeprefix("upload://")
    assert path.suffix == ".MKV" and path.read_bytes() == video


async def test_an_upload_that_does_not_fit_says_so_and_leaves_nothing(client, tmp_path, monkeypatch):
    monkeypatch.setattr(media.shutil, "disk_usage", lambda path: SimpleNamespace(free=1024**3))
    response = await client.post("/upload", params={"name": "a.mp4"}, content=b"x" * 100)
    assert response.status_code == 507 and "disk space" in response.json()["detail"]

    async def endless():  # no content-length, so only counting finds out
        while True:
            yield b"x" * 10**6

    monkeypatch.undo()
    media_config = SimpleNamespace(temp_dir=str(tmp_path), max_video_upload_bytes=3 * 10**6)
    monkeypatch.setattr(media, "_get_authenticated_user_id", AsyncMock(return_value="u"))
    monkeypatch.setattr(media, "get_config", lambda: media_config)
    response = await client.post("/upload", params={"name": "a.mp4"}, content=endless())
    assert response.status_code == 413
    assert not list((tmp_path / "uploads").iterdir())


async def test_uploads_no_generation_uses_are_deleted_after_a_day(tmp_path):
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    old = time.time() - 2 * 86400
    for name in ["used.mp4", "used.transcript_cache.json", "gone.mp4", "gone.transcript_cache.json", "new.mp4"]:
        (uploads / name).write_bytes(b"xx")
        if name != "new.mp4":
            os.utime(uploads / name, (old, old))
    config = Config()
    config.temp_dir = str(tmp_path)
    db = AsyncMock()
    db.execute.return_value = [("upload://used.mp4",), ("https://www.twitch.tv/videos/1",)]
    assert await delete_orphan_uploads(db, config) == 4
    assert sorted(p.name for p in uploads.iterdir()) == ["new.mp4", "used.mp4", "used.transcript_cache.json"]
