"""look: color grading presets from 0.7 pipeline (neutral_punch, warm_lift).

Frames are color-corrected without modifying cuts, seams, or timing.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from claude_agent_sdk import tool

from .. import config, state
from .common import json_result, rel, run, text_result, video_info

# Anchors from 0.7 engine/scripts/grade.py (lines 19-24):
# subtle (strength 0.2), normal (strength 0.6), strong (strength 1.0)
# (shadow lift, contrast, saturation, gamma, brightness, temperature)
_STRENGTH_ANCHORS = {
    0.2: (0.02, 1.04, 1.03, 1.03, 0.02, 5600.0),
    0.6: (0.04, 1.08, 1.08, 1.06, 0.04, 5200.0),
    1.0: (0.06, 1.12, 1.16, 1.10, 0.06, 4400.0),
}


def _interpolate(s: float) -> tuple[float, float, float, float, float, float]:
    if s <= 0.6:
        t = (s - 0.2) / 0.4
        a1 = _STRENGTH_ANCHORS[0.2]
        a2 = _STRENGTH_ANCHORS[0.6]
    else:
        t = (s - 0.6) / 0.4
        a1 = _STRENGTH_ANCHORS[0.6]
        a2 = _STRENGTH_ANCHORS[1.0]

    return tuple(a1[i] + t * (a2[i] - a1[i]) for i in range(6))


def grade_filter(preset: str, strength: float = 0.6) -> str:
    """Build pure ffmpeg video filter chain for the given preset and strength."""
    if preset == "none":
        return ""
    if preset not in ("neutral_punch", "warm_lift"):
        raise ValueError(f"неизвестный пресет '{preset}': допустимы neutral_punch, warm_lift")
    if not (0.2 <= strength <= 1.0):
        raise ValueError(f"strength вне диапазона 0.2–1.0: {strength}")

    lift, con, sat, gam, bri, temp = _interpolate(strength)
    if preset == "neutral_punch":
        sat = 1.0 + (sat - 1.0) * 0.4
        temp_val = None
    else:
        temp_val = int(round(temp))

    chain = [
        f"curves=all='0/{lift:.3f} 0.5/{0.5 + lift * 2:.3f} 1/0.99'",
        f"eq=brightness={bri:.3f}:contrast={con:.3f}:saturation={sat:.3f}:gamma={gam:.3f}",
    ]
    if temp_val:
        chain.append(f"colortemperature=temperature={temp_val}")
    chain.append("unsharp=5:5:0.3")
    return ",".join(chain)


def _latest() -> tuple[str, dict] | None:
    st = state.load()
    name = st.get("latest")
    art = (st.get("artifacts") or {}).get(name or "")
    return (name, art) if art else None


def _make_compare(src: Path, vf: str, out_dir: Path) -> Path:
    info = video_info(src)
    dur = float(info.get("duration") or 0.0)
    t = max(0.0, dur * 0.35)
    before_png = out_dir / "grade_before.png"
    after_png = out_dir / "grade_after.png"
    compare_png = out_dir / "compare.png"

    cmd_before = [
        config.FFMPEG, "-nostdin", "-v", "error", "-y", "-ss", f"{t:.3f}",
        "-i", str(src), "-frames:v", "1", str(before_png)
    ]
    res1 = run(cmd_before, timeout=60, nice=True)
    if res1.returncode != 0 or not before_png.is_file():
        raise RuntimeError(f"ошибка извлечения исходного кадра: {(res1.stderr or '')[-300:]}")

    cmd_after = [
        config.FFMPEG, "-nostdin", "-v", "error", "-y", "-ss", f"{t:.3f}",
        "-i", str(src), "-vf", vf, "-frames:v", "1", str(after_png)
    ]
    res2 = run(cmd_after, timeout=60, nice=True)
    if res2.returncode != 0 or not after_png.is_file():
        raise RuntimeError(f"ошибка создания кадра с цветокоррекцией: {(res2.stderr or '')[-300:]}")

    cmd_stack = [
        config.FFMPEG, "-nostdin", "-v", "error", "-y",
        "-i", str(before_png), "-i", str(after_png),
        "-filter_complex", "hstack=inputs=2", str(compare_png)
    ]
    res3 = run(cmd_stack, timeout=60, nice=True)
    if res3.returncode != 0 or not compare_png.is_file():
        raise RuntimeError(f"ошибка склейки кадра сравнения: {(res3.stderr or '')[-300:]}")

    return compare_png


@tool(
    "look",
    "Цветокоррекция последней версии видео пресетами конвейера 0.7 (neutral_punch, warm_lift). "
    "Можно сначала сделать preview_only для сравнения кадров.",
    {
        "type": "object",
        "required": ["preset"],
        "properties": {
            "preset": {"type": "string", "enum": ["neutral_punch", "warm_lift"]},
            "strength": {"type": "number", "description": "0.2–1.0, по умолчанию 0.6"},
            "preview_only": {"type": "boolean", "description": "только сравнение кадров без новой версии"},
        },
    },
)
async def look(args):
    args = args or {}
    latest = _latest()
    if not latest:
        return text_result("нет версии: сначала cut", True)
    name, art = latest
    src = Path(art["path"])
    try:
        if not src.is_file() or state.sha(src) != art.get("sha"):
            return text_result("файл последней версии изменён вне студии: собери его заново инструментом cut", True)
    except OSError:
        return text_result("файл последней версии изменён вне студии: собери его заново инструментом cut", True)

    preset = args.get("preset")
    if not preset or preset not in ("neutral_punch", "warm_lift"):
        return text_result(f"неизвестный пресет '{preset}': допустимы neutral_punch, warm_lift", True)

    raw_strength = args.get("strength")
    try:
        strength = 0.6 if raw_strength is None else float(raw_strength)
    except (TypeError, ValueError):
        return text_result(f"некорректное значение силы: {raw_strength}", True)

    if not (0.2 <= strength <= 1.0):
        return text_result(f"сила {strength} вне диапазона 0.2–1.0", True)

    preview_only = bool(args.get("preview_only", False))

    try:
        vf = grade_filter(preset, strength)
    except ValueError as exc:
        return text_result(str(exc), True)

    new_name = f"{name}-look"
    out_dir = config.job_dir() / "work" / new_name
    out_dir.mkdir(parents=True, exist_ok=True)
    dst = out_dir / f"{new_name}.mp4"

    try:
        compare_path = _make_compare(src, vf, out_dir)
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        return text_result(str(exc), True)

    if preview_only:
        return json_result({
            "compare": rel(compare_path),
            "preset": preset,
            "strength": strength,
            "next": "открой через Read; если нравится — вызови look без preview_only",
        })

    try:
        res = run([
            config.FFMPEG, "-nostdin", "-y", "-i", str(src), "-vf", vf,
            "-c:v", "libx264", "-crf", "18", "-preset", "medium", "-pix_fmt", "yuv420p",
            "-c:a", "copy", "-movflags", "+faststart", str(dst)
        ], timeout=1800, nice=True)
    except subprocess.TimeoutExpired:
        return text_result("таймаут ffmpeg при цветокоррекции (1800 с)", True)

    if res.returncode != 0 or not dst.is_file():
        return text_result(f"ошибка цветокоррекции ffmpeg: {(res.stderr or '')[-500:]}", True)

    words = src.parent / "words.json"
    if words.is_file():
        (out_dir / "words.json").write_bytes(words.read_bytes())

    state.register_artifact(
        new_name,
        dst,
        kind="look",
        viewed=bool(art.get("viewed")),
        seams=art.get("seams"),
        preset=preset,
        strength=strength,
    )
    state.event("look", name=new_name, preset=preset, strength=strength)
    return json_result({
        "video": rel(dst),
        "preset": preset,
        "strength": strength,
        "compare": rel(compare_path),
        "next": "Цветокоррекция применена. Дальше sound (или графика, когда появится).",
    })


if not callable(look):
    type(look).__call__ = lambda self, *a, **kw: self.handler(*a, **kw)

