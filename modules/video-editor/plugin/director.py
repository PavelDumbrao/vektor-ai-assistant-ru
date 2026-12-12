from __future__ import annotations

import hashlib
import hmac
import json
import subprocess
import os
import pwd
import re
import secrets
import shutil
import time
from pathlib import Path
from typing import Any

from . import critic_client, director_client, engine, schemas, visual

PROTOCOL_VERSION = 1
MAX_WINDOWS = 4
MAX_ISSUES = 12
MAX_AUTO_FIX_LOOPS = 2
VALID_STAGES = {"cut", "master"}
VALID_VERDICTS = {"pass", "fix"}
VALID_SEVERITIES = {"low", "medium", "high"}
VALID_CATEGORIES = {
    "jump_cut", "gesture", "blink", "framing", "caption", "overlay",
    "composition", "proof", "thumbnail", "audio_visual_sync", "pacing", "hook", "other",
}

PLAN_ID_RE = re.compile(r"^plan_(cut|qa_cut|qa_master|captions|motion|look|sound|voice)_[0-9]{1,4}$")


def _safe_plan_file(job: Path, plan_id: str) -> Path:
    val = str(plan_id or "").strip()
    if not PLAN_ID_RE.fullmatch(val):
        raise engine.VideoEditorError("video_director_plan_id_invalid")
    try:
        d_dir = (job / "director").resolve(strict=True)
    except OSError as exc:
        raise engine.VideoEditorError("video_director_plan_missing") from exc
    raw = d_dir / f"{val}.json"
    if raw.is_symlink():
        raise engine.VideoEditorError("video_director_plan_symlink_rejected")
    try:
        path = raw.resolve(strict=True)
    except OSError as exc:
        raise engine.VideoEditorError("video_director_plan_missing") from exc
    if not _inside(path, d_dir) or not path.is_file() or path.is_symlink():
        raise engine.VideoEditorError("video_director_plan_outside_directory")
    return path



def _asset(name: str) -> Path:
    """Shared director asset: <plugin>/director_assets/ when installed, <module>/director/ in the dev tree."""
    here = Path(__file__).resolve().parent
    for candidate in (here / "director_assets" / name, here.parent / "director" / name):
        if candidate.is_file():
            return candidate
    return here / "director_assets" / name

_ZONE_BANDS = {"top": (210, 620), "middle": (620, 1150), "captions": (1150, 1500), "bottom_safe": (1500, 1610)}


def _text_zone_crops(artifact: Path, studio: Path, limit: int = 5) -> list[str]:
    """Full-width, full-resolution crops of each text element at mid-show (storyboard tiles are too small to read)."""
    shots: list[tuple[float, str, str]] = []
    try:
        items = json.loads((studio / "motion.json").read_text(encoding="utf-8")).get("items") or []
    except (OSError, ValueError):
        items = []
    for it in items:
        try:
            mid = (float(it["startMs"]) + float(it["durationMs"]) / 2) / 1000.0
        except (KeyError, TypeError, ValueError):
            continue
        zone = str((it.get("props") or {}).get("zone") or "top")
        shots.append((mid, zone, str(it.get("template") or "motion")))
    try:
        dur = float(json.loads((studio / "timeline.json").read_text(encoding="utf-8")).get("predicted_duration") or 0)
    except (OSError, ValueError):
        dur = 0.0
    if dur:
        shots.append((dur * 0.35, "captions", "captions"))
    out_dir = studio / "review_sheets"
    out_dir.mkdir(parents=True, exist_ok=True)
    paths: list[str] = []
    for n, (t, zone, name) in enumerate(shots[:limit], 1):
        y0, y1 = _ZONE_BANDS.get(zone, (210, 1610))
        y0, y1 = max(0, y0 - 40), min(1920, y1 + 40)
        dst = out_dir / f"text_crop_{n}_{name}_{t:.1f}s.jpg"
        cmd = ["ffmpeg", "-v", "error", "-y", "-ss", f"{t:.3f}", "-i", str(artifact), "-frames:v", "1",
               "-vf", f"scale=1080:1920:force_original_aspect_ratio=decrease,pad=1080:1920:(ow-iw)/2:(oh-ih)/2,"
                      f"crop=1080:{y1 - y0}:0:{y0}", "-q:v", "3", str(dst)]
        try:
            subprocess.run(cmd, check=True, capture_output=True, timeout=30)
            paths.append(str(dst))
        except Exception:
            continue
    return paths


def _director_mode() -> str:
    if os.getenv("VEKTOR_VIDEO_DIRECTOR_MODE", "").strip().lower() == "legacy":
        return "legacy"
    if not director_client._token():
        return "legacy"
    try:
        h = director_client.health()
        if h.get("legacy_mode") is True:
            return "legacy"
    except Exception:
        pass
    return "opus"


def verified_plan(job: Path, meta: dict[str, Any], plan_id: str, expected_stage: str) -> dict[str, Any]:
    """План стадии допускается только если он подписан брокером для этого job, совпадает по sha с job.json и по стадии."""
    val = str(plan_id or "").strip()
    if not PLAN_ID_RE.fullmatch(val) or not val.startswith(f"plan_{expected_stage}_"):
        raise engine.VideoEditorError("video_director_plan_id_invalid")
    plan_path = _safe_plan_file(job, val)
    envelope = _safe_json(plan_path, job / "director")
    if not envelope:
        raise engine.VideoEditorError("video_director_plan_missing")
    recorded = str(((meta.get("director_plans") or {}).get(val) or {}).get("sha256") or "")
    if not recorded or _sha256(plan_path) != recorded:
        raise engine.VideoEditorError("video_director_plan_unverified")
    try:
        res = director_client.verify(job.name, envelope)
    except Exception as exc:
        raise engine.VideoEditorError("video_director_plan_unverified") from exc
    if not res.get("valid"):
        raise engine.VideoEditorError("video_director_plan_unverified")
    if envelope.get("stage") != expected_stage:
        raise engine.VideoEditorError("video_director_plan_stage_mismatch")
    return envelope.get("plan") or {}



def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve(strict=True).relative_to(root.resolve(strict=True))
        return True
    except (OSError, ValueError):
        return False


def _safe_json(path: Path, root: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file() or not _inside(path, root):
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _artifact(job: Path, meta: dict[str, Any], stage: str) -> tuple[Path, str]:
    studio = job / "studio"
    if stage == "cut":
        path, target = studio / "cut.mp4", "cut"
    else:
        preferred = studio / "out" / "final.mp4"
        path = preferred if preferred.is_file() else studio / "out" / "master.mp4"
        target = "final" if path.name == "final.mp4" else "master"
    if path.is_symlink() or not path.is_file() or not _inside(path, studio):
        raise engine.VideoEditorError(f"video_director_{stage}_artifact_missing")
    return path.resolve(strict=True), target


def _fingerprint(path: Path) -> dict[str, Any]:
    info = path.stat()
    return {
        "sha256": _sha256(path),
        "bytes": int(info.st_size),
    }


def _qa_dir(studio: Path) -> Path:
    path = studio / "verify"
    if path.is_symlink():
        raise engine.VideoEditorError("video_director_verify_dir_unsafe")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)
    return path


def _receipt_path(studio: Path, stage: str) -> Path:
    return _qa_dir(studio) / f"director_{stage}.json"


def _pending_path(studio: Path, stage: str) -> Path:
    return _qa_dir(studio) / f"director_{stage}_pending.json"


def _unlink(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def invalidate_master_qa(studio: Path) -> None:
    for path in (_receipt_path(studio, "master"), _pending_path(studio, "master")):
        _unlink(path)


def invalidate_cut_qa(studio: Path) -> None:
    for stage in ("cut", "master"):
        _unlink(_receipt_path(studio, stage))
        _unlink(_pending_path(studio, stage))


def _remove_bound_path(path: Path, studio: Path) -> None:
    if not path.exists() and not path.is_symlink():
        return
    if path.is_symlink():
        path.unlink()
        return
    try:
        path.resolve(strict=True).relative_to(studio.resolve(strict=True))
    except (OSError, ValueError) as exc:
        raise engine.VideoEditorError("video_downstream_path_unsafe") from exc
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink()


def invalidate_for_new_cut(studio: Path) -> None:
    """Remove every artifact whose timeline becomes stale after an EDL change."""
    for name in ("cut.mp4", "preview.mp4", "cut_graded.mp4", "captions.json", "cards.json", "proof.json", "sfx.json", "timeline.json"):
        _remove_bound_path(studio / name, studio)
    for name in ("composition", "out", "verify"):
        _remove_bound_path(studio / name, studio)
    visual_dir = studio / "visual"
    if visual_dir.is_dir() and not visual_dir.is_symlink():
        for pattern in ("timeline_cut_*.jpg", "timeline_master_*.jpg", "timeline_final_*.jpg"):
            for path in visual_dir.glob(pattern):
                if path.is_symlink() or path.is_file():
                    path.unlink(missing_ok=True)


def invalidate_enrichment(studio: Path) -> None:
    """Keep the approved cut, but invalidate everything authored on its timeline."""
    invalidate_master_qa(studio)
    for name in ("cut_graded.mp4", "captions.json", "cards.json", "proof.json", "sfx.json"):
        _remove_bound_path(studio / name, studio)
    for name in ("composition", "out"):
        _remove_bound_path(studio / name, studio)
    visual_dir = studio / "visual"
    if visual_dir.is_dir() and not visual_dir.is_symlink():
        for pattern in ("timeline_master_*.jpg", "timeline_final_*.jpg"):
            for path in visual_dir.glob(pattern):
                if path.is_symlink() or path.is_file():
                    path.unlink(missing_ok=True)


def _timeline(studio: Path) -> dict[str, Any]:
    return _safe_json(studio / "timeline.json", studio)


def _edl(studio: Path) -> dict[str, Any]:
    return _safe_json(studio / "edl.json", studio)


def _duration(studio: Path, artifact: Path) -> float:
    timeline = _timeline(studio)
    if timeline.get("predicted_duration"):
        try:
            return float(timeline["predicted_duration"])
        except (TypeError, ValueError):
            pass
    duration, _, _ = visual._probe_media(artifact)
    return duration


def _clamped_window(center: float, duration: float, width: float, *, kind: str, reason: str, score: float) -> dict[str, Any]:
    width = min(max(0.8, width), max(0.8, duration))
    start = max(0.0, center - width / 2.0)
    end = min(duration, start + width)
    start = max(0.0, end - width)
    return {"start": round(start, 3), "end": round(end, 3), "kind": kind, "reason": reason, "score": round(score, 3)}


def _seam_candidates(studio: Path, duration: float) -> list[dict[str, Any]]:
    timeline = _timeline(studio)
    segments = [x for x in (timeline.get("segments") or []) if isinstance(x, dict)]
    seams = timeline.get("seams") or []
    ranges = [x for x in (_edl(studio).get("ranges") or []) if isinstance(x, dict)]
    ranked: list[dict[str, Any]] = []
    for index, raw_seam in enumerate(seams):
        try:
            seam = float(raw_seam)
        except (TypeError, ValueError):
            continue
        if not 0.05 < seam < duration - 0.05:
            continue
        left = segments[index] if index < len(segments) else {}
        right = segments[index + 1] if index + 1 < len(segments) else {}
        left_edl = ranges[index] if index < len(ranges) else {}
        right_edl = ranges[index + 1] if index + 1 < len(ranges) else {}
        score = 1.0
        reasons: list[str] = []
        if left.get("source") and right.get("source") and left.get("source") != right.get("source"):
            score += 4.0
            reasons.append("source change")
        try:
            left_len = float(left.get("out_end")) - float(left.get("out_start"))
            right_len = float(right.get("out_end")) - float(right.get("out_start"))
            shortest = min(left_len, right_len)
            if shortest < 0.75:
                score += 2.5; reasons.append("very short adjacent beat")
            elif shortest < 1.5:
                score += 1.25; reasons.append("short adjacent beat")
        except (TypeError, ValueError):
            pass
        try:
            zoom_left = float(left_edl.get("zoom") or 1.0)
            zoom_right = float(right_edl.get("zoom") or 1.0)
            if abs(zoom_left - zoom_right) >= 0.12:
                score += 2.0; reasons.append("large zoom step")
            elif abs(zoom_left - zoom_right) >= 0.06:
                score += 1.0; reasons.append("zoom step")
        except (TypeError, ValueError):
            pass
        if seam < 3.0:
            score += 1.0
            reasons.append("opening retention zone")
        left_beat = str(left_edl.get("beat") or left.get("beat") or "").strip()
        right_beat = str(right_edl.get("beat") or right.get("beat") or "").strip()
        if left_beat and right_beat and left_beat != right_beat:
            score += 0.5
            reasons.append("beat transition")
        ranked.append({
            "center": seam,
            "score": score,
            "reason": ", ".join(reasons) or "cut seam",
            "kind": "seam",
        })
    ranked.sort(key=lambda item: (-float(item["score"]), float(item["center"])))
    return ranked


def _add_unique(windows: list[dict[str, Any]], candidate: dict[str, Any]) -> None:
    center = (float(candidate["start"]) + float(candidate["end"])) / 2.0
    if any(abs(center - (float(item["start"]) + float(item["end"])) / 2.0) < 0.65 for item in windows):
        return
    windows.append(candidate)


def _cut_windows(studio: Path, artifact: Path) -> list[dict[str, Any]]:
    duration = _duration(studio, artifact)
    windows: list[dict[str, Any]] = []
    opening_end = min(duration, 2.4)
    if opening_end >= 0.8:
        _add_unique(windows, {
            "start": 0.0, "end": round(opening_end, 3), "kind": "opening",
            "reason": "opening hook, eye contact and first visual beat", "score": 9.0,
        })
    for seam in _seam_candidates(studio, duration):
        _add_unique(windows, _clamped_window(
            float(seam["center"]), duration, 1.9,
            kind="seam", reason=str(seam["reason"]), score=float(seam["score"]),
        ))
        if len(windows) >= MAX_WINDOWS:
            break
    if len(windows) < 2 and duration > 3.0:
        _add_unique(windows, _clamped_window(
            duration * 0.5, duration, min(2.5, duration),
            kind="midpoint", reason="overall gesture/framing continuity sample", score=1.0,
        ))
    return windows[:MAX_WINDOWS]


def _event_candidates(studio: Path, duration: float) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for filename, key, score in (("cards.json", "cards", 3.5), ("proof.json", "beats", 4.0)):
        data = _safe_json(studio / filename, studio)
        for item in data.get(key) or []:
            if not isinstance(item, dict):
                continue
            try:
                start = float(item.get("start") or 0.0)
                span = float(item.get("duration") or 0.0)
            except (TypeError, ValueError):
                continue
            for point, label in ((start, "entry"), (start + span, "exit")):
                if 0.1 < point < duration - 0.1:
                    candidates.append({"center": point, "score": score, "reason": f"{filename[:-5]} {label}", "kind": "visual_event"})
    return candidates


def _master_windows(studio: Path, artifact: Path) -> list[dict[str, Any]]:
    duration = _duration(studio, artifact)
    windows: list[dict[str, Any]] = []
    opening_end = min(duration, 2.5)
    if opening_end >= 0.8:
        _add_unique(windows, {
            "start": 0.0, "end": round(opening_end, 3), "kind": "opening",
            "reason": "final opening, caption readability and first design beat", "score": 10.0,
        })
    candidates = _event_candidates(studio, duration)
    candidates.extend(_seam_candidates(studio, duration)[:2])
    manifest = _safe_json(studio / "out" / "manifest.json", studio)
    thumbs = [x for x in (manifest.get("thumbnails") or []) if isinstance(x, dict)]
    if thumbs:
        try:
            at = float(thumbs[len(thumbs) // 2].get("at"))
            candidates.append({"center": at, "score": 2.5, "reason": "thumbnail/face quality sample", "kind": "thumbnail"})
        except (TypeError, ValueError):
            pass
    candidates.sort(key=lambda item: (-float(item.get("score") or 0), float(item.get("center") or 0)))
    for item in candidates:
        _add_unique(windows, _clamped_window(
            float(item["center"]), duration, 2.0,
            kind=str(item.get("kind") or "final"),
            reason=str(item.get("reason") or "final composition sample"),
            score=float(item.get("score") or 1.0),
        ))
        if len(windows) >= MAX_WINDOWS:
            break
    if len(windows) < 2 and duration > 3.0:
        _add_unique(windows, _clamped_window(duration * 0.5, duration, 2.5, kind="midpoint", reason="final composition midpoint", score=1.0))
    return windows[:MAX_WINDOWS]


def _valid_receipt(studio: Path, stage: str, artifact: Path) -> dict[str, Any] | None:
    receipt = _safe_json(_receipt_path(studio, stage), studio)
    if not receipt or receipt.get("verdict") != "pass":
        return None
    fingerprint = _fingerprint(artifact)
    if receipt.get("artifact_sha256") != fingerprint["sha256"]:
        return None
    if int(receipt.get("artifact_bytes") or -1) != fingerprint["bytes"]:
        return None
    return receipt


def protocol_enabled(meta: dict[str, Any]) -> bool:
    try:
        return int(meta.get("director_protocol_version") or 0) >= PROTOCOL_VERSION
    except (TypeError, ValueError):
        return False


def require_cut_approval(job: Path, meta: dict[str, Any], studio: Path) -> None:
    if not protocol_enabled(meta):
        return
    artifact, _ = _artifact(job, meta, "cut")
    if not _valid_receipt(studio, "cut", artifact):
        raise engine.VideoEditorError("video_director_cut_qa_required")


def cut_approval_status(job: Path, meta: dict[str, Any], studio: Path) -> dict[str, Any]:
    if not protocol_enabled(meta):
        return {"required": False, "approved": None, "protocol_version": 0}
    try:
        artifact, _ = _artifact(job, meta, "cut")
        receipt = _valid_receipt(studio, "cut", artifact)
    except engine.VideoEditorError:
        receipt = None
    return {"required": True, "approved": bool(receipt), "protocol_version": PROTOCOL_VERSION}


def master_approval_status(job: Path, meta: dict[str, Any], studio: Path) -> dict[str, Any]:
    if not protocol_enabled(meta):
        return {"required": False, "approved": None, "protocol_version": 0}
    try:
        artifact, _ = _artifact(job, meta, "master")
        receipt = _valid_receipt(studio, "master", artifact)
    except engine.VideoEditorError:
        receipt = None
    return {"required": True, "approved": bool(receipt), "protocol_version": PROTOCOL_VERSION}


def _existing_pending(studio: Path, stage: str, fingerprint: dict[str, Any]) -> dict[str, Any]:
    pending = _safe_json(_pending_path(studio, stage), studio)
    if not pending:
        return {}
    if pending.get("artifact_sha256") != fingerprint["sha256"]:
        return {}
    if int(pending.get("artifact_bytes") or -1) != fingerprint["bytes"]:
        return {}
    token = str(pending.get("qa_token") or "")
    if not 16 <= len(token) <= 256:
        return {}
    return pending


def _failure_count(meta: dict[str, Any], stage: str) -> int:
    try:
        return max(0, int(((meta.get("director_qa") or {}).get(stage) or {}).get("failures") or 0))
    except (TypeError, ValueError):
        return 0


def _native_video_critic(artifact: Path, stage: str, fingerprint: dict[str, Any]) -> dict[str, Any]:
    health = critic_client.health()
    if not health.get("ok"):
        return {"status": "unavailable", "error": str(health.get("error") or "broker_unavailable")[:120]}
    if not health.get("enabled") or stage not in (health.get("stages") or []):
        return {"status": "disabled", "model": health.get("model")}
    try:
        result = critic_client.critique(artifact, stage, str(fingerprint["sha256"]))
    except critic_client.CriticError as exc:
        return {"status": "unavailable", "error": str(exc)[:120], "model": health.get("model")}
    report = result.get("report") if isinstance(result, dict) else None
    if not isinstance(report, dict):
        return {"status": "unavailable", "error": "critic_report_invalid", "model": health.get("model")}
    return {
        "status": "ok",
        "model": result.get("model") or health.get("model"),
        "provider": result.get("provider") or health.get("upstream"),
        "elapsed_seconds": result.get("elapsed_seconds"),
        "proxy_bytes": result.get("proxy_bytes"),
        "report": report,
    }


def qa(job_id: str, stage: str = "cut") -> dict[str, Any]:
    stage = str(stage or "cut").strip().lower()
    if stage not in VALID_STAGES:
        raise engine.VideoEditorError("video_director_stage_invalid")
    job = engine._job_dir(job_id)
    meta = engine._read_meta(job)
    studio = job / "studio"
    if stage == "cut" and meta.get("state") not in {"needs_visual_qa", "verified", "enriched", "mastered"}:
        raise engine.VideoEditorError("video_director_cut_not_ready")
    if stage == "master" and meta.get("state") not in {"needs_final_visual_qa", "mastered"}:
        raise engine.VideoEditorError("video_director_master_not_ready")
    artifact, target = _artifact(job, meta, stage)
    fingerprint = _fingerprint(artifact)
    pending = _existing_pending(studio, stage, fingerprint)
    token = str(pending.get("qa_token") or secrets.token_urlsafe(24))
    windows = _cut_windows(studio, artifact) if stage == "cut" else _master_windows(studio, artifact)
    if not windows:
        raise engine.VideoEditorError("video_director_no_visual_windows")
    attempt = _failure_count(meta, stage) + 1
    views: list[dict[str, Any]] = []
    content: list[dict[str, Any]] = []
    instruction = (
        f"Director QA stage={stage}. Review ALL attached visual windows against the actual pixels. "
        "Check gesture continuity, eye/blink state, framing, jump cuts, caption/overlay readability, "
        "and whether design beats help rather than obstruct. Audio/transcript remains timing authority. "
        f"After review call video_editor_director_approve with qa_token={token!r}. "
        "Use verdict=fix for any blocking medium/high issue."
    )
    content.append({"type": "text", "text": instruction})
    for index, window in enumerate(windows, 1):
        question = f"Director QA window {index}: {window['reason']}"
        view = visual.timeline_view(
            job_id, target, float(window["start"]), float(window["end"]),
            frames=6 if window["kind"] == "seam" else 4, question=question,
        )
        image_part = next((part for part in view.get("content") or [] if isinstance(part, dict) and part.get("type") == "image_url"), None)
        if image_part is None:
            raise engine.VideoEditorError("video_director_visual_result_missing")
        content.append({"type": "text", "text": f"Window {index}/{len(windows)} · {window['kind']} · {window['start']:.2f}-{window['end']:.2f}s · {window['reason']}"})
        content.append(image_part)
        views.append({**window, "image_path": (view.get("meta") or {}).get("image_path"), "sample_times": (view.get("meta") or {}).get("sample_times") or []})
    cloud_critic = _native_video_critic(artifact, stage, fingerprint)
    if cloud_critic.get("status") == "ok":
        report = cloud_critic.get("report") or {}
        content.append({"type": "text", "text": (
            "Native full-video critic watched the entire current artifact via Gemini 3.8 Flash. "
            "Treat this as a second-director opinion and explicitly acknowledge it in approval.\n"
            + json.dumps(report, ensure_ascii=False, separators=(",", ":"))[:7000]
        )})
    elif cloud_critic.get("status") == "unavailable":
        content.append({"type": "text", "text": "Native full-video critic is temporarily unavailable; local Director QA remains authoritative and the pipeline may continue fail-open."})
    pending_payload = {
        "schema_version": 1,
        "protocol_version": PROTOCOL_VERSION,
        "job_id": job_id,
        "stage": stage,
        "qa_token": token,
        "artifact_sha256": fingerprint["sha256"],
        "artifact_bytes": fingerprint["bytes"],
        "artifact_name": artifact.name,
        "target": target,
        "attempt": attempt,
        "windows": views,
        "cloud_critic": cloud_critic,
        "created_at": int(time.time()),
    }
    engine._atomic_json(_pending_path(studio, stage), pending_payload)
    summary = (
        f"Director QA {stage} for {job_id}: {len(windows)} visual windows, "
        f"artifact_sha256={fingerprint['sha256'][:12]}, attempt={attempt}. "
        f"qa_token={token}. Review all images before approval."
    )
    return {
        "_multimodal": True,
        "content": content,
        "text_summary": summary,
        "meta": {
            "job_id": job_id,
            "stage": stage,
            "qa_token": token,
            "artifact_sha256": fingerprint["sha256"],
            "attempt": attempt,
            "windows": views,
            "cloud_critic": cloud_critic,
            "automatic_correction_budget_remaining": max(0, MAX_AUTO_FIX_LOOPS - _failure_count(meta, stage)),
        },
    }


def _clean_issues(raw_issues: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    if raw_issues is None:
        return []
    if not isinstance(raw_issues, list) or len(raw_issues) > MAX_ISSUES:
        raise engine.VideoEditorError("video_director_issues_invalid")
    issues: list[dict[str, Any]] = []
    for raw in raw_issues:
        if not isinstance(raw, dict):
            raise engine.VideoEditorError("video_director_issue_invalid")
        category = str(raw.get("category") or "other").strip().lower()
        severity = str(raw.get("severity") or "medium").strip().lower()
        if category not in VALID_CATEGORIES or severity not in VALID_SEVERITIES:
            raise engine.VideoEditorError("video_director_issue_taxonomy_invalid")
        detail = " ".join(str(raw.get("detail") or "").split()).strip()
        action = " ".join(str(raw.get("action") or "").split()).strip()
        if not detail or len(detail) > 360 or len(action) > 360:
            raise engine.VideoEditorError("video_director_issue_text_invalid")
        item: dict[str, Any] = {"category": category, "severity": severity, "detail": detail}
        if action:
            item["action"] = action
        if raw.get("at") is not None:
            try:
                at = float(raw.get("at"))
            except (TypeError, ValueError) as exc:
                raise engine.VideoEditorError("video_director_issue_time_invalid") from exc
            if at < 0:
                raise engine.VideoEditorError("video_director_issue_time_invalid")
            item["at"] = round(at, 3)
        issues.append(item)
    return issues


def direct(job_id: str, stage: str, brief: str | None = None) -> dict[str, Any]:
    stage = str(stage or "").strip().lower()
    if stage not in {"cut", "qa_cut", "qa_master", "captions", "motion", "look", "sound", "voice"}:
        raise engine.VideoEditorError("video_director_stage_invalid")

    d_health = director_client.health()
    if not d_health.get("ok"):
        raise engine.VideoEditorError("режиссёр Opus недоступен, повторите позже")
    if not d_health.get("enabled"):
        raise engine.VideoEditorError("video_director_disabled")

    job = engine._job_dir(job_id)
    meta = engine._read_meta(job)
    studio = job / "studio"

    if stage == "cut":
        if meta.get("state") not in {"prepared", "rendered", "preview_ready", "needs_fix", "needs_visual_qa", "verified", "enriched", "needs_final_visual_qa", "mastered"}:
            raise engine.VideoEditorError("video_job_not_ready_for_direct")

        takes_path = studio / "takes.md"
        if not takes_path.is_file():
            raise engine.VideoEditorError("video_takes_not_ready")
        takes = takes_path.read_text(encoding="utf-8")

        taste_path = studio / "taste.md"
        taste = taste_path.read_text(encoding="utf-8") if taste_path.is_file() else ""

        sources_meta = meta.get("sources") or {}
        sources_dict = {
            alias: {"duration": item.get("duration"), "filename": item.get("filename")}
            for alias, item in sources_meta.items()
        }
        silences = [engine._silence_summary(studio, alias) for alias in sources_meta]

        contact_images: list[str] = []
        for alias, sinfo in sources_meta.items():
            dur = float(sinfo.get("duration") or 0.0)
            if dur <= 0.2:
                continue
            op_end = min(dur, 2.5)
            try:
                op_view = visual.timeline_view(job_id, alias, 0.0, op_end, frames=6, question="Opening visual check")
                ip = (op_view.get("meta") or {}).get("image_path")
                if ip and Path(ip).is_file():
                    contact_images.append(str(ip))
            except Exception:
                pass
            if len(contact_images) >= 8:
                break
            for pt in (dur * 0.33, dur * 0.66):
                if len(contact_images) >= 8:
                    break
                ws = max(0.0, pt - 1.0)
                we = min(dur, pt + 1.0)
                if we - ws >= 0.5:
                    try:
                        view = visual.timeline_view(job_id, alias, ws, we, frames=6, question="Visual continuity sample")
                        ip = (view.get("meta") or {}).get("image_path")
                        if ip and Path(ip).is_file():
                            contact_images.append(str(ip))
                    except Exception:
                        pass

        context = {
            "stage": "cut",
            "job_id": job_id,
            "sources": sources_dict,
            "takes": takes[:30000],
            "silences": silences,
            "taste": taste[:4000],
            "brief": str(brief or "")[:1000],
        }

        try:
            res = director_client.direct("cut", job_id, context, contact_images[:8])
        except director_client.DirectorError as exc:
            raise engine.VideoEditorError(f"режиссёр Opus недоступен, повторите позже ({exc})") from exc

        director_dir = job / "director"
        director_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        director_dir.chmod(0o700)
        n = len(list(director_dir.glob("plan_cut_*.json"))) + 1
        plan_id = f"plan_cut_{n}"
        plan_path = director_dir / f"{plan_id}.json"

        envelope = res.get("envelope")
        if not isinstance(envelope, dict):
            envelope = {
                "v": 1,
                "profile": pwd.getpwuid(os.geteuid()).pw_name.lower(),
                "job_id": job_id,
                "stage": "cut",
                "plan": res.get("plan", {}),
                "receipt": res.get("receipt", {}),
                "issued_at": int(time.time()),
                "sig": "",
            }
        envelope["plan_id"] = plan_id
        engine._atomic_json(plan_path, envelope)
        plan_path.chmod(0o600)
        plan_sha = _sha256(plan_path)
        sidecar = director_dir / f"{plan_id}.sha256"
        sidecar.write_text(plan_sha + "\n", encoding="utf-8")
        sidecar.chmod(0o600)

        meta.setdefault("director_plans", {})[plan_id] = {
            "sha256": plan_sha,
            "stage": "cut",
            "created_at": int(time.time()),
            "file": plan_path.name,
        }
        cut_plan_obj = res.get("plan", {})
        if "face_zone" in cut_plan_obj:
            meta["face_zone"] = cut_plan_obj["face_zone"]
            meta["face_timeline"] = cut_plan_obj.get("face_timeline", [])
            (studio / "face.json").write_text(json.dumps({
                "face_zone": cut_plan_obj["face_zone"],
                "face_timeline": cut_plan_obj.get("face_timeline", []),
            }, ensure_ascii=False, indent=2), encoding="utf-8")
        engine._atomic_json(job / "job.json", meta)

        edl_count = len(res.get("plan", {}).get("edl", []))
        return {
            "ok": True,
            "job_id": job_id,
            "stage": "cut",
            "plan_id": plan_id,
            "summary": f"Opus-режиссёр составил монтажный план ({edl_count} сегментов). Используйте video_editor_render(job_id={job_id!r}, plan_id={plan_id!r}).",
            "plan": res.get("plan", {}),
        }

    elif stage in {"qa_cut", "qa_master"}:
        target_stage = "cut" if stage == "qa_cut" else "master"
        if target_stage == "cut" and meta.get("state") not in {"needs_visual_qa", "verified", "enriched", "mastered"}:
            raise engine.VideoEditorError("video_director_cut_not_ready")
        if target_stage == "master" and meta.get("state") not in {"needs_final_visual_qa", "mastered"}:
            raise engine.VideoEditorError("video_director_master_not_ready")

        artifact, target = _artifact(job, meta, target_stage)
        fingerprint = _fingerprint(artifact)
        pending = _safe_json(_pending_path(studio, target_stage), studio)
        if not pending or pending.get("artifact_sha256") != fingerprint["sha256"]:
            qa(job_id, target_stage)
            pending = _safe_json(_pending_path(studio, target_stage), studio)

        qa_images = [
            str(w["image_path"])
            for w in pending.get("windows", [])
            if w.get("image_path") and Path(w["image_path"]).is_file()
        ]

        # Storyboard contact sheets using frames_review
        storyboard_images: list[str] = []
        try:
            from . import frames_review
            sheets_dir = studio / "review_sheets"
            words = None
            cap_p = studio / "captions.json"
            if cap_p.is_file():
                words = cap_p
            sheets = frames_review.build_sheets(artifact, sheets_dir, words=words)
            storyboard_images.extend(sheets)
            if stage == "qa_cut":
                tl_strip = studio / "timeline.json"
                if tl_strip.is_file():
                    try:
                        tl_s = json.loads(tl_strip.read_text(encoding="utf-8"))
                        cuts = [round(float(s["out_start"]), 3) for s in (tl_s.get("segments") or [])[1:]]
                        strip_path = studio / "cuts_strip.jpg"
                        strip = frames_review.build_cut_strips(artifact, strip_path, cuts)
                        if strip and Path(strip).is_file():
                            storyboard_images.append(strip)
                    except Exception:
                        pass
        except Exception:
            pass

        crop_images: list[str] = []
        if stage == "qa_master":
            crop_images = _text_zone_crops(artifact, studio)
        if storyboard_images:
            send_images = storyboard_images[: max(0, 16 - len(crop_images))] + crop_images
        else:
            send_images = (qa_images + crop_images)[:16]

        taste_path = studio / "taste.md"
        taste = taste_path.read_text(encoding="utf-8") if taste_path.is_file() else ""

        context = {
            "stage": stage,
            "job_id": job_id,
            "artifact_sha256": fingerprint["sha256"],
            "qa_token": pending.get("qa_token"),
            "attempt": pending.get("attempt", 1),
            "taste": taste[:4000],
            "brief": str(brief or "")[:1000],
            "windows": [{k: v for k, v in w.items() if k != "image_path"} for w in pending.get("windows", [])],
        }

        if stage == "qa_master":
            loud_file = studio / "loudness.json"
            if loud_file.is_file():
                try:
                    context["audio_levels"] = json.loads(loud_file.read_text(encoding="utf-8"))
                except Exception:
                    pass
            elif meta.get("audio_levels"):
                context["audio_levels"] = meta.get("audio_levels")

        if stage == "qa_cut":
            face_file = studio / "face.json"
            if face_file.is_file():
                try:
                    fdata = json.loads(face_file.read_text(encoding="utf-8"))
                    context["face_zone"] = fdata.get("face_zone")
                    context["face_timeline"] = fdata.get("face_timeline")
                except Exception:
                    pass
            elif meta.get("face_zone"):
                context["face_zone"] = meta.get("face_zone")
                context["face_timeline"] = meta.get("face_timeline")

        # Vision harness data & auto_findings
        cut_vision_path = studio / "vision" / "cut_analysis.json"
        master_vision_path = studio / "vision" / "master_analysis.json"
        vision_file = master_vision_path if (stage == "qa_master" and master_vision_path.is_file()) else cut_vision_path

        if vision_file.is_file():
            try:
                vdata = json.loads(vision_file.read_text(encoding="utf-8"))
                if vdata.get("face_zones"):
                    context["face_zones"] = vdata["face_zones"]
                if vdata.get("face_track"):
                    context["face_track"] = vdata["face_track"]
                context["auto_findings"] = {
                    "face_overlap": (vdata.get("overlays") or {}).get("max_face_overlap", 0.0),
                    "black_segments": vdata.get("black_segments", []),
                    "freeze_segments": vdata.get("freeze_segments", []),
                    # master_analysis runs on the pre-loudnorm base; the final level comes from the master measurement
                    "loudness": context.get("audio_levels") or vdata.get("loudness", {}),
                }
            except Exception:
                pass

        # Everything the reviewer sees (storyboard labels, windows) is OUTPUT time; EDL starts are SOURCE time.
        # 22.10: passing EDL starts as "seams" made Opus report 18/22/26 s on a 9.97 s cut.
        tl_p = studio / "timeline.json"
        if tl_p.is_file():
            try:
                tl_data = json.loads(tl_p.read_text(encoding="utf-8"))
                context["output_duration"] = round(float(tl_data.get("predicted_duration") or 0.0), 3)
                context["seams"] = [round(float(s["out_start"]), 3) for s in (tl_data.get("segments") or [])[1:]]
            except Exception:
                pass
        context["storyboard_note"] = (
            "Dark-gray cells after the last frame of a sheet are empty grid cells, not video frames. "
            "Text graphics are also attached as full-resolution crops (text_crop_*): read titles there, not on tiles. "
            "auto_findings are machine measurements (YuNet face overlap, ffmpeg blackdetect, EBU R128) and override "
            "visual impressions of the small tiles.")
        context["timeline_rule"] = (
            "All timestamps you report (checklist evidence, issues[].t) are OUTPUT-video seconds from 0 to "
            "output_duration, exactly as printed on the storyboard frames. Never use source-recording times. "
            "Seams (cuts) in output time are listed in `seams`.")

        try:
            res = director_client.direct(stage, job_id, context, send_images)
        except director_client.DirectorError as exc:
            raise engine.VideoEditorError(f"режиссёр Opus недоступен, повторите позже ({exc})") from exc

        director_dir = job / "director"
        director_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        director_dir.chmod(0o700)
        n = len(list(director_dir.glob(f"plan_{stage}_*.json"))) + 1
        plan_id = f"plan_{stage}_{n}"
        plan_path = director_dir / f"{plan_id}.json"

        envelope = res.get("envelope")
        if not isinstance(envelope, dict):
            envelope = {
                "v": 1,
                "profile": pwd.getpwuid(os.geteuid()).pw_name.lower(),
                "job_id": job_id,
                "stage": stage,
                "artifact_sha256": fingerprint["sha256"],
                "qa_token": pending.get("qa_token"),
                "plan": res.get("plan", {}),
                "receipt": res.get("receipt", {}),
                "issued_at": int(time.time()),
                "sig": "",
            }
        envelope["plan_id"] = plan_id
        envelope["artifact_sha256"] = fingerprint["sha256"]
        envelope["qa_token"] = pending.get("qa_token")
        engine._atomic_json(plan_path, envelope)
        plan_path.chmod(0o600)
        plan_sha = _sha256(plan_path)
        sidecar = director_dir / f"{plan_id}.sha256"
        sidecar.write_text(plan_sha + "\n", encoding="utf-8")
        sidecar.chmod(0o600)

        meta.setdefault("director_plans", {})[plan_id] = {
            "sha256": plan_sha,
            "stage": stage,
            "created_at": int(time.time()),
            "file": plan_path.name,
        }
        engine._atomic_json(job / "job.json", meta)

        plan_out = res.get("plan", {})
        return {
            "ok": True,
            "job_id": job_id,
            "stage": stage,
            "plan_id": plan_id,
            "verdict": plan_out.get("verdict"),
            "summary": plan_out.get("summary"),
            "issues": plan_out.get("issues", []),
            "next": f"Используйте video_editor_director_approve(job_id={job_id!r}, stage={target_stage!r}, qa_token={pending.get('qa_token')!r}, plan_id={plan_id!r}).",
        }

    else:
        # stage in {"captions", "motion", "look", "sound", "voice"}: Opus оформляет проверенный cut.
        if meta.get("state") not in {"verified", "enriched", "needs_final_visual_qa", "mastered"}:
            raise engine.VideoEditorError("video_cut_must_be_verified_first")
        require_cut_approval(job, meta, studio)

        duration = 0.0
        tl_path = studio / "timeline.json"
        if tl_path.is_file():
            try:
                duration = float(json.loads(tl_path.read_text(encoding="utf-8")).get("predicted_duration") or 0.0)
            except Exception:
                pass
        if duration <= 0.5:
            raise engine.VideoEditorError("video_timeline_missing")

        contact_images: list[str] = []
        num_samples = min(8, max(4, int(duration // 5) or 4))
        for i in range(num_samples):
            center = (i + 0.5) * (duration / num_samples)
            ws = max(0.0, center - 0.5)
            we = min(duration, center + 0.5)
            if we - ws >= 0.2:
                try:
                    view = visual.timeline_view(job_id, "cut", ws, we, frames=6, question=f"{stage} visual reference {i+1}")
                    ip = (view.get("meta") or {}).get("image_path")
                    if ip and Path(ip).is_file():
                        contact_images.append(str(ip))
                except Exception:
                    pass
        if len(contact_images) < 4:
            raise engine.VideoEditorError("video_director_contact_sheets_missing")

        # Транскрипт выходного таймлайна (captions.json) — обязательный контекст для всех стадий оформления.
        captions_path = studio / "captions.json"
        if stage == "captions" and not captions_path.is_file():
            from . import enrichment
            enrichment.captions(job_id)
        if not captions_path.is_file():
            raise engine.VideoEditorError("video_captions_missing")
        try:
            chunks = json.loads(captions_path.read_text(encoding="utf-8")).get("chunks") or []
        except (OSError, json.JSONDecodeError) as exc:
            raise engine.VideoEditorError("video_captions_missing") from exc
        if not chunks:
            raise engine.VideoEditorError("video_captions_missing")

        templates: list[dict[str, Any]] = []
        voices: list[dict[str, Any]] = []
        sfx_catalog: list[str] = []
        if stage == "motion":
            schemas_path = _asset("motion_schemas.json")
            if not schemas_path.is_file():
                schemas_path = Path(__file__).resolve().parent.parent / "motion" / "schemas.json"
            try:
                schemas_obj = json.loads(schemas_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise engine.VideoEditorError("video_motion_schemas_missing") from exc
            templates = [
                {"name": k, "required": v.get("required", []), "description": v.get("description", ""), "props": v.get("properties", {})}
                for k, v in schemas_obj.items() if isinstance(v, dict)
            ]
            if not templates:
                raise engine.VideoEditorError("video_motion_schemas_missing")
        elif stage == "voice":
            v_path = _asset("voices.json")
            if v_path.is_file():
                try:
                    v_data = json.loads(v_path.read_text(encoding="utf-8"))
                    voices = v_data if isinstance(v_data, list) else v_data.get("voices", [])
                except Exception:
                    pass
        elif stage == "sound":
            sfx_catalog = sorted(schemas.VALID_SFX_CATEGORIES)

        taste_path = studio / "taste.md"
        taste = taste_path.read_text(encoding="utf-8") if taste_path.is_file() else ""

        context = {
            "stage": stage,
            "job_id": job_id,
            "duration": round(duration, 3),
            "taste": taste[:4000],
            "brief": str(brief or "")[:1000],
            "chunks": chunks,
            "templates": templates,
            "voices": voices,
            "sfx_catalog": sfx_catalog,
        }

        if stage == "motion":
            cut_vision_path = studio / "vision" / "cut_analysis.json"
            if cut_vision_path.is_file():
                try:
                    cdata = json.loads(cut_vision_path.read_text(encoding="utf-8"))
                    if cdata.get("face_zones"):
                        context["face_zones"] = cdata["face_zones"]
                    if cdata.get("face_track"):
                        context["face_track"] = cdata["face_track"]
                except Exception:
                    pass
            face_file = studio / "face.json"
            if face_file.is_file():
                try:
                    fdata = json.loads(face_file.read_text(encoding="utf-8"))
                    context["face_zone"] = fdata.get("face_zone")
                    context["face_timeline"] = fdata.get("face_timeline")
                except Exception:
                    pass
            elif meta.get("face_zone"):
                context["face_zone"] = meta.get("face_zone")
                context["face_timeline"] = meta.get("face_timeline")

        try:
            res = director_client.direct(stage, job_id, context, contact_images[:8])
        except director_client.DirectorError as exc:
            raise engine.VideoEditorError(f"режиссёр Opus недоступен, повторите позже ({exc})") from exc

        envelope = res.get("envelope")
        if not isinstance(envelope, dict) or not envelope.get("sig"):
            raise engine.VideoEditorError("video_director_envelope_missing")

        director_dir = job / "director"
        director_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        director_dir.chmod(0o700)
        used = [
            int(p.stem.rsplit("_", 1)[-1])
            for p in director_dir.glob(f"plan_{stage}_*.json")
            if p.stem.rsplit("_", 1)[-1].isdigit()
        ]
        plan_id = f"plan_{stage}_{max(used, default=0) + 1}"
        plan_path = director_dir / f"{plan_id}.json"

        envelope["plan_id"] = plan_id
        engine._atomic_json(plan_path, envelope)
        plan_path.chmod(0o600)
        plan_sha = _sha256(plan_path)
        sidecar = director_dir / f"{plan_id}.sha256"
        sidecar.write_text(plan_sha + "\n", encoding="utf-8")
        sidecar.chmod(0o600)

        meta.setdefault("director_plans", {})[plan_id] = {
            "sha256": plan_sha,
            "stage": stage,
            "created_at": int(time.time()),
            "file": plan_path.name,
        }
        engine._atomic_json(job / "job.json", meta)

        stage_tools = {
            "captions": "video_editor_caption_approve",
            "motion": "video_editor_cards",
            "look": "video_editor_look",
            "sound": "video_editor_sound",
            "voice": "video_editor_voice",
        }
        tool_name = stage_tools.get(stage, "video_editor")
        return {
            "ok": True,
            "job_id": job_id,
            "stage": stage,
            "plan_id": plan_id,
            "summary": f"Opus-режиссёр составил план для стадии {stage}. Примените его через {tool_name}(job_id={job_id!r}, plan_id={plan_id!r}).",
            "plan": res.get("plan", {}),
        }


def approve(
    job_id: str,
    stage: str,
    qa_token: str,
    verdict: str | None = None,
    summary: str | None = None,
    issues: list[dict[str, Any]] | None = None,
    cloud_critic_acknowledged: bool = False,
    plan_id: str | None = None,
) -> dict[str, Any]:
    stage = str(stage or "").strip().lower()
    if stage not in VALID_STAGES:
        raise engine.VideoEditorError("video_director_approval_invalid")

    token = str(qa_token or "").strip()
    if not 16 <= len(token) <= 256 or any(ch.isspace() for ch in token):
        raise engine.VideoEditorError("video_director_token_invalid")

    job = engine._job_dir(job_id)
    meta = engine._read_meta(job)
    studio = job / "studio"
    artifact, _ = _artifact(job, meta, stage)
    fingerprint = _fingerprint(artifact)

    mode = _director_mode()
    if mode != "legacy":
        if not plan_id:
            raise engine.VideoEditorError("video_director_plan_id_required")

        plan_path = _safe_plan_file(job, plan_id)

        try:
            envelope = json.loads(plan_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise engine.VideoEditorError("video_director_plan_invalid") from exc

        try:
            verify_res = director_client.verify(job_id, envelope)
        except director_client.DirectorError as exc:
            raise engine.VideoEditorError("video_director_plan_unverified") from exc

        expected_stage = f"qa_{stage}"
        if not verify_res.get("valid") or (verify_res.get("stage") != expected_stage and verify_res.get("stage") != stage):
            raise engine.VideoEditorError("video_director_plan_unverified")

        actual_sha = _sha256(plan_path)
        expected_sha = (meta.get("director_plans") or {}).get(plan_id, {}).get("sha256")
        sidecar = plan_path.with_suffix(".sha256")
        if not expected_sha and sidecar.is_file():
            expected_sha = sidecar.read_text(encoding="utf-8").strip()
        if expected_sha and not hmac.compare_digest(actual_sha, expected_sha):
            raise engine.VideoEditorError("video_director_plan_checksum_mismatch")

        artifact_in_plan = (envelope.get("plan") or {}).get("artifact_sha256") or envelope.get("artifact_sha256")
        if artifact_in_plan and artifact_in_plan != fingerprint["sha256"]:
            raise engine.VideoEditorError("video_director_artifact_changed_since_review")

        inner_plan = envelope.get("plan") or {}
        verdict = str(inner_plan.get("verdict") or "").strip().lower()
        summary = str(inner_plan.get("summary") or "").strip()
        raw_issues = inner_plan.get("issues") or []
        mapped_issues: list[dict[str, Any]] = []
        for it in raw_issues:
            if isinstance(it, dict):
                sev = str(it.get("severity") or "medium").lower()
                if sev == "mid":
                    sev = "medium"
                cat = str(it.get("category") or "other").lower()
                if cat not in VALID_CATEGORIES:
                    cat = "other"
                det = str(it.get("problem") or it.get("detail") or "").strip()
                act = str(it.get("fix") or it.get("action") or "").strip()
                t_val = it.get("t") if it.get("t") is not None else it.get("at")
                clean_it: dict[str, Any] = {"category": cat, "severity": sev, "detail": det}
                if act:
                    clean_it["action"] = act
                if t_val is not None:
                    clean_it["at"] = round(float(t_val), 3)
                mapped_issues.append(clean_it)
        issues = mapped_issues
    else:
        if plan_id:
            plan_path = _safe_plan_file(job, plan_id)
            try:
                envelope = json.loads(plan_path.read_text(encoding="utf-8"))
            except Exception as exc:
                raise engine.VideoEditorError("video_director_plan_invalid") from exc
            inner_plan = envelope.get("plan") or {}
            verdict = str(inner_plan.get("verdict") or verdict or "").strip().lower()
            summary = str(inner_plan.get("summary") or summary or "").strip()
            if inner_plan.get("issues"):
                issues = inner_plan.get("issues")
        verdict = str(verdict or "").strip().lower()
        summary = " ".join(str(summary or "").split()).strip()

    if verdict not in VALID_VERDICTS:
        raise engine.VideoEditorError("video_director_approval_invalid")
    if not 8 <= len(summary) <= 1200:
        raise engine.VideoEditorError("video_director_summary_invalid")

    clean_issues = _clean_issues(issues)
    if verdict == "pass" and any(item["severity"] in {"medium", "high"} for item in clean_issues):
        raise engine.VideoEditorError("video_director_pass_has_blocking_issues")

    pending = _safe_json(_pending_path(studio, stage), studio)
    if not pending or not secrets.compare_digest(str(pending.get("qa_token") or ""), token):
        raise engine.VideoEditorError("video_director_pending_token_mismatch")
    if pending.get("artifact_sha256") != fingerprint["sha256"] or int(pending.get("artifact_bytes") or -1) != fingerprint["bytes"]:
        raise engine.VideoEditorError("video_director_artifact_changed_since_review")

    cloud_critic = pending.get("cloud_critic") if isinstance(pending.get("cloud_critic"), dict) else {}
    if cloud_critic.get("status") == "ok":
        if not bool(cloud_critic_acknowledged):
            raise engine.VideoEditorError("video_director_cloud_critic_ack_required")
        cloud_report = cloud_critic.get("report") if isinstance(cloud_critic.get("report"), dict) else {}
        cloud_issues = [item for item in (cloud_report.get("issues") or []) if isinstance(item, dict)]
        cloud_blocking = [item for item in cloud_issues if str(item.get("severity") or "").lower() in {"medium", "high"}]
        if verdict == "pass" and (str(cloud_report.get("verdict") or "").lower() == "fix" or cloud_blocking):
            raise engine.VideoEditorError("video_director_cloud_critic_blocking_issues")

    attempt = int(pending.get("attempt") or 1)
    receipt = {
        "schema_version": 1,
        "protocol_version": PROTOCOL_VERSION,
        "job_id": job_id,
        "stage": stage,
        "verdict": verdict,
        "summary": summary,
        "issues": clean_issues,
        "artifact_sha256": fingerprint["sha256"],
        "artifact_bytes": fingerprint["bytes"],
        "artifact_name": artifact.name,
        "attempt": attempt,
        "cloud_critic": cloud_critic,
        "cloud_critic_acknowledged": bool(cloud_critic_acknowledged),
        "qa_token_sha256": hashlib.sha256(token.encode("utf-8")).hexdigest(),
        "reviewed_by": "opus" if mode != "legacy" else "hermes",
        "reviewed_at": int(time.time()),
    }
    if plan_id:
        receipt["plan_id"] = plan_id

    engine._atomic_json(_receipt_path(studio, stage), receipt)
    _unlink(_pending_path(studio, stage))

    director_state = meta.setdefault("director_qa", {})
    stage_state = director_state.setdefault(stage, {})
    failures = max(_failure_count(meta, stage), int(stage_state.get("failures") or 0))
    if verdict == "fix":
        failures += 1
    stage_state.update({
        "last_verdict": verdict,
        "last_attempt": attempt,
        "failures": failures,
        "artifact_sha256": fingerprint["sha256"],
        "reviewed_at": receipt["reviewed_at"],
    })
    exhausted = failures >= MAX_AUTO_FIX_LOOPS and verdict == "fix"
    stage_state["automatic_correction_budget_exhausted"] = exhausted
    if stage == "cut":
        if verdict == "pass":
            if meta.get("state") == "needs_visual_qa":
                meta["state"] = "verified"
        else:
            invalidate_enrichment(studio)
            meta["state"] = "needs_fix"
    else:
        if verdict == "pass":
            meta["state"] = "mastered"
            meta["mastered_at"] = int(time.time())
            meta["output"] = str(artifact)
        else:
            meta["state"] = "enriched"
    meta["director_protocol_version"] = PROTOCOL_VERSION
    meta["director_escalation_required"] = bool(exhausted)
    engine._atomic_json(job / "job.json", meta)
    next_step = "Director QA passed. Continue the pipeline."
    if verdict == "fix":
        next_step = (
            "Automatic correction budget exhausted; stop and surface the remaining visual issue to the owner."
            if exhausted else
            "Fix the reported visual issues, rerender the affected artifact, then run Director QA again."
        )
    return {
        "ok": verdict == "pass",
        "job_id": job_id,
        "stage": stage,
        "verdict": verdict,
        "state": meta.get("state"),
        "issues": clean_issues,
        "automatic_correction_budget_exhausted": exhausted,
        "next": next_step,
    }
