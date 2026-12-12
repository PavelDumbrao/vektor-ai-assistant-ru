from __future__ import annotations

import json
import os
from pathlib import Path
import pwd
import stat
from typing import Any
import urllib.error
import urllib.request

BROKER_URL = os.getenv("HERMES_VIDEO_VOICE_BROKER", "http://127.0.0.1:8781").rstrip("/")
MODEL = "eleven_v4_turbo"


class VoiceError(RuntimeError):
    pass


def _hermes_home() -> Path:
    raw = os.getenv("HERMES_HOME")
    return Path(raw).expanduser().resolve() if raw else (Path.home() / ".hermes").resolve()


def _profile() -> str:
    return pwd.getpwuid(os.geteuid()).pw_name.lower()


def _token() -> str:
    path = _hermes_home() / "video_editor" / "voice_token"
    try:
        info = path.lstat()
    except OSError:
        return ""
    if path.is_symlink() or not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or (info.st_mode & 0o077) or info.st_size > 512:
        return ""
    value = path.read_text(encoding="utf-8").strip()
    if not 32 <= len(value) <= 256 or any(ch.isspace() for ch in value):
        return ""
    return value


def available() -> bool:
    token = _token()
    headers = {}
    if token:
        headers["X-Vektor-Profile"] = _profile()
        headers["X-Vektor-Voice-Token"] = token
    req = urllib.request.Request(
        BROKER_URL + "/v1/health" if token else BROKER_URL + "/health",
        headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=3) as response:
            data = json.loads(response.read().decode("utf-8"))
            return bool(data.get("ok"))
    except Exception:
        return False


def synthesize(
    text: str,
    job_id: str,
    voice: str | None = None,
    delivery: str = "even",
    path: Path | str | None = None,
) -> dict[str, Any]:
    token = _token()
    if not token:
        raise VoiceError("voice_broker_token_missing")

    payload: dict[str, Any] = {
        "text": text,
        "job_id": job_id,
        "delivery": delivery,
    }
    if voice:
        payload["voice"] = voice
    if path:
        payload["path"] = str(path)

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        BROKER_URL + "/v1/synthesize",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Content-Length": str(len(body)),
            "X-Vektor-Profile": _profile(),
            "X-Vektor-Voice-Token": token,
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=125) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_text = ""
        try:
            raw = exc.read().decode("utf-8")
            err_data = json.loads(raw)
            if isinstance(err_data, dict) and "error" in err_data:
                err_text = str(err_data["error"])
        except Exception:
            pass
        msg = f"voice_broker_http_{exc.code}" if not err_text else err_text
        raise VoiceError(msg) from exc
    except Exception as exc:
        raise VoiceError("voice_broker_unavailable") from exc

    if not isinstance(data, dict) or not data.get("ok"):
        error_msg = str(data.get("error") if isinstance(data, dict) else "voice_broker_invalid")
        raise VoiceError(error_msg)

    return data
