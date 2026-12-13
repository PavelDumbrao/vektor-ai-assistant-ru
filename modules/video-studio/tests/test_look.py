"""Tests for studio/tools/look.py: presets, strength interpolation, ffmpeg execution, gate."""
from __future__ import annotations

import asyncio
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from studio import config, state  # noqa: E402
from studio.tools.common import video_info  # noqa: E402
from studio.tools.look import grade_filter, look  # noqa: E402
from studio.tools.server import tool_names  # noqa: E402


@pytest.fixture
def job_env(tmp_path, monkeypatch):
    monkeypatch.setenv("STUDIO_JOB", str(tmp_path))
    (tmp_path / "work").mkdir(parents=True, exist_ok=True)
    state.save({"artifacts": {}, "views": {}, "events": []})
    return tmp_path


def _create_synthetic_video(dst: Path, duration: int = 1) -> Path:
    cmd = [
        "nice", "-n", "10", config.FFMPEG, "-nostdin", "-y",
        "-f", "lavfi", "-i", f"testsrc2=size=360x640:d={duration}:r=30",
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
        "-t", str(duration), str(dst)
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    assert res.returncode == 0, f"ffmpeg create synthetic failed: {res.stderr}"
    assert dst.is_file()
    return dst


def _frame_yavg(video_path: Path) -> float:
    cmd = [
        "nice", "-n", "10", config.FFMPEG, "-hide_banner", "-nostats", "-i", str(video_path),
        "-vf", "signalstats,metadata=print:key=lavfi.signalstats.YAVG",
        "-frames:v", "1", "-f", "null", "-"
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    m = re.search(r"YAVG=([\d.]+)", res.stderr)
    assert m, f"could not extract YAVG: {res.stderr}"
    return float(m.group(1))


def test_grade_filter_presets_and_strengths():
    # 1. Non-empty string for both presets
    wf_norm = grade_filter("warm_lift", 0.6)
    np_norm = grade_filter("neutral_punch", 0.6)
    assert bool(wf_norm)
    assert bool(np_norm)
    assert "colortemperature=" in wf_norm
    assert "colortemperature=" not in np_norm

    # 2. Varies with strength (0.3 vs 1.0 are not equal)
    wf_03 = grade_filter("warm_lift", 0.3)
    wf_10 = grade_filter("warm_lift", 1.0)
    assert wf_03 != wf_10

    np_03 = grade_filter("neutral_punch", 0.3)
    np_10 = grade_filter("neutral_punch", 1.0)
    assert np_03 != np_10

    # 3. Strength out of bounds [0.2, 1.0] raises ValueError
    with pytest.raises(ValueError):
        grade_filter("warm_lift", 0.19)
    with pytest.raises(ValueError):
        grade_filter("warm_lift", 1.01)
    with pytest.raises(ValueError):
        grade_filter("neutral_punch", -0.1)
    with pytest.raises(ValueError):
        grade_filter("neutral_punch", 2.0)

    # 4. Unknown preset raises ValueError
    with pytest.raises(ValueError):
        grade_filter("unknown_preset", 0.6)


def test_synthetic_warm_lift(job_env):
    src_dir = job_env / "work" / "cut"
    src_dir.mkdir(parents=True, exist_ok=True)
    src = src_dir / "cut.mp4"
    _create_synthetic_video(src, duration=1)
    (src_dir / "words.json").write_text(json.dumps([{"word": "тест", "start": 0.1, "end": 0.9}]), encoding="utf-8")

    state.register_artifact("cut", src, viewed=True, seams=[[0.0, 1.0]])

    res = asyncio.run(look({"preset": "warm_lift", "strength": 0.8}))
    assert not res.get("is_error"), f"look failed: {res}"

    data = json.loads(res["content"][0]["text"])
    assert data["preset"] == "warm_lift"
    assert data["strength"] == 0.8

    dst = job_env / data["video"]
    assert dst.is_file()

    # Duration within ±0.1s
    info_src = video_info(src)
    info_dst = video_info(dst)
    assert abs(info_dst["duration"] - info_src["duration"]) <= 0.1

    # Mean frame color differs
    y_src = _frame_yavg(src)
    y_dst = _frame_yavg(dst)
    assert abs(y_dst - y_src) > 0.5, f"y_src={y_src}, y_dst={y_dst} — color did not change significantly"

    # Comparison frame exists
    compare = job_env / data["compare"]
    assert compare.is_file()

    # words.json copied beside output
    assert (dst.parent / "words.json").is_file()

    # State registered
    st = state.load()
    assert st["latest"] == "cut-look"
    art = st["artifacts"]["cut-look"]
    assert art["kind"] == "look"
    assert art["viewed"] is True
    assert art["preset"] == "warm_lift"
    assert art["strength"] == 0.8
    assert art["seams"] == [[0.0, 1.0]]


def test_gate_modified_outside_studio(job_env):
    src_dir = job_env / "work" / "cut"
    src_dir.mkdir(parents=True, exist_ok=True)
    src = src_dir / "cut.mp4"
    _create_synthetic_video(src, duration=1)
    state.register_artifact("cut", src, viewed=True)

    # Tamper with file
    src.write_bytes(src.read_bytes() + b"\x00\x00tampered")

    res = asyncio.run(look({"preset": "warm_lift", "strength": 0.6}))
    assert res.get("is_error") is True
    assert "изменён вне студии" in res["content"][0]["text"]


def test_preview_only(job_env):
    src_dir = job_env / "work" / "cut"
    src_dir.mkdir(parents=True, exist_ok=True)
    src = src_dir / "cut.mp4"
    _create_synthetic_video(src, duration=1)
    state.register_artifact("cut", src, viewed=True)

    res = asyncio.run(look({"preset": "warm_lift", "strength": 0.6, "preview_only": True}))
    assert not res.get("is_error")

    data = json.loads(res["content"][0]["text"])
    compare = job_env / data["compare"]
    assert compare.is_file()
    assert "открой через Read; если нравится — вызови look без preview_only" in data["next"]

    # Full render mp4 must NOT have been created
    out_mp4 = job_env / "work" / "cut-look" / "cut-look.mp4"
    assert not out_mp4.is_file()

    # Latest artifact must still be original 'cut'
    st = state.load()
    assert st["latest"] == "cut"


def test_neutral_punch_apply(job_env):
    src_dir = job_env / "work" / "cut"
    src_dir.mkdir(parents=True, exist_ok=True)
    src = src_dir / "cut.mp4"
    _create_synthetic_video(src, duration=1)
    state.register_artifact("cut", src, viewed=True)

    res = asyncio.run(look({"preset": "neutral_punch", "strength": 0.6}))
    assert not res.get("is_error")

    data = json.loads(res["content"][0]["text"])
    dst = job_env / data["video"]
    assert dst.is_file()

    compare = job_env / data["compare"]
    assert compare.is_file()


def test_server_tools_order():
    names = tool_names()
    assert "mcp__studio__look" in names
    idx_sound = names.index("mcp__studio__sound")
    idx_look = names.index("mcp__studio__look")
    idx_gfx = names.index("mcp__studio__render_graphics")
    assert idx_sound < idx_look < idx_gfx
