"""Geometry, coordinate mapping, and zone mathematics for video-vision."""
from __future__ import annotations

from typing import Any

CANVAS_WIDTH = 1080
CANVAS_HEIGHT = 1920

ZONES: dict[str, tuple[int, int]] = {
    "top": (210, 620),
    "middle": (620, 1150),
    "captions": (1150, 1500),
    "bottom_safe": (1500, 1610),
}


class CanvasMapping:
    """Calculates scaling and letterboxing/pillarboxing from source video to canvas."""

    def __init__(self, source_w: int, source_h: int, canvas_w: int = CANVAS_WIDTH, canvas_h: int = CANVAS_HEIGHT) -> None:
        if source_w <= 0 or source_h <= 0:
            raise ValueError(f"Invalid source dimensions: {source_w}x{source_h}")
        self.source_w = int(source_w)
        self.source_h = int(source_h)
        self.canvas_w = int(canvas_w)
        self.canvas_h = int(canvas_h)

        scale = min(self.canvas_w / self.source_w, self.canvas_h / self.source_h)
        self.scale = scale
        self.scaled_w = round(self.source_w * scale)
        self.scaled_h = round(self.source_h * scale)
        self.pad_x = (self.canvas_w - self.scaled_w) / 2.0
        self.pad_y = (self.canvas_h - self.scaled_h) / 2.0

    def map_point(self, x: float, y: float) -> tuple[float, float]:
        """Maps point (x, y) from source video coords to canvas coords."""
        return (self.pad_x + x * self.scale, self.pad_y + y * self.scale)

    def map_bbox(self, bbox: list[float] | tuple[float, float, float, float]) -> list[int]:
        """Maps [x0, y0, x1, y1] from source video coords to canvas integer coords."""
        x0, y0, x1, y1 = bbox
        cx0 = round(self.pad_x + x0 * self.scale)
        cy0 = round(self.pad_y + y0 * self.scale)
        cx1 = round(self.pad_x + x1 * self.scale)
        cy1 = round(self.pad_y + y1 * self.scale)
        return [cx0, cy0, cx1, cy1]

    @property
    def filter_string(self) -> str:
        """Filter chain string without input/output labels."""
        return (
            f"scale={self.canvas_w}:{self.canvas_h}:force_original_aspect_ratio=decrease:flags=lanczos,"
            f"pad={self.canvas_w}:{self.canvas_h}:(ow-iw)/2:(oh-ih)/2,setsar=1"
        )

    def ffmpeg_filter(self, input_label: str = "0:v", output_label: str = "base") -> str:
        """Exact ffmpeg filter chain matching plugin/motion.py composite."""
        return (
            f"[{input_label}]scale={self.canvas_w}:{self.canvas_h}:force_original_aspect_ratio=decrease:flags=lanczos,"
            f"pad={self.canvas_w}:{self.canvas_h}:(ow-iw)/2:(oh-ih)/2,setsar=1[{output_label}]"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "width": self.canvas_w,
            "height": self.canvas_h,
            "scale": round(self.scale, 4),
            "pad_x": round(self.pad_x, 2),
            "pad_y": round(self.pad_y, 2),
            "filter": self.ffmpeg_filter(),
        }


def bbox_area(box: list[int | float] | tuple[int | float, ...]) -> float:
    """Returns area of bbox [x0, y0, x1, y1]."""
    x0, y0, x1, y1 = box
    w = max(0.0, float(x1 - x0))
    h = max(0.0, float(y1 - y0))
    return w * h


def bbox_intersection(
    box1: list[int | float] | tuple[int | float, ...],
    box2: list[int | float] | tuple[int | float, ...],
) -> tuple[float, float, float, float] | None:
    """Returns intersection bbox [ix0, iy0, ix1, iy1] or None if disjoint."""
    ix0 = max(float(box1[0]), float(box2[0]))
    iy0 = max(float(box1[1]), float(box2[1]))
    ix1 = min(float(box1[2]), float(box2[2]))
    iy1 = min(float(box1[3]), float(box2[3]))
    if ix1 > ix0 and iy1 > iy0:
        return (ix0, iy0, ix1, iy1)
    return None


def face_intersects_zone(
    face_box: list[int | float] | tuple[int | float, ...],
    zone: str | tuple[int | float, int | float],
    margin_pct: float = 0.08,
) -> bool:
    """Checks whether face bbox with margin_pct height extension intersects the zone."""
    if isinstance(zone, str):
        if zone not in ZONES:
            return False
        zy0, zy1 = ZONES[zone]
    else:
        zy0, zy1 = zone
    fh = max(0.0, float(face_box[3] - face_box[1]))
    margin = margin_pct * fh
    fy0 = float(face_box[1]) - margin
    fy1 = float(face_box[3]) + margin
    return max(fy0, float(zy0)) < min(fy1, float(zy1))


def get_face_zones_at_sample(
    face_box: list[int | float] | tuple[int | float, ...] | None,
    margin_pct: float = 0.08,
) -> list[str]:
    """Returns list of zones intersected by the face at this sample."""
    if not face_box:
        return []
    return [z for z in ("top", "middle", "captions", "bottom_safe") if face_intersects_zone(face_box, z, margin_pct)]


def compute_face_overlap_ratio(
    face_box: list[int | float] | tuple[int | float, ...],
    overlay_box: list[int | float] | tuple[int | float, ...],
) -> float:
    """Calculates fraction of face area covered by overlay bbox (0.0 to 1.0)."""
    f_area = bbox_area(face_box)
    if f_area <= 0:
        return 0.0
    inter = bbox_intersection(face_box, overlay_box)
    if not inter:
        return 0.0
    return bbox_area(inter) / f_area
