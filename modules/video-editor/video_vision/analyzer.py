"""Core video analyzer combining face tracking, defect detection, loudness, and storyboard sheets."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from .artifacts import detect_black_segments, detect_freeze_segments
from .audio import measure_loudness
from .face import FaceDetector, compute_face_zones
from .geometry import CanvasMapping
from .overlays import analyze_overlays
from .sheets import build_cut_strips, build_sheets


def probe_video(video_path: str | Path) -> dict[str, Any]:
    """Probes video metadata via ffprobe."""
    p = Path(video_path).resolve()
    if not p.is_file():
        raise FileNotFoundError(f"Video not found: {p}")

    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height,r_frame_rate,duration:format=duration",
        "-of", "json",
        str(p),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
    info = json.loads(proc.stdout)
    stream = (info.get("streams") or [{}])[0]
    format_info = info.get("format") or {}

    dur_str = format_info.get("duration") or stream.get("duration") or "0"
    duration = float(dur_str)

    w = int(stream.get("width") or 0)
    h = int(stream.get("height") or 0)

    # Frame rate
    r_fr = str(stream.get("r_frame_rate") or "30/1")
    if "/" in r_fr:
        num, den = r_fr.split("/")
        fps = round(float(num) / float(den), 2) if float(den) > 0 else 30.0
    else:
        fps = round(float(r_fr), 2)

    return {
        "duration": round(duration, 3),
        "width": w,
        "height": h,
        "fps": fps,
    }


def extract_video_frame_bgr(video_path: str | Path, t_sec: float) -> Any | None:
    """Extracts a single frame as BGR numpy array using ffmpeg."""
    import numpy as np

    p = Path(video_path)
    cmd = [
        "ffmpeg", "-v", "error",
        "-ss", f"{max(0.0, t_sec):.3f}",
        "-i", str(p),
        "-vframes", "1",
        "-f", "image2pipe",
        "-pix_fmt", "bgr24",
        "-vcodec", "rawvideo",
        "-",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=10)
        if proc.returncode == 0 and proc.stdout:
            # We need width and height to reshape
            probe = probe_video(video_path)
            w, h = probe["width"], probe["height"]
            expected_bytes = w * h * 3
            if len(proc.stdout) >= expected_bytes:
                arr = np.frombuffer(proc.stdout[:expected_bytes], dtype=np.uint8)
                return arr.reshape((h, w, 3))
    except Exception:
        pass
    return None


def analyze(
    video: str | Path,
    out: str | Path,
    step: float = 0.5,
    words: Any = None,
    overlays: Any = None,
    seams: list[float] | None = None,
    canvas: str = "1080x1920",
    model_path: str | Path | None = None,
    skip_sheets: bool = False,
) -> dict[str, Any]:
    """Runs complete video analysis and writes analysis.json + sheets to out dir."""
    video_path = Path(video).resolve()
    if not video_path.is_file():
        raise FileNotFoundError(f"Video not found: {video_path}")

    out_dir = Path(out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Video and Canvas geometry
    v_info = probe_video(video_path)
    dur = float(v_info["duration"])
    src_w, src_h = v_info["width"], v_info["height"]

    cw, ch = 1080, 1920
    if "x" in canvas:
        parts = canvas.lower().split("x")
        try:
            cw, ch = int(parts[0]), int(parts[1])
        except (ValueError, IndexError):
            cw, ch = 1080, 1920

    mapping = CanvasMapping(src_w, src_h, canvas_w=cw, canvas_h=ch)

    # 2. Face tracking
    face_track: list[dict[str, Any]] = []
    face_detector = None
    try:
        face_detector = FaceDetector(model_path=model_path, score_threshold=0.6)
    except Exception as exc:
        # If YuNet model cannot be loaded (e.g. running in minimal test env without model)
        pass

    sample_times = []
    t = 0.0
    while t < dur - 1e-6:
        sample_times.append(round(t, 3))
        t += step
    if not sample_times:
        sample_times = [0.0]

    for ts in sample_times:
        bbox_canvas = None
        score = None
        if face_detector:
            frame_bgr = extract_video_frame_bgr(video_path, ts)
            if frame_bgr is not None:
                det = face_detector.detect_largest_face(frame_bgr)
                if det is not None:
                    src_bbox, score = det
                    bbox_canvas = mapping.map_bbox(src_bbox)

        face_track.append({
            "t": ts,
            "bbox_canvas": bbox_canvas,
            "score": score,
        })

    # 3. Face zones
    face_zones = compute_face_zones(face_track, duration_s=dur, step=step, margin_pct=0.08)

    # 4. Defect detection (black and freeze segments)
    black_segs = detect_black_segments(video_path)
    freeze_segs = detect_freeze_segments(video_path)

    # 5. Audio loudness
    loudness = measure_loudness(video_path)

    # 6. Overlays analysis
    overlays_spec: list[dict[str, Any]] = []
    if overlays:
        if isinstance(overlays, (str, Path)):
            op = Path(overlays)
            if op.is_file():
                try:
                    loaded = json.loads(op.read_text(encoding="utf-8"))
                    overlays_spec = loaded if isinstance(loaded, list) else loaded.get("items", [])
                except Exception:
                    overlays_spec = []
        elif isinstance(overlays, list):
            overlays_spec = overlays
        elif isinstance(overlays, dict):
            overlays_spec = overlays.get("items", [])

    overlays_result = analyze_overlays(overlays_spec, face_track, step=step)

    # 7. Storyboard sheets and cut strips
    sheets_list: list[str] = []
    if not skip_sheets:
        sheets_dir = out_dir / "sheets"
        sheets_list = build_sheets(video_path, sheets_dir, words=words, step=step)

    strips_path = None
    if seams:
        strips_dir = out_dir / "strips"
        strips_path = build_cut_strips(video_path, strips_dir / "cut_strip.jpg", cuts=seams)

    analysis_result: dict[str, Any] = {
        "video": v_info,
        "canvas": mapping.to_dict(),
        "face_track": face_track,
        "face_zones": face_zones,
        "black_segments": black_segs,
        "freeze_segments": freeze_segs,
        "loudness": loudness,
        "overlays": overlays_result,
        "sheets": sheets_list,
    }
    if strips_path:
        analysis_result["strips"] = strips_path

    # Write output analysis.json
    analysis_file = out_dir / "analysis.json"
    analysis_file.write_text(json.dumps(analysis_result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return analysis_result
