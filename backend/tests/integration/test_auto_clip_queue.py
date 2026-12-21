import json

import pytest
from sqlalchemy import text

from src import auto_clip, twitch
from tests.conftest import FakeQueueAdapter
from tests.fixtures.factories import create_source, create_task, create_user


def _vod(vod_id):
    return {
        "id": vod_id, "url": f"https://www.twitch.tv/videos/{vod_id}", "title": f"Stream {vod_id}", "duration": "3h2m1s",
        "created_at": "2999-01-01T00:00:00Z", "type": "archive", "stream_id": f"s{vod_id}",
    }


@pytest.mark.asyncio
async def test_a_stream_that_ended_is_clipped_once_with_the_last_look(
    client, auth_headers, db_session, tmp_path, monkeypatch
):
    monkeypatch.setattr(auto_clip, "_file", lambda: tmp_path / "auto_clip.json")
    on_twitch, live = [_vod("900001")], [None]

    async def vods(after=None):
        return {"logged_in": True, "vods": list(on_twitch)}

    async def live_id():
        return live[0]

    monkeypatch.setattr(twitch, "list_my_vods", vods)
    monkeypatch.setattr(twitch, "live_stream_id", live_id)
    FakeQueueAdapter.enqueued_jobs.clear()

    user = await create_user(db_session, user_id="user-1")
    await db_session.execute(text("DELETE FROM sources WHERE url LIKE '%twitch.tv/videos/90000%'"))  # an earlier run's
    source = await create_source(db_session)
    last = await create_task(db_session, user_id=user["id"], source_id=source["id"])
    await db_session.execute(text("UPDATE tasks SET status = 'completed'"))
    await db_session.execute(
        text("UPDATE tasks SET caption_template = 'karaoke', font_family = NULL, created_at = NOW() + INTERVAL '1 minute',"
             " source_metadata = CAST(:meta AS jsonb) WHERE id = :id"),
        {"id": last["id"], "meta": json.dumps({
            "output_format": "floating_cam", "add_subtitles": False, "remove_filler_words": False,
            "clip_request": "only the deaths", "long_form": None,
        })},
    )
    await db_session.commit()

    assert (await client.get("/tasks/twitch/auto-clip", headers=auth_headers)).json() == {"enabled": False}
    on = await client.post("/tasks/twitch/auto-clip", json={"enabled": True}, headers=auth_headers)
    assert on.json() == {"enabled": True}, on.text

    # Nothing new; then a stream on air; then it ends while another generation runs.
    assert await auto_clip.check(FakeQueueAdapter) is None
    on_twitch.insert(0, _vod("900002"))
    live[0] = "s900002"
    assert await auto_clip.check(FakeQueueAdapter) is None
    live[0] = None
    await db_session.execute(text("UPDATE tasks SET status = 'processing' WHERE id = :id"), {"id": last["id"]})
    await db_session.commit()
    assert await auto_clip.check(FakeQueueAdapter) is None
    await db_session.execute(text("UPDATE tasks SET status = 'completed' WHERE id = :id"), {"id": last["id"]})
    await db_session.commit()

    task_id = await auto_clip.check(FakeQueueAdapter)
    assert [job["args"][:2] for job in FakeQueueAdapter.enqueued_jobs] == [(task_id, "https://www.twitch.tv/videos/900002")]
    row = (await db_session.execute(
        text("SELECT t.*, s.title FROM tasks t JOIN sources s ON s.id = t.source_id WHERE t.id = :id"), {"id": task_id}
    )).mappings().one()
    meta = row["source_metadata"]
    assert (row["title"], row["user_id"], row["caption_template"], row["font_family"]) == ("Stream 900002", "user-1", "karaoke", None)
    assert (meta["output_format"], meta["add_subtitles"], meta["remove_filler_words"]) == ("floating_cam", False, False)
    assert meta["clip_request"] == ""

    # Once only, and a stream already clipped by hand is left alone.
    by_hand = await create_source(db_session, source_type="twitch", url="https://www.twitch.tv/videos/900003?t=1h")
    await create_task(db_session, user_id=user["id"], source_id=by_hand["id"])
    await db_session.execute(text("UPDATE tasks SET status = 'completed'"))
    await db_session.commit()
    on_twitch.insert(0, _vod("900003"))
    assert await auto_clip.check(FakeQueueAdapter) is None
    assert len(FakeQueueAdapter.enqueued_jobs) == 1

    # Logging out turns it off: the next login may be another channel.
    await client.post("/tasks/twitch/logout", headers=auth_headers)
    assert auto_clip.load()["enabled"] is False


@pytest.mark.asyncio
async def test_it_cannot_be_turned_on_without_a_twitch_login(client, auth_headers, tmp_path, monkeypatch):
    monkeypatch.setattr(auto_clip, "_file", lambda: tmp_path / "auto_clip.json")
    monkeypatch.setattr(twitch, "_auth_file", lambda: tmp_path / "twitch_login.json")
    response = await client.post("/tasks/twitch/auto-clip", json={"enabled": True}, headers=auth_headers)
    assert response.status_code == 400
    assert auto_clip.load() == {}
