from __future__ import annotations

import json
import os
from pathlib import Path
import pwd
import stat
from typing import Any
import urllib.error
import urllib.request

BROKER_URL = os.getenv("HERMES_VIDEO_CLOUD_BROKER", "http://127.0.0.1:8785").rstrip("/")


class CloudVideoError(RuntimeError):
    pass


BROLL_SCHEMA = {
    "name": "video_editor_broll",
    "description": (
        "Generate cinematic AI B-roll video (4-15s MP4 with native audio) via Wan 3.0 (wan-3.0-value2). "
        "Supports text-to-video and image-to-video (reference_image_path inside your home/workspace). "
        "Saves MP4 to ~/workspace/broll/<filename>.mp4. "
        "You can deliver the finished video directly to the user with MEDIA:<output_path> or pass output_path as broll_path into video_editor_modal_render."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "prompt": {
                "type": "string",
                "minLength": 4,
                "maxLength": 3500,
                "description": "Detailed visual & motion prompt describing subject, camera movement, lighting, and atmosphere.",
            },
            "seconds": {
                "type": "integer",
                "minimum": 4,
                "maximum": 15,
                "default": 5,
                "description": "Clip duration in seconds (4..15).",
            },
            "resolution": {
                "type": "string",
                "enum": ["720p", "1080p"],
                "default": "720p",
                "description": "Video resolution (720p default for fast/economical B-roll, 1080p for hero shots).",
            },
            "ratio": {
                "type": "string",
                "enum": ["9:16", "16:9", "1:1"],
                "default": "9:16",
                "description": "Aspect ratio (9:16 vertical Reels/Shorts, 16:9 landscape, 1:1 square).",
            },
            "reference_image_path": {
                "type": "string",
                "description": "Optional absolute path to a local reference image (.png/.jpg/.webp) inside your home/workspace for image-to-video.",
            },
            "output_filename": {
                "type": "string",
                "maxLength": 80,
                "description": "Optional filename for ~/workspace/broll/<output_filename>.mp4.",
            },
        },
        "required": ["prompt"],
    },
}


SCENE_ITEM_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "maxLength": 140},
        "subtitle": {"type": "string", "maxLength": 220},
        "kicker": {"type": "string", "maxLength": 80},
        "lower_third": {"type": "string", "maxLength": 100},
        "bullets": {"type": "array", "maxItems": 5, "items": {"type": "string", "maxLength": 120}},
        "duration": {"type": "number", "minimum": 1.0, "maximum": 120.0, "default": 4.0},
        "broll_path": {"type": "string", "description": "Optional scene background MP4 inside your home/workspace."},
        "video_path": {"type": "string", "description": "Optional alias for broll_path."},
        "theme": {"type": "string", "enum": ["dark", "light"], "default": "dark"},
    },
}


CAPTION_ITEM_SCHEMA = {
    "type": "object",
    "properties": {
        "text": {"type": "string", "maxLength": 180},
        "start": {"type": "number", "minimum": 0},
        "end": {"type": "number", "minimum": 0},
    },
    "required": ["text"],
}


MODAL_RENDER_SCHEMA = {
    "name": "video_editor_modal_render",
    "description": (
        "Fast cloud rendering of motion videos, animated Cyrillic title cards, lower-thirds, captions, voiceover, and B-roll on Modal.com "
        "(OpenMotion / HyperFrames 30fps, -14 LUFS). "
        "Supports TWO modes: "
        "(1) Declarative composition: pass scenes[] OR title/subtitle/kicker/bullets/captions + optional broll_path/video_path and audio_path; "
        "(2) Custom project_dir: pass an existing OpenMotion/HyperFrames folder inside your home/workspace containing index.html (with data-duration). "
        "Saves MP4 to ~/workspace/renders/<filename>.mp4 and auto-extracts 3 PNG check-frames in qa_frames[] (pass qa_frames[1] directly to vision_analyze — NEVER pass .mp4 to vision_analyze). Deliver the rendered file to the user with MEDIA:<output_path>."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "title": {"type": "string", "maxLength": 140, "description": "Animated hero headline (Cyrillic/Latin supported)."},
            "subtitle": {"type": "string", "maxLength": 220, "description": "Supporting subtitle below headline."},
            "kicker": {"type": "string", "maxLength": 80, "description": "Small uppercase pill badge above headline."},
            "lower_third": {"type": "string", "maxLength": 100, "description": "Optional speaker/topic lower-third badge."},
            "bullets": {
                "type": "array",
                "maxItems": 5,
                "items": {"type": "string", "maxLength": 120},
                "description": "Optional staggered animated bullet points.",
            },
            "scenes": {
                "type": "array",
                "maxItems": 24,
                "items": SCENE_ITEM_SCHEMA,
                "description": "Optional multi-scene timeline sequence.",
            },
            "captions": {
                "type": "array",
                "maxItems": 60,
                "items": CAPTION_ITEM_SCHEMA,
                "description": "Optional timed caption overlays [{text, start, end}].",
            },
            "broll_path": {
                "type": "string",
                "description": "Optional absolute local MP4 path inside your home/workspace (e.g. output_path from video_editor_broll).",
            },
            "video_path": {
                "type": "string",
                "description": "Optional alias for background video MP4 path inside your home/workspace.",
            },
            "audio_path": {
                "type": "string",
                "description": "Optional absolute local WAV/MP3 voiceover path inside your home/workspace.",
            },
            "keep_video_audio": {
                "type": "boolean",
                "description": "Whether to keep audio from broll_path/video_path (defaults to true when audio_path is not set).",
            },
            "ratio": {
                "type": "string",
                "enum": ["9:16", "16:9", "1:1"],
                "default": "9:16",
                "description": "Output aspect ratio (9:16 -> 1080x1920, 16:9 -> 1920x1080, 1:1 -> 1080x1080).",
            },
            "duration": {
                "type": "number",
                "minimum": 1.5,
                "maximum": 180.0,
                "description": "Total duration in seconds for single-scene declarative mode (defaults to audio/video duration or 5s).",
            },
            "theme": {
                "type": "string",
                "enum": ["dark", "light"],
                "default": "dark",
            },
            "project_dir": {
                "type": "string",
                "description": "Optional path inside your home/workspace to a custom OpenMotion/HyperFrames project directory containing index.html.",
            },
            "output_filename": {
                "type": "string",
                "maxLength": 80,
                "description": "Optional output filename for ~/workspace/renders/<output_filename>.mp4.",
            },
        },
    },
}


def _hermes_home() -> Path:
    raw = os.getenv("HERMES_HOME")
    return Path(raw).expanduser().resolve() if raw else (Path.home() / ".hermes").resolve()


def _profile() -> str:
    return pwd.getpwuid(os.geteuid()).pw_name.lower()


def _token() -> str:
    base = _hermes_home() / "video_editor"
    for name in ("cloud_token", "asr_token"):
        path = base / name
        try:
            info = path.lstat()
        except OSError:
            continue
        if path.is_symlink() or not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or (info.st_mode & 0o077) or info.st_size > 512:
            continue
        value = path.read_text(encoding="utf-8").strip()
        if 32 <= len(value) <= 256 and not any(ch.isspace() for ch in value):
            return value
    return ""


def available() -> bool:
    token = _token()
    if not token:
        return False
    req = urllib.request.Request(
        BROKER_URL + "/v1/health",
        headers={
            "Authorization": f"Bearer {token}",
            "X-Vektor-Profile": _profile(),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=2.5) as response:
            data = json.loads(response.read().decode("utf-8"))
            return bool(data.get("ok"))
    except Exception:
        return False


def _post_broker(endpoint: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
    token = _token()
    if not token:
        raise CloudVideoError("cloud_video_token_missing")
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    req = urllib.request.Request(
        f"{BROKER_URL}{endpoint}",
        data=body,
        headers={
            "Authorization": f"Bearer {token}",
            "X-Vektor-Profile": _profile(),
            "Content-Type": "application/json",
            "Content-Length": str(len(body)),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_msg = f"cloud_broker_http_{exc.code}"
        try:
            err_json = json.loads(exc.read().decode("utf-8", errors="replace"))
            if isinstance(err_json, dict) and err_json.get("error"):
                err_msg = str(err_json["error"])
        except Exception:
            pass
        raise CloudVideoError(err_msg) from exc
    except Exception as exc:
        raise CloudVideoError(f"cloud_broker_unavailable:{exc}") from exc

    if not isinstance(data, dict) or not data.get("ok"):
        raise CloudVideoError(str(data.get("error") if isinstance(data, dict) else "cloud_broker_invalid_response"))
    if data.get("output_path"):
        data["delivery_hint"] = f"MEDIA:{data['output_path']}"
    return data


def generate_broll(args: dict[str, Any]) -> dict[str, Any]:
    return _post_broker("/wan_broll", dict(args or {}), timeout=460.0)


def modal_render(args: dict[str, Any]) -> dict[str, Any]:
    return _post_broker("/modal_render", dict(args or {}), timeout=1180.0)


def guard(fn, args: dict[str, Any]) -> str:
    try:
        result = fn(args)
    except (CloudVideoError, ValueError) as exc:
        result = {"ok": False, "error": str(exc)}
    return json.dumps(result, ensure_ascii=False, separators=(",", ":"))


def register_tools(ctx: Any) -> None:
    ctx.register_tool(
        name="video_editor_broll",
        toolset="video_editor",
        schema=BROLL_SCHEMA,
        handler=lambda args, **_: guard(generate_broll, args),
        check_fn=available,
        description="Generate AI B-roll video (4-15s MP4 with audio) via Wan 3.0 in the cloud.",
        emoji="🎥",
        timeout_seconds=480,
    )
    ctx.register_tool(
        name="video_editor_modal_render",
        toolset="video_editor",
        schema=MODAL_RENDER_SCHEMA,
        handler=lambda args, **_: guard(modal_render, args),
        check_fn=available,
        description="Fast-render motion titles, captions, voiceover, and B-roll compositions on Modal.com (OpenMotion/HyperFrames) -> MP4.",
        emoji="⚡",
        timeout_seconds=1200,
    )
