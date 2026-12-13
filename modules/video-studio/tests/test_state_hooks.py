"""Harness rules: freehand pixels are denied, gated tools wait until the agent has opened every sheet."""
import asyncio
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from studio import hooks, state  # noqa: E402


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.setenv("STUDIO_JOB", str(tmp_path))
    (tmp_path / "work").mkdir()
    return tmp_path


def _pre(tool, **tool_input):
    return asyncio.run(hooks.pre_tool_use({"tool_name": tool, "tool_input": tool_input}, "tu1", None))


def _post_read(path):
    return asyncio.run(hooks.post_tool_use({"tool_name": "Read", "tool_input": {"file_path": path}}, "tu2", None))


def test_freehand_ffmpeg_is_denied(job):
    out = _pre("Bash", command="ffmpeg -i in/a.mp4 -vf drawtext=text=hi work/x.mp4")
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "drawtext" in out["hookSpecificOutput"]["permissionDecisionReason"]
    assert _pre("Bash", command="npx remotion render src/index.ts Main out.mp4")["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert _pre("Bash", command="ffmpeg -nostdin -ss 3 -i in/a.mp4 -frames:v 1 work/f.png") == {}
    assert _pre("Bash", command="ffprobe -v error -show_format in/a.mp4") == {}


def test_writing_to_out_is_denied(job):
    assert _pre("Bash", command="cp work/cut/cut.mp4 out/final.mp4")["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_gated_tool_requires_watching_every_sheet(job):
    video = job / "work" / "cut.mp4"
    video.write_bytes(b"x" * 2048)
    state.register_artifact("cut", video)
    denied = _pre("mcp__studio__deliver", summary="готово")
    assert denied["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "watch" in denied["hookSpecificOutput"]["permissionDecisionReason"]
    sheets = [str(job / "work" / f"sheet_0{i}.jpg") for i in range(3)]
    state.require_views(state.sha(video), sheets)
    _post_read(sheets[0])
    still = _pre("mcp__studio__deliver", summary="готово")
    assert still["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "sheet_01" in still["hookSpecificOutput"]["permissionDecisionReason"]
    _post_read(sheets[1])
    _post_read(sheets[2])
    assert _pre("mcp__studio__deliver", summary="готово") == {}
    assert state.load()["artifacts"]["cut"]["viewed"] is True


def test_new_version_resets_the_gate(job):
    v1 = job / "work" / "cut.mp4"
    v1.write_bytes(b"a" * 2048)
    state.register_artifact("cut", v1)
    state.require_views(state.sha(v1), [str(job / "s1.jpg")])
    _post_read(str(job / "s1.jpg"))
    assert _pre("mcp__studio__deliver", summary="x") == {}
    v2 = job / "work" / "cut2.mp4"
    v2.write_bytes(b"b" * 2048)
    state.register_artifact("cut2", v2)
    assert _pre("mcp__studio__deliver", summary="x")["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_ungated_tools_pass(job):
    assert _pre("mcp__studio__probe", path="in/a.mov") == {}
    assert _pre("Read", file_path="work/notes.md") == {}


def test_artifact_modified_outside_the_studio_is_rejected(job):
    video = job / "work" / "cut.mp4"
    video.write_bytes(b"a" * 2048)
    state.register_artifact("cut", video)
    state.require_views(state.sha(video), [str(job / "s1.jpg")])
    _post_read(str(job / "s1.jpg"))
    assert _pre("mcp__studio__deliver", summary="x") == {}
    video.write_bytes(b"b" * 2048)  # e.g. ffmpeg loudnorm via a python script, then mv over the original
    out = _pre("mcp__studio__deliver", summary="x")
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "вне студии" in out["hookSpecificOutput"]["permissionDecisionReason"]


def test_sound_artifact_inherits_viewed(job):
    v1 = job / "work" / "cut.mp4"
    v1.write_bytes(b"a" * 2048)
    state.register_artifact("cut", v1)
    state.require_views(state.sha(v1), [str(job / "s1.jpg")])
    _post_read(str(job / "s1.jpg"))
    v2 = job / "work" / "cut-sound.mp4"
    v2.write_bytes(b"c" * 2048)
    state.register_artifact("cut-sound", v2, viewed=True)
    assert state.unviewed() == []
