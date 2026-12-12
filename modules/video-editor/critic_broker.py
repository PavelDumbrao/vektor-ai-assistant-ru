#!/usr/bin/env python3
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import pwd
import re
import stat
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

HOST = os.getenv("VEKTOR_VIDEO_CRITIC_HOST", "127.0.0.1")
PORT = int(os.getenv("VEKTOR_VIDEO_CRITIC_PORT", "8778"))
PRIMARY_MODEL = "qwen3.8-omni-flash"
LINGSUAN_MODELS = ("gemini-4-neon", "gemini-4-hydrogen", "gemini-4-carbon")
MODELS = (PRIMARY_MODEL, *LINGSUAN_MODELS)
MODEL = PRIMARY_MODEL
UNOROUTER_URL = "https://api.unorouter.com/v1/chat/completions"
LINGSUAN_URL = "https://lingsuan.top/v1/chat/completions"
UPSTREAM_URL = UNOROUTER_URL
COST_INGEST_URL = os.getenv("PROAI_KEYBROKER_INGEST_URL", "http://127.0.0.1:21000/ingest")
PRIVATE_ROOT = Path(os.getenv("VEKTOR_VIDEO_PRIVATE_ROOT", "/opt/vektor/video-editor/private"))
CRITIC_ENV_FILE = PRIVATE_ROOT / "critic.env"
SECRET_FILE = PRIVATE_ROOT / "lingsuan.env"
PLATFORM_ENV_FILE = Path("/etc/proai-hermes-platform.env")
CLIENT_ROOT = PRIVATE_ROOT / "critic-clients"
POLICY_ROOT = PRIVATE_ROOT / "critic-policies"
TMP_ROOT = PRIVATE_ROOT / "critic-tmp"
PROFILE_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
THINK_RE = re.compile(r"<think(?:ing)?>[\s\S]*?</think(?:ing)?>", re.IGNORECASE)
VIDEO_EXTS = {".mp4", ".mov", ".webm", ".mkv"}
MAX_LOCAL_BODY = 32 * 1024
MAX_SOURCE_BYTES = 2 * 1024 * 1024 * 1024
MAX_PROXY_BYTES = 24 * 1024 * 1024
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_DURATION = 1200.0
UPSTREAM_TIMEOUT = 90.0
GATE = threading.BoundedSemaphore(1)
VALID_STAGES = {"cut", "master"}


def _report_cost(event: dict[str, Any]) -> None:
    payload = {
        "ts": float(event.get("ts") or time.time()),
        "client": str(event.get("client") or "unknown"),
        "source": str(event.get("source") or "critic_broker"),
        "category": str(event.get("category") or "video_critic"),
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


def _unorouter_key() -> str:
    direct = os.getenv("UNOROUTER_API_KEY", "").strip()
    if 16 <= len(direct) <= 256 and not any(ch.isspace() for ch in direct):
        return direct
    if CRITIC_ENV_FILE.is_file():
        _secure_regular(CRITIC_ENV_FILE, max_bytes=8192)
        for line in CRITIC_ENV_FILE.read_text(encoding="utf-8").splitlines():
            if line.startswith("UNOROUTER_API_KEY="):
                value = line.partition("=")[2].strip().strip('"').strip("'")
                if 16 <= len(value) <= 256 and not any(ch.isspace() for ch in value):
                    return value
    if PLATFORM_ENV_FILE.is_file():
        try:
            for line in PLATFORM_ENV_FILE.read_text(encoding="utf-8").splitlines():
                if line.startswith("UNOROUTER_API_KEY="):
                    value = line.partition("=")[2].strip().strip('"').strip("'")
                    if 16 <= len(value) <= 256 and not any(ch.isspace() for ch in value):
                        return value
        except OSError:
            pass
    raise RuntimeError("unorouter_key_missing")


def _lingsuan_key() -> str:
    _secure_regular(SECRET_FILE, max_bytes=4096)
    for line in SECRET_FILE.read_text(encoding="utf-8").splitlines():
        if line.startswith("LINGSUAN_API_KEY="):
            value = line.partition("=")[2].strip()
            if 32 <= len(value) <= 256 and not any(ch.isspace() for ch in value):
                return value
    raise RuntimeError("lingsuan_key_missing")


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
        str(headers.get("X-Vektor-Critic-Token", "")).strip()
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
        return {"enabled": False, "stages": []}
    stages = [x for x in data.get("stages", []) if x in VALID_STAGES]
    return {"enabled": bool(data.get("enabled")), "stages": stages}


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _validate_video_path(profile: str, value: str) -> Path:
    entry = pwd.getpwnam(profile)
    root = (Path(entry.pw_dir) / ".hermes" / "video_editor" / "jobs").resolve(strict=True)
    raw = Path(str(value or "").strip())
    if not raw.is_absolute() or raw.is_symlink():
        raise RuntimeError("critic_path_invalid")
    try:
        path = raw.resolve(strict=True)
    except OSError as exc:
        raise RuntimeError("critic_path_missing") from exc
    if not _inside(path, root) or not path.is_file() or path.suffix.lower() not in VIDEO_EXTS:
        raise RuntimeError("critic_path_outside_profile_jobs")
    current = root
    for part in path.relative_to(root).parts:
        current = current / part
        if current.is_symlink():
            raise RuntimeError("critic_path_symlink_rejected")
    info = path.stat()
    if info.st_uid != entry.pw_uid or info.st_size <= 0 or info.st_size > MAX_SOURCE_BYTES:
        raise RuntimeError("critic_path_ownership_or_size_invalid")
    return path


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _probe(path: Path) -> float:
    proc = subprocess.run([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=nw=1:nk=1", str(path),
    ], capture_output=True, text=True, errors="replace", timeout=30)
    try:
        duration = float(proc.stdout.strip())
    except ValueError as exc:
        raise RuntimeError("critic_duration_invalid") from exc
    if proc.returncode != 0 or duration <= 0 or duration > MAX_DURATION:
        raise RuntimeError("critic_duration_not_supported")
    return duration


def _proxy_once(source: Path, target: Path, *, size: int, fps: int, crf: int, audio_k: int) -> None:
    vf = f"scale={size}:{size}:force_original_aspect_ratio=decrease,fps={fps}"
    proc = subprocess.run([
        "ffmpeg", "-y", "-loglevel", "error", "-i", str(source),
        "-map", "0:v:0", "-map", "0:a:0?", "-vf", vf,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", f"{audio_k}k",
        "-ac", "1", "-ar", "16000", "-movflags", "+faststart", str(target),
    ], capture_output=True, text=True, errors="replace", timeout=900)
    if proc.returncode != 0 or not target.is_file() or target.stat().st_size <= 0:
        raise RuntimeError("critic_proxy_failed")


def _make_proxy(source: Path, root: Path) -> tuple[Path, float]:
    duration = _probe(source)
    target = root / "critic-proxy.mp4"
    _proxy_once(source, target, size=480, fps=2, crf=35, audio_k=48)
    if target.stat().st_size > MAX_PROXY_BYTES:
        target.unlink(missing_ok=True)
        _proxy_once(source, target, size=360, fps=1, crf=37, audio_k=32)
    if target.stat().st_size > MAX_PROXY_BYTES:
        raise RuntimeError("critic_proxy_too_large")
    target.chmod(0o600)
    return target, duration


def _prompt(stage: str) -> str:
    phase = "base edited cut before graphics" if stage == "cut" else "final edited master with captions, graphics and sound"
    return f"""You are the second video director reviewing a {phase}.
Watch the ENTIRE attached video, including audio. Return one final JSON object only.
Schema: {{"verdict":"pass|fix","summary":"short Russian summary","issues":[{{"category":"jump_cut|gesture|blink|framing|caption|overlay|composition|proof|thumbnail|audio_visual_sync|pacing|hook|other","severity":"low|medium|high","at":12.3,"detail":"what is visibly wrong","action":"concrete edit"}}]}}.
Use timestamps in seconds. Mark verdict=fix when any medium/high issue would make a professional social-video editor change the cut or final design.
Inspect: opening hook, pacing/dead air, jump cuts, gesture continuity, eye/blink states, framing, audio-video sync, and semantic coherence. For final masters also inspect caption readability, cards/B-roll/overlays, visual clutter and whether effects distract from speech.
Do not invent issues. Low severity is advisory. Be concise; maximum 10 issues."""


def _strip_thinking(text: str) -> str:
    return THINK_RE.sub("", text or "").strip()


def _extract_json(text: str) -> dict[str, Any] | None:
    cleaned = _strip_thinking(text)
    decoder = json.JSONDecoder()
    candidates: list[dict[str, Any]] = []
    for index, ch in enumerate(cleaned):
        if ch != "{":
            continue
        try:
            value, _ = decoder.raw_decode(cleaned[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            candidates.append(value)
    preferred = [x for x in candidates if str(x.get("verdict") or "").lower() in {"pass", "fix"}]
    return (preferred or candidates)[-1] if (preferred or candidates) else None


def _normalise_report(raw: dict[str, Any] | None, fallback_text: str) -> dict[str, Any]:
    fallback_clean = _strip_thinking(fallback_text)
    if not isinstance(raw, dict):
        return {"verdict": "review", "summary": fallback_clean[:1200], "issues": [], "structured": False}
    verdict = str(raw.get("verdict") or "review").strip().lower()
    if verdict not in {"pass", "fix"}:
        verdict = "review"
    summary = " ".join(str(raw.get("summary") or fallback_clean).split()).strip()[:1200]
    allowed_categories = {"jump_cut", "gesture", "blink", "framing", "caption", "overlay", "composition", "proof", "thumbnail", "audio_visual_sync", "pacing", "hook", "other"}
    issues = []
    for item in (raw.get("issues") or [])[:10]:
        if not isinstance(item, dict):
            continue
        category = str(item.get("category") or "other").strip().lower()
        severity = str(item.get("severity") or "medium").strip().lower()
        if category not in allowed_categories:
            category = "other"
        if severity not in {"low", "medium", "high"}:
            severity = "medium"
        detail = " ".join(str(item.get("detail") or "").split()).strip()[:360]
        action = " ".join(str(item.get("action") or "").split()).strip()[:360]
        if not detail:
            continue
        clean: dict[str, Any] = {"category": category, "severity": severity, "detail": detail}
        if action:
            clean["action"] = action
        try:
            if item.get("at") is not None:
                clean["at"] = round(max(0.0, float(item["at"])), 3)
        except (TypeError, ValueError):
            pass
        issues.append(clean)
    return {"verdict": verdict, "summary": summary, "issues": issues, "structured": True}


def _retry_delay(attempt: int, retry_after: str | None) -> float:
    if retry_after:
        try:
            return min(20.0, max(1.0, float(retry_after)))
        except ValueError:
            pass
    return min(16.0, float(2 ** attempt))


def _post_chat_upstream(
    *,
    url: str,
    api_key: str,
    model: str,
    video_b64: str,
    stage: str,
    user_agent: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": _prompt(stage)},
            {"type": "video_url", "video_url": {"url": "data:video/mp4;base64," + video_b64}},
        ]}],
        "temperature": 0.1,
        "max_tokens": 2200,
        "stream": False,
    }
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    last = "upstream_failed"
    for attempt in range(1, 3):
        req = urllib.request.Request(url, data=body, headers={
            "Authorization": "Bearer " + api_key,
            "Content-Type": "application/json",
            "User-Agent": user_agent,
        }, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=UPSTREAM_TIMEOUT) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise RuntimeError("response_too_large")
                data = json.loads(raw.decode("utf-8"))
                text = str(data["choices"][0]["message"].get("content") or "")
                usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
                return _normalise_report(_extract_json(text), text), usage
        except urllib.error.HTTPError as exc:
            last = f"http_{exc.code}"
            if exc.code == 524 or exc.code not in {429, 500, 502, 503, 504}:
                break
            if attempt < 2:
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                time.sleep(_retry_delay(attempt, retry_after))
        except (urllib.error.URLError, TimeoutError):
            last = "timeout_or_transport_error"
            if attempt < 2:
                time.sleep(_retry_delay(attempt, None))
        except (json.JSONDecodeError, KeyError, IndexError, TypeError, RuntimeError):
            last = "response_invalid"
            if attempt < 2:
                time.sleep(_retry_delay(attempt, None))
    raise RuntimeError(last)


def _post_critic(
    proxy: Path,
    stage: str,
    *,
    profile: str = "unknown",
    duration: float = 0.0,
) -> tuple[dict[str, Any], str, str]:
    video_b64 = base64.b64encode(proxy.read_bytes()).decode("ascii")
    last_error = "critic_unavailable"

    # Tier 1 Primary: UnoRouter qwen3.8-omni-flash
    try:
        uno_key = _unorouter_key()
    except RuntimeError:
        uno_key = ""

    if uno_key:
        try:
            report, usage = _post_chat_upstream(
                url=UNOROUTER_URL,
                api_key=uno_key,
                model=PRIMARY_MODEL,
                video_b64=video_b64,
                stage=stage,
                user_agent="VektorVideoCritic/0.2",
            )
            prompt_tokens = int(usage.get("prompt_tokens") or 0)
            completion_tokens = int(usage.get("completion_tokens") or 0)
            raw_cost = usage.get("cost") if usage.get("cost") is not None else usage.get("total_cost")
            try:
                cost_usd = float(raw_cost) if raw_cost is not None else 0.0
            except (TypeError, ValueError):
                cost_usd = 0.0
            if cost_usd <= 0.0:
                cost_usd = (prompt_tokens * 0.10 + completion_tokens * 0.40) / 1_000_000.0
            _report_cost({
                "client": profile,
                "source": "critic_broker",
                "category": "video_critic",
                "provider": "unorouter",
                "model": PRIMARY_MODEL,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "video_sec": duration,
                "cost_usd": cost_usd,
                "status": 200,
            })
            return report, PRIMARY_MODEL, "api.unorouter.com"
        except RuntimeError as exc:
            last_error = f"unorouter_{exc}"

    # Tier 2 Fallback: Lingsuan Gemini 4 Neon -> Hydrogen -> Carbon
    try:
        ls_key = _lingsuan_key()
    except RuntimeError as exc:
        raise RuntimeError(last_error) from exc

    for model_index, model in enumerate(LINGSUAN_MODELS):
        try:
            report, usage = _post_chat_upstream(
                url=LINGSUAN_URL,
                api_key=ls_key,
                model=model,
                video_b64=video_b64,
                stage=stage,
                user_agent="curl/8.7.1",
            )
            prompt_tokens = int(usage.get("prompt_tokens") or 0)
            completion_tokens = int(usage.get("completion_tokens") or 0)
            cost_usd = (prompt_tokens * 0.30 + completion_tokens * 1.50) / 1_000_000.0
            _report_cost({
                "client": profile,
                "source": "critic_broker",
                "category": "video_critic",
                "provider": "lingsuan",
                "model": model,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "video_sec": duration,
                "cost_usd": cost_usd,
                "status": 200,
            })
            return report, model, "lingsuan.top"
        except RuntimeError as exc:
            last_error = f"lingsuan_{exc}"
            if model_index < len(LINGSUAN_MODELS) - 1:
                time.sleep(0.5)

    raise RuntimeError(last_error)


def _post_lingsuan(proxy: Path, stage: str) -> tuple[dict[str, Any], str]:
    report, used_model, _ = _post_critic(proxy, stage)
    return report, used_model


def _json_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


class BrokerServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 8


class Handler(BaseHTTPRequestHandler):
    server_version = "VektorVideoCritic/0.2"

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
            uno_ok = False
            ls_ok = False
            try:
                _unorouter_key()
                uno_ok = True
            except RuntimeError:
                pass
            try:
                _lingsuan_key()
                ls_ok = True
            except RuntimeError:
                pass
            secret_ok = uno_ok or ls_ok
            self._reply(200 if secret_ok else 503, {
                "ok": secret_ok,
                "model": PRIMARY_MODEL if uno_ok else LINGSUAN_MODELS[0],
                "upstream": "api.unorouter.com" if uno_ok else "lingsuan.top",
                "fallback_upstream": "lingsuan.top",
                "fallback_models": list(LINGSUAN_MODELS),
                "keys_configured": {"unorouter": uno_ok, "lingsuan": ls_ok},
            })
            return
        if self.path != "/v1/health":
            self._reply(404, {"ok": False, "error": "not_found"})
            return
        authorized, profile = _authorized(self.headers)
        if not authorized:
            self._reply(403, {"ok": False, "error": "forbidden"})
            return
        policy = _policy(profile)
        self._reply(200, {
            "ok": True,
            "model": PRIMARY_MODEL,
            "upstream": "api.unorouter.com",
            "fallback_upstream": "lingsuan.top",
            "fallback_models": list(LINGSUAN_MODELS),
            "enabled": policy["enabled"],
            "stages": policy["stages"],
        })

    def do_POST(self) -> None:
        if self.path != "/v1/critique":
            self._reply(404, {"ok": False, "error": "not_found"})
            return
        authorized, profile = _authorized(self.headers)
        if not authorized:
            self._reply(403, {"ok": False, "error": "forbidden"})
            return
        policy = _policy(profile)
        if not policy["enabled"]:
            self._reply(403, {"ok": False, "error": "critic_disabled"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_LOCAL_BODY:
            self._reply(413, {"ok": False, "error": "request_too_large"})
            return
        try:
            raw = self.rfile.read(length)
            body = json.loads(raw.decode("utf-8"))
            stage = str(body.get("stage") or "").strip().lower()
            if stage not in VALID_STAGES or stage not in policy["stages"]:
                self._reply(403, {"ok": False, "error": "critic_stage_disabled"})
                return
            source = _validate_video_path(profile, str(body.get("path") or ""))
            expected_sha = str(body.get("artifact_sha256") or "").strip().lower()
            actual_sha = _sha256(source)
            if not re.fullmatch(r"[0-9a-f]{64}", expected_sha) or not hmac.compare_digest(expected_sha, actual_sha):
                self._reply(409, {"ok": False, "error": "artifact_fingerprint_mismatch"})
                return
        except (UnicodeDecodeError, json.JSONDecodeError, RuntimeError, KeyError, OSError) as exc:
            self._reply(400, {"ok": False, "error": str(exc)[:100]})
            return
        if not GATE.acquire(timeout=60.0):
            self._reply(503, {"ok": False, "error": "critic_busy"})
            return
        started = time.monotonic()
        try:
            with tempfile.TemporaryDirectory(prefix=f"{profile}-", dir=TMP_ROOT) as tmp_name:
                tmp = Path(tmp_name)
                tmp.chmod(0o700)
                proxy, duration = _make_proxy(source, tmp)
                report, used_model, used_provider = _post_critic(
                    proxy,
                    stage,
                    profile=profile,
                    duration=duration,
                )
                self._reply(200, {
                    "ok": True,
                    "model": used_model,
                    "provider": used_provider,
                    "stage": stage,
                    "artifact_sha256": actual_sha,
                    "duration": round(duration, 3),
                    "proxy_bytes": proxy.stat().st_size,
                    "elapsed_seconds": round(time.monotonic() - started, 3),
                    "report": report,
                })
        except Exception as exc:
            self._reply(502, {"ok": False, "error": str(exc)[:120]})
        finally:
            GATE.release()


def main() -> int:
    if HOST not in {"127.0.0.1", "::1"}:
        raise RuntimeError("critic_broker_must_bind_loopback")
    for path in (PRIVATE_ROOT, CLIENT_ROOT, POLICY_ROOT, TMP_ROOT):
        _secure_root_dir(path)
    uno_ok = False
    ls_ok = False
    try:
        _unorouter_key()
        uno_ok = True
    except RuntimeError:
        pass
    try:
        _lingsuan_key()
        ls_ok = True
    except RuntimeError:
        pass
    if not (uno_ok or ls_ok):
        raise RuntimeError("critic_keys_missing")
    BrokerServer((HOST, PORT), Handler).serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
