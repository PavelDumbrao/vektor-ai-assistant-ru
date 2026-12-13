"""sound: loudness to broadcast level (two-pass loudnorm). Video stream is copied, frames do not change."""
from __future__ import annotations

import json
import re
from pathlib import Path

from claude_agent_sdk import tool

from .. import config, state
from .common import json_result, rel, run, text_result


def _latest() -> tuple[str, dict] | None:
    st = state.load()
    name = st.get("latest")
    art = (st.get("artifacts") or {}).get(name or "")
    return (name, art) if art else None


def loudnorm(src: Path, dst: Path, target: float, tp: float) -> dict:
    first = run([config.FFMPEG, "-nostdin", "-hide_banner", "-nostats", "-i", str(src), "-af",
                 f"loudnorm=I={target}:TP={tp}:LRA=11:print_format=json", "-f", "null", "-"], timeout=900, nice=True)
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", first.stderr, re.S)
    if not m:
        raise RuntimeError("loudnorm pass 1 failed: " + (first.stderr or "")[-300:])
    meas = json.loads(m.group(0))
    af = (f"loudnorm=I={target}:TP={tp}:LRA=11:measured_I={meas['input_i']}:measured_TP={meas['input_tp']}:"
          f"measured_LRA={meas['input_lra']}:measured_thresh={meas['input_thresh']}:offset={meas['target_offset']}:"
          "linear=true:print_format=summary")
    second = run([config.FFMPEG, "-nostdin", "-v", "error", "-y", "-i", str(src), "-af", af, "-ar", "48000",
                  "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(dst)], timeout=1800, nice=True)
    if second.returncode != 0 or not dst.is_file():
        raise RuntimeError("loudnorm pass 2 failed: " + (second.stderr or "")[-300:])
    check = run([config.FFMPEG, "-nostdin", "-hide_banner", "-nostats", "-i", str(dst), "-af", "ebur128=peak=true",
                 "-f", "null", "-"], timeout=900)
    tail = check.stderr[check.stderr.rfind("Summary:"):]
    mi = re.search(r"I:\s+(-?[\d.]+) LUFS", tail)
    mp = re.search(r"Peak:\s+(-?[\d.]+) dBFS", tail)
    return {"input_lufs": float(meas["input_i"]), "lufs": float(mi.group(1)) if mi else None,
            "true_peak": float(mp.group(1)) if mp else None}


@tool("sound", "Привести громкость последней версии к норме (по умолчанию −14 LUFS, пики −1.5 dBTP, двухпроходный "
              "loudnorm). Кадры не меняются, просмотр заново не нужен. Музыка и SFX — позже.",
      {"type": "object", "properties": {
          "target_lufs": {"type": "number", "description": "целевая громкость, по умолчанию -14"},
          "true_peak": {"type": "number", "description": "потолок пиков, по умолчанию -1.5"}}})
async def sound(args):
    latest = _latest()
    if not latest:
        return text_result("нет версии: сначала cut", True)
    name, art = latest
    src = Path(art["path"])
    if state.sha(src) != art["sha"]:
        return text_result("файл последней версии изменён вне студии: собери его заново инструментом cut", True)
    target = float(args.get("target_lufs") or -14.0)
    tp = float(args.get("true_peak") or -1.5)
    new_name = f"{name}-sound"
    out_dir = config.job_dir() / "work" / new_name
    out_dir.mkdir(parents=True, exist_ok=True)
    dst = out_dir / f"{new_name}.mp4"
    try:
        m = loudnorm(src, dst, target, tp)
    except RuntimeError as exc:
        return text_result(str(exc), True)
    words = src.parent / "words.json"
    if words.is_file():
        (out_dir / "words.json").write_bytes(words.read_bytes())
    state.register_artifact(new_name, dst, kind="sound", viewed=bool(art.get("viewed")), seams=art.get("seams"))
    state.event("sound", name=new_name, **m)
    return json_result({"video": rel(dst), **m, "next": "Громкость в норме. Дальше deliver (или графика, когда появится)."})
