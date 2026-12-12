#!/usr/bin/env python3
from __future__ import annotations

import base64
import html as html_lib
import hmac
import json
import logging
import os
from pathlib import Path
import pwd
import re
import secrets
import shutil
import stat
import subprocess
import threading
import time
from typing import Any
import urllib.error
import urllib.request
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOG = logging.getLogger("vektor.cloud_video_broker")

HOST = os.getenv("VEKTOR_VIDEO_CLOUD_HOST", "127.0.0.1")
PORT = int(os.getenv("VEKTOR_VIDEO_CLOUD_PORT", "8785"))
BROLL_MODEL = "wan-3.0-value2"
DEFAULT_SAVORHEART_BASE = "https://api.savorheart.com"
COST_INGEST_URL = os.getenv("PROAI_KEYBROKER_INGEST_URL", "http://127.0.0.1:21000/ingest")

PRIVATE_ROOT = Path(os.getenv("VEKTOR_VIDEO_PRIVATE_ROOT", "/opt/vektor/video-editor/private"))
CLIENT_ROOT = PRIVATE_ROOT / "clients"
CLOUD_ENV_FILE = PRIVATE_ROOT / "cloud-video.env"
BROLL_LEDGER_FILE = PRIVATE_ROOT / "broll_ledger.jsonl"
STAGE_ROOT = PRIVATE_ROOT / "cloud-stage"

MODAL_BIN = Path("/usr/local/bin/modal")
OM_MODAL_RUNNER = Path("/opt/openmotion-tools/modal/om_modal_render.py")
OM_TEMPLATE_ASSETS = Path("/root/om-work/proai_g1/proj/assets")
MODAL_RENDER_WORKDIR = Path("/root/work/modal-render")

PROFILE_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
SAFE_NAME_RE = re.compile(r"[^a-zA-Z0-9._-]+")
IMAGE_MIMES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}
VIDEO_EXTS = {".mp4", ".mov", ".webm", ".mkv"}
AUDIO_EXTS = {".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg"}

MAX_JSON_BODY = 256 * 1024
MAX_REF_IMAGE_BYTES = 15 * 1024 * 1024
MAX_MEDIA_BYTES = 1024 * 1024 * 1024
MAX_VIDEO_DOWNLOAD_BYTES = 256 * 1024 * 1024

BROLL_GATE = threading.BoundedSemaphore(2)
MODAL_GATE = threading.BoundedSemaphore(2)
LEDGER_LOCK = threading.Lock()


def _report_cost(event: dict[str, Any]) -> None:
    payload = {
        "ts": float(event.get("ts") or time.time()),
        "client": str(event.get("client") or "unknown"),
        "source": str(event.get("source") or "cloud_video_broker"),
        "category": str(event.get("category") or ""),
        "provider": str(event.get("provider") or ""),
        "model": str(event.get("model") or ""),
        "prompt_tokens": int(event.get("prompt_tokens") or 0),
        "completion_tokens": int(event.get("completion_tokens") or 0),
        "chars": int(event.get("chars") or 0),
        "audio_sec": round(float(event.get("audio_sec") or 0.0), 4),
        "video_sec": round(float(event.get("video_sec") or 0.0), 4),
        "render_sec": round(float(event.get("render_sec") or 0.0), 4),
        "cost_usd": round(float(event.get("cost_usd") or 0.0), 8),
        "status": int(event.get("status") or 200),
    }

    def _send() -> None:
        try:
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            req = urllib.request.Request(
                COST_INGEST_URL,
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                resp.read(256)
        except Exception:
            pass

    threading.Thread(target=_send, daemon=True).start()


def _secure_regular(path: Path, *, expected_uid: int = 0, max_bytes: int = 65536) -> os.stat_result:
    try:
        info = path.lstat()
    except OSError as exc:
        raise RuntimeError("secret_file_missing") from exc
    if path.is_symlink() or not stat.S_ISREG(info.st_mode):
        raise RuntimeError("secret_file_unsafe")
    if info.st_uid != expected_uid or (info.st_mode & 0o077):
        raise RuntimeError("secret_file_permissions_unsafe")
    if info.st_size <= 0 or info.st_size > max_bytes:
        raise RuntimeError("secret_file_size_invalid")
    return info


def _secure_root_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = path.lstat()
    if path.is_symlink() or not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or (info.st_mode & 0o077):
        raise RuntimeError("private_directory_unsafe")
    path.chmod(0o700)


def _savorheart_config() -> tuple[str, str]:
    key = os.getenv("SAVORHEART_VIDEO_VALUE2_KEY", "").strip()
    base = os.getenv("SAVORHEART_BASE_URL", "").strip()
    if not key:
        _secure_regular(CLOUD_ENV_FILE, max_bytes=8192)
        for line in CLOUD_ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("SAVORHEART_VIDEO_VALUE2_KEY="):
                val = line.partition("=")[2].strip().strip('"').strip("'")
                if len(val) >= 16 and not any(ch.isspace() for ch in val):
                    key = val
            elif line.startswith("SAVORHEART_BASE_URL=") and not base:
                base = line.partition("=")[2].strip().strip('"').strip("'")
    if len(key) < 16 or any(ch.isspace() for ch in key):
        raise RuntimeError("savorheart_key_missing")
    base_url = (base or DEFAULT_SAVORHEART_BASE).rstrip("/")
    return key, base_url


def _client_token(profile: str) -> str:
    if not PROFILE_RE.fullmatch(profile):
        return ""
    path = CLIENT_ROOT / f"{profile}.token"
    try:
        _secure_regular(path, max_bytes=512)
        value = path.read_text(encoding="utf-8").strip()
    except (OSError, RuntimeError):
        return ""
    if not 32 <= len(value) <= 256 or any(ch.isspace() for ch in value):
        return ""
    return value


def _authorized(headers) -> tuple[bool, str]:
    profile = str(headers.get("X-Vektor-Profile", "")).strip().lower()
    auth_hdr = str(headers.get("Authorization", "")).strip()
    bearer = auth_hdr[7:].strip() if auth_hdr.lower().startswith("bearer ") else ""
    supplied = (
        bearer
        or str(headers.get("X-Vektor-Cloud-Token", "")).strip()
        or str(headers.get("X-Vektor-ASR-Token", "")).strip()
        or str(headers.get("X-Vektor-Token", "")).strip()
    )
    if not supplied:
        return False, ""
    if profile:
        expected = _client_token(profile)
        return bool(expected and hmac.compare_digest(supplied, expected)), profile
    try:
        for path in CLIENT_ROOT.glob("*.token"):
            if path.name.endswith(".voice.token"):
                continue
            cand = path.stem.lower()
            if not PROFILE_RE.fullmatch(cand):
                continue
            expected = _client_token(cand)
            if expected and hmac.compare_digest(supplied, expected):
                return True, cand
    except OSError:
        pass
    return False, ""


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _validate_profile_file(
    profile: str,
    raw_value: str,
    *,
    allowed_exts: set[str],
    max_bytes: int,
) -> Path:
    entry = pwd.getpwnam(profile)
    home_root = Path(entry.pw_dir).resolve(strict=True)
    raw = Path(str(raw_value or "").strip())
    if not raw.is_absolute() or raw.is_symlink():
        raise RuntimeError("path_must_be_absolute_non_symlink")
    try:
        resolved = raw.resolve(strict=True)
    except OSError as exc:
        raise RuntimeError("path_not_found") from exc
    if not _inside(resolved, home_root):
        raise RuntimeError("path_outside_profile_home")
    # Walk every component from home_root to target checking for symlinks
    rel_parts = raw.relative_to(home_root).parts if _inside(raw, home_root) else resolved.relative_to(home_root).parts
    curr = home_root
    for part in rel_parts:
        curr = curr / part
        if curr.is_symlink():
            raise RuntimeError("path_symlink_escape_rejected")
    if not resolved.is_file():
        raise RuntimeError("path_not_regular_file")
    if resolved.suffix.lower() not in allowed_exts:
        raise RuntimeError("path_extension_not_allowed")
    st = resolved.lstat()
    if stat.S_ISLNK(st.st_mode) or st.st_size <= 0 or st.st_size > max_bytes:
        raise RuntimeError("path_size_invalid")
    return resolved


def _validate_profile_dir(profile: str, raw_value: str) -> Path:
    entry = pwd.getpwnam(profile)
    home_root = Path(entry.pw_dir).resolve(strict=True)
    raw = Path(str(raw_value or "").strip())
    if not raw.is_absolute() or raw.is_symlink():
        raise RuntimeError("project_dir_must_be_absolute_non_symlink")
    try:
        resolved = raw.resolve(strict=True)
    except OSError as exc:
        raise RuntimeError("project_dir_not_found") from exc
    if not _inside(resolved, home_root) or resolved == home_root:
        raise RuntimeError("project_dir_outside_profile_home")
    rel_parts = raw.relative_to(home_root).parts if _inside(raw, home_root) else resolved.relative_to(home_root).parts
    curr = home_root
    for part in rel_parts:
        curr = curr / part
        if curr.is_symlink():
            raise RuntimeError("project_dir_symlink_escape_rejected")
    if not resolved.is_dir():
        raise RuntimeError("project_dir_not_directory")
    return resolved


def _ensure_profile_output_dir(profile: str, subdir: str) -> tuple[Path, int, int]:
    entry = pwd.getpwnam(profile)
    home_root = Path(entry.pw_dir).resolve(strict=True)
    ws = home_root / "workspace"
    target_dir = ws / subdir
    for d in (ws, target_dir):
        if d.is_symlink():
            raise RuntimeError("workspace_symlink_rejected")
        if not d.exists():
            d.mkdir(mode=0o750)
            os.chown(d, entry.pw_uid, entry.pw_gid)
        elif not d.is_dir():
            raise RuntimeError("workspace_not_directory")
    return target_dir, entry.pw_uid, entry.pw_gid


def _safe_mp4_name(raw_name: str | None, prefix: str) -> str:
    cleaned = str(raw_name or "").strip()
    if cleaned.lower().endswith(".mp4"):
        cleaned = cleaned[:-4]
    cleaned = SAFE_NAME_RE.sub("_", cleaned).strip("._-")[:72]
    if not cleaned:
        cleaned = f"{prefix}_{int(time.time())}_{secrets.token_hex(3)}"
    return f"{cleaned}.mp4"


def _probe_media(path: Path) -> dict[str, Any]:
    proc = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration:stream=codec_type,codec_name,width,height",
            "-of", "json",
            str(path),
        ],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=30,
    )
    if proc.returncode != 0:
        raise RuntimeError("ffprobe_failed")
    data = json.loads(proc.stdout or "{}")
    fmt = data.get("format") or {}
    duration = float(fmt.get("duration") or 0.0)
    width = 0
    height = 0
    has_video = False
    has_audio = False
    for stream in data.get("streams") or []:
        if not isinstance(stream, dict):
            continue
        ctype = stream.get("codec_type")
        if ctype == "video" and not has_video:
            has_video = True
            width = int(stream.get("width") or 0)
            height = int(stream.get("height") or 0)
        elif ctype == "audio":
            has_audio = True
    return {
        "duration_sec": round(duration, 3),
        "width": width,
        "height": height,
        "has_video": has_video,
        "has_audio": has_audio,
    }


def _append_broll_ledger(record: dict[str, Any]) -> None:
    if BROLL_LEDGER_FILE.is_symlink():
        raise RuntimeError("broll_ledger_symlink_rejected")
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    with LEDGER_LOCK:
        fd = os.open(str(BROLL_LEDGER_FILE), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line.encode("utf-8"))
        finally:
            os.close(fd)
        try:
            BROLL_LEDGER_FILE.chmod(0o600)
        except OSError:
            pass


def _run_wan_broll(profile: str, body: dict[str, Any]) -> dict[str, Any]:
    prompt = str(body.get("prompt") or "").strip()
    if not prompt or len(prompt) > 4000:
        raise ValueError("invalid_prompt")

    try:
        raw_sec = int(body.get("seconds", 5))
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid_seconds") from exc
    seconds = max(4, min(15, raw_sec))

    resolution = str(body.get("resolution") or "720p").strip().lower()
    if resolution not in {"480p", "720p", "1080p"}:
        raise ValueError("invalid_resolution")

    ratio = str(body.get("ratio") or "9:16").strip()
    if ratio not in {"9:16", "16:9", "1:1"}:
        raise ValueError("invalid_ratio")

    ref_image_raw = str(body.get("reference_image_path") or "").strip()
    image_data_uri = ""
    if ref_image_raw:
        ref_path = _validate_profile_file(
            profile,
            ref_image_raw,
            allowed_exts=set(IMAGE_MIMES.keys()),
            max_bytes=MAX_REF_IMAGE_BYTES,
        )
        mime = IMAGE_MIMES[ref_path.suffix.lower()]
        b64 = base64.b64encode(ref_path.read_bytes()).decode("ascii")
        image_data_uri = f"data:{mime};base64,{b64}"

    out_dir, uid, gid = _ensure_profile_output_dir(profile, "broll")
    safe_name = _safe_mp4_name(body.get("output_filename"), "wan3_broll")
    out_path = out_dir / safe_name
    if out_path.is_symlink():
        raise RuntimeError("output_symlink_rejected")

    key, base_url = _savorheart_config()
    submit_payload: dict[str, Any] = {
        "model": BROLL_MODEL,
        "prompt": prompt,
        "seconds": seconds,
        "resolution": resolution,
        "ratio": ratio,
    }
    if image_data_uri:
        submit_payload["image"] = image_data_uri

    req_bytes = json.dumps(submit_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    submit_req = urllib.request.Request(
        f"{base_url}/v1/videos",
        data=req_bytes,
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "User-Agent": "VektorCloudVideoBroker/1.0",
            "Connection": "close",
        },
        method="POST",
    )

    # STRICT AT-MOST-ONCE SUBMIT: never auto-retry POST on timeout or error!
    try:
        with urllib.request.urlopen(submit_req, timeout=90.0) as resp:
            sub_raw = resp.read(256 * 1024)
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read(1024).decode("utf-8", errors="replace")[:160]
        except Exception:
            pass
        _append_broll_ledger({
            "ts": round(time.time(), 3),
            "client": profile,
            "model": BROLL_MODEL,
            "seconds": seconds,
            "resolution": resolution,
            "ratio": ratio,
            "status": f"submit_http_{exc.code}",
            "detail": err_body,
        })
        raise RuntimeError(f"savorheart_submit_http_{exc.code}") from exc
    except Exception as exc:
        _append_broll_ledger({
            "ts": round(time.time(), 3),
            "client": profile,
            "model": BROLL_MODEL,
            "seconds": seconds,
            "resolution": resolution,
            "ratio": ratio,
            "status": "submit_uncertain_no_retry",
            "detail": str(exc)[:120],
        })
        raise RuntimeError("savorheart_submit_timeout_no_retry") from exc

    sub_data = json.loads(sub_raw.decode("utf-8"))
    task_id = str(sub_data.get("id") or sub_data.get("task_id") or "").strip()
    if not task_id:
        raise RuntimeError("savorheart_task_id_missing")

    _append_broll_ledger({
        "ts": round(time.time(), 3),
        "client": profile,
        "task_id": task_id,
        "model": BROLL_MODEL,
        "seconds": seconds,
        "resolution": resolution,
        "ratio": ratio,
        "has_reference_image": bool(image_data_uri),
        "status": "submitted",
    })

    # Poll GET /v1/videos/{task_id} every 8s up to 420s with Connection: close
    poll_url = f"{base_url}/v1/videos/{task_id}"
    deadline = time.monotonic() + 420.0
    completed = False
    while time.monotonic() < deadline:
        time.sleep(8.0)
        poll_req = urllib.request.Request(
            poll_url,
            headers={
                "Authorization": f"Bearer {key}",
                "User-Agent": "VektorCloudVideoBroker/1.0",
                "Connection": "close",
            },
            method="GET",
        )
        try:
            with urllib.request.urlopen(poll_req, timeout=25.0) as resp:
                p_data = json.loads(resp.read(256 * 1024).decode("utf-8"))
        except Exception:
            continue

        st = str(p_data.get("status") or "").strip().lower()
        if st in {"completed", "succeeded"}:
            completed = True
            break
        if st in {"failed", "error", "cancelled", "canceled"}:
            err_msg = str(p_data.get("error") or p_data.get("fail_reason") or "generation_failed")[:140]
            _append_broll_ledger({
                "ts": round(time.time(), 3),
                "client": profile,
                "task_id": task_id,
                "status": "failed",
                "detail": err_msg,
            })
            raise RuntimeError(f"savorheart_task_failed:{err_msg}")

    if not completed:
        _append_broll_ledger({
            "ts": round(time.time(), 3),
            "client": profile,
            "task_id": task_id,
            "status": "poll_timeout",
        })
        raise RuntimeError(f"savorheart_poll_timeout:{task_id}")

    # Download GET /v1/videos/{task_id}/content with Bearer key
    content_req = urllib.request.Request(
        f"{base_url}/v1/videos/{task_id}/content",
        headers={
            "Authorization": f"Bearer {key}",
            "User-Agent": "VektorCloudVideoBroker/1.0",
            "Connection": "close",
        },
        method="GET",
    )
    with urllib.request.urlopen(content_req, timeout=120.0) as resp:
        mp4_bytes = resp.read(MAX_VIDEO_DOWNLOAD_BYTES + 1)
    if len(mp4_bytes) > MAX_VIDEO_DOWNLOAD_BYTES or len(mp4_bytes) < 1024:
        raise RuntimeError("savorheart_download_size_invalid")

    tmp_file = out_dir / f".{safe_name}.{secrets.token_hex(4)}.tmp"
    try:
        tmp_file.write_bytes(mp4_bytes)
        probe = _probe_media(tmp_file)
        if not probe["has_video"] or probe["duration_sec"] <= 0:
            raise RuntimeError("savorheart_invalid_mp4")
        os.chmod(tmp_file, 0o640)
        os.chown(tmp_file, uid, gid)
        os.replace(tmp_file, out_path)
    finally:
        tmp_file.unlink(missing_ok=True)

    rate_rmb = 0.08 if resolution == "480p" else (0.12 if resolution == "720p" else 0.15)
    cost_usd = round(seconds * rate_rmb * 0.15, 6)

    _append_broll_ledger({
        "ts": round(time.time(), 3),
        "client": profile,
        "task_id": task_id,
        "output_path": str(out_path),
        "duration_sec": probe["duration_sec"],
        "cost_usd": cost_usd,
        "status": "completed",
    })
    _report_cost({
        "client": profile,
        "source": "cloud_video_broker",
        "category": "video_broll",
        "provider": "savorheart",
        "model": BROLL_MODEL,
        "video_sec": probe["duration_sec"],
        "cost_usd": cost_usd,
        "status": 200,
    })

    return {
        "ok": True,
        "task_id": task_id,
        "output_path": str(out_path),
        "duration_sec": probe["duration_sec"],
        "width": probe["width"],
        "height": probe["height"],
        "cost_usd": cost_usd,
    }


def _write_silent_wav(path: Path, duration_sec: float = 1.0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = max(4800, int(48000 * min(5.0, max(0.5, duration_sec))))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(48000)
        wf.writeframes(b"\x00\x00\x00\x00" * n_frames)


def _font_face_css() -> str:
    return """
@font-face{font-family:'Onest';font-style:normal;font-weight:400;font-display:block;src:url('assets/fonts/onest/cyrillic-400-normal.woff2') format('woff2');unicode-range:U+0301,U+0400-045F,U+0490-0491,U+04B0-04B1,U+2116}
@font-face{font-family:'Onest';font-style:normal;font-weight:400;font-display:block;src:url('assets/fonts/onest/latin-400-normal.woff2') format('woff2');unicode-range:U+0000-00FF,U+0131,U+0152-0153,U+02BB-02BC,U+02C6,U+02DA,U+02DC,U+0304,U+0308,U+0329,U+2000-206F,U+20AC,U+2122,U+2191,U+2193,U+2212,U+2215,U+FEFF,U+FFFD}
@font-face{font-family:'Onest';font-style:normal;font-weight:700;font-display:block;src:url('assets/fonts/onest/cyrillic-700-normal.woff2') format('woff2');unicode-range:U+0301,U+0400-045F,U+0490-0491,U+04B0-04B1,U+2116}
@font-face{font-family:'Onest';font-style:normal;font-weight:700;font-display:block;src:url('assets/fonts/onest/latin-700-normal.woff2') format('woff2');unicode-range:U+0000-00FF,U+0131,U+0152-0153,U+02BB-02BC,U+02C6,U+02DA,U+02DC,U+0304,U+0308,U+0329,U+2000-206F,U+20AC,U+2122,U+2191,U+2193,U+2212,U+2215,U+FEFF,U+FFFD}
@font-face{font-family:'Onest';font-style:normal;font-weight:900;font-display:block;src:url('assets/fonts/onest/cyrillic-900-normal.woff2') format('woff2');unicode-range:U+0301,U+0400-045F,U+0490-0491,U+04B0-04B1,U+2116}
@font-face{font-family:'Onest';font-style:normal;font-weight:900;font-display:block;src:url('assets/fonts/onest/latin-900-normal.woff2') format('woff2');unicode-range:U+0000-00FF,U+0131,U+0152-0153,U+02BB-02BC,U+02C6,U+02DA,U+02DC,U+0304,U+0308,U+0329,U+2000-206F,U+20AC,U+2122,U+2191,U+2193,U+2212,U+2215,U+FEFF,U+FFFD}
@font-face{font-family:'Unbounded';font-style:normal;font-weight:900;font-display:block;src:url('assets/fonts/unbounded/cyrillic-900-normal.woff2') format('woff2');unicode-range:U+0301,U+0400-045F,U+0490-0491,U+04B0-04B1,U+2116}
@font-face{font-family:'Unbounded';font-style:normal;font-weight:900;font-display:block;src:url('assets/fonts/unbounded/latin-900-normal.woff2') format('woff2');unicode-range:U+0000-00FF,U+0131,U+0152-0153,U+02BB-02BC,U+02C6,U+02DA,U+02DC,U+0304,U+0308,U+0329,U+2000-206F,U+20AC,U+2122,U+2191,U+2193,U+2212,U+2215,U+FEFF,U+FFFD}
@font-face{font-family:'JetBrains Mono';font-style:normal;font-weight:400;font-display:block;src:url('assets/fonts/jetbrains-mono/cyrillic-400-normal.woff2') format('woff2');unicode-range:U+0301,U+0400-045F,U+0490-0491,U+04B0-04B1,U+2116}
@font-face{font-family:'JetBrains Mono';font-style:normal;font-weight:400;font-display:block;src:url('assets/fonts/jetbrains-mono/latin-400-normal.woff2') format('woff2');unicode-range:U+0000-00FF,U+0131,U+0152-0153,U+02BB-02BC,U+02C6,U+02DA,U+02DC,U+0304,U+0308,U+0329,U+2000-206F,U+20AC,U+2122,U+2191,U+2193,U+2212,U+2215,U+FEFF,U+FFFD}
@font-face{font-family:'JetBrains Mono';font-style:normal;font-weight:700;font-display:block;src:url('assets/fonts/jetbrains-mono/cyrillic-700-normal.woff2') format('woff2');unicode-range:U+0301,U+0400-045F,U+0490-0491,U+04B0-04B1,U+2116}
@font-face{font-family:'JetBrains Mono';font-style:normal;font-weight:700;font-display:block;src:url('assets/fonts/jetbrains-mono/latin-700-normal.woff2') format('woff2');unicode-range:U+0000-00FF,U+0131,U+0152-0153,U+02BB-02BC,U+02C6,U+02DA,U+02DC,U+0304,U+0308,U+0329,U+2000-206F,U+20AC,U+2122,U+2191,U+2193,U+2212,U+2215,U+FEFF,U+FFFD}
""".strip()


def _copy_tree_no_symlinks(src: Path, dst: Path) -> None:
    for root, dirs, files in os.walk(src, followlinks=False):
        root_path = Path(root)
        rel = root_path.relative_to(src)
        if ".hyperframes" in rel.parts:
            dirs[:] = []
            continue
        target_root = dst / rel
        target_root.mkdir(parents=True, exist_ok=True)
        for d in list(dirs):
            dp = root_path / d
            if dp.is_symlink():
                raise RuntimeError("project_contains_symlink")
        for f in files:
            fp = root_path / f
            if fp.is_symlink():
                raise RuntimeError("project_contains_symlink")
            if not fp.is_file():
                continue
            shutil.copy2(fp, target_root / f)



def _ensure_stage_om_assets(stage_proj: Path) -> None:
    """Ensure offline GSAP 3.12 and Cyrillic WOFF2 fonts (Onest, Unbounded, JetBrains Mono) exist in stage_proj/assets,
    and inject @font-face + local gsap.min.js into index.html / compositions/*.html when omitted by custom OpenMotion projects.
    """
    assets_dir = stage_proj / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    if OM_TEMPLATE_ASSETS.is_dir():
        gsap_src = OM_TEMPLATE_ASSETS / "gsap.min.js"
        gsap_dst = assets_dir / "gsap.min.js"
        if gsap_src.is_file() and not gsap_dst.is_file():
            shutil.copy2(gsap_src, gsap_dst)
        fonts_src = OM_TEMPLATE_ASSETS / "fonts"
        if fonts_src.is_dir():
            shutil.copytree(fonts_src, assets_dir / "fonts", dirs_exist_ok=True)

    font_css_block = '<style id="om-auto-fonts">\n' + _font_face_css() + "\n</style>"
    staged_ix = stage_proj / "index.html"
    if staged_ix.is_file():
        ix_html = staged_ix.read_text(encoding="utf-8")
        changed = False
        cdn_pat = re.compile(r"""<script[^>]+src=["']https?://[^"']*gsap[^"']*["'][^>]*>\s*</script>""", re.IGNORECASE)
        if cdn_pat.search(ix_html):
            ix_html = cdn_pat.sub('<script src="assets/gsap.min.js"></script>', ix_html)
            changed = True
        if "assets/fonts/onest" not in ix_html and "om-auto-fonts" not in ix_html:
            if "</head>" in ix_html:
                ix_html = ix_html.replace("</head>", font_css_block + "\n</head>", 1)
            else:
                ix_html = font_css_block + "\n" + ix_html
            changed = True
        if "gsap" in ix_html and "gsap.min.js" not in ix_html:
            gsap_tag = '<script src="assets/gsap.min.js"></script>'
            if "</head>" in ix_html:
                ix_html = ix_html.replace("</head>", gsap_tag + "\n</head>", 1)
            else:
                ix_html = gsap_tag + "\n" + ix_html
            changed = True
        if changed:
            staged_ix.write_text(ix_html, encoding="utf-8")

    comp_dir = stage_proj / "compositions"
    if comp_dir.is_dir():
        for comp_file in sorted(comp_dir.rglob("*.html")):
            if comp_file.is_symlink() or not comp_file.is_file():
                continue
            c_html = comp_file.read_text(encoding="utf-8")
            if "assets/fonts/onest" not in c_html and "om-auto-fonts" not in c_html:
                if "<template>" in c_html:
                    c_html = c_html.replace("<template>", "<template>\n" + font_css_block, 1)
                else:
                    c_html = font_css_block + "\n" + c_html
                comp_file.write_text(c_html, encoding="utf-8")


def _stage_existing_project(profile: str, raw_project_dir: str, stage_proj: Path) -> float:
    user_proj = _validate_profile_dir(profile, raw_project_dir)
    ix = user_proj / "index.html"
    if ix.is_symlink() or not ix.is_file():
        raise ValueError("project_index_html_missing")
    _copy_tree_no_symlinks(user_proj, stage_proj)
    _ensure_stage_om_assets(stage_proj)

    staged_ix = stage_proj / "index.html"
    html_text = staged_ix.read_text(encoding="utf-8")
    m = re.search(r'data-duration="([0-9.]+)"', html_text)
    if not m:
        raise ValueError("project_index_missing_data_duration")
    duration = float(m.group(1))
    if not (0.5 <= duration <= 900.0):
        raise ValueError("project_duration_out_of_bounds")

    hf_json = stage_proj / "hyperframes.json"
    if not hf_json.is_file():
        hf_json.write_text(json.dumps({
            "$schema": "https://hyperframes.heygen.com/schema/hyperframes.json",
            "paths": {
                "blocks": "compositions",
                "components": "compositions/components",
                "assets": "assets",
            },
        }, indent=2), encoding="utf-8")

    # Guarantee an audio stream exists so om_modal_render.py's [k:a] concat never fails on silent graphics
    if "<audio" not in html_text:
        sil = stage_proj / "assets" / "_hf_silence.wav"
        _write_silent_wav(sil, 1.0)
        audio_tag = f'\n  <audio id="hf-silence" class="clip" src="assets/_hf_silence.wav" data-start="0" data-duration="{duration:.3f}" data-track-index="99" data-volume="0"></audio>\n'
        idx_close = html_text.rfind("</div>")
        if idx_close != -1:
            html_text = html_text[:idx_close] + audio_tag + html_text[idx_close:]
            staged_ix.write_text(html_text, encoding="utf-8")

    return duration


def _build_scene_composition_html(
    comp_id: str,
    width: int,
    height: int,
    scene: dict[str, Any],
    *,
    has_bg_video: bool,
    captions: list[dict[str, Any]],
) -> str:
    is_vertical = height > width
    dur = max(0.5, float(scene.get("duration") or 4.0))
    title = html_lib.escape(str(scene.get("title") or "").strip()[:140])
    subtitle = html_lib.escape(str(scene.get("subtitle") or "").strip()[:220])
    kicker = html_lib.escape(str(scene.get("kicker") or scene.get("badge") or "").strip()[:80])
    lower_third = html_lib.escape(str(scene.get("lower_third") or "").strip()[:100])
    bullets_raw = scene.get("bullets") if isinstance(scene.get("bullets"), list) else []
    bullets = [html_lib.escape(str(b).strip()[:120]) for b in bullets_raw[:5] if str(b).strip()]
    theme = str(scene.get("theme") or "dark").strip().lower()

    pad = "220px 84px 320px 72px" if is_vertical else "84px 128px"
    h1_size = "68px" if is_vertical else "72px"
    sub_size = "34px" if is_vertical else "34px"

    if has_bg_video:
        bg_css = "background: linear-gradient(180deg, rgba(10,12,18,0.68) 0%, rgba(10,12,18,0.18) 38%, rgba(10,12,18,0.22) 64%, rgba(10,12,18,0.78) 100%);"
    elif theme == "light":
        bg_css = "background-color: #F4F2EC; background-image: radial-gradient(#D2CEC4 1.2px, transparent 1.2px); background-size: 28px 28px;"
    else:
        bg_css = "background: radial-gradient(760px 540px at 50% 36%, rgba(110,86,248,0.25) 0%, rgba(14,15,20,0) 72%), radial-gradient(520px 380px at 82% 78%, rgba(47,191,143,0.14) 0%, rgba(14,15,20,0) 70%), #0E0F14;"

    fg_primary = "#121318" if (theme == "light" and not has_bg_video) else "#F4F2EC"
    fg_sub = "#4A4C54" if (theme == "light" and not has_bg_video) else "#D2CEC4"
    card_bg = "rgba(17, 19, 28, 0.78)" if has_bg_video else ("rgba(255,255,255,0.92)" if theme == "light" else "rgba(21, 24, 34, 0.86)")
    card_border = "rgba(255,255,255,0.16)" if (has_bg_video or theme != "light") else "rgba(18,19,24,0.12)"

    has_hero_card = bool(title or subtitle or kicker or bullets)
    align_justify = "flex-start" if (has_bg_video and captions) else "center"

    html_parts = [
        "<template>",
        "<style>",
        _font_face_css(),
        f"""
* {{ box-sizing: border-box; }}
#root {{ position: absolute; inset: 0; width: {width}px; height: {height}px; overflow: hidden; font-family: 'Onest', 'DejaVu Sans', sans-serif; -webkit-font-smoothing: antialiased; }}
.sc-bg {{ position: absolute; inset: 0; {bg_css} }}
.sc-stage {{ position: absolute; inset: 0; display: flex; flex-direction: column; justify-content: {align_justify}; align-items: stretch; padding: {pad}; }}
.sc-card {{
  background: {card_bg};
  border: 1.5px solid {card_border};
  border-radius: 28px;
  padding: {'44px 42px' if is_vertical else '48px 56px'};
  box-shadow: 0 28px 80px rgba(0, 0, 0, 0.42);
  display: flex;
  flex-direction: column;
  gap: 20px;
}}
.sc-kicker {{
  align-self: flex-start;
  font-family: 'JetBrains Mono', monospace;
  font-weight: 700;
  font-size: 21px;
  letter-spacing: 0.04em;
  text-transform: uppercase;
  color: #5CE0B2;
  background: rgba(47, 191, 143, 0.16);
  border: 1px solid rgba(47, 191, 143, 0.45);
  border-radius: 999px;
  padding: 9px 22px;
}}
.sc-title-row {{ display: flex; align-items: stretch; gap: 22px; }}
.sc-accent-bar {{
  width: 8px;
  border-radius: 6px;
  background: linear-gradient(180deg, #8B77FF 0%, #2FBF8F 100%);
  box-shadow: 0 0 24px rgba(139, 119, 255, 0.65);
  flex-shrink: 0;
  transform-origin: top center;
}}
.sc-title {{
  font-family: 'Unbounded', 'Onest', sans-serif;
  font-weight: 900;
  font-size: {h1_size};
  line-height: 1.08;
  letter-spacing: -0.02em;
  color: {fg_primary};
  margin: 0;
}}
.sc-sub {{
  font-family: 'Onest', sans-serif;
  font-weight: 700;
  font-size: {sub_size};
  line-height: 1.32;
  color: {fg_sub};
  margin: 0;
}}
.sc-bullets {{ display: flex; flex-direction: column; gap: 14px; margin-top: 6px; }}
.sc-bullet {{
  display: flex; align-items: center; gap: 16px;
  padding: 16px 22px; border-radius: 16px;
  background: rgba(110, 86, 248, 0.12);
  border: 1px solid rgba(139, 119, 255, 0.28);
  font-weight: 700; font-size: 28px; color: {fg_primary};
}}
.sc-dot {{ width: 12px; height: 12px; border-radius: 50%; background: #5CE0B2; flex-shrink: 0; }}
.sc-lt {{
  position: absolute;
  left: {'72px' if is_vertical else '128px'};
  bottom: {('490px' if captions else '350px') if is_vertical else ('205px' if captions else '92px')};
  display: flex; align-items: center; gap: 16px;
  background: rgba(15, 17, 24, 0.90);
  border: 1.5px solid rgba(139, 119, 255, 0.48);
  border-radius: 18px;
  padding: 16px 26px;
  box-shadow: 0 18px 48px rgba(0,0,0,0.48);
}}
.sc-lt-bar {{ width: 6px; height: 34px; border-radius: 4px; background: #8B77FF; }}
.sc-lt-txt {{ font-family: 'Onest', sans-serif; font-weight: 700; font-size: 28px; color: #F4F2EC; }}
.sc-cap {{
  position: absolute;
  left: {'72px' if is_vertical else '180px'};
  right: {'84px' if is_vertical else '180px'};
  bottom: {'340px' if is_vertical else '84px'};
  display: flex; justify-content: center; pointer-events: none;
  opacity: 0;
}}
.sc-cap-pill {{
  background: rgba(14, 15, 20, 0.88);
  border: 1.5px solid rgba(255, 255, 255, 0.18);
  border-radius: 22px;
  padding: 20px 32px;
  font-family: 'Onest', sans-serif;
  font-weight: 900;
  font-size: {'42px' if is_vertical else '38px'};
  line-height: 1.24;
  color: #FFFFFF;
  text-align: center;
  box-shadow: 0 18px 50px rgba(0,0,0,0.55);
}}
""",
        "</style>",
        f'<div id="root" data-composition-id="{comp_id}" data-width="{width}" data-height="{height}">',
        '  <div class="sc-bg" id="sc-bg" data-layout-ignore></div>',
        '  <div class="sc-stage" id="sc-stage">',
    ]

    if has_hero_card:
        html_parts.append('    <div class="sc-card" id="sc-card">')
        if kicker:
            html_parts.append(f'      <div class="sc-kicker" id="sc-kicker">{kicker}</div>')
        if title:
            html_parts.append('      <div class="sc-title-row">')
            html_parts.append('        <div class="sc-accent-bar" id="sc-bar"></div>')
            html_parts.append(f'        <h1 class="sc-title" id="sc-title">{title}</h1>')
            html_parts.append('      </div>')
        if subtitle:
            html_parts.append(f'      <p class="sc-sub" id="sc-sub">{subtitle}</p>')
        if bullets:
            html_parts.append('      <div class="sc-bullets">')
            for b_idx, b_txt in enumerate(bullets):
                html_parts.append(f'        <div class="sc-bullet" id="sc-b{b_idx}"><span class="sc-dot"></span><span>{b_txt}</span></div>')
            html_parts.append('      </div>')
        html_parts.append('    </div>')

    html_parts.append('  </div>')

    if lower_third:
        html_parts.append(
            f'  <div class="sc-lt" id="sc-lt"><div class="sc-lt-bar"></div><div class="sc-lt-txt">{lower_third}</div></div>'
        )

    for c_idx, cap in enumerate(captions):
        c_txt = html_lib.escape(str(cap.get("text") or "").strip()[:180])
        if c_txt:
            html_parts.append(
                f'  <div class="sc-cap" id="sc-cap-{c_idx}"><div class="sc-cap-pill">{c_txt}</div></div>'
            )

    html_parts.append("</div>")
    html_parts.append("<script>")
    html_parts.append("(() => {")
    html_parts.append("  const tl = gsap.timeline({ paused: true });")
    if has_hero_card:
        card_hold_end = min(dur - 0.25, 3.4) if (has_bg_video and captions and dur > 4.2) else (dur - 0.05)
        html_parts.append('  tl.fromTo("#sc-card", { opacity: 0, y: 28, scale: 0.97 }, { opacity: 1, y: 0, scale: 1, duration: 0.34, ease: "power3.out" }, 0.02);')
        if kicker:
            html_parts.append('  tl.fromTo("#sc-kicker", { opacity: 0, y: 10 }, { opacity: 1, y: 0, duration: 0.24, ease: "power3.out" }, 0.08);')
        if title:
            html_parts.append('  tl.fromTo("#sc-bar", { scaleY: 0, opacity: 0 }, { scaleY: 1, opacity: 1, duration: 0.28, ease: "power3.out" }, 0.10);')
            html_parts.append('  tl.fromTo("#sc-title", { opacity: 0, y: 18 }, { opacity: 1, y: 0, duration: 0.30, ease: "power4.out" }, 0.12);')
        if subtitle:
            html_parts.append('  tl.fromTo("#sc-sub", { opacity: 0, y: 14 }, { opacity: 1, y: 0, duration: 0.26, ease: "power3.out" }, 0.20);')
        for b_idx in range(len(bullets)):
            t_in = round(0.26 + b_idx * 0.12, 3)
            html_parts.append(f'  tl.fromTo("#sc-b{b_idx}", {{ opacity: 0, x: -20 }}, {{ opacity: 1, x: 0, duration: 0.24, ease: "power3.out" }}, {t_in});')
        if has_bg_video and captions and dur > 4.2:
            html_parts.append(f'  tl.to("#sc-card", {{ opacity: 0, y: -18, duration: 0.26, ease: "power2.in" }}, {card_hold_end:.3f});')

    if lower_third:
        html_parts.append('  tl.fromTo("#sc-lt", { opacity: 0, x: -28 }, { opacity: 1, x: 0, duration: 0.30, ease: "power3.out" }, 0.22);')

    for c_idx, cap in enumerate(captions):
        c_txt = str(cap.get("text") or "").strip()
        if not c_txt:
            continue
        cs = max(0.0, float(cap.get("start", 0.0)))
        ce = min(dur, max(cs + 0.2, float(cap.get("end", dur))))
        fade_in = min(0.16, (ce - cs) * 0.25)
        fade_out = min(0.14, (ce - cs) * 0.25)
        html_parts.append(f'  tl.fromTo("#sc-cap-{c_idx}", {{ opacity: 0, y: 16, scale: 0.97 }}, {{ opacity: 1, y: 0, scale: 1, duration: {fade_in:.3f}, ease: "power3.out" }}, {cs:.3f});')
        if ce < dur - 0.04:
            html_parts.append(f'  tl.to("#sc-cap-{c_idx}", {{ opacity: 0, y: -8, duration: {fade_out:.3f}, ease: "power2.in" }}, {max(cs + fade_in, ce - fade_out):.3f});')

    html_parts.append(f"  tl.to({{}}, {{ duration: 0.02 }}, {max(0.05, dur - 0.02):.3f});")
    html_parts.append("  window.__timelines = window.__timelines || {};")
    html_parts.append(f'  window.__timelines["{comp_id}"] = tl;')
    html_parts.append("})();")
    html_parts.append("</script>")
    html_parts.append("</template>")
    return "\n".join(html_parts)


def _build_declarative_project(profile: str, body: dict[str, Any], stage_proj: Path) -> float:
    assets_dir = stage_proj / "assets"
    comp_dir = stage_proj / "compositions"
    assets_dir.mkdir(parents=True, exist_ok=True)
    comp_dir.mkdir(parents=True, exist_ok=True)

    # Copy GSAP + Cyrillic woff2 fonts from verified template assets
    if OM_TEMPLATE_ASSETS.is_dir():
        gsap_src = OM_TEMPLATE_ASSETS / "gsap.min.js"
        if gsap_src.is_file():
            shutil.copy2(gsap_src, assets_dir / "gsap.min.js")
        fonts_src = OM_TEMPLATE_ASSETS / "fonts"
        if fonts_src.is_dir():
            shutil.copytree(fonts_src, assets_dir / "fonts", dirs_exist_ok=True)

    (stage_proj / "hyperframes.json").write_text(json.dumps({
        "$schema": "https://hyperframes.heygen.com/schema/hyperframes.json",
        "paths": {
            "blocks": "compositions",
            "components": "compositions/components",
            "assets": "assets",
        },
    }, indent=2), encoding="utf-8")

    ratio = str(body.get("ratio") or body.get("aspect") or "9:16").strip()
    if body.get("width") and body.get("height"):
        width = max(320, min(3840, int(body["width"])))
        height = max(320, min(3840, int(body["height"])))
    elif ratio == "16:9":
        width, height = 1920, 1080
    elif ratio == "1:1":
        width, height = 1080, 1080
    else:
        width, height = 1080, 1920

    # Optional voiceover / audio track
    audio_raw = str(body.get("audio_path") or body.get("voice_path") or "").strip()
    audio_rel = ""
    audio_dur = 0.0
    if audio_raw:
        audio_file = _validate_profile_file(profile, audio_raw, allowed_exts=AUDIO_EXTS, max_bytes=MAX_MEDIA_BYTES)
        audio_rel = f"assets/vo{audio_file.suffix.lower()}"
        shutil.copy2(audio_file, stage_proj / audio_rel)
        audio_dur = _probe_media(stage_proj / audio_rel)["duration_sec"]

    # Optional top-level background video / B-roll
    top_video_raw = str(body.get("video_path") or body.get("broll_path") or "").strip()
    top_video_rel = ""
    top_video_probe: dict[str, Any] = {}
    if top_video_raw:
        vid_file = _validate_profile_file(profile, top_video_raw, allowed_exts=VIDEO_EXTS, max_bytes=MAX_MEDIA_BYTES)
        top_video_rel = f"assets/bg_main{vid_file.suffix.lower()}"
        shutil.copy2(vid_file, stage_proj / top_video_rel)
        top_video_probe = _probe_media(stage_proj / top_video_rel)

    raw_scenes = body.get("scenes") if isinstance(body.get("scenes"), list) else []
    raw_captions = body.get("captions") if isinstance(body.get("captions"), list) else []

    if not raw_scenes:
        inferred_dur = float(body.get("duration") or 0.0)
        if inferred_dur <= 0:
            inferred_dur = audio_dur or float(top_video_probe.get("duration_sec") or 0.0) or 5.0
        inferred_dur = max(1.5, min(180.0, inferred_dur))
        raw_scenes = [{
            "title": body.get("title") or "",
            "subtitle": body.get("subtitle") or "",
            "kicker": body.get("kicker") or body.get("badge") or "",
            "lower_third": body.get("lower_third") or "",
            "bullets": body.get("bullets") if isinstance(body.get("bullets"), list) else [],
            "theme": body.get("theme") or "dark",
            "duration": inferred_dur,
        }]

    # Normalise captions if provided
    total_est_dur = sum(max(1.0, min(120.0, float(s.get("duration") or 4.0))) for s in raw_scenes if isinstance(s, dict))
    if body.get("duration") and len(raw_scenes) == 1:
        total_est_dur = max(1.5, min(180.0, float(body["duration"])))
        raw_scenes[0]["duration"] = total_est_dur

    norm_captions: list[dict[str, Any]] = []
    if raw_captions:
        n_caps = len(raw_captions)
        slot_len = total_est_dur / max(1, n_caps)
        for idx, item in enumerate(raw_captions):
            if isinstance(item, str):
                norm_captions.append({
                    "text": item,
                    "start": round(idx * slot_len, 3),
                    "end": round((idx + 1) * slot_len, 3),
                })
            elif isinstance(item, dict) and str(item.get("text") or "").strip():
                cs = float(item.get("start", idx * slot_len))
                ce = float(item.get("end", cs + slot_len))
                norm_captions.append({"text": str(item["text"]), "start": cs, "end": ce})

    video_tags: list[str] = []
    host_tags: list[str] = []
    audio_tags: list[str] = []
    cursor = 0.0

    for idx, sc in enumerate(raw_scenes[:24]):
        if not isinstance(sc, dict):
            continue
        sc_dur = max(1.0, min(120.0, float(sc.get("duration") or 4.0)))
        comp_id = f"s{idx + 1}"
        sc_video_raw = str(sc.get("video_path") or sc.get("broll_path") or "").strip()
        has_bg = bool(top_video_rel)

        if sc_video_raw:
            sv_file = _validate_profile_file(profile, sc_video_raw, allowed_exts=VIDEO_EXTS, max_bytes=MAX_MEDIA_BYTES)
            sv_rel = f"assets/sc_vid_{idx + 1}{sv_file.suffix.lower()}"
            shutil.copy2(sv_file, stage_proj / sv_rel)
            sv_probe = _probe_media(stage_proj / sv_rel)
            has_bg = True
            video_tags.append(
                f'  <video id="vid-{comp_id}" class="clip bgvid" src="{sv_rel}" data-start="{cursor:.3f}" data-duration="{sc_dur:.3f}" data-media-start="0.0" data-track-index="2" muted playsinline></video>'
            )
            if sv_probe.get("has_audio") and not audio_rel and body.get("keep_video_audio", True):
                wav_rel = f"assets/sc_aud_{idx + 1}.wav"
                subprocess.run(
                    ["ffmpeg", "-y", "-v", "error", "-i", str(stage_proj / sv_rel), "-vn", "-ac", "2", "-ar", "48000", str(stage_proj / wav_rel)],
                    check=False,
                    timeout=45,
                )
                if (stage_proj / wav_rel).is_file():
                    audio_tags.append(
                        f'  <audio id="aud-{comp_id}" class="clip" src="{wav_rel}" data-start="{cursor:.3f}" data-duration="{sc_dur:.3f}" data-media-start="0.0" data-track-index="22" data-volume="1"></audio>'
                    )

        sc_caps: list[dict[str, Any]] = []
        for cap in norm_captions:
            if cap["end"] > cursor and cap["start"] < cursor + sc_dur:
                sc_caps.append({
                    "text": cap["text"],
                    "start": max(0.0, cap["start"] - cursor),
                    "end": min(sc_dur, cap["end"] - cursor),
                })

        comp_html = _build_scene_composition_html(
            comp_id,
            width,
            height,
            {**sc, "duration": sc_dur},
            has_bg_video=has_bg,
            captions=sc_caps,
        )
        (comp_dir / f"{comp_id}.html").write_text(comp_html, encoding="utf-8")
        host_tags.append(
            f'  <div id="h-{comp_id}" class="clip host" data-composition-id="{comp_id}" data-composition-src="compositions/{comp_id}.html" data-start="{cursor:.3f}" data-duration="{sc_dur:.3f}" data-track-index="5" data-track-kind="graphics" data-width="{width}" data-height="{height}"></div>'
        )
        cursor = round(cursor + sc_dur, 3)

    total_duration = max(1.5, round(cursor, 3))

    if top_video_rel:
        bg_clip_dur = min(total_duration, float(top_video_probe.get("duration_sec") or total_duration))
        video_tags.insert(
            0,
            f'  <video id="vid-main" class="clip bgvid" src="{top_video_rel}" data-start="0" data-duration="{bg_clip_dur:.3f}" data-media-start="0.0" data-track-index="1" muted playsinline></video>',
        )
        keep_vid_aud = body.get("keep_video_audio", not bool(audio_rel))
        if top_video_probe.get("has_audio") and keep_vid_aud:
            wav_rel = "assets/bg_main_audio.wav"
            subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-i", str(stage_proj / top_video_rel), "-vn", "-ac", "2", "-ar", "48000", str(stage_proj / wav_rel)],
                check=False,
                timeout=60,
            )
            if (stage_proj / wav_rel).is_file():
                vol = "0.22" if audio_rel else "1"
                audio_tags.append(
                    f'  <audio id="aud-bg-main" class="clip" src="{wav_rel}" data-start="0" data-duration="{bg_clip_dur:.3f}" data-media-start="0.0" data-track-index="21" data-volume="{vol}"></audio>'
                )

    if audio_rel:
        vo_clip_dur = min(total_duration, audio_dur or total_duration)
        audio_tags.append(
            f'  <audio id="vo-main" class="clip" src="{audio_rel}" data-start="0" data-duration="{vo_clip_dur:.3f}" data-media-start="0.0" data-track-index="20" data-volume="1"></audio>'
        )

    if not audio_tags:
        _write_silent_wav(assets_dir / "_hf_silence.wav", 1.0)
        audio_tags.append(
            f'  <audio id="hf-silence" class="clip" src="assets/_hf_silence.wav" data-start="0" data-duration="{total_duration:.3f}" data-track-index="99" data-volume="0"></audio>'
        )

    doc_title = html_lib.escape(str(body.get("title") or "Vektor Cloud Motion Render")[:80])
    index_html = "\n".join([
        "<!doctype html>",
        '<html lang="ru">',
        "<head>",
        '  <meta charset="utf-8" />',
        f"  <title>{doc_title}</title>",
        '  <script src="assets/gsap.min.js"></script>',
        "  <style>",
        _font_face_css(),
        f"    * {{ box-sizing: border-box; }}",
        f"    html, body {{ margin: 0; padding: 0; width: {width}px; height: {height}px; overflow: hidden; background: #0E0F14; }}",
        f"    #main {{ position: relative; width: {width}px; height: {height}px; overflow: hidden; background: #0E0F14; }}",
        f"    #main > .clip {{ position: absolute; inset: 0; width: {width}px; height: {height}px; }}",
        f"    #main > video.bgvid {{ position: absolute; inset: 0; width: {width}px; height: {height}px; object-fit: cover; }}",
        "  </style>",
        "</head>",
        "<body>",
        f'  <div id="main" data-composition-id="main" data-start="0" data-duration="{total_duration:.3f}" data-width="{width}" data-height="{height}" data-fps="30">',
        *video_tags,
        *host_tags,
        *audio_tags,
        "  </div>",
        "  <script>",
        "    window.__timelines = window.__timelines || {};",
        '    window.__timelines["main"] = gsap.timeline({ paused: true });',
        "  </script>",
        "</body>",
        "</html>",
    ])
    (stage_proj / "index.html").write_text(index_html, encoding="utf-8")
    return total_duration


def _execute_modal_cli(stage_proj: Path, stage_out: Path, run_id: str) -> tuple[str, float]:
    cmd = [
        str(MODAL_BIN),
        "run",
        str(OM_MODAL_RUNNER),
        "--project", str(stage_proj),
        "--out", str(stage_out),
        "--chunk-sec", "15.0",
        "--fps", "30",
        "--loudnorm",
        "--run", run_id,
    ]
    t0 = time.monotonic()
    last_err = "modal_render_failed"

    for modal_profile in ("acc1", "acc2"):
        env = dict(os.environ)
        env["MODAL_PROFILE"] = modal_profile
        env.setdefault("HOME", "/root")
        env["PATH"] = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
        proc = subprocess.run(
            cmd,
            env=env,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=1200,
        )
        if proc.returncode == 0 and stage_out.is_file() and stage_out.stat().st_size > 1024:
            return modal_profile, round(time.monotonic() - t0, 3)

        combined = f"{proc.stdout}\n{proc.stderr}"
        if modal_profile == "acc1" and "exceeded its spend limit" in combined.lower():
            LOG.warning("Modal acc1 spend limit exceeded, retrying once with acc2")
            shutil.rmtree(MODAL_RENDER_WORKDIR / run_id, ignore_errors=True)
            continue

        tail = " ".join(combined.strip().splitlines()[-6:])[:220]
        last_err = f"modal_rc_{proc.returncode}:{tail}"
        break

    raise RuntimeError(last_err)



def _extract_qa_frames(mp4_path: Path, out_dir: Path, safe_stem: str, duration_sec: float, uid: int, gid: int) -> list[str]:
    """Extract 3 full-resolution PNG QA frames (start, mid, end) so the agent can pass qa_frames directly to vision_analyze."""
    qa_dir = out_dir / f"qa_{safe_stem}"
    qa_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(qa_dir, 0o750)
    os.chown(qa_dir, uid, gid)
    dur = max(0.6, float(duration_sec or 4.0))
    points = [
        ("start.png", round(min(0.8, dur * 0.2), 2)),
        ("mid.png", round(dur * 0.5, 2)),
        ("end.png", round(max(0.1, dur - 0.35), 2)),
    ]
    frames: list[str] = []
    for fname, ts in points:
        dst = qa_dir / fname
        if dst.is_symlink():
            continue
        proc = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-ss", f"{ts:.2f}", "-i", str(mp4_path), "-frames:v", "1", str(dst)],
            capture_output=True,
            timeout=25,
            stdin=subprocess.DEVNULL,
        )
        if proc.returncode == 0 and dst.is_file() and dst.stat().st_size > 256:
            os.chmod(dst, 0o640)
            os.chown(dst, uid, gid)
            frames.append(str(dst))
    return frames


def _run_modal_render(profile: str, body: dict[str, Any]) -> dict[str, Any]:
    out_dir, uid, gid = _ensure_profile_output_dir(profile, "renders")
    safe_name = _safe_mp4_name(body.get("output_filename"), "modal_render")
    final_out = out_dir / safe_name
    if final_out.is_symlink():
        raise RuntimeError("output_symlink_rejected")

    run_id = f"vc_{profile[:10]}_{int(time.time())}_{secrets.token_hex(3)}"
    run_stage = STAGE_ROOT / run_id
    stage_proj = run_stage / "proj"
    stage_out = run_stage / "out" / safe_name
    stage_proj.mkdir(parents=True, exist_ok=True)
    stage_out.parent.mkdir(parents=True, exist_ok=True)

    try:
        raw_project_dir = str(body.get("project_dir") or "").strip()
        if raw_project_dir:
            _stage_existing_project(profile, raw_project_dir, stage_proj)
        else:
            has_declarative = any(
                body.get(k)
                for k in ("scenes", "video_path", "broll_path", "title", "subtitle", "captions", "bullets", "audio_path", "voice_path")
            )
            if not has_declarative:
                raise ValueError("missing_project_dir_or_declarative_composition")
            _build_declarative_project(profile, body, stage_proj)

        used_modal_profile, render_wall_sec = _execute_modal_cli(stage_proj, stage_out, run_id)
        probe = _probe_media(stage_out)
        if not probe["has_video"] or probe["duration_sec"] <= 0:
            raise RuntimeError("modal_output_invalid_mp4")

        tmp_dest = out_dir / f".{safe_name}.{secrets.token_hex(4)}.tmp"
        try:
            shutil.move(str(stage_out), str(tmp_dest))
            os.chmod(tmp_dest, 0o640)
            os.chown(tmp_dest, uid, gid)
            os.replace(tmp_dest, final_out)
        finally:
            tmp_dest.unlink(missing_ok=True)

        cost_usd = round(render_wall_sec * 0.0018, 6)
        _report_cost({
            "client": profile,
            "source": "cloud_video_broker",
            "category": "modal_render",
            "provider": f"modal:{used_modal_profile}",
            "model": "hyperframes-0.9.7",
            "video_sec": probe["duration_sec"],
            "render_sec": render_wall_sec,
            "cost_usd": cost_usd,
            "status": 200,
        })
        qa_frames = _extract_qa_frames(final_out, out_dir, final_out.stem, probe["duration_sec"], uid, gid)
        return {
            "ok": True,
            "output_path": str(final_out),
            "qa_frames": qa_frames,
            "duration_sec": probe["duration_sec"],
            "width": probe["width"],
            "height": probe["height"],
            "render_wall_sec": render_wall_sec,
            "modal_profile": used_modal_profile,
            "cost_usd": cost_usd,
        }
    finally:
        shutil.rmtree(run_stage, ignore_errors=True)
        shutil.rmtree(MODAL_RENDER_WORKDIR / run_id, ignore_errors=True)


def _json_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


class BrokerServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 16


class Handler(BaseHTTPRequestHandler):
    server_version = "VektorCloudVideoBroker/1.0"

    def log_message(self, fmt: str, *args) -> None:
        return

    def _reply(self, status: int, payload: dict[str, Any]) -> None:
        body = _json_bytes(payload)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path not in {"/health", "/v1/health"}:
            self._reply(404, {"ok": False, "error": "not_found"})
            return
        if self.path == "/v1/health":
            authorized, _ = _authorized(self.headers)
            if not authorized:
                self._reply(403, {"ok": False, "error": "forbidden"})
                return
        try:
            _savorheart_config()
            wan_ok = True
        except Exception:
            wan_ok = False
        modal_ok = MODAL_BIN.exists() and OM_MODAL_RUNNER.is_file()
        ok = wan_ok and modal_ok
        self._reply(200 if ok else 503, {
            "ok": ok,
            "modal": modal_ok,
            "wan_broll": wan_ok,
            "broll_model": BROLL_MODEL,
        })

    def do_POST(self) -> None:
        if self.path not in {"/wan_broll", "/v1/wan_broll", "/modal_render", "/v1/modal_render"}:
            self._reply(404, {"ok": False, "error": "not_found"})
            return

        authorized, profile = _authorized(self.headers)
        if not authorized:
            self._reply(403, {"ok": False, "error": "forbidden"})
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_JSON_BODY:
            self._reply(413, {"ok": False, "error": "request_too_large"})
            return

        try:
            raw = self.rfile.read(length)
            body = json.loads(raw.decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError("json_object_required")
        except Exception:
            self._reply(400, {"ok": False, "error": "invalid_json"})
            return

        is_broll = self.path.endswith("/wan_broll")
        gate = BROLL_GATE if is_broll else MODAL_GATE
        if not gate.acquire(timeout=180.0):
            self._reply(503, {"ok": False, "error": "cloud_broker_busy"})
            return

        try:
            if is_broll:
                result = _run_wan_broll(profile, body)
            else:
                result = _run_modal_render(profile, body)
            self._reply(200, result)
        except ValueError as exc:
            self._reply(400, {"ok": False, "error": str(exc)[:160]})
        except RuntimeError as exc:
            msg = str(exc)
            code = 400 if msg.startswith(("path_", "project_", "output_", "workspace_")) else 502
            self._reply(code, {"ok": False, "error": msg[:220]})
        except Exception as exc:
            self._reply(500, {"ok": False, "error": str(exc)[:180]})
        finally:
            gate.release()


def main() -> int:
    if HOST not in {"127.0.0.1", "::1"}:
        raise RuntimeError("cloud_video_broker_must_bind_loopback")
    for path in (PRIVATE_ROOT, CLIENT_ROOT, STAGE_ROOT):
        _secure_root_dir(path)
    _savorheart_config()
    if not MODAL_BIN.exists() or not OM_MODAL_RUNNER.is_file():
        raise RuntimeError("modal_runner_missing")
    BrokerServer((HOST, PORT), Handler).serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
