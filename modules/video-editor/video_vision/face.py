"""Face detection with OpenCV YuNet and face zones timeline computation."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .geometry import CanvasMapping, face_intersects_zone, get_face_zones_at_sample

DEFAULT_MODEL_PATH = Path("/opt/vektor/video-vision/models/face_detection_yunet_2023mar.onnx")


class FaceDetector:
    """Wrapper around OpenCV YuNet face detector."""

    def __init__(self, model_path: str | Path | None = None, score_threshold: float = 0.6) -> None:
        p = Path(model_path) if model_path else DEFAULT_MODEL_PATH
        if not p.is_file():
            # Check relative dev path fallback
            alt = Path(__file__).resolve().parent.parent / "models" / "face_detection_yunet_2023mar.onnx"
            if alt.is_file():
                p = alt
            else:
                raise FileNotFoundError(f"YuNet model not found: {p}")

        import cv2

        self._cv2 = cv2
        self.model_path = str(p)
        self.score_threshold = float(score_threshold)
        self._detector = cv2.FaceDetectorYN.create(
            self.model_path,
            "",
            (320, 320),
            self.score_threshold,
            0.3,
            5000,
        )

    def detect_largest_face(self, frame_bgr: Any) -> tuple[list[float], float] | None:
        """Detects faces in BGR frame and returns (bbox, score) of largest face, or None.
        
        bbox is [x0, y0, x1, y1] in frame coordinates.
        """
        h, w = frame_bgr.shape[:2]
        self._detector.setInputSize((w, h))
        _, faces = self._detector.detect(frame_bgr)
        if faces is None or len(faces) == 0:
            return None

        best_face = None
        best_area = -1.0
        for f in faces:
            score = float(f[14])
            if score < self.score_threshold:
                continue
            x, y, fw, fh = float(f[0]), float(f[1]), float(f[2]), float(f[3])
            area = max(0.0, fw) * max(0.0, fh)
            if area > best_area:
                best_area = area
                best_face = ([x, y, x + fw, y + fh], round(score, 4))

        return best_face


def smooth_zone_occupancy(zone_series: list[bool]) -> list[bool]:
    """Applies 2-out-of-3 majority smoothing to a boolean occupancy series.
    
    A zone is occupied at sample i if it was occupied in >= 2 out of 3 adjacent samples.
    At boundaries (window length 2), it requires both (2 out of 2) or single sample if len is 1.
    """
    n = len(zone_series)
    if n == 0:
        return []
    if n == 1:
        return list(zone_series)

    smoothed: list[bool] = []
    for i in range(n):
        i_start = max(0, i - 1)
        i_end = min(n, i + 2)
        window = zone_series[i_start:i_end]
        required = 2 if len(window) >= 2 else 1
        smoothed.append(sum(1 for x in window if x) >= required)
    return smoothed


def compute_face_zones(
    raw_samples: list[dict[str, Any]],
    duration_s: float,
    step: float = 0.5,
    margin_pct: float = 0.08,
) -> list[dict[str, Any]]:
    """Computes merged face zones intervals from raw face track samples.
    
    Returns [{startMs: int, endMs: int, zones: list[str]}].
    """
    if not raw_samples:
        total_ms = max(0, int(round(duration_s * 1000)))
        return [{"startMs": 0, "endMs": total_ms, "zones": []}] if total_ms > 0 else []

    all_zones = ("top", "middle", "captions", "bottom_safe")

    # 1. Determine raw zone occupancy for each sample
    per_zone_raw: dict[str, list[bool]] = {z: [] for z in all_zones}
    for s in raw_samples:
        box = s.get("bbox_canvas")
        occupied = set(get_face_zones_at_sample(box, margin_pct=margin_pct))
        for z in all_zones:
            per_zone_raw[z].append(z in occupied)

    # 2. Smooth each zone series (>= 2 of 3 rule)
    per_zone_smoothed: dict[str, list[bool]] = {
        z: smooth_zone_occupancy(per_zone_raw[z]) for z in all_zones
    }

    n_samples = len(raw_samples)
    duration_ms = int(round(duration_s * 1000))
    sample_dur_ms = int(round(step * 1000))

    # 3. Create discrete intervals for each sample
    discrete_intervals: list[dict[str, Any]] = []
    for i, s in enumerate(raw_samples):
        t_ms = int(round(float(s["t"]) * 1000))
        if i < n_samples - 1:
            next_t_ms = int(round(float(raw_samples[i + 1]["t"]) * 1000))
            end_t_ms = next_t_ms
        else:
            end_t_ms = max(t_ms + sample_dur_ms, duration_ms)

        active = [z for z in all_zones if per_zone_smoothed[z][i]]
        discrete_intervals.append({
            "startMs": t_ms,
            "endMs": end_t_ms,
            "zones": active,
        })

    # 4. Merge adjacent intervals with identical zones
    merged: list[dict[str, Any]] = []
    for cur in discrete_intervals:
        if not merged:
            merged.append(dict(cur))
            continue
        prev = merged[-1]
        if prev["zones"] == cur["zones"] and prev["endMs"] == cur["startMs"]:
            prev["endMs"] = cur["endMs"]
        else:
            merged.append(dict(cur))

    # Adjust final interval end to exactly match duration_ms if available
    if merged and duration_ms > 0:
        merged[-1]["endMs"] = max(merged[-1]["endMs"], duration_ms)

    return merged
