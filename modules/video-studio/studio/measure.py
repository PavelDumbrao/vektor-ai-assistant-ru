"""Машинные замеры видео одним вызовом: формат, звук, чёрные и замёрзшие кадры, лицо, крупный текст у края, транскрипт.

Перенесено из /opt/vclaude/broker.py (_probe, _vertical, _machine, _words) и /opt/vclaude/textedge.py.

CLI: python3 -m studio.measure <video> --out <dir> [--source <src>] [--transcript]
JSON печатается в stdout. Код выхода 0 — замер выполнен (ok может быть false), 1 — замер не выполнен.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

WHISPER_MODEL = Path("/opt/vclaude/cache/whisper-cpp/ggml-large-v3-turbo-q8_0.bin")
VIDEO_VISION = Path("/usr/local/bin/video-vision")
VV_PYTHON = Path("/opt/vektor/video-vision/venv/bin/python")
TEXTEDGE = Path(__file__).resolve().parent / "tools" / "textedge.py"

FACE_KEEP_RATIO = 0.9  # доля кадров с лицом в результате к доле в исходнике; ниже — «лицо пропало»


def probe(path: Path) -> dict:
    """ffprobe -show_streams -show_format как dict. Файл, который ffprobe не открыл, → RuntimeError."""
    proc = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe не открыл {path}: {proc.stderr.strip()[-300:]}")
    return json.loads(proc.stdout or "{}")


def _stream(data: dict, codec_type: str) -> dict:
    return next((s for s in data.get("streams", []) if s.get("codec_type") == codec_type), {})


def is_vertical(path: Path) -> bool:
    """Вертикальный ли ролик с учётом поворота: rotation из side_data или тег rotate (90/270 меняют местами)."""
    v = _stream(probe(path), "video")
    w, h = int(v.get("width") or 0), int(v.get("height") or 0)
    rot = 0
    for sd in v.get("side_data_list") or []:
        if "rotation" in sd:
            rot = abs(int(float(sd["rotation"])))
    rot = rot or abs(int(float((v.get("tags") or {}).get("rotate") or 0)))
    if rot in (90, 270):
        w, h = h, w
    return h > w


def _lines(words: list[dict]) -> list[str]:
    """Строки транскрипта примерно по 4 с: «[начало–конец] слова»."""
    lines: list[str] = []
    cur: list[str] = []
    start = 0.0
    for w in words:
        if not cur:
            start = w["start"]
        cur.append(w["text"])
        if w["end"] - start >= 4.0:
            lines.append(f"[{start:.1f}–{w['end']:.1f}] " + " ".join(cur))
            cur = []
    if cur:
        lines.append(f"[{start:.1f}–{words[-1]['end']:.1f}] " + " ".join(cur))
    return lines


def transcript(video: Path, out_dir: Path, model: Path = WHISPER_MODEL) -> dict:
    """Транскрипт по словам: whisper-cli (large-v3-turbo q8, ru, один сегмент на слово).

    Пишет out_dir/words.json и out_dir/transcript.txt. Возвращает {"words", "lines", "text"}.
    Whisper долгий, поэтому в тестах не запускается.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    wav = out_dir / "audio.wav"
    proc = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(video), "-ar", "16000", "-ac", "1", str(wav)],
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg не извлёк звук: {proc.stderr.strip()[-300:]}")
    asr_json = out_dir / "asr.json"
    asr_json.unlink(missing_ok=True)  # старый результат не должен подменить новый
    try:
        proc = subprocess.run(["nice", "-n", "10", "whisper-cli", "-m", str(model), "-l", "ru", "-t", "6",
                               "-ml", "1", "-sow", "-oj", "-of", str(out_dir / "asr"), "-f", str(wav)],
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=900)
    finally:
        wav.unlink(missing_ok=True)
    try:
        asr = json.loads(asr_json.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError) as e:
        raise RuntimeError(f"whisper-cli не дал транскрипт: {proc.stderr.strip()[-300:]}") from e
    words = []
    for seg in asr.get("transcription") or []:
        word = (seg.get("text") or "").strip()
        off = seg.get("offsets") or {}
        if word:
            words.append({"text": word, "start": off.get("from", 0) / 1000, "end": off.get("to", 0) / 1000})
    (out_dir / "words.json").write_text(json.dumps({"words": words}, ensure_ascii=False), encoding="utf-8")
    lines = _lines(words)
    text = "\n".join(lines)
    (out_dir / "transcript.txt").write_text(text, encoding="utf-8")
    return {"words": words, "lines": lines, "text": text}


def _text_at_edge(video: Path, edge_dir: Path) -> list[int] | None:
    """Секунды, на которых крупный текст упирается в край кадра (кадр в секунду, textedge через VV_PYTHON -I).

    None — проверка не выполнилась: упал ffmpeg или textedge, либо вывод не JSON.
    """
    shutil.rmtree(edge_dir, ignore_errors=True)
    edge_dir.mkdir(parents=True)
    try:
        ff = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(video), "-vf", "fps=1",
                             str(edge_dir / "t%03d.png")], stdin=subprocess.DEVNULL, capture_output=True, timeout=600)
        if ff.returncode != 0:
            return None
        frames = sorted(edge_dir.glob("t*.png"))
        if not frames:
            return []
        proc = subprocess.run([str(VV_PYTHON), "-I", str(TEXTEDGE), *map(str, frames)],
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=900)
        if proc.returncode != 0:
            return None
        return [int(re.search(r"\d+", r["frame"]).group()) - 1
                for r in json.loads(proc.stdout) if r.get("large_text_at_edge")]
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    finally:
        shutil.rmtree(edge_dir, ignore_errors=True)


def _load_analysis(vv: Path) -> dict | None:
    try:
        return json.loads((vv / "analysis.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _analyze(video: Path, vv: Path) -> tuple[dict | None, str]:
    """video-vision analyze → vv/analysis.json. Старый результат в vv удаляется заранее.

    Возвращает (analysis или None, хвост stderr при неудаче).
    """
    shutil.rmtree(vv, ignore_errors=True)
    proc = subprocess.run([str(VIDEO_VISION), "analyze", str(video), "--out", str(vv)],
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=900)
    an = _load_analysis(vv)
    return an, ("" if an is not None else proc.stderr.strip()[-300:])


def _cache_hit(vv: Path, key: dict) -> bool:
    try:
        stored = json.loads((vv / "source.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return stored == key and _load_analysis(vv) is not None


def _source_analysis(source: Path, out_dir: Path) -> tuple[dict | None, str]:
    """video-vision исходника с кэшем в out_dir/vv_source. Ключ кэша — путь, размер и mtime файла."""
    st = source.stat()
    key = {"path": str(source.resolve()), "size": st.st_size, "mtime_ns": st.st_mtime_ns}
    vv = out_dir / "vv_source"
    if _cache_hit(vv, key):
        return _load_analysis(vv), ""
    an, err = _analyze(source, vv)
    if an is not None:
        (vv / "source.json").write_text(json.dumps(key), encoding="utf-8")
    return an, err


def _face_samples(an: dict) -> tuple[int, int]:
    """(сэмплы с найденным лицом, всего сэмплов). video-vision берёт сэмпл каждые 0.5 с; без лица bbox_canvas = None."""
    track = an.get("face_track") or []
    return sum(1 for t in track if t.get("bbox_canvas") is not None), len(track)


def _face_lost(an: dict, source: Path, out_dir: Path, m: dict) -> str | None:
    """Доля кадров с лицом в результате к доле в исходнике. Ниже FACE_KEEP_RATIO → текст issue. Дополняет m."""
    src, err = _source_analysis(source, out_dir)
    if src is None:
        m.update(source_vision="failed", source_vision_error=err)
        return f"Проверка лица не выполнена: video-vision не разобрал исходник ({str(err)[:120]}). Повтори замер; если повторяется, сообщи архитектору."
    found, total = _face_samples(an)
    s_found, s_total = _face_samples(src)
    m.update(source_face_frames=s_found, source_face_samples=s_total)
    if not s_found or not total:
        return None  # в исходнике лица не найдено: терять нечего
    share, s_share = found / total, s_found / s_total
    ratio = share / s_share
    m["face_ratio"] = round(ratio, 3)
    if ratio >= FACE_KEEP_RATIO:
        return None
    return (f"Лицо пропало или закрыто: в результате лицо найдено в {share:.0%} сэмплов ({found} из {total}, "
            f"сэмпл раз в 0.5 с), в исходнике — в {s_share:.0%} ({s_found} из {s_total}). Нужно не меньше "
            f"{FACE_KEEP_RATIO:.0%} от исходника: открой кадры без лица и убери перекрытие текстом и графикой.")


def measure(video: Path, out_dir: Path, source: Path | None = None) -> dict:
    """Все машинные замеры ролика за один вызов: {"ok": bool, "issues": [str], "metrics": {...}}.

    Тексты issues — по-русски, их читает агент-монтажёр. out_dir — рабочая папка: edge/ (временные кадры,
    удаляются), vv/ (video-vision результата), vv_source/ (video-vision исходника, кэш). С source размер
    сверяется с его ориентацией, а лицо сравнивается с исходником.
    """
    video, out_dir = Path(video), Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    issues: list[str] = []
    data = probe(video)
    v, a = _stream(data, "video"), _stream(data, "audio")
    w, h = int(v.get("width") or 0), int(v.get("height") or 0)
    dur = float((data.get("format") or {}).get("duration") or 0)
    vertical = is_vertical(source) if source is not None else h > w
    target = (1080, 1920) if vertical else (1920, 1080)
    m: dict = {"width": w, "height": h, "duration": round(dur, 2), "vcodec": v.get("codec_name"),
               "acodec": a.get("codec_name"), "target": f"{target[0]}x{target[1]}"}
    if (w, h) != target:
        issues.append(f"Размер {w}×{h}, нужен {target[0]}×{target[1]} (как у исходника): пересобери в этом размере, "
                      "графику и субтитры раскладывай под него.")
    if v.get("codec_name") != "h264" or a.get("codec_name") != "aac":
        issues.append("Кодеки должны быть H.264 + AAC.")

    # громкость по EBU R128: интегральная и true peak
    proc = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(video), "-af", "ebur128=peak=true",
                           "-f", "null", "-"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=600)
    tail = proc.stderr[max(proc.stderr.rfind("Summary:"), 0):]
    mi = re.search(r"I:\s+(-?[\d.]+) LUFS", tail)
    mp = re.search(r"Peak:\s+(-?[\d.]+) dBFS", tail)
    lufs = float(mi.group(1)) if mi else None
    tp = float(mp.group(1)) if mp else None
    m.update(lufs=lufs, true_peak=tp)
    if lufs is None or not -15.0 <= lufs <= -13.0:
        issues.append(f"Громкость {lufs} LUFS, нужно −14 ±1 (loudnorm I=-14:TP=-1.5, двухпроходный).")
    if tp is not None and tp > -0.9:
        issues.append(f"True peak {tp} dBTP, нужно не выше −1.")

    cut = _text_at_edge(video, out_dir / "edge")
    m["text_cut_seconds"] = "check failed" if cut is None else cut
    if cut is None:
        issues.append("Проверка текста у края не выполнена (детектор PP-OCR упал). Повтори замер; если повторяется, сообщи архитектору.")
    if cut:
        secs = ", ".join(f"{s} с" for s in cut[:12])
        issues.append(f"Крупный текст упирается в край кадра (обрезан или не помещается) на {secs}. Уменьши кегль "
                      "или переноси строку так, чтобы весь текст был внутри x 84–996, и проверь эти секунды кадрами.")

    an, err = _analyze(video, out_dir / "vv")
    if an is None:
        m.update(vision="failed", vision_error=err)
        issues.append(f"Проверка лица, чёрных и замёрзших кадров не выполнена: video-vision упал ({str(err)[:120]}). Повтори замер; если повторяется, сообщи архитектору.")
    else:
        found, total = _face_samples(an)
        m.update(black=an.get("black_segments"), freeze=an.get("freeze_segments"),
                 face_frames=found, face_samples=total, face_zones=an.get("face_zones"))
        if an.get("black_segments"):
            issues.append(f"Чёрные кадры: {an['black_segments']}.")
        if an.get("freeze_segments"):
            issues.append(f"Замёрзшие кадры: {an['freeze_segments']}.")
        if source is not None:
            lost = _face_lost(an, Path(source), out_dir, m)
            if lost:
                issues.append(lost)
    return {"ok": not issues, "issues": issues, "metrics": m}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Машинные замеры видео. Результат — JSON в stdout.")
    ap.add_argument("video", type=Path)
    ap.add_argument("--out", type=Path, required=True, help="рабочая папка замеров")
    ap.add_argument("--source", type=Path, default=None, help="исходник: ориентация и проверка лица")
    ap.add_argument("--transcript", action="store_true", help="дополнительно транскрипт через whisper (долго)")
    args = ap.parse_args(argv)
    try:
        result = measure(args.video, args.out, args.source)
        if args.transcript:
            result["transcript"] = transcript(args.video, args.out)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as e:
        result = {"ok": False, "issues": [f"Замер не выполнен: {e}"], "metrics": {}}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
