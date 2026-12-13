import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from studio.tools import probe  # noqa: E402


def test_words_from_dtw_joins_subtokens_and_uses_onsets():
    asr = {"transcription": [{"tokens": [
        {"text": "[_BEG_]", "t_dtw": -1, "offsets": {"from": 0, "to": 0}},
        {"text": " Каж", "t_dtw": 12, "offsets": {"from": 0, "to": 3080}},
        {"text": "дая", "t_dtw": 30, "offsets": {"from": 0, "to": 3080}},
        {"text": " модель,", "t_dtw": 55, "offsets": {"from": 0, "to": 0}},
        {"text": " она", "t_dtw": 300, "offsets": {"from": 0, "to": 0}},
    ]}]}
    words = probe.words_from_dtw(asr)
    assert [w["text"] for w in words] == ["Каждая", "модель,", "она"]
    assert words[0]["start"] == 0.12 and words[0]["end"] == 0.55
    assert words[1]["end"] == 1.75  # capped at 1.2 s after start, not stretched to the next word 2.45 s later
    assert words[2]["end"] == 3.35
    assert all(w["end"] > w["start"] for w in words)
