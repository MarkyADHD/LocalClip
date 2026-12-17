from types import SimpleNamespace
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest

from src.api.routes import editor
from src.database import get_db
from src.editor_document import EditDocument, atomic_json, editor_dir


@pytest.fixture
async def client(tmp_path, monkeypatch):
    task = {"id": "task", "user_id": "owner", "status": "completed"}
    clip = {"id": "clip", "task_id": "task", "filename": "clip.mp4"}
    service = SimpleNamespace(
        task_repo=SimpleNamespace(get_task_by_id=AsyncMock(return_value=task)),
        clip_repo=SimpleNamespace(get_clip_by_id=AsyncMock(return_value=clip)),
        config=SimpleNamespace(temp_dir=str(tmp_path)),
    )
    monkeypatch.setattr(editor, "TaskService", lambda db: service)
    monkeypatch.setattr(
        "src.api.routes.tasks._get_user_id_from_headers",
        AsyncMock(return_value="owner"),
    )
    monkeypatch.setattr(editor.JobQueue, "enqueue_job", AsyncMock(return_value="job"))

    @asynccontextmanager
    async def transaction(*args):
        yield

    monkeypatch.setattr(editor, "task_edit_transaction", transaction)
    db = SimpleNamespace(close=AsyncMock())
    app = FastAPI()
    app.include_router(editor.router)
    app.dependency_overrides[get_db] = lambda: db
    directory = editor_dir(str(tmp_path), "task", "clip", "clip.mp4")
    doc = EditDocument.model_validate(
        {"segments": [{"id": "one", "start": 0, "end": 2}]}
    ).model_dump()
    atomic_json(directory / "draft.json", {"revision": 0, "document": doc})
    atomic_json(directory / "original.json", doc)
    atomic_json(directory / "asset.json", {"status": "ready", "duration": 2})
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as http:
        yield http, service, doc, directory


async def test_drafts_require_task_and_clip_ownership(client, monkeypatch):
    http, service, doc, directory = client
    monkeypatch.setattr(
        "src.api.routes.tasks._get_user_id_from_headers",
        AsyncMock(return_value="outsider"),
    )
    assert (await http.get("/tasks/task/clips/clip/editor")).status_code == 403
    assert (
        await http.patch(
            "/tasks/task/clips/clip/editor",
            json={"basis": "clip.mp4", "revision": 0, "document": doc},
        )
    ).status_code == 403
    monkeypatch.setattr(
        "src.api.routes.tasks._get_user_id_from_headers",
        AsyncMock(return_value="owner"),
    )
    service.clip_repo.get_clip_by_id.return_value = {
        "id": "clip",
        "task_id": "other",
        "filename": "clip.mp4",
    }
    assert (await http.get("/tasks/task/clips/clip/editor")).status_code == 404


async def test_revision_and_basis_prevent_stale_writes(client):
    http, service, doc, directory = client
    payload = {"basis": "clip.mp4", "revision": 0, "document": doc}
    assert (await http.patch("/tasks/task/clips/clip/editor", json=payload)).json()[
        "revision"
    ] == 1
    assert (
        await http.patch("/tasks/task/clips/clip/editor", json=payload)
    ).status_code == 409
    payload["basis"] = "previous.mp4"
    assert (
        await http.patch("/tasks/task/clips/clip/editor", json=payload)
    ).status_code == 409
    payload.update(basis="clip.mp4", revision=1, document={**doc, "volume": -1})
    assert (
        await http.patch("/tasks/task/clips/clip/editor", json=payload)
    ).status_code == 400


async def test_export_snapshot_cancel_and_private_download(client):
    http, service, doc, directory = client
    response = await http.post(
        "/tasks/task/clips/clip/editor/exports",
        json={"basis": "clip.mp4", "document": doc, "preset": "reels"},
    )
    assert response.status_code == 202
    job = response.json()["id"]
    assert (directory / f"request-{job}.json").exists()
    assert (
        await http.get(f"/tasks/task/clips/clip/editor/exports/{job}/file")
    ).status_code == 409
    assert (
        await http.delete(f"/tasks/task/clips/clip/editor/exports/{job}")
    ).status_code == 200
    assert (directory / f"cancel-{job}").exists()
    assert (
        await http.get("/tasks/task/clips/clip/editor/media/draft.json")
    ).status_code == 404
    assert (
        await http.get("/tasks/task/clips/clip/editor/exports/not-a-job")
    ).status_code == 404


async def test_failed_enqueue_is_retryable(client, monkeypatch):
    http, service, doc, directory = client
    monkeypatch.setattr(
        editor.JobQueue, "enqueue_job", AsyncMock(side_effect=ConnectionError())
    )
    response = await http.post(
        "/tasks/task/clips/clip/editor/exports",
        json={"basis": "clip.mp4", "document": doc},
    )
    assert response.status_code == 503
    state = (await http.get("/tasks/task/clips/clip/editor")).json()
    assert state["jobs"][0]["status"] == "failed"


async def test_regenerate_captions_transcribes_the_clip_again(client, monkeypatch, tmp_path):
    http, service, doc, directory = client
    url = "/tasks/task/clips/clip/editor/captions"
    assert (await http.get(url)).json() == {"status": "none"}
    assert (await http.post(url)).json() == {"status": "pending"}
    assert (await http.post(url)).json() == {"status": "pending"}
    editor.JobQueue.enqueue_job.assert_awaited_once_with("recaption_editor", "task", "clip", "clip.mp4")

    from src.services import editor_service

    def transcribe(source, folder):  # stands in for Whisper
        atomic_json(folder / "transcript.json", {"words": [
            {"s": 0.1, "e": 0.5, "t": "hello"}, {"s": 1.8, "e": 2.4, "t": "there"}, {"s": 2.5, "e": 2.9, "t": "gone"},
        ]})

    monkeypatch.setattr("src.services.project_service.transcribe", transcribe)
    monkeypatch.setattr("src.media.diarization.label_speakers", lambda path, words: [0, 1])
    monkeypatch.setattr("src.config.get_config", lambda: SimpleNamespace(temp_dir=str(tmp_path)))
    await editor_service.recaption_editor({}, "task", "clip", "clip.mp4")
    result = (await http.get(url)).json()
    assert result["status"] == "ready"
    assert [(w["text"], w["speaker"]) for w in result["words"]] == [("hello", 0), ("there", 1)]
    # The words fit the clip (the last one is clipped to its end) and save as a draft.
    EditDocument.model_validate({**doc, "words": result["words"]}).validate_duration(2)
    assert not (directory / "transcript.json").exists()


async def test_combine_passes_the_frame_rate_to_the_worker(client, tmp_path):
    """The montage is rendered at the first clip's frame rate; without it a 60 fps stream came out at 30."""
    import json

    http, service, doc, _ = client
    service.clip_repo.get_clip_by_id.side_effect = lambda db, i: {"id": i, "task_id": "task", "filename": f"{i}.mp4"}
    service._get_clip_source_ranges = lambda clip: [(0, 2)]
    for i in ("a", "b"):
        directory = editor_dir(str(tmp_path), "task", i, f"{i}.mp4")
        atomic_json(directory / "draft.json", {"revision": 0, "document": doc})
        atomic_json(directory / "original.json", doc)
        state = {"status": "ready", "duration": 2, "width": 1920, "height": 1080, "hasAudio": True, "fps": 60}
        atomic_json(directory / "asset.json", state)
    response = await http.post("/tasks/task/editor/combine", json={"clip_ids": ["a", "b"]})
    assert response.status_code == 202, response.text
    request = editor_dir(str(tmp_path), "task", "a", "a.mp4") / f"request-{response.json()['id']}.json"
    assert all(entry["state"]["fps"] == 60 for entry in json.loads(request.read_text())["inputs"])
