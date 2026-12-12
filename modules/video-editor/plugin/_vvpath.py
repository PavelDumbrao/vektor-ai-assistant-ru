"""Make the shared video-vision harness importable from the Hermes plugin process.

Only pure-python parts (geometry, sheets) are imported in-process; analysis with OpenCV runs in the
harness venv via vision_client (subprocess).
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

RUNTIME_JSON = Path(os.environ.get("VIDEO_VISION_RUNTIME_JSON", "/opt/vektor/video-vision/runtime.json"))


def _candidates() -> list[Path]:
    paths: list[Path] = []
    try:
        lib = json.loads(RUNTIME_JSON.read_text(encoding="utf-8")).get("lib")
        if lib:
            paths.append(Path(lib))
    except (OSError, ValueError):
        pass
    paths.append(Path("/opt/vektor/video-vision/lib"))
    paths.append(Path(__file__).resolve().parent.parent)  # dev tree: <module>/video_vision
    return paths


for _p in _candidates():
    if (_p / "video_vision" / "__init__.py").is_file():
        if str(_p) not in sys.path:
            sys.path.append(str(_p))
        break
