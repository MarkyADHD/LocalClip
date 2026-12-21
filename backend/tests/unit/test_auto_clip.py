from src.auto_clip import finished_streams, new_streams, vod_seconds


def _vod(vod_id, created="2026-12-20T18:00:00Z", duration="3h8m33s", kind="archive", stream_id=None):
    return {"id": vod_id, "created_at": created, "duration": duration, "type": kind, "stream_id": stream_id or f"s{vod_id}"}


def test_the_stream_on_air_and_highlights_are_not_finished_streams():
    vods = [_vod("3", stream_id="live"), _vod("2", kind="highlight"), _vod("1")]
    assert [v["id"] for v in finished_streams(vods, "live")] == ["1"]
    assert [v["id"] for v in finished_streams(vods, None)] == ["3", "1"]


def test_only_streams_that_ended_since_the_switch_was_turned_on_are_new():
    state = {"since": "2026-12-20T20:00:00+00:00", "seen": ["1"]}
    vods = [
        _vod("3"),  # was on air when the switch was turned on
        _vod("2", duration="2m10s"),  # a test stream
        _vod("1"),
        _vod("0", created="2026-11-01T10:00:00Z"),  # moved up the list after others were deleted
    ]
    assert [v["id"] for v in new_streams(vods, state)] == ["3"]


def test_vod_seconds():
    assert (vod_seconds("3h8m33s"), vod_seconds("45s"), vod_seconds("2h"), vod_seconds("")) == (11313, 45, 7200, 0)
