"""Analysis of motion overlays: alpha bounding boxes, face occlusion, and pairwise collisions."""
from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path
from typing import Any

from PIL import Image

from .geometry import bbox_area, bbox_intersection, compute_face_overlap_ratio


def extract_overlay_alpha_bbox(overlay_path: str | Path, t_rel: float = 0.0) -> list[int] | None:
    """Extracts alpha-channel bounding box of overlay video at relative time t_rel."""
    p = Path(overlay_path)
    if not p.is_file():
        return None

    cmd = [
        "ffmpeg", "-v", "error",
        "-ss", f"{max(0.0, t_rel):.3f}",
        "-i", str(p),
        "-vframes", "1",
        "-vf", "alphaextract,format=gray",
        "-f", "image2",
        "-c:v", "png",
        "pipe:1",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=15)
        if proc.returncode == 0 and proc.stdout:
            with Image.open(io.BytesIO(proc.stdout)) as im:
                box = im.point(lambda v: 255 if v > 16 else 0).getbbox()
                if box:
                    return [int(box[0]), int(box[1]), int(box[2]), int(box[3])]
    except Exception:
        pass
    return None


def analyze_overlays(
    overlays_spec: list[dict[str, Any]],
    face_track: list[dict[str, Any]],
    step: float = 0.5,
) -> dict[str, Any]:
    """Analyzes overlays against face track: calculates face_overlap and pairwise collisions."""
    if not overlays_spec:
        return {"items": [], "max_face_overlap": 0.0, "pairwise_overlap": []}

    # Build timestamp lookup for face track
    face_by_t: dict[float, list[int] | None] = {}
    for entry in face_track:
        t = round(float(entry.get("t", 0.0)), 3)
        face_by_t[t] = entry.get("bbox_canvas")

    items_result: list[dict[str, Any]] = []
    overall_max_face_overlap = 0.0

    # Cache extracted alpha bboxes: (overlay_idx, t) -> bbox
    bbox_cache: dict[tuple[int, float], list[int] | None] = {}

    for idx, ov in enumerate(overlays_spec):
        name = str(ov.get("name") or ov.get("composition") or f"overlay_{idx}")
        path = str(ov.get("path") or "")
        start_ms = int(ov.get("startMs", 0))
        dur_ms = int(ov.get("durationMs", 0))
        start_s = start_ms / 1000.0
        end_s = (start_ms + dur_ms) / 1000.0

        item_samples: list[dict[str, Any]] = []
        item_max_overlap = 0.0
        item_max_t = start_s

        # Find sample timestamps in range [start_s, end_s]
        # Always include start_s, intermediate steps, and near-end
        sample_times: set[float] = set()
        for t in face_by_t:
            if start_s - 0.05 <= t <= end_s + 0.05:
                sample_times.add(t)
        if not sample_times:
            sample_times.add(round(start_s, 3))

        for t in sorted(sample_times):
            rel_t = t - start_s
            bbox = extract_overlay_alpha_bbox(path, rel_t)
            bbox_cache[(idx, t)] = bbox

            # Nearest face bbox
            face_box = face_by_t.get(t)
            if face_box is None and face_by_t:
                # Find closest timestamp within 0.3s
                closest_t = min(face_by_t.keys(), key=lambda ft: abs(ft - t))
                if abs(closest_t - t) <= 0.3:
                    face_box = face_by_t[closest_t]

            overlap = 0.0
            if bbox and face_box:
                overlap = round(compute_face_overlap_ratio(face_box, bbox), 4)

            if overlap > item_max_overlap:
                item_max_overlap = overlap
                item_max_t = t

            item_samples.append({
                "t": t,
                "bbox": bbox,
                "face_overlap": overlap,
            })

        if item_max_overlap > overall_max_face_overlap:
            overall_max_face_overlap = item_max_overlap

        items_result.append({
            "name": name,
            "path": path,
            "startMs": start_ms,
            "durationMs": dur_ms,
            "max_face_overlap": item_max_overlap,
            "max_overlap_t": item_max_t,
            "samples": item_samples,
        })

    # Pairwise overlap checks for concurrent overlays
    pairwise_results: list[dict[str, Any]] = []
    n = len(overlays_spec)
    for i in range(n):
        for j in range(i + 1, n):
            ov1 = overlays_spec[i]
            ov2 = overlays_spec[j]
            s1, e1 = int(ov1.get("startMs", 0)), int(ov1.get("startMs", 0)) + int(ov1.get("durationMs", 0))
            s2, e2 = int(ov2.get("startMs", 0)), int(ov2.get("startMs", 0)) + int(ov2.get("durationMs", 0))
            if max(s1, s2) < min(e1, e2):
                # Concurrently displayed: check overlapping bboxes
                max_pair_ratio = 0.0
                max_pair_t = max(s1, s2) / 1000.0
                all_t = {t for (idx_k, t) in bbox_cache if idx_k in (i, j)}
                for t in sorted(all_t):
                    b1 = bbox_cache.get((i, t))
                    b2 = bbox_cache.get((j, t))
                    if b1 and b2:
                        inter = bbox_intersection(b1, b2)
                        if inter:
                            a_inter = bbox_area(inter)
                            a1, a2 = bbox_area(b1), bbox_area(b2)
                            sm = min(a1, a2)
                            if sm > 0:
                                ratio = a_inter / sm
                                if ratio > max_pair_ratio:
                                    max_pair_ratio = round(ratio, 4)
                                    max_pair_t = t
                if max_pair_ratio > 0.02:
                    pairwise_results.append({
                        "item1": ov1.get("name") or f"overlay_{i}",
                        "item2": ov2.get("name") or f"overlay_{j}",
                        "t": max_pair_t,
                        "overlap_ratio": max_pair_ratio,
                    })

    return {
        "items": items_result,
        "max_face_overlap": overall_max_face_overlap,
        "pairwise_overlap": pairwise_results,
    }
