"""Studio paths, binaries and budgets. Everything the sandboxed agent may touch lives under the job dir."""
from __future__ import annotations

import os
from pathlib import Path

MODEL = os.getenv("STUDIO_MODEL", "claude-opus-5-5")
EFFORT = os.getenv("STUDIO_EFFORT", "high")
MAX_BUDGET_USD = float(os.getenv("STUDIO_MAX_BUDGET_USD", "6"))
MAX_TURNS = int(os.getenv("STUDIO_MAX_TURNS", "160"))

FFMPEG = "ffmpeg"
FFPROBE = "ffprobe"
WHISPER_CLI = "whisper-cli"
WHISPER_MODEL = Path("/opt/vclaude/cache/whisper-cpp/ggml-large-v3-turbo-q8_0.bin")
VIDEO_VISION = "/usr/local/bin/video-vision"
FRAMES_05S = "/opt/video-skills/tools/frames_05s.py"
CUT_STRIP = "/opt/video-skills/tools/cut_strip.py"
ERM_RU = "erm-ru"
NICE = ["nice", "-n", "10"]

# Reels canvas and zones (same numbers as the 0.7 pipeline and video-vision)
CANVAS_V = (1080, 1920)
CANVAS_H = (1920, 1080)
SAFE_X = (84, 996)
SAFE_Y = (210, 1610)

FILLERS_HARD = {"ну", "вот", "эм", "э", "ээ", "эээ", "ммм", "понимаете", "короче", "типа"}

# Bash patterns the agent may never run: pixels are produced only by studio tools
FORBIDDEN_BASH = ("drawtext", "overlay=", "libx264", "libx265", "libvpx", "-c:v", "remotion render", "hyperframes render",
                  "npx remotion", "subtitles=", "ass=", "concat=", "xfade")
ALLOWED_BASH_HINT = "ffprobe, ffmpeg -frames:v (один кадр для просмотра), python3 -I скрипты анализа, ls/cat/grep"


def job_dir() -> Path:
    return Path(os.environ["STUDIO_JOB"]).resolve()
