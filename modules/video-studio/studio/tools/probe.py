"""probe: what is in the footage — format, words with timings, pauses, fillers, face zones, loudness."""
from __future__ import annotations

import json
from pathlib import Path

from claude_agent_sdk import tool

from .. import config, state
from .common import ToolError, canvas_for, job_path, json_result, rel, run, text_result, video_info


def words_from_dtw(asr: dict, max_word: float = 1.2) -> list[dict]:
    """Token onsets from whisper.cpp DTW (t_dtw, 10 ms units) -> words; a word ends where the next one starts.
    Segment-level offsets with -ml 1 gave 12 of 114 words under 20 ms; DTW onsets are monotonic and usable."""
    words: list[dict] = []
    for seg in asr.get("transcription") or []:
        for tok in seg.get("tokens") or []:
            text = tok.get("text") or ""
            if text.startswith("[_") or not text.strip():
                continue
            dtw = tok.get("t_dtw")
            off = tok.get("offsets") or {}
            start = dtw / 100.0 if isinstance(dtw, (int, float)) and dtw >= 0 else off.get("from", 0) / 1000.0
            if words and not text.startswith(" "):
                words[-1]["text"] += text
            else:
                words.append({"text": text.strip(), "start": round(start, 3)})
    for a, b in zip(words, words[1:]):
        a["end"] = round(max(a["start"] + 0.05, min(b["start"], a["start"] + max_word)), 3)
    if words:
        words[-1]["end"] = round(words[-1]["start"] + 0.35, 3)
    return words


def transcribe(video: Path, out_dir: Path) -> dict:
    """whisper.cpp large-v3-turbo with DTW token timestamps -> words with timings."""
    out_dir.mkdir(parents=True, exist_ok=True)
    wav = out_dir / "audio16k.wav"
    run([config.FFMPEG, "-nostdin", "-v", "error", "-y", "-i", str(video), "-ar", "16000", "-ac", "1", str(wav)], timeout=600)
    try:
        proc = run([config.WHISPER_CLI, "-m", str(config.WHISPER_MODEL), "-l", "ru", "-t", "6", "-dtw", "large.v3.turbo",
                    "-ojf", "-of", str(out_dir / "asr"), "-f", str(wav)], timeout=1800, nice=True)
    except FileNotFoundError as exc:
        raise ToolError(f"распознавание речи: не найден {exc.filename}")
    wav.unlink(missing_ok=True)
    try:
        asr = json.loads((out_dir / "asr.json").read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        raise ToolError("распознавание речи не удалось (whisper rc=%s): %s" % (proc.returncode, (proc.stderr or "")[-300:]))
    data = {"words": words_from_dtw(asr)}
    (out_dir / "words.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return data


def transcript_lines(words: list[dict], span: float = 4.0) -> list[str]:
    lines, cur, start = [], [], 0.0
    for w in words:
        if not cur:
            start = w["start"]
        cur.append(w["text"])
        if w["end"] - start >= span or w["text"].endswith((".", "!", "?")):
            lines.append(f"[{start:.1f}–{w['end']:.1f}] " + " ".join(cur))
            cur = []
    if cur:
        lines.append(f"[{start:.1f}–{words[-1]['end']:.1f}] " + " ".join(cur))
    return lines


def pauses(words: list[dict], min_gap: float = 0.6) -> list[dict]:
    out = []
    for a, b in zip(words, words[1:]):
        gap = b["start"] - a["end"]
        if gap >= min_gap:
            out.append({"after": a["text"], "at": a["end"], "gap": round(gap, 2)})
    return sorted(out, key=lambda x: -x["gap"])[:20]


def fillers(words: list[dict]) -> list[dict]:
    out = []
    for w in words:
        if w["text"].lower().strip(",.!?…") in config.FILLERS_HARD:
            out.append({"word": w["text"], "start": w["start"], "end": w["end"]})
    return out[:40]


def vision(video: Path, out_dir: Path) -> dict:
    run([config.VIDEO_VISION, "analyze", str(video), "--out", str(out_dir)], timeout=1800, nice=True)
    try:
        return json.loads((out_dir / "analysis.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


@tool("probe", "Разобрать исходник: формат, речь со словами и таймингами, паузы, слова-паразиты, где лицо, громкость, "
              "чёрные и замёрзшие кадры. Вызывать первым, один раз на исходник.",
      {"type": "object", "required": ["path"], "properties": {
          "path": {"type": "string", "description": "путь к видео внутри папки задания, например in/source.mov"}}})
async def probe(args):
    try:
        video = job_path(args["path"])
    except ToolError as exc:
        return text_result(str(exc), True)
    if not video.is_file():
        return text_result(f"нет файла {args['path']}", True)
    out_dir = config.job_dir() / "work" / "probe"
    info = video_info(video)
    canvas = canvas_for(info)
    try:
        words = transcribe(video, out_dir)["words"]
    except ToolError as exc:
        return text_result(str(exc), True)
    vis = vision(video, out_dir / "vision")
    face_track = vis.get("face_track") or []
    face_n = sum(1 for f in face_track if f.get("bbox_canvas"))
    summary = {
        "video": info, "canvas": f"{canvas[0]}x{canvas[1]}",
        "transcript": transcript_lines(words), "words_file": rel(out_dir / "words.json"), "words_total": len(words),
        "pauses_top": pauses(words), "fillers": fillers(words),
        "face": {"frames_with_face": face_n, "frames_total": len(face_track), "zones": vis.get("face_zones")},
        "black_segments": vis.get("black_segments"), "freeze_segments": vis.get("freeze_segments"),
        "loudness": vis.get("loudness"),
        "next": "Посмотри исходник целиком: watch(video=<этот путь>). Потом запиши work/notes.md: главная мысль, "
                "2–3 кандидата на хук (слова и секунды), что вырезать (мусор, паузы, паразиты), где склеивать.",
    }
    (out_dir / "probe.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    state.event("probe", path=rel(video), words=len(words), face=face_n)
    return json_result(summary)
