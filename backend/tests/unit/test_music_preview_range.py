from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from src.api.routes import projects


async def test_music_free_preview_rejects_a_huge_range_without_building_it(monkeypatch, tmp_path):
    """last=10**12 used to build a list of 10**12 paths before checking any of them."""
    (tmp_path / "assets" / "abcdef012345" / "music-free").mkdir(parents=True)
    monkeypatch.setattr(projects, "owned", AsyncMock(return_value=tmp_path))
    with pytest.raises(HTTPException) as error:
        await projects.music_free_preview("p", "abcdef012345", 0, 10**12, None, db=None)
    assert error.value.status_code == 404
