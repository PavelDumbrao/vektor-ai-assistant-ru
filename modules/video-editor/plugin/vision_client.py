"""Client for invoking video_vision harness via subprocess."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

from . import engine

PYTHON_BIN_PRIMARY = Path("/opt/vektor/video-vision/venv/bin/python")
LIB_DIR_PRIMARY = Path("/opt/vektor/video-vision/lib")
REPO_ROOT = Path(__file__).resolve().parent.parent


def _get_python_bin() -> Path:
    if PYTHON_BIN_PRIMARY.is_file():
        return PYTHON_BIN_PRIMARY
    # Fallback to current python if video_vision can be imported
    return Path(os.sys.executable)


def is_available() -> bool:
    """Returns True if video-vision venv is installed or executable."""
    return PYTHON_BIN_PRIMARY.is_file()


def analyze(
    video: str | Path,
    out_dir: str | Path,
    step: float = 0.5,
    words: Any = None,
    overlays: Any = None,
    seams: list[float] | None = None,
    canvas: str = "1080x1920",
    timeout: int = 180,
    skip_sheets: bool = False,
) -> dict[str, Any]:
    """Runs video_vision analyze CLI and returns the parsed analysis.json dictionary.
    
    Raises VideoEditorError('video_vision_unavailable') on failure.
    """
    video_path = Path(video).resolve()
    if not video_path.is_file():
        raise engine.VideoEditorError(f"video_not_found:{video_path}")

    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)

    py_bin = _get_python_bin()
    if not py_bin.is_file():
        raise engine.VideoEditorError("video_vision_unavailable")

    env = dict(os.environ)
    paths = [str(LIB_DIR_PRIMARY), str(REPO_ROOT)]
    if "PYTHONPATH" in env:
        paths.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = ":".join(paths)

    cmd = [
        str(py_bin),
        "-m", "video_vision",
        "analyze", str(video_path),
        "--out", str(out),
        "--step", str(step),
        "--canvas", str(canvas),
    ]

    # Handle words (path, json string, or write to tmp)
    words_tmp = None
    if words is not None:
        if isinstance(words, (str, Path)) and Path(words).is_file():
            cmd += ["--words", str(Path(words).resolve())]
        else:
            words_tmp = out / ".words_tmp.json"
            words_tmp.write_text(json.dumps(words, ensure_ascii=False), encoding="utf-8")
            cmd += ["--words", str(words_tmp)]

    # Handle overlays
    overlays_tmp = None
    if overlays is not None:
        if isinstance(overlays, (str, Path)) and Path(overlays).is_file():
            cmd += ["--overlays", str(Path(overlays).resolve())]
        else:
            overlays_tmp = out / ".overlays_tmp.json"
            overlays_tmp.write_text(json.dumps(overlays, ensure_ascii=False), encoding="utf-8")
            cmd += ["--overlays", str(overlays_tmp)]

    # Handle seams
    if seams:
        seams_arg = ",".join(f"{float(s):.3f}" for s in seams)
        cmd += ["--seams", seams_arg]

    if skip_sheets:
        cmd.append("--skip-sheets")

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        if proc.returncode != 0:
            err = proc.stderr[-400:] if proc.stderr else proc.stdout[-400:]
            raise engine.VideoEditorError(f"video_vision_unavailable:{err.strip()}")
    except subprocess.TimeoutExpired as exc:
        raise engine.VideoEditorError("video_vision_unavailable:timeout") from exc
    except OSError as exc:
        raise engine.VideoEditorError(f"video_vision_unavailable:{exc}") from exc
    finally:
        if words_tmp and words_tmp.is_file():
            words_tmp.unlink(missing_ok=True)
        if overlays_tmp and overlays_tmp.is_file():
            overlays_tmp.unlink(missing_ok=True)

    analysis_file = out / "analysis.json"
    if not analysis_file.is_file():
        raise engine.VideoEditorError("video_vision_unavailable:missing_analysis_json")

    try:
        return json.loads(analysis_file.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise engine.VideoEditorError("video_vision_unavailable:invalid_json") from exc
