from xml.dom.minidom import parseString

from src.notify import message_for, toast_xml


def test_what_each_ending_says():
    assert message_for("completed", "Ranked", {"new_clips": 1}) == ("1 clip ready", "Ranked")
    assert message_for("completed", None, {"new_clips": 8}) == ("8 clips ready", "Your video")
    assert message_for("completed", "Ranked", {"project_id": "p", "clips_count": 0}) == ("Your long video is ready", "Ranked")
    assert message_for("completed", "Ranked", {"clips_count": 0, "message": "Claude Code is signed out"}) == (
        "No new clips", "Ranked. Claude Code is signed out",
    )
    assert message_for("error", "Ranked", None)[0] == "LocalClip couldn't finish"


def test_cancelled_and_skipped_runs_stay_quiet():
    assert message_for("cancelled", "Ranked", None) is None
    assert message_for("completed", "Ranked", {"clips_count": 0, "message": "Search cancelled"}) is None
    assert message_for("completed", "Ranked", {"skipped": True}) is None


def test_a_title_cannot_break_out_of_the_notification():
    title = '</text><actions/> "$(calc)" & <3'
    toast = parseString(toast_xml("8 clips ready", title, "http://localhost:3107/tasks/a?b=1&c=2")).documentElement
    assert toast.getElementsByTagName("text")[1].firstChild.data == title
    assert not toast.getElementsByTagName("actions")
    assert toast.getAttribute("launch") == "http://localhost:3107/tasks/a?b=1&c=2"
