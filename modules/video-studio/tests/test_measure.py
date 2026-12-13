"""Тесты studio/measure.py на синтетических роликах (ffmpeg в tmp_path). Whisper не запускается, сети нет."""
import subprocess
from pathlib import Path

import pytest

from studio import measure as mz

FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
ENC = ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac"]


def _ff(*args: str) -> None:
    proc = subprocess.run(["ffmpeg", "-v", "error", "-y", *args], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0, proc.stderr


def _clip(path: Path, size: str = "1080x1920", dur: int = 3) -> Path:
    """Чистый ролик: testsrc2 с тишиной, H.264 + AAC."""
    _ff("-f", "lavfi", "-i", f"testsrc2=size={size}:rate=30:duration={dur}",
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-shortest", *ENC, str(path))
    return path


def _tone(path: Path, af: str) -> Path:
    """Синус 440 Гц под testsrc2 с аудиофильтром af."""
    _ff("-f", "lavfi", "-i", "testsrc2=size=1080x1920:rate=30:duration=5",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=5", "-af", af, *ENC, str(path))
    return path


def test_public_api_exists():
    for name in ("probe", "is_vertical", "transcript", "measure"):
        assert callable(getattr(mz, name))


def test_is_vertical_respects_rotation(tmp_path):
    land = _clip(tmp_path / "land.mp4", size="1280x720", dur=1)
    rot = tmp_path / "rot.mp4"
    _ff("-display_rotation:v:0", "90", "-i", str(land), "-c", "copy", str(rot))  # поворот в display matrix
    assert mz.is_vertical(rot) is True
    assert mz.is_vertical(land) is False


def test_size_ok_without_source(tmp_path):
    res = mz.measure(_clip(tmp_path / "v.mp4"), tmp_path / "out")
    assert not any("Размер" in i for i in res["issues"]), res["issues"]
    assert res["metrics"]["target"] == "1080x1920"


def test_size_mismatch_with_vertical_source(tmp_path):
    video = _clip(tmp_path / "v.mp4", size="720x1280")
    source = _clip(tmp_path / "src.mp4")
    res = mz.measure(video, tmp_path / "out", source=source)
    assert any(i.startswith("Размер 720×1280") for i in res["issues"]), res["issues"]
    assert not res["ok"]


def test_black_segment_detected(tmp_path):
    video = tmp_path / "black.mp4"
    _ff("-f", "lavfi", "-i", "color=black:size=1080x1920:rate=30:duration=1",
        "-f", "lavfi", "-i", "testsrc2=size=1080x1920:rate=30:duration=2",
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
        "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]", "-map", "[v]", "-map", "2:a", "-shortest",
        *ENC, str(video))
    res = mz.measure(video, tmp_path / "out")
    assert any(i.startswith("Чёрные кадры") for i in res["issues"]), res["issues"]


@pytest.mark.parametrize("x, expect_issue", [
    ("-200", True),           # текст уходит за левый край кадра
    ("(w-text_w)/2", False),  # тот же текст по центру
])
def test_large_text_at_edge(tmp_path, x, expect_issue):
    video = tmp_path / "text.mp4"
    _ff("-f", "lavfi", "-i", "testsrc2=size=1080x1920:rate=30:duration=3",
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-shortest",
        "-vf", f"drawtext=fontfile={FONT}:text='ПРИМЕР':fontsize=160:fontcolor=white:x={x}:y=900",
        *ENC, str(video))
    res = mz.measure(video, tmp_path / "out")
    has_issue = any(i.startswith("Крупный текст") for i in res["issues"])
    assert has_issue == expect_issue, res["metrics"].get("text_cut_seconds")


def test_loudness_quiet_vs_normalized(tmp_path):
    quiet = mz.measure(_tone(tmp_path / "quiet.mp4", "volume=-30dB"), tmp_path / "q")
    assert any(i.startswith("Громкость") for i in quiet["issues"]), quiet["metrics"]
    norm = mz.measure(_tone(tmp_path / "norm.mp4", "volume=-30dB,loudnorm=I=-14:TP=-1.5"), tmp_path / "n")
    assert not any(i.startswith("Громкость") for i in norm["issues"]), norm["metrics"]


def test_face_check_no_issue_when_source_has_no_faces(tmp_path):
    res = mz.measure(_clip(tmp_path / "v.mp4"), tmp_path / "out", source=_clip(tmp_path / "src.mp4"))
    assert not any(i.startswith("Лицо пропало") for i in res["issues"]), res["metrics"]
