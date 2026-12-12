#!/usr/bin/env python3
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import pwd
import re
import stat
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from director import schemas

LOG = logging.getLogger("vektor.director_broker")
HOST = os.getenv("VEKTOR_VIDEO_DIRECTOR_HOST", "127.0.0.1")
PORT = int(os.getenv("VEKTOR_VIDEO_DIRECTOR_PORT", "8779"))
PRIVATE_ROOT = Path(os.getenv("VEKTOR_VIDEO_PRIVATE_ROOT", "/opt/vektor/video-editor/private"))
SECRET_FILE = PRIVATE_ROOT / "opus.env"
SIGNING_KEY_FILE = PRIVATE_ROOT / "director-signing.key"
LEGACY_FLAG_FILE = PRIVATE_ROOT / "director-legacy.flag"
CLIENT_ROOT = PRIVATE_ROOT / "director-clients"
POLICY_ROOT = PRIVATE_ROOT / "director-policies"
TMP_ROOT = PRIVATE_ROOT / "director-tmp"
DEFAULT_MODEL = "claude-opus-5-5"
MODEL = os.getenv("VEKTOR_VIDEO_DIRECTOR_MODEL", DEFAULT_MODEL)
YICIYUANG_URL = "https://newapi.yiciyuang.com/v1/messages"
LINGSUAN_URL = "https://api.lingsuan.si/v1/messages"
UPSTREAM_URL = LINGSUAN_URL
COST_INGEST_URL = os.getenv("PROAI_KEYBROKER_INGEST_URL", "http://127.0.0.1:21000/ingest")
UPSTREAM_TIMEOUT = 180.0
MAX_TOKENS = 8000
TEMPERATURE = 0.3
GATE = threading.BoundedSemaphore(2)

PROFILE_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
THINKING_TAG_RE = re.compile(r"<think(?:ing)?>[\s\S]*?</think(?:ing)?>", re.IGNORECASE)
IMAGE_EXTS = {".jpg", ".jpeg", ".png"}
MAX_LOCAL_BODY = 64 * 1024
MAX_VERIFY_BODY = 256 * 1024
MAX_IMAGE_BYTES = int(1.5 * 1024 * 1024)
MAX_IMAGES = 16
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_BODY_BYTES = 18 * 1024 * 1024
VALID_STAGES = {"cut", "qa_cut", "qa_master", "captions", "motion", "look", "sound", "voice"}

BALANCE_KEYWORDS = ("余额不足", "insufficient", "quota", "额度")

# Exact USD rates per 1M tokens for each tier:
# Tier 1: Yiciyuang 0.20x promo -> $0.12 / $0.60 per 1M
# Tier 2: Lingsuan cc-aws 0.78x -> $0.468 / $2.34 per 1M
# Tier 3: Lingsuan cc-max 1.88x -> $1.128 / $5.64 per 1M
TIER_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "yiciyuang_promo": (0.12, 0.60),
    "primary": (0.468, 2.34),
    "secondary": (1.128, 5.64),
}


def _report_cost(event: dict[str, Any]) -> None:
    payload = {
        "ts": float(event.get("ts") or time.time()),
        "client": str(event.get("client") or "unknown"),
        "source": str(event.get("source") or "director_broker"),
        "category": str(event.get("category") or "video_director"),
        "provider": str(event.get("provider") or ""),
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


def _legacy_mode() -> bool:
    try:
        info = LEGACY_FLAG_FILE.lstat()
        if not LEGACY_FLAG_FILE.is_symlink() and stat.S_ISREG(info.st_mode) and info.st_uid == 0:
            return True
    except OSError:
        pass
    return False


def _secure_regular(path: Path, *, expected_uid: int = 0, max_bytes: int = 65536) -> os.stat_result:
    try:
        info = path.lstat()
    except OSError as exc:
        raise RuntimeError("secure_file_missing") from exc
    if path.is_symlink() or not stat.S_ISREG(info.st_mode):
        raise RuntimeError("secure_file_unsafe")
    if info.st_uid != expected_uid or (info.st_mode & 0o077):
        raise RuntimeError("secure_file_permissions_unsafe")
    if info.st_size <= 0 or info.st_size > max_bytes:
        raise RuntimeError("secure_file_size_invalid")
    return info


def _secure_root_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = path.lstat()
    if path.is_symlink() or not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or (info.st_mode & 0o077):
        raise RuntimeError("private_directory_unsafe")
    path.chmod(0o700)


def _opus_all_keys() -> dict[str, str]:
    _secure_regular(SECRET_FILE, max_bytes=8192)
    promo = ""
    primary = ""
    secondary = ""
    for line in SECRET_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("YICIYUANG_CLAUDE_PROMO_KEY="):
            val = line.partition("=")[2].strip().strip('"').strip("'")
            if 16 <= len(val) <= 256 and not any(ch.isspace() for ch in val):
                promo = val
        elif line.startswith("LINGSUAN_OPUS_PRIMARY_KEY="):
            val = line.partition("=")[2].strip().strip('"').strip("'")
            if 16 <= len(val) <= 256 and not any(ch.isspace() for ch in val):
                primary = val
        elif line.startswith("LINGSUAN_OPUS_SECONDARY_KEY="):
            val = line.partition("=")[2].strip().strip('"').strip("'")
            if 16 <= len(val) <= 256 and not any(ch.isspace() for ch in val):
                secondary = val
    if not (promo or primary or secondary):
        raise RuntimeError("opus_keys_missing")
    return {"yiciyuang_promo": promo, "primary": primary, "secondary": secondary}


def _opus_keys() -> tuple[str, str]:
    keys = _opus_all_keys()
    return keys["primary"], keys["secondary"]


def _signing_key() -> bytes:
    _secure_regular(SIGNING_KEY_FILE, max_bytes=256)
    key_data = SIGNING_KEY_FILE.read_bytes()
    if len(key_data) < 32:
        raise RuntimeError("signing_key_too_short")
    return key_data


def _canonical_json(data: dict[str, Any]) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _sign_envelope(profile: str, job_id: str, stage: str, plan: dict[str, Any], receipt: dict[str, Any]) -> dict[str, Any]:
    issued_at = int(time.time())
    sign_payload = {
        "v": 1,
        "profile": profile,
        "job_id": job_id,
        "stage": stage,
        "plan": plan,
        "issued_at": issued_at,
    }
    key = _signing_key()
    sig = hmac.new(key, _canonical_json(sign_payload), hashlib.sha256).hexdigest()
    return {
        "v": 1,
        "profile": profile,
        "job_id": job_id,
        "stage": stage,
        "plan": plan,
        "receipt": receipt,
        "issued_at": issued_at,
        "sig": sig,
    }


def _verify_envelope(profile: str, job_id: str, envelope: Any) -> tuple[bool, str]:
    if not isinstance(envelope, dict):
        return False, ""
    if envelope.get("v") != 1:
        return False, ""
    if str(envelope.get("profile") or "").strip().lower() != profile:
        return False, ""
    if str(envelope.get("job_id") or "").strip() != job_id:
        return False, ""
    stage = str(envelope.get("stage") or "").strip().lower()
    if stage not in VALID_STAGES:
        return False, ""
    plan = envelope.get("plan")
    if not isinstance(plan, dict):
        return False, ""
    try:
        issued_at = int(envelope.get("issued_at"))
    except (TypeError, ValueError):
        return False, ""
    sig = str(envelope.get("sig") or "").strip()
    if not sig:
        return False, ""

    sign_payload = {
        "v": 1,
        "profile": profile,
        "job_id": job_id,
        "stage": stage,
        "plan": plan,
        "issued_at": issued_at,
    }
    key = _signing_key()
    try:
        expected_sig = hmac.new(key, _canonical_json(sign_payload), hashlib.sha256).hexdigest()
    except (TypeError, ValueError):
        return False, stage
    if not hmac.compare_digest(sig, expected_sig):
        return False, stage
    return True, stage


def _client_token(profile: str) -> str:
    if not PROFILE_RE.fullmatch(profile):
        return ""
    for root in (CLIENT_ROOT, PRIVATE_ROOT / "clients"):
        path = root / f"{profile}.token"
        try:
            _secure_regular(path, max_bytes=512)
            value = path.read_text(encoding="utf-8").strip()
            if 32 <= len(value) <= 256 and not any(ch.isspace() for ch in value):
                return value
        except (OSError, RuntimeError):
            continue
    return ""


def _authorized(headers) -> tuple[bool, str]:
    profile = str(headers.get("X-Vektor-Profile", "")).strip().lower()
    supplied = (
        str(headers.get("X-Vektor-Director-Token", "")).strip()
        or str(headers.get("X-Vektor-Token", "")).strip()
        or str(headers.get("Authorization", "")).removeprefix("Bearer ").strip()
    )
    expected = _client_token(profile)
    return bool(expected and supplied and hmac.compare_digest(expected, supplied)), profile


def _policy(profile: str) -> dict[str, Any]:
    path = POLICY_ROOT / f"{profile}.json"
    try:
        _secure_regular(path, max_bytes=4096)
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, RuntimeError, json.JSONDecodeError):
        return {"enabled": False}
    return {"enabled": bool(data.get("enabled"))}


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _validate_image_path(profile: str, job_id: str, value: str) -> Path:
    entry = pwd.getpwnam(profile)
    jobs_root = (Path(entry.pw_dir) / ".hermes" / "video_editor" / "jobs").resolve(strict=True)
    job_root = (jobs_root / job_id).resolve(strict=True)

    raw = Path(str(value or "").strip())
    if not raw.is_absolute() or raw.is_symlink():
        raise RuntimeError("director_image_path_invalid")
    try:
        path = raw.resolve(strict=True)
    except OSError as exc:
        raise RuntimeError("director_image_path_missing") from exc

    if not _inside(path, job_root) or not path.is_file() or path.suffix.lower() not in IMAGE_EXTS:
        raise RuntimeError("director_image_path_outside_job")

    current = jobs_root
    for part in path.relative_to(jobs_root).parts:
        current = current / part
        if current.is_symlink():
            raise RuntimeError("director_image_symlink_rejected")

    info = path.stat()
    if info.st_uid != entry.pw_uid or info.st_size <= 0 or info.st_size > MAX_IMAGE_BYTES:
        raise RuntimeError("director_image_ownership_or_size_invalid")
    return path


def _read_bible() -> str:
    bible_path = Path(__file__).resolve().parent / "director" / "EDITOR_BIBLE.md"
    if not bible_path.is_file():
        dev_path = Path("/opt/vektor-dev/ve07/director/EDITOR_BIBLE.md")
        if dev_path.is_file():
            bible_path = dev_path
    if bible_path.is_file():
        try:
            return bible_path.read_text(encoding="utf-8")[:16000]
        except OSError:
            pass
    return "You are an expert video director and post-production supervisor."


def _default_http_post(url: str, headers: dict[str, str], body: bytes, timeout: float = 180.0) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            status = getattr(response, "status", 200)
            resp_headers = {k.lower(): v for k, v in response.headers.items()}
            data = response.read(MAX_RESPONSE_BYTES + 1)
            if len(data) > MAX_RESPONSE_BYTES:
                raise RuntimeError("director_response_too_large")
            return status, resp_headers, data
    except urllib.error.HTTPError as exc:
        resp_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        try:
            data = exc.read(MAX_RESPONSE_BYTES)
        except Exception:
            data = b""
        return exc.code, resp_headers, data


def _is_balance_error(status: int, text: str) -> bool:
    if status in {401, 402, 403}:
        return True
    lower = text.lower()
    return any(keyword.lower() in lower for keyword in BALANCE_KEYWORDS)


def _backoff_delay(attempt: int, retry_after: str | None = None) -> float:
    if retry_after:
        try:
            val = float(retry_after)
            if 0.0 < val <= 30.0:
                return val
        except (ValueError, TypeError):
            pass
    return 2.0 if attempt == 1 else 6.0


def _strip_thinking_tags(text: str) -> str:
    return THINKING_TAG_RE.sub("", text or "").strip()


def _prepare_tier_payload(payload: dict[str, Any], slot_name: str) -> bytes:
    clean_payload = dict(payload)
    # On Yiciyuang /v1/messages, thinking: {"type": "disabled"} returns HTTP 400; omit disabled thinking.
    if slot_name == "yiciyuang_promo" and isinstance(clean_payload.get("thinking"), dict):
        if str(clean_payload["thinking"].get("type") or "").lower() == "disabled":
            clean_payload.pop("thinking", None)
    body_bytes = json.dumps(clean_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(body_bytes) > MAX_BODY_BYTES:
        raise RuntimeError("director_request_body_too_large")
    return body_bytes


def _call_opus(
    payload: dict[str, Any],
    *,
    http_post: Callable[..., tuple[int, dict[str, str], bytes]] = _default_http_post,
    promo_key: str | None = None,
    primary_key: str | None = None,
    secondary_key: str | None = None,
    profile: str = "unknown",
) -> tuple[dict[str, Any], dict[str, Any]]:
    explicit_override = any(k is not None for k in (promo_key, primary_key, secondary_key))
    if not explicit_override:
        try:
            loaded = _opus_all_keys()
            promo_key = loaded["yiciyuang_promo"]
            primary_key = loaded["primary"]
            secondary_key = loaded["secondary"]
        except Exception:
            promo_key = ""
            primary_key = ""
            secondary_key = ""
    else:
        promo_key = promo_key or ""
        primary_key = primary_key or ""
        secondary_key = secondary_key or ""

    # 3-tier failover: Yiciyuang 0.20x -> Lingsuan 0.78x -> Lingsuan 1.88x
    tiers: list[tuple[str, str, str, str]] = []
    if promo_key:
        tiers.append(("yiciyuang_promo", "yiciyuang", YICIYUANG_URL, promo_key))
    if primary_key:
        tiers.append(("primary", "lingsuan", LINGSUAN_URL, primary_key))
    if secondary_key:
        tiers.append(("secondary", "lingsuan", LINGSUAN_URL, secondary_key))

    if not tiers:
        raise RuntimeError("director_unavailable")

    started_all = time.monotonic()
    total_attempts = 0
    saw_bad_request = False

    for tier_idx, (slot_name, provider_name, upstream_url, key) in enumerate(tiers):
        body_bytes = _prepare_tier_payload(payload, slot_name)
        headers = {
            "x-api-key": key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
            "user-agent": "VektorVideoDirector/0.2",
        }
        is_last_tier = tier_idx == len(tiers) - 1

        for attempt in range(1, 3):
            total_attempts += 1
            try:
                status, resp_headers, data = http_post(upstream_url, headers, body_bytes, timeout=UPSTREAM_TIMEOUT)
            except (urllib.error.URLError, TimeoutError, OSError):
                if attempt < 2:
                    time.sleep(_backoff_delay(attempt, None))
                    continue
                break

            text = data.decode("utf-8", errors="replace")

            if _is_balance_error(status, text):
                break

            if status == 400:
                saw_bad_request = True
                # If Yiciyuang promo rejects a request quirk with 400, fail over to authentic Lingsuan tiers.
                if slot_name == "yiciyuang_promo" and not is_last_tier:
                    LOG.warning("yiciyuang_promo returned 400, failing over to Lingsuan: %s", text[:180])
                    break
                raise RuntimeError("director_bad_request")

            if status == 200:
                try:
                    result = json.loads(text)
                except json.JSONDecodeError:
                    if attempt < 2:
                        time.sleep(_backoff_delay(attempt, None))
                        continue
                    break

                latency_ms = int((time.monotonic() - started_all) * 1000)
                usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
                raw_in = int(usage.get("input_tokens") or 0)
                cache_create = int(usage.get("cache_creation_input_tokens") or 0)
                cache_read = int(usage.get("cache_read_input_tokens") or 0)
                prompt_tokens = raw_in + cache_create + cache_read
                completion_tokens = int(usage.get("output_tokens") or 0)
                in_rate, out_rate = TIER_PRICING_PER_1M.get(slot_name, (0.468, 2.34))
                cost_usd = round((prompt_tokens * in_rate + completion_tokens * out_rate) / 1_000_000.0, 8)
                used_model = str(result.get("model") or MODEL)

                _report_cost({
                    "client": profile,
                    "source": "director_broker",
                    "category": "video_director",
                    "provider": provider_name,
                    "model": used_model,
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "cost_usd": cost_usd,
                    "status": 200,
                })

                receipt = {
                    "key_slot": slot_name,
                    "provider": provider_name,
                    "attempts": total_attempts,
                    "model": used_model,
                    "input_tokens": prompt_tokens,
                    "output_tokens": completion_tokens,
                    "cost_usd": cost_usd,
                    "latency_ms": latency_ms,
                    "ts": int(time.time()),
                }
                return result, receipt

            if status in {429, 500, 502, 503, 504, 524, 529}:
                if attempt < 2:
                    retry_after = resp_headers.get("retry-after")
                    time.sleep(_backoff_delay(attempt, retry_after))
                    continue
                break

            if attempt < 2:
                time.sleep(_backoff_delay(attempt, None))
                continue
            break

    if saw_bad_request:
        raise RuntimeError("director_bad_request")
    raise RuntimeError("director_unavailable")


def _extract_json(text: str) -> dict[str, Any] | None:
    cleaned = _strip_thinking_tags(text)

    # 1. First look for markdown json fences
    match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", cleaned)
    if match:
        snippet = match.group(1).strip()
        try:
            val = json.loads(snippet)
            if isinstance(val, dict):
                return val
        except json.JSONDecodeError:
            pass

    # 2. Raw JSON decode candidate search
    decoder = json.JSONDecoder()
    candidates: list[dict[str, Any]] = []
    for idx, ch in enumerate(cleaned):
        if ch != "{":
            continue
        try:
            val, _ = decoder.raw_decode(cleaned[idx:])
            if isinstance(val, dict):
                candidates.append(val)
        except json.JSONDecodeError:
            continue

    if not candidates:
        return None

    for cand in reversed(candidates):
        if "edl" in cand or "verdict" in cand:
            return cand
    return max(candidates, key=lambda cand: len(json.dumps(cand, ensure_ascii=False)))


def _extract_text_from_message(data: dict[str, Any]) -> str:
    content = data.get("content")
    if isinstance(content, list):
        parts = []
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "thinking":
                continue
            if part.get("type") == "text":
                parts.append(str(part.get("text") or ""))
        return _strip_thinking_tags("\n".join(parts))
    if isinstance(content, str):
        return _strip_thinking_tags(content)
    return ""


def _encode_image(path: Path) -> dict[str, Any]:
    media_type = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
    b64 = base64.b64encode(path.read_bytes()).decode("ascii")
    return {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": media_type,
            "data": b64,
        },
    }


def _build_system_prompt(stage: str, context: dict[str, Any]) -> str:
    bible = _read_bible()
    taste = str(context.get("taste") or "").strip()[:4000]

    instructions = [
        bible,
        f"\n## Current Stage: {stage}\n",
        "You are Claude Opus 5.5 serving as the Lead Director for social talking-head video post-production.",
        "Your decisions on cuts, timing, visual continuity, and QA are authoritative and final.",
        "CRITICAL REQUIREMENT: You MUST reply ONLY with a valid JSON object matching the required schema. Do not output any markdown explanations outside the JSON.",
    ]

    if taste:
        instructions.append(f"\n## Owner Taste Memory:\n{taste}\nRespect the owner's taste preferences in all creative choices.\n")

    if stage == "cut":
        instructions.append(
            "\n### Cut Stage Requirements:\n"
            "Analyze the transcripts, cut points, source durations, brief, and attached sample contact sheets.\n"
            "Select the best take segments and assemble a punchy, coherent, engaging talking-head cut.\n"
            "JSON Schema for cut:\n"
            "{\n"
            '  "edl": [{"source": "source_01", "start": 0.0, "end": 2.5, "reason": "Hook phrase"}],\n'
            '  "hook": {"start": 0.0, "end": 2.2, "text": "SHORT HOOK IN ALL CAPS"},\n'
            '  "notes": "Brief director notes on pacing and structure"\n'
            "}\n"
            "Rules: start < end, segments from the same source must not overlap, segments must stay within source durations."
        )
    elif stage in {"qa_cut", "qa_master"}:
        phase = "base cut seams" if stage == "qa_cut" else "final master with graphics and sound"
        seam_item = '    "seam_glitch": {"ok": true, "evidence": [], "note": "No seam glitch or solid frame"},\n' if stage == "qa_cut" else ""
        instructions.append(
            f"\n### Visual QA Stage Requirements ({phase}):\n"
            "Просмотри КАЖДЫЙ кадр раскадровки по порядку. Для каждого пункта чек-листа укажи таймкоды. Не пиши, что лицо не закрыто, если не проверил каждый кадр хука.\n"
            "Inspect all storyboard sheets and visual windows.\n"
            "Look for jump cuts, gesture continuity errors, eye blinks, framing flaws, audio-visual sync, and caption readability.\n"
            "JSON Schema for QA:\n"
            "{\n"
            '  "verdict": "pass" | "fix",\n'
            '  "summary": "Director visual review summary in Russian (8-1200 chars)",\n'
            '  "checklist": {\n'
            '    "text_overlaps_text": {"ok": true, "evidence": [], "note": "No overlapping text elements"},\n'
            '    "graphics_cover_face": {"ok": true, "evidence": [], "note": "No graphics covering speaker face"},\n'
            '    "text_cut_by_frame_edge": {"ok": true, "evidence": [], "note": "All text inside frame"},\n'
            '    "outside_reels_safe_zone": {"ok": true, "evidence": [], "note": "All elements in reels safe zone (top 210, bottom 310, right 84)"},\n'
            '    "caption_readability": {"ok": true, "evidence": [], "note": "Captions readable"},\n'
            '    "filler_at_start": {"ok": true, "evidence": [], "note": "No filler words at start"},\n'
            '    "dead_or_black_frames": {"ok": true, "evidence": [], "note": "No dead or black frames"},\n'
            f'{seam_item}'
            '    "audio_level_ok": {"ok": true, "evidence": [], "note": "Target -14 LUFS"},\n'
            '    "hook_in_first_2_5s": {"ok": true, "evidence": [], "note": "Hook present in first 2.5s"}\n'
            '  },\n'
            '  "issues": [{"t": 1.25, "severity": "low" | "mid" | "high", "problem": "visible flaw", "fix": "concrete action"}]\n'
            "}\n"
            "Mark verdict='pass' ONLY when all checklist items have ok=true and medium/high issues are absent. If any checklist item has ok=false, mark verdict='fix', provide non-empty evidence timestamps, and include an issue with action/fix in issues."
        )
    elif stage == "captions":
        instructions.append(
            "\n### Captions Stage Requirements:\n"
            "Review the ASR transcript chunks against the video and speech.\n"
            "Fix ASR errors, name misspellings, domain terms. Maximum 4 words modified per chunk.\n"
            "Select words for emphasis if appropriate.\n"
            "JSON Schema for captions:\n"
            "{\n"
            '  "fixes": [{"chunk": 0, "text": "corrected chunk text"}],\n'
            '  "emphasis": [{"chunk": 0, "word": "keyterm"}],\n'
            '  "notes": "Director captions notes"\n'
            "}\n"
        )
    elif stage == "motion":
        instructions.append(
            "\n### Motion Stage Requirements:\n"
            "Design Remotion motion graphics following EDITOR_BIBLE rules:\n"
            "- HookTitle in first 2-2.5s (startMs <= 2500).\n"
            "- Typography cards (PunchWord) no more often than once every 8-10s, duration 0.6-1.8s, not on visual peak.\n"
            "- Safe zones respected (1080x1920 9:16 vertical).\n"
            "- Allowed templates: HookTitle, KaraokeCaptions, PunchWord, ListCard, Counter, LowerThird, ProofFrame.\n"
            "- Style presets: 'clean', 'bold', 'warm-film'.\n"
            "- Props must match the template schema exactly (no extra keys, no imageSrc); props.durationMs equals item durationMs.\n"
            "JSON Schema for motion:\n"
            "{\n"
            '  "style_preset": "clean" | "bold" | "warm-film",\n'
            '  "items": [{"template": "HookTitle", "startMs": 0, "durationMs": 2200, "props": {...}, "reason": "hook"}]\n'
            "}\n"
        )
    elif stage == "look":
        instructions.append(
            "\n### Look (Color Grade) Stage Requirements:\n"
            "Select a color preset and parameters matching the brief and tone.\n"
            "Allowed presets: 'none', 'warm_lift', 'neutral_punch', 'cool_clean'.\n"
            "JSON Schema for look:\n"
            "{\n"
            '  "preset": "warm_lift" | "neutral_punch" | "cool_clean" | "none",\n'
            '  "params": {"strength": "subtle" | "normal" | "strong"},\n'
            '  "reason": "Director rationale for color grade"\n'
            "}\n"
        )
    elif stage == "sound":
        instructions.append(
            "\n### Sound Stage Requirements:\n"
            "Plan sound effects and audio balance per EDITOR_BIBLE:\n"
            "- SFX should be rare and motivated (whoosh, pop, click, etc.).\n"
            "- By default music is NOT used (use: false) unless explicitly requested in brief.\n"
            "- Target loudness LUFS is -14.\n"
            "JSON Schema for sound:\n"
            "{\n"
            '  "sfx": [{"t": 1.2, "category": "pop", "gain_db": -6.0}],\n'
            '  "music": {"use": false, "reason": "No music by default"},\n'
            '  "loudness_lufs": -14\n'
            "}\n"
        )
    elif stage == "voice":
        instructions.append(
            "\n### Voice (Voiceover) Stage Requirements:\n"
            "Plan voiceover speech synthesis ONLY if requested in client brief. Otherwise return empty segments list.\n"
            "Select curated voice from voices catalog, delivery 'lively' or 'even'.\n"
            "JSON Schema for voice:\n"
            "{\n"
            '  "segments": [{"text": "voiceover line", "voice_id": "3EuKHIEZbSzrHGNmdYsx", "delivery": "even", "place_at_ms": 1000, "purpose": "context"}]\n'
            "}\n"
        )
    return "\n".join(instructions)


def _build_user_content(stage: str, context: dict[str, Any], images: list[Path]) -> list[dict[str, Any]]:
    brief = str(context.get("brief") or "").strip()
    sources = context.get("sources") or {}
    takes = context.get("takes") or ""
    silences = context.get("silences") or []
    duration = context.get("duration")
    chunks = context.get("chunks") or []
    templates = context.get("templates") or []
    voices = context.get("voices") or []
    sfx_catalog = context.get("sfx_catalog") or []

    prompt_lines = [f"Stage: {stage}"]
    if brief:
        prompt_lines.append(f"Client Brief: {brief}")
    if duration:
        prompt_lines.append(f"Timeline duration: {duration}s")
    if sources:
        prompt_lines.append(f"Sources metadata: {json.dumps(sources, ensure_ascii=False)}")
    if silences:
        prompt_lines.append(f"Silence cut-points: {json.dumps(silences, ensure_ascii=False)}")
    if takes:
        prompt_lines.append(f"Prepared transcript:\n{takes}")
    if chunks:
        prompt_lines.append(f"Caption chunks:\n{json.dumps(chunks, ensure_ascii=False, indent=1)}")
    if templates:
        prompt_lines.append(f"Available motion templates:\n{json.dumps(templates, ensure_ascii=False)}")
    if voices:
        prompt_lines.append(f"Available curated voices:\n{json.dumps(voices, ensure_ascii=False)}")
    if sfx_catalog:
        prompt_lines.append(f"Available SFX categories: {json.dumps(sfx_catalog, ensure_ascii=False)}")

    audio_levels = context.get("audio_levels") or context.get("audio_level")
    face_zone = context.get("face_zone")
    face_timeline = context.get("face_timeline")
    seams = context.get("seams")

    if audio_levels:
        prompt_lines.append(f"Measured audio levels (EBU R128): {json.dumps(audio_levels, ensure_ascii=False)}")
    if face_zone:
        prompt_lines.append(f"Speaker face zone: {face_zone}")
    if face_timeline:
        prompt_lines.append(f"Speaker face timeline: {json.dumps(face_timeline, ensure_ascii=False)}")
    if seams:
        prompt_lines.append(f"Seam cut times: {json.dumps(seams, ensure_ascii=False)}")

    content: list[dict[str, Any]] = [
        {"type": "text", "text": "\n\n".join(prompt_lines)}
    ]
    for img_path in images:
        content.append(_encode_image(img_path))
    return content


def _direct_stage(
    profile: str,
    stage: str,
    job_id: str,
    context: dict[str, Any],
    images_raw: list[str],
    *,
    http_post: Callable = _default_http_post,
) -> dict[str, Any]:
    if stage not in VALID_STAGES:
        raise RuntimeError("director_stage_invalid")

    if not isinstance(images_raw, list) or len(images_raw) > MAX_IMAGES:
        raise RuntimeError("director_images_count_invalid")

    validated_images: list[Path] = []
    for raw in images_raw:
        validated_images.append(_validate_image_path(profile, job_id, raw))

    system_prompt = _build_system_prompt(stage, context)
    user_content = _build_user_content(stage, context, validated_images)

    payload = {
        "model": MODEL,
        "max_tokens": MAX_TOKENS,
        "temperature": TEMPERATURE,
        "system": system_prompt,
        "messages": [
            {"role": "user", "content": user_content}
        ],
    }

    result_data, receipt = _call_opus(payload, http_post=http_post, profile=profile)
    resp_text = _extract_text_from_message(result_data)
    extracted = _extract_json(resp_text)

    ok, err_msg, plan = schemas.validate_stage_plan(stage, extracted, context)
    if ok:
        envelope = _sign_envelope(profile, job_id, stage, plan, receipt)
        return {"ok": True, "stage": stage, "plan": plan, "receipt": receipt, "envelope": envelope}

    messages = list(payload["messages"])
    last_text, last_err = resp_text, err_msg
    history: list[str] = []
    for attempt in (1, 2):
        LOG.warning("director plan invalid: stage=%s job=%s attempt=%d reason=%s", stage, job_id, attempt, str(last_err)[:300])
        history.append(str(last_err))
        listed = "\n".join(f"{n}. {e}" for n, e in enumerate(history, 1))
        messages = messages + [
            {"role": "assistant", "content": last_text or "{}"},
            {"role": "user", "content": (
                "The output was not valid for the stage schema. All problems found so far (your next answer must "
                f"satisfy ALL of them at once, not only the last one):\n{listed}\n"
                "Re-check the storyboard frames if it is about layout, face or overlaps, "
                "and return ONLY the corrected JSON according to the schema.")},
        ]
        result_n, receipt_n = _call_opus({**payload, "messages": messages}, http_post=http_post, profile=profile)
        last_text = _extract_text_from_message(result_n)
        ok_n, last_err, plan_n = schemas.validate_stage_plan(stage, _extract_json(last_text), context)
        if ok_n:
            envelope_n = _sign_envelope(profile, job_id, stage, plan_n, receipt_n)
            return {"ok": True, "stage": stage, "plan": plan_n, "receipt": receipt_n, "envelope": envelope_n}

    LOG.warning("director plan rejected: stage=%s job=%s reason=%s", stage, job_id, str(last_err)[:300])
    raise RuntimeError("director_invalid_output:" + str(last_err)[:200])


class BrokerServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 16


class Handler(BaseHTTPRequestHandler):
    server_version = "VektorVideoDirector/0.2"

    def log_message(self, fmt: str, *args) -> None:
        return

    def _reply(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path == "/health":
            promo_ok = False
            primary_ok = False
            secondary_ok = False
            sign_ok = False
            try:
                loaded = _opus_all_keys()
                promo_ok = bool(loaded["yiciyuang_promo"])
                primary_ok = bool(loaded["primary"])
                secondary_ok = bool(loaded["secondary"])
            except Exception:
                pass
            try:
                _signing_key()
                sign_ok = True
            except Exception:
                sign_ok = False

            secret_ok = (promo_ok or primary_ok or secondary_ok) and sign_ok
            status = 200 if secret_ok else 503
            self._reply(status, {
                "ok": secret_ok,
                "model": MODEL,
                "legacy_mode": _legacy_mode(),
                "tiers": ["yiciyuang:0.20x", "lingsuan:0.78x", "lingsuan:1.88x"],
                "keys_configured": {
                    "yiciyuang_promo": promo_ok,
                    "primary": primary_ok,
                    "secondary": secondary_ok,
                },
            })
            return

        if self.path == "/v1/health":
            authorized, profile = _authorized(self.headers)
            if not authorized:
                self._reply(403, {"ok": False, "error": "forbidden"})
                return
            pol = _policy(profile)
            self._reply(200, {
                "ok": True,
                "model": MODEL,
                "legacy_mode": _legacy_mode(),
                "tiers": ["yiciyuang:0.20x", "lingsuan:0.78x", "lingsuan:1.88x"],
                "enabled": pol.get("enabled", False),
            })
            return

        self._reply(404, {"ok": False, "error": "not_found"})

    def do_POST(self) -> None:
        if self.path not in {"/v1/direct", "/v1/verify"}:
            self._reply(404, {"ok": False, "error": "not_found"})
            return

        authorized, profile = _authorized(self.headers)
        if not authorized:
            self._reply(403, {"ok": False, "error": "forbidden"})
            return

        pol = _policy(profile)
        if not pol.get("enabled"):
            self._reply(403, {"ok": False, "error": "director_disabled"})
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0

        max_limit = MAX_VERIFY_BODY if self.path == "/v1/verify" else MAX_LOCAL_BODY
        if length <= 0 or length > max_limit:
            self._reply(413, {"ok": False, "error": "request_too_large"})
            return

        try:
            raw = self.rfile.read(length)
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._reply(400, {"ok": False, "error": "invalid_json"})
            return

        if self.path == "/v1/verify":
            job_id = str(body.get("job_id") or "").strip()
            envelope = body.get("envelope")
            try:
                valid, stage = _verify_envelope(profile, job_id, envelope)
            except Exception:
                valid, stage = False, ""
            self._reply(200, {"ok": True, "valid": valid, "stage": stage})
            return

        stage = str(body.get("stage") or "").strip().lower()
        if stage not in VALID_STAGES:
            self._reply(400, {"ok": False, "error": "director_stage_invalid"})
            return

        job_id = str(body.get("job_id") or "").strip()
        if not job_id or not re.fullmatch(r"^[a-z0-9_-]{1,64}$", job_id):
            self._reply(400, {"ok": False, "error": "director_job_id_invalid"})
            return

        context = body.get("context") if isinstance(body.get("context"), dict) else {}
        images = body.get("images") if isinstance(body.get("images"), list) else []

        if not GATE.acquire(timeout=120.0):
            self._reply(503, {"ok": False, "error": "director_busy"})
            return

        try:
            result = _direct_stage(profile, stage, job_id, context, images)
            self._reply(200, result)
        except RuntimeError as exc:
            msg = str(exc)
            if msg == "director_bad_request":
                self._reply(400, {"ok": False, "error": "director_bad_request"})
            elif msg == "director_unavailable":
                self._reply(503, {"ok": False, "error": "director_unavailable"})
            elif msg.startswith("director_invalid_output"):
                self._reply(502, {"ok": False, "error": msg[:260]})
            elif "image" in msg or "path" in msg or "invalid" in msg:
                self._reply(400, {"ok": False, "error": msg})
            else:
                self._reply(502, {"ok": False, "error": msg})
        except Exception as exc:
            self._reply(502, {"ok": False, "error": str(exc)[:120]})
        finally:
            GATE.release()


def main() -> int:
    if HOST not in {"127.0.0.1", "::1"}:
        raise RuntimeError("director_broker_must_bind_loopback")
    for path in (PRIVATE_ROOT, CLIENT_ROOT, POLICY_ROOT, TMP_ROOT):
        _secure_root_dir(path)
    _opus_all_keys()
    _signing_key()
    BrokerServer((HOST, PORT), Handler).serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
