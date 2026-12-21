import json

from src import youtube_signals
from src.ai import _crowd_signals
from src.youtube_signals import parse_live_chat, replay_peaks, youtube_signal_lines


def _line(second, *runs, kind="liveChatTextMessageRenderer"):
    item = {kind: {"message": {"runs": list(runs)}}}
    return json.dumps({"replayChatItemAction": {
        "actions": [{"addChatItemAction": {"item": item}}], "videoOffsetTimeMsec": str(int(second * 1000)),
    }})


def test_live_chat_messages_with_emoji():
    lines = [
        _line(0, {"text": "first!"}),  # the waiting room
        _line(12.5, {"text": "no way "}, {"emoji": {"emojiId": "💀"}}),
        _line(13, {"emoji": {"emojiId": "UC123/abc", "isCustomEmoji": True, "shortcuts": [":kekw:"]}}),
        _line(14, {"text": "take my money"}, kind="liveChatPaidMessageRenderer"),
        _line(15, {"text": "Welcome to live chat!"}, kind="liveChatViewerEngagementMessageRenderer"),
        json.dumps({"clickTrackingParams": "x"}),
        '{"replayChatItemAction": {"act',  # cut off half-way
    ]
    assert parse_live_chat(lines) == [(12.5, "no way 💀"), (13.0, ":kekw:"), (14.0, "take my money")]


def test_most_replayed_peaks_leave_out_the_opening():
    values = [1.0, 0.8, 0.6, 0.5] + [0.2] * 96
    values[40:43] = [0.5, 0.9, 0.6]
    values[70] = 0.3  # barely above usual
    heatmap = [{"start_time": i * 6.0, "end_time": i * 6.0 + 6, "value": v} for i, v in enumerate(values)]
    assert replay_peaks(heatmap) == [(246.0, 252.0)]
    assert replay_peaks([]) == []


def test_signals_reach_the_clip_picker(monkeypatch):
    chat = [[t, "hi"] for t in range(1, 600, 10)] + [[308 + i * 0.1, "LMAO 💀"] for i in range(40)]
    heatmap = [{"start_time": i * 6.0, "end_time": i * 6.0 + 6, "value": 0.9 if i == 80 else 0.2} for i in range(100)]
    monkeypatch.setattr(youtube_signals, "_fetch", lambda _id: {"heatmap": heatmap, "messages": chat})
    lines = youtube_signal_lines("https://youtu.be/dQw4w9WgXcQ", 600)
    assert [reason.split(" (")[0] for _, _, reason in _crowd_signals("\n".join(lines))] == [
        "YouTube chat exploded here", "most replayed part of the video",
    ]
    assert all("score=4.0" in line for line in lines)

    def broken(_id):
        raise RuntimeError("Sign in to confirm you're not a bot")

    monkeypatch.setattr(youtube_signals, "_fetch", broken)
    assert youtube_signal_lines("https://youtu.be/dQw4w9WgXcQ", 600) == []
