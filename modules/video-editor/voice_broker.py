#!/usr/bin/env python3
from __future__ import annotations

import base64
from datetime import datetime, timezone
import difflib
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import pwd
import re
import secrets
import stat
import subprocess
import threading
import time
from typing import Any, Callable
import urllib.error
import urllib.request
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

logger = logging.getLogger("voice_broker")

HOST = os.getenv("VEKTOR_VIDEO_VOICE_HOST", "127.0.0.1")
PORT = int(os.getenv("VEKTOR_VIDEO_VOICE_PORT", "8781"))
MODEL = "eleven_v4_turbo"
VIBI_BASE_URL = os.getenv("VIBI_API_BASE", "https://api.vibi.pro").rstrip("/")
OPENROUTER_ASR_URL = "https://openrouter.ai/api/v1/audio/transcriptions"
OPENROUTER_ASR_MODEL = "openai/whisper-large-v3-turbo"
COST_INGEST_URL = os.getenv("PROAI_KEYBROKER_INGEST_URL", "http://127.0.0.1:21000/ingest")
PRIVATE_ROOT = Path(os.getenv("VEKTOR_VIDEO_PRIVATE_ROOT", "/opt/vektor/video-editor/private"))
VIBI_ENV_FILE = Path(os.getenv("VEKTOR_VIDEO_VIBI_ENV", str(PRIVATE_ROOT / "vibi_voice.env")))
VOICES_FILE = Path(os.getenv("VEKTOR_VIDEO_VOICES_FILE", str(Path(__file__).resolve().parent / "director" / "voices.json")))
DEFAULT_VOICE_ID = "3EuKHIEZbSzrHGNmdYsx"
GLOBAL_MONTHLY_LIMIT = 80000
DEFAULT_PROFILE_MONTHLY_LIMIT = 15000
MAX_TEXT_LEN = 2500
PROFILE_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
AUDIO_TAG_RE = re.compile(r"\[[a-zA-Z0-9_,\s-]+\]")
GATE = threading.BoundedSemaphore(2)


def _report_cost(event: dict[str, Any]) -> None:
    payload = {
        "ts": float(event.get("ts") or time.time()),
        "client": str(event.get("client") or "unknown"),
        "source": str(event.get("source") or "voice_broker"),
        "category": str(event.get("category") or "tts"),
        "provider": str(event.get("provider") or "vibi"),
        "model": str(event.get("model") or MODEL),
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


def _secure_regular(path: Path, *, expected_uid: int | None = 0, max_bytes: int = 65536) -> os.stat_result:
    try:
        info = path.lstat()
    except OSError as exc:
        raise RuntimeError("secret_file_missing") from exc
    if path.is_symlink() or not stat.S_ISREG(info.st_mode):
        raise RuntimeError("secret_file_unsafe")
    if expected_uid is not None and info.st_uid != expected_uid:
        raise RuntimeError("secret_file_permissions_unsafe")
    if info.st_mode & 0o077:
        raise RuntimeError("secret_file_permissions_unsafe")
    if info.st_size <= 0 or info.st_size > max_bytes:
        raise RuntimeError("secret_file_size_invalid")
    return info


def _secure_root_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = path.lstat()
    if path.is_symlink() or not stat.S_ISDIR(info.st_mode):
        raise RuntimeError("private_directory_unsafe")
    if os.geteuid() == 0 and info.st_uid != 0:
        raise RuntimeError("private_directory_unsafe")
    if info.st_mode & 0o077:
        raise RuntimeError("private_directory_unsafe")
    try:
        path.chmod(0o700)
    except OSError:
        pass


def _vibi_key() -> str:
    direct = os.getenv("VIBI_API_KEY", "").strip()
    if direct and len(direct) >= 16 and not any(ch.isspace() for ch in direct):
        return direct
    expected_uid = 0 if os.geteuid() == 0 else os.geteuid()
    _secure_regular(VIBI_ENV_FILE, expected_uid=expected_uid, max_bytes=8192)
    for line in VIBI_ENV_FILE.read_text(encoding="utf-8").splitlines():
        if line.startswith("VIBI_API_KEY="):
            value = line.partition("=")[2].strip().strip('"').strip("'")
            if len(value) >= 16 and not any(ch.isspace() for ch in value):
                return value
    raise RuntimeError("vibi_key_missing")


def _openrouter_key() -> str:
    direct = os.getenv("OPENROUTER_API_KEY", "").strip()
    if direct and len(direct) >= 16 and not any(ch.isspace() for ch in direct):
        return direct
    expected_uid = 0 if os.geteuid() == 0 else os.geteuid()
    for env_path in (VIBI_ENV_FILE, PRIVATE_ROOT / "openrouter.env"):
        if not env_path.is_file():
            continue
        try:
            _secure_regular(env_path, expected_uid=expected_uid, max_bytes=8192)
            for line in env_path.read_text(encoding="utf-8").splitlines():
                if line.startswith("OPENROUTER_API_KEY="):
                    value = line.partition("=")[2].strip().strip('"').strip("'")
                    if len(value) >= 16 and not any(ch.isspace() for ch in value):
                        return value
        except RuntimeError:
            continue
    raise RuntimeError("openrouter_key_missing")


def _elevenlabs_key() -> str:
    return _vibi_key()


def _is_key_configured() -> bool:
    try:
        _vibi_key()
        return True
    except Exception:
        return False


def _client_token(profile: str) -> str:
    if not PROFILE_RE.fullmatch(profile):
        return ""
    expected_uid = 0 if os.geteuid() == 0 else os.geteuid()
    candidate_paths = [
        PRIVATE_ROOT / "voice-clients" / f"{profile}.token",
        PRIVATE_ROOT / "clients" / f"{profile}.voice.token",
        PRIVATE_ROOT / "clients" / f"{profile}.token",
    ]
    for path in candidate_paths:
        try:
            _secure_regular(path, expected_uid=expected_uid, max_bytes=512)
            value = path.read_text(encoding="utf-8").strip()
            if 32 <= len(value) <= 256 and not any(ch.isspace() for ch in value):
                return value
        except (OSError, RuntimeError):
            continue
    return ""


def _authorized(headers) -> tuple[bool, str]:
    profile = str(headers.get("X-Vektor-Profile", "")).strip().lower()
    supplied = (
        str(headers.get("X-Vektor-Voice-Token", "")).strip()
        or str(headers.get("X-Vektor-Token", "")).strip()
        or str(headers.get("Authorization", "")).removeprefix("Bearer ").strip()
    )
    expected = _client_token(profile)
    return bool(expected and supplied and hmac.compare_digest(supplied, expected)), profile


def load_catalog(voices_file: Path | None = None) -> list[dict[str, Any]]:
    path = voices_file or VOICES_FILE
    if not path.is_file():
        raise RuntimeError("voices_catalog_missing")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return data
        if isinstance(data, dict) and "voices" in data:
            return data["voices"]
        return []
    except Exception as exc:
        raise RuntimeError("voices_catalog_invalid") from exc


def get_allowed_voices(voices_file: Path | None = None) -> dict[str, dict[str, Any]]:
    catalog = load_catalog(voices_file)
    return {v["id"]: v for v in catalog if isinstance(v, dict) and "id" in v}


def sanitize_text(text: str) -> tuple[str, list[str]]:
    warnings: list[str] = []
    for ch in text:
        if ord(ch) < 32 and ch not in "\r\n\t":
            raise ValueError("control_characters_rejected")

    if re.search(r"<[^>]+>", text):
        warnings.append("ssml_stripped")
        text = re.sub(r"<[^>]+>", "", text)

    cleaned = text.strip()
    if not (1 <= len(cleaned) <= MAX_TEXT_LEN):
        raise ValueError("invalid_text_length")
    return cleaned, warnings


def _is_same_calendar_month(ts: Any, year: int, month: int) -> bool:
    try:
        if isinstance(ts, (int, float)):
            dt = datetime.fromtimestamp(float(ts), tz=timezone.utc)
        elif isinstance(ts, str):
            try:
                dt = datetime.fromisoformat(ts)
            except ValueError:
                dt = datetime.fromtimestamp(float(ts), tz=timezone.utc)
        else:
            return False
        return dt.year == year and dt.month == month
    except Exception:
        return False


def get_profile_policy(profile: str, private_root: Path | None = None) -> dict[str, Any]:
    root = private_root or PRIVATE_ROOT
    policy_file = root / "voice-policies" / f"{profile}.json"
    if not policy_file.is_file():
        return {"enabled": True, "monthly_chars": DEFAULT_PROFILE_MONTHLY_LIMIT}
    try:
        data = json.loads(policy_file.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            enabled = bool(data.get("enabled", True))
            monthly = int(data.get("monthly_chars", DEFAULT_PROFILE_MONTHLY_LIMIT))
            return {"enabled": enabled, "monthly_chars": monthly}
    except Exception:
        pass
    return {"enabled": True, "monthly_chars": DEFAULT_PROFILE_MONTHLY_LIMIT}


def get_profile_monthly_chars(profile: str, year: int, month: int, private_root: Path | None = None) -> int:
    root = private_root or PRIVATE_ROOT
    ledger_file = root / "voice-ledger" / f"{profile}.jsonl"
    if not ledger_file.is_file():
        return 0
    total = 0
    try:
        for line in ledger_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if entry.get("result") == "ok" and _is_same_calendar_month(entry.get("ts"), year, month):
                total += int(entry.get("chars", 0))
    except OSError:
        pass
    return total


def get_global_monthly_chars(year: int, month: int, private_root: Path | None = None) -> int:
    root = private_root or PRIVATE_ROOT
    ledger_dir = root / "voice-ledger"
    if not ledger_dir.is_dir():
        return 0
    total = 0
    for p in ledger_dir.glob("*.jsonl"):
        try:
            for line in p.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if entry.get("result") == "ok" and _is_same_calendar_month(entry.get("ts"), year, month):
                    total += int(entry.get("chars", 0))
        except OSError:
            continue
    return total


def check_quotas(profile: str, chars: int, private_root: Path | None = None) -> None:
    policy = get_profile_policy(profile, private_root)
    if not policy.get("enabled", True):
        raise RuntimeError("voice_disabled")

    now = datetime.now(timezone.utc)
    profile_used = get_profile_monthly_chars(profile, now.year, now.month, private_root)
    monthly_limit = policy.get("monthly_chars", DEFAULT_PROFILE_MONTHLY_LIMIT)
    if profile_used + chars > monthly_limit:
        raise RuntimeError("voice_profile_quota")

    global_used = get_global_monthly_chars(now.year, now.month, private_root)
    if global_used + chars > GLOBAL_MONTHLY_LIMIT:
        raise RuntimeError("voice_global_quota")


def record_ledger(profile: str, chars: int, voice_id: str, model: str, result: str, private_root: Path | None = None) -> None:
    root = private_root or PRIVATE_ROOT
    ledger_dir = root / "voice-ledger"
    ledger_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = ledger_dir / f"{profile}.jsonl"
    if path.is_symlink():
        raise RuntimeError("ledger_symlink_rejected")
    entry = {
        "ts": round(time.time(), 3),
        "chars": chars,
        "voice_id": voice_id,
        "model": model,
        "provider": "vibi",
        "result": result,
    }
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, line.encode("utf-8"))
    finally:
        os.close(fd)
    try:
        path.chmod(0o600)
    except OSError:
        pass


def alignment_to_words(alignment: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not alignment or not isinstance(alignment, dict):
        return []
    chars = alignment.get("characters") or []
    starts = alignment.get("character_start_times_seconds") or []
    ends = alignment.get("character_end_times_seconds") or []
    if not chars:
        return []

    words: list[dict[str, Any]] = []
    current_chars: list[str] = []
    word_start: float | None = None
    word_end: float | None = None

    for i, ch in enumerate(chars):
        s = float(starts[i]) if i < len(starts) else 0.0
        e = float(ends[i]) if i < len(ends) else s

        if ch.isspace():
            if current_chars and word_start is not None and word_end is not None:
                w_str = "".join(current_chars)
                words.append({
                    "word": w_str,
                    "startMs": int(round(word_start * 1000)),
                    "endMs": int(round(word_end * 1000)),
                    "start": round(word_start, 3),
                    "end": round(word_end, 3),
                })
                current_chars = []
                word_start = None
                word_end = None
        else:
            if word_start is None:
                word_start = s
            word_end = e
            current_chars.append(ch)

    if current_chars and word_start is not None and word_end is not None:
        w_str = "".join(current_chars)
        words.append({
            "word": w_str,
            "startMs": int(round(word_start * 1000)),
            "endMs": int(round(word_end * 1000)),
            "start": round(word_start, 3),
            "end": round(word_end, 3),
        })

    return words


def save_pcm_as_wav(pcm_bytes: bytes, wav_path: Path) -> float:
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(48000)
        wf.writeframes(pcm_bytes)
    duration_s = round(len(pcm_bytes) / 96000.0, 3)
    return duration_s


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def validate_output_paths(
    profile: str,
    job_id: str,
    requested_path: str | Path | None = None,
    preferred_format: str = "wav",
) -> tuple[Path, Path, int, int]:
    if not PROFILE_RE.fullmatch(profile):
        raise RuntimeError("voice_path_invalid_profile")
    entry = pwd.getpwnam(profile)

    custom_root = os.getenv("HERMES_JOBS_ROOT")
    if custom_root:
        jobs_root = Path(custom_root).resolve()
    else:
        hermes_env = os.getenv("HERMES_HOME")
        home = Path(hermes_env).resolve() if hermes_env else Path(entry.pw_dir) / ".hermes"
        jobs_root = (home / "video_editor" / "jobs").resolve()

    if not re.fullmatch(r"^[a-zA-Z0-9_-]{1,64}$", job_id):
        raise RuntimeError("voice_path_invalid_job_id")

    voice_dir = jobs_root / job_id / "voice"

    curr = voice_dir
    while curr != curr.parent:
        if curr.is_symlink():
            raise RuntimeError("voice_path_symlink_rejected")
        curr = curr.parent

    voice_dir = voice_dir.resolve()
    if not _inside(voice_dir, jobs_root):
        raise RuntimeError("voice_path_outside_job")

    ext = ".mp3" if preferred_format.lower() in ("mp3", "mp3_44100_128") else ".wav"
    if requested_path:
        raw_target = Path(requested_path)
        curr = raw_target
        while curr != curr.parent:
            if curr.is_symlink():
                raise RuntimeError("voice_path_symlink_rejected")
            curr = curr.parent

        target = raw_target.resolve()
        if not _inside(target, voice_dir):
            raise RuntimeError("voice_path_outside_job")
        if target.is_dir():
            raise RuntimeError("voice_path_is_directory")
        if not re.fullmatch(r"^voice_[a-zA-Z0-9_-]+\.(wav|mp3)$", target.name):
            raise RuntimeError("voice_path_invalid_filename")
        if target.suffix != ext:
            target = target.with_suffix(ext)
    else:
        job_dir = jobs_root / job_id
        if job_dir.is_symlink() or not job_dir.is_dir():
            raise RuntimeError("voice_path_job_missing")
        if not voice_dir.exists():
            voice_dir.mkdir(mode=0o700)
            if os.geteuid() == 0:
                os.chown(voice_dir, entry.pw_uid, entry.pw_gid)
        index = 1
        while True:
            candidate = voice_dir / f"voice_{index}{ext}"
            candidate_alt = voice_dir / f"voice_{index}.wav" if ext == ".mp3" else voice_dir / f"voice_{index}.mp3"
            if not candidate.exists() and not candidate_alt.exists():
                target = candidate
                break
            index += 1

    timeline_target = target.with_name(f"{target.stem}.timeline.json")

    check_node = voice_dir
    while check_node != jobs_root.parent and check_node != check_node.parent:
        if check_node.is_symlink():
            raise RuntimeError("voice_path_symlink_rejected")
        if check_node.exists():
            st = check_node.lstat()
            if check_node.is_symlink():
                raise RuntimeError("voice_path_symlink_rejected")
            if os.geteuid() == 0 and st.st_uid != entry.pw_uid:
                raise RuntimeError("voice_path_ownership_invalid")
        check_node = check_node.parent

    for f in (target, timeline_target):
        if f.is_symlink():
            raise RuntimeError("voice_path_symlink_rejected")
        if f.exists():
            st = f.lstat()
            if stat.S_ISLNK(st.st_mode):
                raise RuntimeError("voice_path_symlink_rejected")
            if os.geteuid() == 0 and st.st_uid != entry.pw_uid:
                raise RuntimeError("voice_path_ownership_invalid")

    return target, timeline_target, entry.pw_uid, entry.pw_gid


def _default_http_request(
    method: str,
    url: str,
    body: bytes | None,
    headers: dict[str, str],
    timeout: float,
) -> tuple[int, bytes, dict[str, str]]:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            status = getattr(response, "status", getattr(response, "code", 200))
            resp_body = response.read(32 * 1024 * 1024)
            resp_headers = {k: v for k, v in response.headers.items()}
            return status, resp_body, resp_headers
    except urllib.error.HTTPError as exc:
        resp_headers = {k: v for k, v in exc.headers.items()} if exc.headers else {}
        resp_body = exc.read(1024 * 1024) if hasattr(exc, "read") else b""
        return exc.code, resp_body, resp_headers


def _default_http_post(url: str, body: bytes, headers: dict[str, str], timeout: float) -> tuple[int, bytes, dict[str, str]]:
    return _default_http_request("POST", url, body, headers, timeout)


HTTP_POST_FN: Callable[[str, bytes, dict[str, str], float], tuple[int, bytes, dict[str, str]]] = _default_http_post


def _retry_delay(attempt: int, retry_after: str | None) -> float:
    if retry_after:
        try:
            val = float(retry_after)
            if 0 < val <= 30.0:
                return max(1.0, val)
        except ValueError:
            pass
    return 2.0 if attempt == 1 else 6.0


def _mp3_to_pcm_48k(mp3_bytes: bytes) -> bytes:
    proc = subprocess.run(
        [
            "ffmpeg", "-v", "error",
            "-i", "pipe:0",
            "-f", "s16le", "-acodec", "pcm_s16le", "-ac", "1", "-ar", "48000",
            "pipe:1",
        ],
        input=mp3_bytes,
        capture_output=True,
        timeout=45,
    )
    if proc.returncode != 0 or not proc.stdout:
        raise RuntimeError("voice_ffmpeg_transcode_failed")
    return proc.stdout


def _whisper_word_timestamps(mp3_bytes: bytes) -> list[dict[str, Any]]:
    try:
        or_key = _openrouter_key()
    except RuntimeError:
        return []
    payload = {
        "model": OPENROUTER_ASR_MODEL,
        "input_audio": {
            "data": base64.b64encode(mp3_bytes).decode("ascii"),
            "format": "mp3",
        },
        "language": "ru",
        "temperature": 0,
        "response_format": "verbose_json",
        "timestamp_granularities": ["word"],
    }
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    headers = {
        "Authorization": "Bearer " + or_key,
        "Content-Type": "application/json",
        "User-Agent": "VektorVoiceBroker/1.0",
    }
    try:
        status, resp_bytes, _ = _default_http_request("POST", OPENROUTER_ASR_URL, body, headers, 45.0)
        if status != 200:
            return []
        data = json.loads(resp_bytes.decode("utf-8"))
        raw_words = data.get("words") if isinstance(data, dict) else None
        if not isinstance(raw_words, list):
            return []
        parsed: list[dict[str, Any]] = []
        for item in raw_words:
            if not isinstance(item, dict):
                continue
            w = str(item.get("word") or item.get("text") or "").strip()
            if not w:
                continue
            try:
                s = max(0.0, float(item["start"]))
                e = max(s, float(item["end"]))
            except (KeyError, TypeError, ValueError):
                continue
            parsed.append({"word": w, "start": s, "end": e})
        return parsed
    except Exception:
        return []


def _norm_word(token: str) -> str:
    return re.sub(r"[^\w]", "", token.lower(), flags=re.UNICODE)


def _char_weight(ch: str) -> float:
    if ch.isspace():
        return 0.55
    if ch in ".!?;:—":
        return 1.6
    if ch in ",":
        return 1.1
    return 1.0


def _interpolate_character_alignment(spoken_text: str, duration_s: float) -> dict[str, Any]:
    total_dur = max(0.05, float(duration_s))
    chars = list(spoken_text)
    if not chars:
        return {"characters": [], "character_start_times_seconds": [], "character_end_times_seconds": []}
    weights = [_char_weight(c) for c in chars]
    total_w = sum(weights) or float(len(chars))
    starts: list[float] = []
    ends: list[float] = []
    acc = 0.0
    for w in weights:
        s = total_dur * (acc / total_w)
        acc += w
        e = total_dur * (acc / total_w)
        starts.append(round(s, 3))
        ends.append(round(max(s, e), 3))
    ends[-1] = round(total_dur, 3)
    return {
        "characters": chars,
        "character_start_times_seconds": starts,
        "character_end_times_seconds": ends,
    }


def build_character_alignment(
    raw_text: str,
    duration_s: float,
    whisper_words: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    spoken = " ".join(AUDIO_TAG_RE.sub(" ", raw_text).split()).strip()
    if not spoken:
        spoken = " ".join(raw_text.split()).strip()
    if not spoken:
        return {"characters": [], "character_start_times_seconds": [], "character_end_times_seconds": []}

    total_dur = max(0.05, float(duration_s))
    spans = list(re.finditer(r"\S+|\s+", spoken))
    word_indices = [idx for idx, m in enumerate(spans) if not m.group(0).isspace()]
    if not word_indices or not whisper_words:
        return _interpolate_character_alignment(spoken, total_dur)

    orig_tokens = [spans[idx].group(0) for idx in word_indices]
    orig_norm = [_norm_word(t) or t.lower() for t in orig_tokens]
    asr_norm = [_norm_word(w["word"]) or w["word"].lower() for w in whisper_words]

    n_words = len(orig_tokens)
    word_times: list[tuple[float, float] | None] = [None] * n_words

    matcher = difflib.SequenceMatcher(None, orig_norm, asr_norm, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for offset in range(i2 - i1):
                aw = whisper_words[j1 + offset]
                s = min(total_dur, max(0.0, float(aw["start"])))
                e = min(total_dur, max(s, float(aw["end"])))
                word_times[i1 + offset] = (s, e)
        elif tag == "replace" and (i2 - i1) == (j2 - j1):
            for offset in range(i2 - i1):
                aw = whisper_words[j1 + offset]
                s = min(total_dur, max(0.0, float(aw["start"])))
                e = min(total_dur, max(s, float(aw["end"])))
                word_times[i1 + offset] = (s, e)

    # Fill any unmatched word slices proportionally by character count between surrounding anchors
    idx = 0
    while idx < n_words:
        if word_times[idx] is not None:
            idx += 1
            continue
        end_idx = idx
        while end_idx < n_words and word_times[end_idx] is None:
            end_idx += 1
        left_t = word_times[idx - 1][1] if idx > 0 and word_times[idx - 1] is not None else 0.0
        right_t = word_times[end_idx][0] if end_idx < n_words and word_times[end_idx] is not None else total_dur
        if right_t < left_t:
            right_t = left_t
        span_dur = max(0.0, right_t - left_t)
        slice_weights = [max(1.0, sum(_char_weight(c) for c in orig_tokens[k])) for k in range(idx, end_idx)]
        total_sw = sum(slice_weights) or float(end_idx - idx)
        gap_ratio = 0.08 if (end_idx - idx) > 1 and span_dur > 0.08 else 0.0
        acc = 0.0
        for offset, sw in enumerate(slice_weights):
            ws = left_t + span_dur * (acc / total_sw)
            acc += sw
            we = left_t + span_dur * (acc / total_sw)
            if gap_ratio > 0 and offset < len(slice_weights) - 1:
                we = max(ws, we - (we - ws) * gap_ratio)
            word_times[idx + offset] = (min(total_dur, ws), min(total_dur, max(ws, we)))
        idx = end_idx

    # Enforce strict monotonic non-decreasing intervals
    clean_word_times: list[tuple[float, float]] = []
    cursor = 0.0
    for item in word_times:
        s, e = item if item is not None else (cursor, cursor)
        s = max(cursor, min(total_dur, s))
        e = max(s, min(total_dur, e))
        clean_word_times.append((s, e))
        cursor = e

    # Expand word & whitespace spans to character arrays
    characters: list[str] = []
    char_starts: list[float] = []
    char_ends: list[float] = []
    word_pos_map = {span_idx: w_idx for w_idx, span_idx in enumerate(word_indices)}

    for span_idx, match in enumerate(spans):
        chunk = match.group(0)
        L = len(chunk)
        if span_idx in word_pos_map:
            wi = word_pos_map[span_idx]
            ws, we = clean_word_times[wi]
        else:
            # Whitespace span between previous word and next word
            prev_words = [w_i for w_i, s_i in enumerate(word_indices) if s_i < span_idx]
            next_words = [w_i for w_i, s_i in enumerate(word_indices) if s_i > span_idx]
            ws = clean_word_times[prev_words[-1]][1] if prev_words else 0.0
            we = clean_word_times[next_words[0]][0] if next_words else total_dur
            if we < ws:
                we = ws

        for k, ch in enumerate(chunk):
            cs = ws + (we - ws) * (k / max(1, L))
            ce = ws + (we - ws) * ((k + 1) / max(1, L))
            characters.append(ch)
            char_starts.append(round(cs, 3))
            char_ends.append(round(max(cs, ce), 3))

    return {
        "characters": characters,
        "character_start_times_seconds": char_starts,
        "character_end_times_seconds": char_ends,
    }


def post_elevenlabs(
    voice_id: str,
    text: str,
    stability: float,
    api_key: str | None = None,
    output_format: str = "pcm_48000",
) -> tuple[bytes, dict[str, Any], str]:
    key = api_key or _vibi_key()
    submit_url = f"{VIBI_BASE_URL}/v1/text-to-speech/{voice_id}"
    payload = {
        "text": text,
        "model_id": MODEL,
        "provider": "elevenlabs",
        "language_code": "ru",
        "voice_settings": {
            "stability": stability,
            "similarity_boost": 0.8,
            "use_speaker_boost": True,
            "speed": 1.0,
        },
        "export_transcript": False,
    }
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    headers = {
        "xi-api-key": key,
        "Content-Type": "application/json",
        "User-Agent": "VektorVoiceBroker/1.0",
    }

    task_id = ""
    last_error = "vibi_submit_failed"
    for attempt in range(1, 3):
        status, resp_bytes, resp_headers = HTTP_POST_FN(submit_url, body, headers, 120.0)
        if status in (200, 201, 202):
            data = json.loads(resp_bytes.decode("utf-8"))
            # Backward-compatible shortcut if a mock test returns synchronous audio_base64
            if isinstance(data, dict) and data.get("audio_base64"):
                audio_bytes = base64.b64decode(data["audio_base64"])
                alignment = data.get("alignment") or data.get("normalized_alignment") or {}
                return audio_bytes, alignment, output_format
            task_id = str((data.get("id") or data.get("task_id") or "") if isinstance(data, dict) else "").strip()
            if not task_id:
                raise RuntimeError("vibi_task_id_missing")
            break
        if status in (401, 403):
            raise RuntimeError("voice_auth")
        if status == 402:
            raise RuntimeError("voice_quota")
        if status in (429, 500, 502, 503, 504) and attempt < 2:
            last_error = f"vibi_http_{status}"
            time.sleep(_retry_delay(attempt, resp_headers.get("Retry-After")))
            continue
        raise RuntimeError(f"vibi_http_{status}")

    if not task_id:
        raise RuntimeError(last_error)

    # Poll GET /v1/history/{task_id}
    poll_url = f"{VIBI_BASE_URL}/v1/history/{task_id}"
    poll_headers = {
        "xi-api-key": key,
        "User-Agent": "VektorVoiceBroker/1.0",
        "Connection": "close",
    }
    deadline = time.monotonic() + 120.0
    audio_url = ""
    while time.monotonic() < deadline:
        time.sleep(1.5)
        try:
            p_status, p_bytes, _ = _default_http_request("GET", poll_url, None, poll_headers, 15.0)
        except (urllib.error.URLError, TimeoutError, OSError):
            continue
        if p_status != 200:
            continue
        try:
            p_data = json.loads(p_bytes.decode("utf-8"))
        except json.JSONDecodeError:
            continue
        st = str(p_data.get("status") or "").lower()
        if st == "completed":
            res_obj = p_data.get("result") if isinstance(p_data.get("result"), dict) else {}
            audio_url = str(res_obj.get("audio_url") or f"{VIBI_BASE_URL}/audio/{task_id}.mp3").strip()
            break
        if st in ("failed", "error", "cancelled"):
            err_detail = str(p_data.get("detail_error") or p_data.get("error") or "task_failed")[:120]
            raise RuntimeError(f"vibi_tts_failed:{err_detail}")

    if not audio_url:
        raise RuntimeError("vibi_poll_timeout")

    # Download MP3 from result.audio_url
    dl_headers = {
        "User-Agent": "VektorVoiceBroker/1.0",
        "Connection": "close",
    }
    if audio_url.startswith(VIBI_BASE_URL):
        dl_headers["xi-api-key"] = key
    dl_status, mp3_bytes, _ = _default_http_request("GET", audio_url, None, dl_headers, 35.0)
    if dl_status != 200 or len(mp3_bytes) < 256:
        raise RuntimeError(f"vibi_audio_download_failed:{dl_status}")

    # Transcode MP3 -> 48kHz 16-bit mono PCM to compute exact duration and write WAV cleanly
    pcm_bytes = _mp3_to_pcm_48k(mp3_bytes)
    duration_s = round(len(pcm_bytes) / 96000.0, 3)

    # Align words via OpenRouter Whisper Turbo + deterministic character interpolation fallback
    whisper_words = _whisper_word_timestamps(mp3_bytes)
    alignment = build_character_alignment(text, duration_s, whisper_words)

    if output_format.lower().startswith("mp3"):
        return mp3_bytes, alignment, "mp3_44100_128"
    return pcm_bytes, alignment, "pcm_48000"


def _json_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


class BrokerServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 16


class Handler(BaseHTTPRequestHandler):
    server_version = "VektorVideoVoice/1.1"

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
        if self.path == "/health":
            key_ok = _is_key_configured()
            try:
                allowed = get_allowed_voices()
                n_voices = len(allowed)
            except Exception:
                n_voices = 0
            self._reply(200 if key_ok else 503, {
                "ok": key_ok,
                "model": MODEL,
                "provider": "vibi",
                "key_configured": key_ok,
                "voices": n_voices,
            })
            return

        if self.path == "/v1/health":
            authorized, profile = _authorized(self.headers)
            if not authorized:
                self._reply(403, {"ok": False, "error": "forbidden"})
                return
            key_ok = _is_key_configured()
            try:
                allowed = get_allowed_voices()
                n_voices = len(allowed)
            except Exception:
                n_voices = 0
            self._reply(200 if key_ok else 503, {
                "ok": key_ok,
                "model": MODEL,
                "provider": "vibi",
                "key_configured": key_ok,
                "voices": n_voices,
            })
            return

        self._reply(404, {"ok": False, "error": "not_found"})

    def do_POST(self) -> None:
        if self.path not in ("/v1/synthesize", "/v1/voice"):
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
        if length <= 0 or length > 64 * 1024:
            self._reply(413, {"ok": False, "error": "request_too_large"})
            return

        try:
            raw = self.rfile.read(length)
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            self._reply(400, {"ok": False, "error": "invalid_json"})
            return

        raw_text = str(body.get("text") or "")
        try:
            text, warnings = sanitize_text(raw_text)
        except ValueError as exc:
            self._reply(400, {"ok": False, "error": str(exc)})
            return

        allowed_voices = get_allowed_voices()
        req_voice = str(body.get("voice") or body.get("voice_id") or "").strip()
        voice_id = req_voice if req_voice else DEFAULT_VOICE_ID

        if voice_id not in allowed_voices:
            self._reply(403, {"ok": False, "error": "voice_not_allowed"})
            return
        voice_info = allowed_voices[voice_id]

        delivery = str(body.get("delivery") or "").strip().lower()
        if delivery == "lively":
            stability = 0.25
        elif delivery == "even":
            stability = 0.55
        elif "stability" in body:
            try:
                stability = float(body["stability"])
                if not (0.0 <= stability <= 1.0):
                    self._reply(400, {"ok": False, "error": "invalid_stability"})
                    return
            except (ValueError, TypeError):
                self._reply(400, {"ok": False, "error": "invalid_stability"})
                return
        else:
            stability = float(voice_info.get("default_stability", 0.55))

        job_id = str(body.get("job_id") or "").strip()
        if not job_id:
            self._reply(400, {"ok": False, "error": "missing_job_id"})
            return

        chars = len(text)
        try:
            check_quotas(profile, chars)
        except RuntimeError as exc:
            code = 429 if "quota" in str(exc) else 403
            self._reply(code, {"ok": False, "error": str(exc)})
            return

        requested_path = body.get("path") or body.get("output_path")
        req_fmt = str(body.get("output_format") or "wav").strip().lower()
        preferred_fmt = "mp3" if (req_fmt.startswith("mp3") or (isinstance(requested_path, str) and requested_path.lower().endswith(".mp3"))) else "wav"
        try:
            audio_target, timeline_target, uid, gid = validate_output_paths(
                profile, job_id, requested_path, preferred_format=preferred_fmt
            )
        except RuntimeError as exc:
            self._reply(400, {"ok": False, "error": str(exc)})
            return

        if not GATE.acquire(timeout=60.0):
            self._reply(503, {"ok": False, "error": "voice_broker_busy"})
            return

        started = time.monotonic()
        try:
            upstream_fmt = "mp3_44100_128" if preferred_fmt == "mp3" else "pcm_48000"
            audio_bytes, alignment, fmt_used = post_elevenlabs(
                voice_id, text, stability, output_format=upstream_fmt
            )

            if fmt_used.startswith("mp3"):
                if audio_target.suffix != ".mp3":
                    audio_target = audio_target.with_suffix(".mp3")
                    timeline_target = audio_target.with_name(f"{audio_target.stem}.timeline.json")
                audio_target.write_bytes(audio_bytes)
                if alignment and alignment.get("character_end_times_seconds"):
                    duration_s = round(float(alignment["character_end_times_seconds"][-1]), 3)
                else:
                    duration_s = round(len(audio_bytes) / 16000.0, 3)
            else:
                duration_s = save_pcm_as_wav(audio_bytes, audio_target)

            audio_target.chmod(0o600)
            try:
                os.chown(audio_target, uid, gid)
            except (PermissionError, OSError):
                pass

            words = alignment_to_words(alignment)
            timeline_payload = {
                "words": words,
                "alignment": alignment,
                "duration_s": duration_s,
            }
            timeline_target.write_text(json.dumps(timeline_payload, ensure_ascii=False, indent=2), encoding="utf-8")
            timeline_target.chmod(0o600)
            try:
                os.chown(timeline_target, uid, gid)
            except (PermissionError, OSError):
                pass

            record_ledger(profile, chars, voice_id, MODEL, "ok")
            cost_usd = round(chars * (0.05 / 1000.0), 8)
            _report_cost({
                "client": profile,
                "source": "voice_broker",
                "category": "tts",
                "provider": "vibi",
                "model": MODEL,
                "chars": chars,
                "audio_sec": duration_s,
                "cost_usd": cost_usd,
                "status": 200,
            })

            receipt = f"rcpt_{hashlib.sha256(f'{profile}:{voice_id}:{chars}:{time.time()}:{secrets.token_hex(4)}'.encode()).hexdigest()[:24]}"

            self._reply(200, {
                "ok": True,
                "path": str(audio_target),
                "timeline_path": str(timeline_target),
                "duration_s": duration_s,
                "chars": chars,
                "cost_usd": cost_usd,
                "voice": {"id": voice_id, "name": voice_info.get("name", "")},
                "model": MODEL,
                "provider": "vibi",
                "receipt": receipt,
                "elapsed_seconds": round(time.monotonic() - started, 3),
            })
        except RuntimeError as exc:
            record_ledger(profile, chars, voice_id, MODEL, f"error:{exc}")
            err_msg = str(exc)
            self._reply(502, {"ok": False, "error": err_msg})
        except Exception as exc:
            record_ledger(profile, chars, voice_id, MODEL, "error:internal")
            self._reply(500, {"ok": False, "error": str(exc)[:120]})
        finally:
            GATE.release()


def main() -> int:
    if HOST not in {"127.0.0.1", "::1"}:
        raise RuntimeError("broker_must_bind_loopback")
    for subdir in ("voice-clients", "clients", "voice-policies", "voice-ledger"):
        _secure_root_dir(PRIVATE_ROOT / subdir)
    _secure_root_dir(PRIVATE_ROOT)
    _vibi_key()
    load_catalog()
    server = BrokerServer((HOST, PORT), Handler)
    logger.info("Voice broker listening on %s:%d", HOST, PORT)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
