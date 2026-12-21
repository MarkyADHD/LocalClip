from src.api.routes.post import EXPORT_ROOT, export_folder, export_name, safe_name


def test_names_are_safe_for_windows():
    assert safe_name('He said: "WHAT?" <no/way>...', "x") == "He said WHAT no way"
    assert safe_name(" .. ", "fallback") == "fallback"
    assert len(safe_name("a" * 300, "x")) == 80


def test_export_paths():
    assert export_name({"clip_order": 3, "hook_title": "1v4 clutch?!"}, "original") == "03 1v4 clutch !.mp4"
    assert export_name({"clip_order": 12, "hook_title": None}, "tiktok") == "12 clip (tiktok).mp4"
    assert export_folder({"id": "abcdef123456", "source_title": "Ranked: day 4"}) == EXPORT_ROOT / "Ranked day 4"
    assert export_folder({"id": "abcdef123456", "source_title": None}) == EXPORT_ROOT / "abcdef12"
    assert safe_name("con", "x") == "_con" and safe_name("NUL.txt", "x") == "_NUL.txt" and safe_name("Console", "x") == "Console"


async def test_export_with_a_preset_leaves_no_copy_in_temp(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from src.api.routes import post

    clip_file = tmp_path / "clip.mp4"
    clip_file.write_bytes(b"clip")
    rendered = tmp_path / "exports" / "tiktok_123.mp4"
    clip = {"file_path": str(clip_file), "clip_order": 1, "hook_title": "gg"}
    monkeypatch.setattr(post, "owned_clip", AsyncMock(return_value=({"id": "t" * 8, "source_title": "s"}, clip)))
    monkeypatch.setattr(post, "EXPORT_ROOT", tmp_path / "Videos")
    monkeypatch.setattr(post, "get_config", lambda: SimpleNamespace(temp_dir=str(tmp_path)))
    monkeypatch.setattr(post, "remember", lambda *a: None)
    monkeypatch.setattr(post, "export_with_preset", lambda src, out, preset: (rendered.parent.mkdir(), rendered.write_bytes(b"x"), rendered)[2])

    result = await post.export_clip_to_folder("t", "c", None, "tiktok", db=AsyncMock())

    assert (tmp_path / "Videos" / "s" / "01 gg (tiktok).mp4").read_bytes() == b"x" == post.Path(result["path"]).read_bytes()
    assert not rendered.exists() and clip_file.exists()


def test_explorer_gets_the_path_quoted_after_select(monkeypatch):
    from types import SimpleNamespace

    from src.api.routes import post

    calls = []
    monkeypatch.setattr(post, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(post.subprocess, "Popen", calls.append)
    post.open_in_explorer(r"C:\Users\Jo Smith\clip.mp4", select=True)
    post.open_in_explorer(r"C:\Users\Jo Smith\Videos")
    assert calls == [r'explorer /select,"C:\Users\Jo Smith\clip.mp4"', r'explorer "C:\Users\Jo Smith\Videos"']


async def test_raw_export_without_the_full_video_says_why(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import pytest
    from fastapi import HTTPException

    from src.api.routes import post

    clip_file = tmp_path / "clip.mp4"
    clip_file.write_bytes(b"x")
    monkeypatch.setattr(post, "owned_clip", AsyncMock(return_value=({"id": "t"}, {"file_path": str(clip_file)})))
    gone = AsyncMock(side_effect=ValueError("The full video was deleted to save space"))
    monkeypatch.setattr(post, "TaskService", lambda _db: SimpleNamespace(render_raw_clip=gone))
    with pytest.raises(HTTPException) as caught:
        await post.export_clip_to_folder("t", "c", SimpleNamespace(), preset="raw", db=None)
    assert caught.value.status_code == 400 and "deleted" in caught.value.detail


def test_exports_follow_a_videos_folder_onedrive_moved(monkeypatch):
    import sys
    from contextlib import nullcontext
    from pathlib import Path
    from types import SimpleNamespace

    from src.api.routes.post import videos_folder

    monkeypatch.setenv("OneDrive", "/users/jo/OneDrive")
    asked = []
    monkeypatch.setitem(sys.modules, "winreg", SimpleNamespace(
        HKEY_CURRENT_USER=1,
        OpenKey=lambda root, path: asked.append(path) or nullcontext("key"),
        QueryValueEx=lambda key, name: ("${OneDrive}/Videos", 2),
    ))
    assert videos_folder() == Path("/users/jo/OneDrive/Videos")
    assert asked == ["Software\\Microsoft\\Windows\\CurrentVersion\\Explorer\\User Shell Folders"]
