"""Thin backward-compatibility wrapper around video_vision.sheets."""
from __future__ import annotations

import sys
from pathlib import Path

from . import _vvpath  # noqa: F401

try:
    from video_vision.sheets import (
        FONT_PATHS,
        SYSTEM_FONT,
        _load_words,
        _probe_duration,
        build_cut_strips,
        build_sheets,
    )
except ImportError:
    repo_root = Path(__file__).resolve().parent.parent
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from video_vision.sheets import (
        FONT_PATHS,
        SYSTEM_FONT,
        _load_words,
        _probe_duration,
        build_cut_strips,
        build_sheets,
    )

__all__ = [
    "FONT_PATHS",
    "SYSTEM_FONT",
    "_load_words",
    "_probe_duration",
    "build_cut_strips",
    "build_sheets",
]
