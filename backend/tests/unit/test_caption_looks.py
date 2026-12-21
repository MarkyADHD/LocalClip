import json
from pathlib import Path
import re

import pytest

from src.caption_templates import CAPTION_TEMPLATES
from src.editor_document import CaptionStyle, EditDocument, write_ass
from src.media.captions import build_assemblyai_ass_subtitles

INSPECTOR = Path(__file__).parents[3] / "frontend/src/components/editor/inspector.tsx"


def test_generation_looks_match_the_editor_presets():
    source = INSPECTOR.read_text(encoding="utf-8")
    block = source[source.index("export const PRESETS") :].split("\n];", 1)[0]
    rows = re.findall(r'\["([^"]+)", (\{[^}]*\})\]', block)
    assert len(rows) >= 12
    for name, fields in rows:
        style = json.loads(re.sub(r"(\w+): ", r'"\1": ', fields))
        CaptionStyle.model_validate(style)
        assert CAPTION_TEMPLATES[name.lower()]["name"] == name
        assert CAPTION_TEMPLATES[name.lower()]["editor"] == style


def _captions(tmp_path, look, texts):
    words = [{"text": text, "start": i * 0.4, "end": i * 0.4 + 0.35} for i, text in enumerate(texts)]
    path = tmp_path / f"{look}.ass"
    assert build_assemblyai_ass_subtitles(
        tmp_path / "source.mp4", clip_start=0, clip_end=60, video_width=1080, video_height=1920,
        output_ass_path=path, caption_template=look, caption_words=words,
    )
    return words, [line for line in path.read_text().splitlines() if line.startswith("Dialogue:")]


@pytest.mark.parametrize("look", [name for name, t in CAPTION_TEMPLATES.items() if t.get("editor")])
def test_a_look_is_drawn_exactly_like_in_the_clip_editor(tmp_path, look):
    words, lines = _captions(tmp_path, look, ["and", "then", "he", "just", "went", "over"])
    document = EditDocument(
        segments=[{"id": "s", "start": 0, "end": 60}],
        words=[{**word, "id": str(i)} for i, word in enumerate(words)],
        captions={**CAPTION_TEMPLATES[look]["editor"], "y": CAPTION_TEMPLATES[look]["position_y"]},
    )
    write_ass(tmp_path / "editor.ass", document, 1080, 1920)
    drawn = [line for line in (tmp_path / "editor.ass").read_text().splitlines() if line.startswith("Dialogue:")]
    assert [line.replace(",Look", ",Default") for line in lines] == drawn


def test_a_long_caption_wraps_instead_of_running_off_the_picture(tmp_path):
    _, lines = _captions(tmp_path, "default", ["unbelievable", "extraordinary", "championship", "performance"])
    assert lines and all("\\N" in line for line in lines)
