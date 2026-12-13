"""remotion: pure functions for Remotion template rendering, composition and face occlusion checks."""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
from pathlib import Path
from typing import Any

RUNTIME_PATH = Path("/opt/vektor/video-editor/motion/runtime.json")
VIDEO_VISION = "/usr/local/bin/video-vision"


def _norm_word(text: str) -> str:
    """Normalize word for matching: lowercase, strip punctuation except %."""
    return re.sub(r"[^\w%]", "", text).lower()


def load_runtime(path: Path | str | None = None) -> dict:
    """Loads runtime.json and verifies bundle/index.html, remotion CLI, and chrome exist."""
    p = Path(path) if path else RUNTIME_PATH
    if not p.is_file():
        raise FileNotFoundError(f"runtime.json не найден: {p}")
    data = json.loads(p.read_text(encoding="utf-8"))

    remotion = Path(data.get("remotion", ""))
    chrome = Path(data.get("chrome", ""))
    bundle = Path(data.get("bundle", ""))
    bundle_html = bundle / "index.html"

    if not remotion.is_file():
        raise FileNotFoundError(f"remotion cli не найден: {remotion}")
    if not chrome.is_file():
        raise FileNotFoundError(f"chrome executable не найден: {chrome}")
    if not bundle_html.is_file():
        raise FileNotFoundError(f"bundle index.html не найден: {bundle_html}")

    return data


def build_render_cmd(
    template_or_runtime: str | dict,
    props_or_template: Path | str,
    out_or_props: Path | str | None = None,
    runtime_or_out: dict | Path | str | None = None,
    runtime: dict | None = None,
    nice: bool = True,
) -> list[str]:
    """Builds remotion render command line without running it.

    Supports signatures:
      build_render_cmd(template, props_path, out_path, runtime=...)
      build_render_cmd(runtime, template, props_path, out_path)
    """
    if isinstance(template_or_runtime, dict):
        rt = template_or_runtime
        tmpl = str(props_or_template)
        props_p = str(out_or_props)
        out_p = str(runtime_or_out)
    else:
        tmpl = str(template_or_runtime)
        props_p = str(props_or_template)
        out_p = str(out_or_props)
        if runtime is not None:
            rt = runtime
        elif isinstance(runtime_or_out, dict):
            rt = runtime_or_out
        else:
            rt = load_runtime()

    cmd: list[str] = []
    if nice:
        cmd.extend(["nice", "-n", "10"])

    cmd.extend([
        "node",
        str(rt["remotion"]),
        "render",
        str(rt["bundle"]),
        tmpl,
        str(out_p),
        f"--props={props_p}",
        "--codec=prores",
        "--prores-profile=4444",
        "--pixel-format=yuva444p10le",
        f"--browser-executable={rt['chrome']}",
        "--concurrency=2",
        "--overwrite",
    ])
    return cmd


def build_composite_cmd(base: Path | str, overlays: list[dict], out: Path | str) -> list[str]:
    """Builds ffmpeg composite command with 1080x1920 canvas and overlay timings."""
    cmd = ["ffmpeg", "-nostdin", "-y", "-i", str(base)]
    for ov in overlays:
        cmd.extend(["-i", str(ov["path"])])

    parts = ["[0:v]scale=1080:1920:force_original_aspect_ratio=decrease:flags=lanczos,pad=1080:1920:(ow-iw)/2:(oh-ih)/2,setsar=1[base]"]
    if not overlays:
        last_label = "base"
    else:
        for idx, ov in enumerate(overlays, start=1):
            st_sec = ov["startMs"] / 1000.0
            dur_sec = ov["durationMs"] / 1000.0
            en_sec = st_sec + dur_sec
            parts.append(f"[{idx}:v]setpts=PTS-STARTPTS+{st_sec:.3f}/TB[o{idx}]")
            prev_v = "base" if idx == 1 else f"v{idx - 1}"
            curr_v = f"v{idx}"
            parts.append(f"[{prev_v}][o{idx}]overlay=0:0:enable='between(t,{st_sec:.3f},{en_sec:.3f})':eof_action=pass[{curr_v}]")
        last_label = f"v{len(overlays)}"

    fc = ";".join(parts)
    cmd.extend([
        "-filter_complex", fc,
        "-map", f"[{last_label}]",
        "-map", "0:a?",
        "-r", "30",
        "-c:v", "libx264",
        "-crf", "18",
        "-preset", "medium",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-b:a", "192k",
        "-ar", "48000",
        "-movflags", "+faststart",
        str(out),
    ])
    return cmd


def render_overlay(template: str, props: dict, out_dir: Path, runtime: dict | None = None) -> Path:
    """Renders single Remotion overlay layer to transparent ProRes 4444 .mov.

    Caches result by sha12(props). Reuses existing file if present.
    """
    if runtime is None:
        runtime = load_runtime()

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    clean_props = dict(props)
    if "durationMs" not in clean_props:
        raise ValueError(f"Шаблон {template}: отсутствует обязательное свойство durationMs в props")

    props_str = json.dumps(clean_props, sort_keys=True, ensure_ascii=False)
    sha12 = hashlib.sha256(props_str.encode("utf-8")).hexdigest()[:12]
    out_file = out_dir / f"{template}_{sha12}.mov"

    if out_file.is_file() and out_file.stat().st_size > 0:
        return out_file

    props_file = out_dir / f"{template}_{sha12}.props.json"
    props_file.write_text(props_str, encoding="utf-8")

    cmd = build_render_cmd(template, props_file, out_file, runtime=runtime, nice=True)

    bundle_dir = Path(runtime["bundle"])
    cwd = bundle_dir.parent if (bundle_dir.parent / "remotion.config.ts").is_file() else bundle_dir

    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=600,
        stdin=subprocess.DEVNULL,
    )
    if proc.returncode != 0 or not out_file.is_file():
        raise RuntimeError(f"Remotion render failed ({proc.returncode}): {proc.stderr[-500:]}")

    return out_file


def composite(base: Path, overlays: list[dict], out: Path) -> Path:
    """Composites transparent ProRes overlays onto base video with ffmpeg."""
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = build_composite_cmd(base, overlays, out)
    full_cmd = ["nice", "-n", "10"] + cmd
    proc = subprocess.run(
        full_cmd,
        capture_output=True,
        text=True,
        timeout=900,
        stdin=subprocess.DEVNULL,
    )
    if proc.returncode != 0 or not out.is_file():
        raise RuntimeError(f"FFmpeg composite failed ({proc.returncode}): {proc.stderr[-500:]}")
    return out


def _get_chunk_word_timings(chunk: dict, words_list: list[dict] | None, w_cursor: int) -> tuple[list[dict], int]:
    chunk_words = chunk.get("words") or []
    if not chunk_words:
        return [], w_cursor

    ch_start = float(chunk.get("start", 0.0))
    ch_end = float(chunk.get("end", ch_start + 0.4))
    ch_dur = max(0.1, ch_end - ch_start)
    k = len(chunk_words)

    matched = []
    curr_idx = w_cursor
    if words_list:
        for cw in chunk_words:
            target = _norm_word(cw.get("text", ""))
            found_idx = -1
            for j in range(curr_idx, min(len(words_list), curr_idx + 15)):
                if _norm_word(words_list[j].get("text", "")) == target:
                    found_idx = j
                    break
            if found_idx != -1:
                matched.append((cw["text"], float(words_list[found_idx].get("start", 0.0)), float(words_list[found_idx].get("end", 0.0))))
                curr_idx = found_idx + 1
            else:
                matched = None
                break
    else:
        matched = None

    result = []
    if matched:
        for text, st, en in matched:
            result.append({"text": text, "start": st, "end": en})
        return result, curr_idx
    else:
        step = ch_dur / k
        for i, cw in enumerate(chunk_words):
            st = ch_start + i * step
            en = ch_start + (i + 1) * step
            result.append({"text": cw.get("text", ""), "start": st, "end": en})
        return result, w_cursor


def caption_layers(
    chunks: list[dict],
    style: str,
    duration_ms: int,
    max_words: int = 180,
    words: list[dict] | None = None,
) -> list[dict]:
    """Builds KaraokeCaptions layers from chunks and words.

    Groups chunks so each layer has <= max_words (default 180).
    Timings inside props.words are relative to each layer's startMs.
    """
    if isinstance(max_words, list):
        words = max_words
        max_words = 180

    if not chunks:
        return []

    duration_ms = max(400, duration_ms)

    # 1. Obtain timings for words in each chunk
    w_cursor = 0
    chunk_word_data: list[tuple[dict, list[dict]]] = []
    for ch in chunks:
        w_timings, w_cursor = _get_chunk_word_timings(ch, words, w_cursor)
        chunk_word_data.append((ch, w_timings))

    # 2. Group chunks so that each layer has <= max_words
    layer_groups: list[list[tuple[dict, list[dict]]]] = []
    current_group: list[tuple[dict, list[dict]]] = []
    current_count = 0

    for ch, w_timings in chunk_word_data:
        cnt = len(w_timings)
        if current_group and (current_count + cnt > max_words):
            layer_groups.append(current_group)
            current_group = [(ch, w_timings)]
            current_count = cnt
        else:
            current_group.append((ch, w_timings))
            current_count += cnt

    if current_group:
        layer_groups.append(current_group)

    # 3. Build KaraokeCaptions layer elements
    layers = []
    valid_style = style if style in ("clean", "bold", "warm-film") else "clean"

    for group in layer_groups:
        all_words: list[dict] = []
        for ch, w_timings in group:
            all_words.extend(w_timings)

        if not all_words:
            continue

        first_st = all_words[0]["start"]
        last_en = all_words[-1]["end"]

        layer_start_ms = max(0, int(round(first_st * 1000)))
        layer_end_ms = max(layer_start_ms + 400, int(round(last_en * 1000)))
        layer_dur_ms = layer_end_ms - layer_start_ms

        props_words = []
        for w in all_words:
            w_st_ms = int(round(w["start"] * 1000))
            w_en_ms = int(round(w["end"] * 1000))
            rel_st = max(0, w_st_ms - layer_start_ms)
            rel_en = max(rel_st + 50, w_en_ms - layer_start_ms)
            props_words.append({
                "text": str(w["text"])[:32],
                "startMs": rel_st,
                "endMs": rel_en,
            })

        if props_words:
            layer_dur_ms = max(layer_dur_ms, props_words[-1]["endMs"])

        if layer_start_ms + layer_dur_ms > duration_ms + 100:
            layer_dur_ms = max(400, (duration_ms + 100) - layer_start_ms)

        layers.append({
            "template": "KaraokeCaptions",
            "startMs": layer_start_ms,
            "durationMs": layer_dur_ms,
            "props": {
                "words": props_words,
                "durationMs": layer_dur_ms,
                "zone": "captions",
                "style": valid_style,
            },
        })

    return layers


def face_overlap(video: Path, overlays: list[dict], out_dir: Path) -> dict:
    """Checks face occlusion via video-vision --overlays.

    Returns dict {"max": float, "items":[{"name","startMs","max_face_overlap","max_overlap_t"}]}.
    """
    if not overlays:
        return {"max": 0.0, "items": []}

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    overlays_spec = []
    for idx, ov in enumerate(overlays):
        name = ov.get("name") or ov.get("template") or f"overlay_{idx}"
        overlays_spec.append({
            "name": name,
            "path": str(ov["path"]),
            "startMs": int(ov["startMs"]),
            "durationMs": int(ov["durationMs"]),
        })

    overlays_json = out_dir / "overlays.json"
    overlays_json.write_text(json.dumps(overlays_spec, ensure_ascii=False, indent=2), encoding="utf-8")

    cmd = [
        "nice", "-n", "10",
        VIDEO_VISION,
        "analyze",
        str(video),
        "--out", str(out_dir),
        "--overlays", str(overlays_json),
        "--canvas", "1080x1920",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600, stdin=subprocess.DEVNULL)
    analysis_file = out_dir / "analysis.json"
    if proc.returncode != 0 or not analysis_file.is_file():
        raise RuntimeError(f"video-vision analyze failed ({proc.returncode}): {proc.stderr[-500:]}")

    data = json.loads(analysis_file.read_text(encoding="utf-8"))
    ov_data = data.get("overlays") or {}
    items = []
    for it in ov_data.get("items") or []:
        items.append({
            "name": it.get("name"),
            "startMs": it.get("startMs"),
            "max_face_overlap": float(it.get("max_face_overlap") or 0.0),
            "max_overlap_t": float(it.get("max_overlap_t") or 0.0),
        })

    return {
        "max": float(ov_data.get("max_face_overlap") or 0.0),
        "items": items,
        "pairwise": [{"item1": q.get("item1"), "item2": q.get("item2"), "t": q.get("t"), "overlap_ratio": q.get("overlap_ratio")} for q in (ov_data.get("pairwise_overlap") or [])],
    }
