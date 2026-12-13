import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from studio.tools import cut  # noqa: E402


def test_segments_may_be_reordered_but_not_overlap():
    segs = cut._segments([{"start": 26.9, "end": 29.8}, {"start": 11.4, "end": 20.0}], 42.7)
    assert segs == [(26.9, 29.8), (11.4, 20.0)]
    with pytest.raises(cut.ToolError, match="пересекается"):
        cut._segments([{"start": 10.0, "end": 20.0}, {"start": 15.0, "end": 25.0}], 42.7)
    with pytest.raises(cut.ToolError, match="короче"):
        cut._segments([{"start": 10.0, "end": 10.2}], 42.7)


def test_words_follow_the_new_order():
    words = [{"text": "a", "start": 1.0, "end": 1.5}, {"text": "b", "start": 5.0, "end": 5.5}]
    out = cut._remap_words(words, [(4.5, 6.0), (0.5, 2.0)])
    assert [w["text"] for w in out] == ["b", "a"]
    assert out[0]["start"] == 0.5 and out[1]["start"] == pytest.approx(2.0)
