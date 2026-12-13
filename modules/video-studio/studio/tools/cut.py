"""cut: assemble a rough cut from an EDL (source-time segments). The studio does the encoding, the agent decides."""
from __future__ import annotations

import json
import re
from pathlib import Path

from claude_agent_sdk import tool

from .. import config, state
from .common import ToolError, canvas_for, job_path, json_result, rel, run, text_result, video_info


def _source() -> Path:
    for p in sorted((config.job_dir() / "in").iterdir()):
        if p.suffix.lower() in (".mp4", ".mov", ".mkv", ".webm", ".m4v"):
            return p
    raise ToolError("в in/ нет видео")


def _segments(raw, duration: float) -> list[tuple[float, float]]:
    segs = []
    for i, s in enumerate(raw or []):
        try:
            a, b = float(s["start"]), float(s["end"])
        except (KeyError, TypeError, ValueError):
            raise ToolError(f"сегмент #{i + 1}: нужны числа start и end")
        a, b = max(0.0, a), min(duration, b)
        if b - a < 0.3:
            raise ToolError(f"сегмент #{i + 1} короче 0.3 с ({a}–{b})")
        for j, (pa, pb) in enumerate(segs):
            if a < pb and b > pa:
                raise ToolError(f"сегмент #{i + 1} ({a}–{b}) пересекается с сегментом #{j + 1} ({pa}–{pb}): один и тот же кусок "
                                "речи дважды в ролике не ставим")
        segs.append((round(a, 3), round(b, 3)))
    if not segs:
        raise ToolError("пустой EDL")
    return segs


def _remap_words(words: list[dict], segs: list[tuple[float, float]]) -> list[dict]:
    out, offset = [], 0.0
    for a, b in segs:
        for w in words:
            mid = (w["start"] + w["end"]) / 2
            if a <= mid < b:
                out.append({"text": w["text"], "start": round(w["start"] - a + offset, 3), "end": round(w["end"] - a + offset, 3)})
        offset += b - a
    return out


def _black(video: Path) -> list[str]:
    proc = run([config.FFMPEG, "-nostdin", "-hide_banner", "-nostats", "-i", str(video), "-vf", "blackdetect=d=0.08:pic_th=0.98",
                "-f", "null", "-"], timeout=600)
    return re.findall(r"black_start:([\d.]+) black_end:([\d.]+)", proc.stderr)


@tool("cut", "Собрать нарезку по EDL: сегменты исходника в секундах в том порядке, в каком они пойдут в ролике "
            "(порядок речи можно менять, например хук из середины — первым). Студия кодирует в холст "
            "(1080x1920 для вертикального), пересчитывает слова, проверяет первое слово, чёрные кадры и склейки.",
      {"type": "object", "required": ["segments"], "properties": {
          "segments": {"type": "array", "description": "сегменты исходника в порядке показа, в секундах; пересечения запрещены",
                       "items": {"type": "object", "required": ["start", "end"],
                                 "properties": {"start": {"type": "number"}, "end": {"type": "number"}}}},
          "name": {"type": "string", "description": "имя версии: cut (по умолчанию), cut2, cut3…"}}})
async def cut(args):
    name = re.sub(r"[^\w\-]", "", str(args.get("name") or "cut"))[:24] or "cut"
    try:
        src = _source()
        info = video_info(src)
        segs = _segments(args.get("segments"), info["duration"])
    except ToolError as exc:
        return text_result(str(exc), True)
    w, h = canvas_for(info)
    out_dir = config.job_dir() / "work" / name
    out_dir.mkdir(parents=True, exist_ok=True)
    dst = out_dir / f"{name}.mp4"
    parts, labels = [], ""
    for i, (a, b) in enumerate(segs):
        parts.append(f"[0:v]trim=start={a}:end={b},setpts=PTS-STARTPTS[v{i}];[0:a]atrim=start={a}:end={b},asetpts=PTS-STARTPTS[a{i}]")
        labels += f"[v{i}][a{i}]"
    fc = ";".join(parts) + f";{labels}concat=n={len(segs)}:v=1:a=1[vc][ac];[vc]scale={w}:{h}:force_original_aspect_ratio=decrease:flags=lanczos,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30[vo]"
    proc = run([config.FFMPEG, "-nostdin", "-v", "error", "-y", "-i", str(src), "-filter_complex", fc, "-map", "[vo]", "-map", "[ac]",
                "-c:v", "libx264", "-crf", "18", "-preset", "medium", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
                "-movflags", "+faststart", str(dst)], timeout=1800, nice=True)
    if proc.returncode != 0 or not dst.is_file():
        return text_result("ffmpeg не собрал нарезку: " + (proc.stderr or "")[-400:], True)
    words_src = []
    wf = config.job_dir() / "work" / "probe" / "words.json"
    if wf.is_file():
        words_src = json.loads(wf.read_text(encoding="utf-8")).get("words") or []
    words = _remap_words(words_src, segs)
    (out_dir / "words.json").write_text(json.dumps({"words": words}, ensure_ascii=False), encoding="utf-8")
    (out_dir / "edl.json").write_text(json.dumps({"source": rel(src), "segments": [{"start": a, "end": b} for a, b in segs]},
                                                 ensure_ascii=False, indent=1), encoding="utf-8")
    seams, t = [], 0.0
    for a, b in segs[:-1]:
        t += b - a
        seams.append(round(t, 3))
    checks: list[str] = []
    first = words[0]["text"].lower().strip(",.!?…") if words else ""
    if first in config.FILLERS_HARD:
        checks.append(f"первое слово — паразит «{words[0]['text']}»: сдвинь начало первого сегмента к следующему слову")
    black = _black(dst)
    if black:
        checks.append("чёрные кадры: " + ", ".join(f"{a}–{b} с" for a, b in black[:6]))
    strip = None
    if seams:
        strip_p = out_dir / "seams.jpg"
        run(["python3", "-I", config.CUT_STRIP, str(dst), str(strip_p), *[f"{s:.3f}" for s in seams[:12]]], timeout=300)
        strip = str(strip_p) if strip_p.is_file() else None
    out_info = video_info(dst)
    state.register_artifact(name, dst, kind="cut", seams=seams)
    state.event("cut", name=name, segments=len(segs), duration=out_info["duration"], checks=checks)
    return json_result({
        "video": rel(dst), "duration": out_info["duration"], "canvas": f"{w}x{h}", "seams": seams,
        "words_file": rel(out_dir / "words.json"), "first_words": " ".join(x["text"] for x in words[:8]),
        "checks": checks or ["первое слово не паразит, чёрных кадров нет"], "seams_strip": strip,
        "next": "Посмотри нарезку: watch(video=...). Склейки — на полоске seams_strip (кадры ±0.2 с вокруг каждой). "
                "Рывок, повтор или обрезанное слово → поправь EDL и собери cut2.",
    })
