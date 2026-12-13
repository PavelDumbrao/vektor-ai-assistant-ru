"""watch: look at a video the way Pavel asked — a frame every 0.5 s with the spoken word, plus full frames."""
from __future__ import annotations

import json
from pathlib import Path

from claude_agent_sdk import tool

from .. import config, state
from .common import ToolError, canvas_for, job_path, json_result, rel, run, text_result, video_info


def words_for(video: Path) -> Path | None:
    """Words in this video's own time: probe words for the source, remapped words for cuts."""
    job = config.job_dir()
    candidates = [video.with_suffix(".words.json"), video.parent / "words.json"]
    if str(video).startswith(str(job / "in")):
        candidates.append(job / "work" / "probe" / "words.json")
    return next((c for c in candidates if c.is_file()), None)


def sheets_and_frames(video: Path, out_dir: Path, start: float | None, end: float | None) -> tuple[list[str], list[str]]:
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = ["python3", "-I", config.FRAMES_05S, str(video), str(out_dir), "--cols", "4", "--rows", "3", "--width", "300"]
    wf = words_for(video)
    if wf:
        cmd += ["--words", str(wf)]
    if start is not None:
        cmd += ["--start", f"{start:.2f}"]
    if end is not None:
        cmd += ["--end", f"{end:.2f}"]
    proc = run(cmd, timeout=900, nice=True)
    sheets = sorted(str(p) for p in out_dir.glob("sheet_*.jpg"))
    if not sheets:
        raise ToolError("раскадровка не получилась: " + (proc.stderr or "")[-300:])
    info = video_info(video)
    w, h = canvas_for(info)
    dur = info["duration"]
    lo = start or 0.0
    hi = end or dur
    points = sorted({round(lo + 0.5, 1), round(lo + (hi - lo) * 0.33, 1), round(lo + (hi - lo) * 0.66, 1), round(max(lo, hi - 0.7), 1)})
    fulls = []
    for t in points:
        dst = out_dir / f"full_{t:06.1f}s.png"
        run([config.FFMPEG, "-nostdin", "-v", "error", "-y", "-ss", f"{t:.3f}", "-i", str(video), "-frames:v", "1",
             "-vf", f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2", str(dst)], timeout=60)
        if dst.is_file():
            fulls.append(str(dst))
    return sheets, fulls


@tool("watch", "Посмотреть видео: листы кадров каждые 0.5 с с подписью времени и звучащего слова + полные кадры. "
              "Открой КАЖДЫЙ возвращённый файл инструментом Read: без этого следующие шаги заблокированы.",
      {"type": "object", "required": ["video"], "properties": {
          "video": {"type": "string", "description": "путь к видео внутри задания"},
          "start": {"type": "number", "description": "с какой секунды (необязательно)"},
          "end": {"type": "number", "description": "по какую секунду (необязательно)"}}})
async def watch(args):
    try:
        video = job_path(args["video"])
    except ToolError as exc:
        return text_result(str(exc), True)
    if not video.is_file():
        return text_result(f"нет файла {args['video']}", True)
    start = args.get("start")
    end = args.get("end")
    digest = state.sha(video)
    st = state.load()
    name = next((n for n, a in (st.get("artifacts") or {}).items() if a["sha"] == digest), None)
    if name is None:
        name = rel(video)
        state.register_artifact(name, video)
    out_dir = config.job_dir() / "work" / "watch" / digest
    try:
        sheets, fulls = sheets_and_frames(video, out_dir, start, end)
    except ToolError as exc:
        return text_result(str(exc), True)
    if start is None and end is None:
        state.require_views(digest, sheets + fulls)
    state.event("watch", video=rel(video), sheets=len(sheets))
    index = out_dir / "index.tsv"
    return json_result({
        "sheets": sheets, "full_frames": fulls, "index": str(index) if index.is_file() else None,
        "how": "Смотри кадры по порядку слева направо, сверху вниз. На каждом подписаны время и слово, которое звучит. "
               "Проверяй: лицо открыто, текст целиком в кадре и в безопасной зоне, нет чёрных кадров, склейки без рывков, "
               "субтитры совпадают с речью. Спорное место — отдельный кадр: ffmpeg -nostdin -ss T -i видео -frames:v 1 x.png.",
    })
