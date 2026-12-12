"""video_vision: Universal Video Vision Harness for video-editor."""
from __future__ import annotations



def analyze(*args, **kwargs):
    """Lazy: the analyzer needs OpenCV, which exists only in the video-vision venv."""
    from .analyzer import analyze as _analyze
    return _analyze(*args, **kwargs)


def probe_video(*args, **kwargs):
    from .analyzer import probe_video as _probe_video
    return _probe_video(*args, **kwargs)

from .geometry import (
    CANVAS_HEIGHT,
    CANVAS_WIDTH,
    ZONES,
    CanvasMapping,
    bbox_area,
    bbox_intersection,
    compute_face_overlap_ratio,
    face_intersects_zone,
    get_face_zones_at_sample,
)

__version__ = "0.7.0"

__all__ = [
    "CANVAS_HEIGHT",
    "CANVAS_WIDTH",
    "ZONES",
    "CanvasMapping",
    "__version__",
    "analyze",
    "bbox_area",
    "bbox_intersection",
    "compute_face_overlap_ratio",
    "face_intersects_zone",
    "get_face_zones_at_sample",
    "probe_video",
]
