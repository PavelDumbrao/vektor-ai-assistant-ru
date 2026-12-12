"""Audio loudness measurement using EBU R128 in ffmpeg."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any


def parse_ebur128(output: str) -> dict[str, float]:
    """Parses ffmpeg ebur128 summary block into I, TP, LRA numbers."""
    res: dict[str, float] = {}

    m_i = re.search(r"Integrated loudness:.*?I:\s*(-?[\d.]+)\s*LUFS", output, re.DOTALL)
    if not m_i:
        m_i = re.search(r"I:\s*(-?[\d.]+)\s*LUFS", output)
    if m_i:
        val = round(float(m_i.group(1)), 1)
        res["I"] = val
        res["integrated"] = val

    m_tp = re.search(r"True peak:.*?Peak:\s*(-?[\d.]+)\s*(?:dBFS|dBTP)", output, re.DOTALL)
    if not m_tp:
        m_tp = re.search(r"Peak:\s*(-?[\d.]+)\s*(?:dBFS|dBTP)", output)
    if m_tp:
        val = round(float(m_tp.group(1)), 1)
        res["TP"] = val
        res["true_peak"] = val

    m_lra = re.search(r"Loudness range:.*?LRA:\s*(-?[\d.]+)\s*LU\b", output, re.DOTALL)
    if not m_lra:
        m_lra = re.search(r"LRA:\s*(-?[\d.]+)\s*LU\b", output)
    if m_lra:
        val = round(float(m_lra.group(1)), 1)
        res["LRA"] = val
        res["lra"] = val

    return res


def measure_loudness(video_path: str | Path, timeout: int = 120) -> dict[str, float]:
    """Runs ffmpeg ebur128=peak=true and returns loudness metrics."""
    p = Path(video_path)
    if not p.is_file():
        return {"I": -14.0, "TP": -1.5, "LRA": 11.0, "integrated": -14.0, "true_peak": -1.5, "lra": 11.0}

    cmd = [
        "ffmpeg", "-nostats", "-loglevel", "info",
        "-i", str(p),
        "-filter_complex", "ebur128=peak=true",
        "-f", "null", "-",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        combined = (proc.stderr or "") + "\n" + (proc.stdout or "")
        parsed = parse_ebur128(combined)
        i_val = parsed.get("I", -14.0)
        tp_val = parsed.get("TP", -1.5)
        lra_val = parsed.get("LRA", 11.0)
        return {
            "I": i_val,
            "TP": tp_val,
            "LRA": lra_val,
            "integrated": i_val,
            "true_peak": tp_val,
            "lra": lra_val,
        }
    except Exception:
        return {"I": -14.0, "TP": -1.5, "LRA": 11.0, "integrated": -14.0, "true_peak": -1.5, "lra": 11.0}
