"""Helpers shared by studio tools: subprocess, ffprobe, paths inside the job, tool results."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from .. import config


class ToolError(RuntimeError):
    pass


def run(cmd: list[str], timeout: int = 900, nice: bool = False) -> subprocess.CompletedProcess:
    full = (config.NICE + cmd) if nice else cmd
    return subprocess.run(full, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)


def ffprobe(path: Path) -> dict:
    proc = run([config.FFPROBE, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)], timeout=60)
    return json.loads(proc.stdout or "{}")


def video_info(path: Path) -> dict:
    data = ffprobe(path)
    v = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), {})
    a = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), None)
    w, h = int(v.get("width") or 0), int(v.get("height") or 0)
    rot = 0
    for sd in v.get("side_data_list") or []:
        if "rotation" in sd:
            rot = abs(int(float(sd["rotation"])))
    rot = rot or abs(int(float((v.get("tags") or {}).get("rotate") or 0)))
    if rot in (90, 270):
        w, h = h, w
    fps = v.get("r_frame_rate", "30/1")
    try:
        num, den = fps.split("/")
        fps_f = float(num) / float(den)
    except (ValueError, ZeroDivisionError):
        fps_f = 30.0
    return {"width": w, "height": h, "vertical": h > w, "fps": round(fps_f, 3),
            "duration": round(float((data.get("format") or {}).get("duration") or 0), 3),
            "vcodec": v.get("codec_name"), "acodec": (a or {}).get("codec_name"), "has_audio": a is not None}


def canvas_for(info: dict) -> tuple[int, int]:
    return config.CANVAS_V if info["vertical"] else config.CANVAS_H


def job_path(rel: str) -> Path:
    """Resolve a path the agent gave us; it must stay inside the job dir."""
    job = config.job_dir()
    p = (job / rel).resolve() if not Path(rel).is_absolute() else Path(rel).resolve()
    if not str(p).startswith(str(job) + "/"):
        raise ToolError(f"путь вне папки задания: {rel}")
    return p


def text_result(text: str, is_error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "is_error": is_error}


def json_result(data: dict, is_error: bool = False) -> dict:
    return text_result(json.dumps(data, ensure_ascii=False, indent=1), is_error)


def rel(p: Path) -> str:
    try:
        return str(p.relative_to(config.job_dir()))
    except ValueError:
        return str(p)
