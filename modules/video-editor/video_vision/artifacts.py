"""Detection of visual defects: black frames and frozen video segments."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any


def parse_blackdetect(output: str) -> list[dict[str, float]]:
    """Parses ffmpeg blackdetect lines into list of {start, end, duration}."""
    segments: list[dict[str, float]] = []
    # Pattern: black_start:([0-9.]+) black_end:([0-9.]+) black_duration:([0-9.]+)
    pattern = re.compile(
        r"black_start:\s*([0-9.]+)\s+black_end:\s*([0-9.]+)\s+black_duration:\s*([0-9.]+)"
    )
    for match in pattern.finditer(output):
        try:
            st = round(float(match.group(1)), 3)
            en = round(float(match.group(2)), 3)
            dur = round(float(match.group(3)), 3)
            segments.append({"start": st, "end": en, "duration": dur})
        except (ValueError, IndexError):
            continue
    return segments


def parse_freezedetect(output: str) -> list[dict[str, float]]:
    """Parses ffmpeg freezedetect lines into list of {start, end, duration}."""
    segments: list[dict[str, float]] = []
    # Lines often appear as:
    # freeze_start: 1.234
    # freeze_duration: 0.567
    # freeze_end: 1.801
    cur_start: float | None = None
    cur_dur: float | None = None

    for line in output.splitlines():
        m_start = re.search(r"freeze_start:\s*([0-9.]+)", line)
        if m_start:
            try:
                cur_start = round(float(m_start.group(1)), 3)
            except ValueError:
                cur_start = None

        m_dur = re.search(r"freeze_duration:\s*([0-9.]+)", line)
        if m_dur:
            try:
                cur_dur = round(float(m_dur.group(1)), 3)
            except ValueError:
                cur_dur = None

        m_end = re.search(r"freeze_end:\s*([0-9.]+)", line)
        if m_end:
            try:
                end_val = round(float(m_end.group(1)), 3)
                if cur_start is not None:
                    dur_val = cur_dur if cur_dur is not None else round(end_val - cur_start, 3)
                    segments.append({"start": cur_start, "end": end_val, "duration": dur_val})
                cur_start = None
                cur_dur = None
            except ValueError:
                pass

    return segments


def detect_black_segments(video_path: str | Path, min_duration: float = 0.08, pic_th: float = 0.98, timeout: int = 120) -> list[dict[str, float]]:
    """Runs ffmpeg blackdetect filter and extracts black frame intervals."""
    p = Path(video_path)
    if not p.is_file():
        return []

    cmd = [
        "ffmpeg", "-nostats", "-loglevel", "info",
        "-i", str(p),
        "-vf", f"blackdetect=d={min_duration}:pic_th={pic_th}",
        "-f", "null", "-",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        output = (proc.stderr or "") + "\n" + (proc.stdout or "")
        return parse_blackdetect(output)
    except Exception:
        return []


def detect_freeze_segments(video_path: str | Path, noise: float = 0.003, min_duration: float = 0.5, timeout: int = 120) -> list[dict[str, float]]:
    """Runs ffmpeg freezedetect filter and extracts frozen frame intervals."""
    p = Path(video_path)
    if not p.is_file():
        return []

    cmd = [
        "ffmpeg", "-nostats", "-loglevel", "info",
        "-i", str(p),
        "-vf", f"freezedetect=n={noise}:d={min_duration}",
        "-f", "null", "-",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        output = (proc.stderr or "") + "\n" + (proc.stdout or "")
        return parse_freezedetect(output)
    except Exception:
        return []
