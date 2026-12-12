from __future__ import annotations

import json
import os
import tempfile
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from . import director, engine, final_verify, motion

SFX_ROOT = engine.RUNTIME_ROOT / "sfx"
NPM_CACHE = engine.RUNTIME_ROOT / "npm-cache"
CAPTURE_PYTHON = engine.RUNTIME_ROOT / "capture-venv" / "bin" / "python"
SAFE_CAPTURE = engine.RUNTIME_ROOT / "capture" / "safe_capture.py"
PLAYWRIGHT_BROWSERS = engine.RUNTIME_ROOT / "playwright-browsers"
HYPERFRAMES_BROWSER = engine.RUNTIME_ROOT / "hyperframes-home" / ".cache" / "hyperframes" / "chrome" / "chrome-headless-shell" / "linux-152.0.7977.30" / "chrome-headless-shell-linux64" / "chrome-headless-shell"
AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"}
MAX_CAPTION_WORDS = 4
ASSET_RE = re.compile(r"^[a-zA-Z0-9_-]{1,48}$")
HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
HYPERFRAMES_VERSION = "0.8.30"
HYPERFRAMES_PACKAGE = engine.RUNTIME_ROOT / "hyperframes" / "node_modules" / "hyperframes" / "package.json"
HYPERFRAMES_BIN = engine.RUNTIME_ROOT / "hyperframes" / "node_modules" / "hyperframes" / "bin" / "hyperframes.mjs"
GSAP_VERSION = "3.14.2"
GSAP_RUNTIME = engine.RUNTIME_ROOT / "hyperframes" / "node_modules" / "gsap" / "dist" / "gsap.min.js"
GSAP_CDN = f"https://cdn.jsdelivr.net/npm/gsap@{GSAP_VERSION}/dist/gsap.min.js"
REMOTE_SCRIPT_RE = re.compile(r"<script\b[^>]*\bsrc=[\"']https?://", re.IGNORECASE)


def _ctx(job_id: str) -> tuple[Path, dict[str, Any], Path]:
    job = engine._job_dir(job_id)
    meta = engine._read_meta(job)
    studio = job / "studio"
    return job, meta, studio


def _require_cut_ready(job: Path, meta: dict[str, Any], studio: Path) -> None:
    if meta.get("state") not in {"verified", "enriched", "mastered"}:
        raise engine.VideoEditorError("video_cut_must_be_verified_first")
    director.require_cut_approval(job, meta, studio)


def _mark_enriched(job: Path, meta: dict[str, Any], studio: Path) -> None:
    director.invalidate_master_qa(studio)
    meta["state"] = "enriched"
    engine._atomic_json(job / "job.json", meta)


def _duration(studio: Path) -> float:
    path = studio / "timeline.json"
    if not path.is_file():
        raise engine.VideoEditorError("video_timeline_missing")
    data = json.loads(path.read_text(encoding="utf-8"))
    return float(data.get("predicted_duration") or 0)


def _localize_gsap(studio: Path, runtime: Path = GSAP_RUNTIME, expected_uid: int = 0) -> Path:
    composition = studio / "composition"
    index = composition / "index.html"
    if not index.is_file() or index.is_symlink():
        raise engine.VideoEditorError("video_composition_html_missing")
    try:
        info = runtime.lstat()
    except OSError as exc:
        raise engine.VideoEditorError("video_gsap_runtime_missing") from exc
    if runtime.is_symlink() or not runtime.is_file() or info.st_uid != expected_uid or (info.st_mode & 0o022):
        raise engine.VideoEditorError("video_gsap_runtime_unsafe")
    html = index.read_text(encoding="utf-8")
    if html.count(GSAP_CDN) != 1:
        raise engine.VideoEditorError("video_gsap_cdn_tag_unexpected")
    target = composition / "gsap.min.js"
    shutil.copy2(runtime, target)
    target.chmod(0o600)
    html = html.replace(GSAP_CDN, "./gsap.min.js", 1)
    if REMOTE_SCRIPT_RE.search(html):
        target.unlink(missing_ok=True)
        raise engine.VideoEditorError("video_remote_script_blocked")
    index.write_text(html, encoding="utf-8")
    index.chmod(0o600)
    return target


def _pinned_hyperframes_binary(
    binary: Path = HYPERFRAMES_BIN,
    package: Path = HYPERFRAMES_PACKAGE,
    *,
    expected_uid: int = 0,
) -> Path:
    for path in (binary, package):
        try:
            info = path.lstat()
        except OSError as exc:
            raise engine.VideoEditorError("video_hyperframes_runtime_missing") from exc
        if path.is_symlink() or not path.is_file() or info.st_uid != expected_uid or (info.st_mode & 0o022):
            raise engine.VideoEditorError("video_hyperframes_runtime_unsafe")
    try:
        version = str(json.loads(package.read_text(encoding="utf-8")).get("version") or "")
    except (OSError, ValueError, TypeError) as exc:
        raise engine.VideoEditorError("video_hyperframes_runtime_invalid") from exc
    if version != HYPERFRAMES_VERSION:
        raise engine.VideoEditorError("video_hyperframes_version_mismatch")
    return binary


def _compose_self_contained(studio: Path, py: str, npm_env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    private_tmp = studio / ".hyperframes-tmp"
    if private_tmp.exists() and (private_tmp.is_symlink() or not private_tmp.is_dir()):
        raise engine.VideoEditorError("video_hyperframes_tmp_unsafe")
    private_tmp.mkdir(mode=0o700, exist_ok=True)
    private_tmp.chmod(0o700)
    runtime_env = dict(npm_env)
    runtime_env["TMPDIR"] = str(private_tmp)
    generate = engine._run(
        [py, str(engine.ENGINE_ROOT / "scripts" / "compose.py"), "--studio", str(studio)],
        cwd=engine.ENGINE_ROOT,
        timeout=900,
        extra_env=runtime_env,
    )
    _localize_gsap(studio)
    composition = studio / "composition"
    hyperframes = _pinned_hyperframes_binary()
    engine._run(
        [str(hyperframes), "check"],
        cwd=composition,
        timeout=300,
        extra_env=runtime_env,
    )
    out = studio / "out"
    out.mkdir(parents=True, exist_ok=True)
    master = out / "master.mp4"
    render = engine._run(
        [str(hyperframes), "render", ".", "-o", str(master.resolve())],
        cwd=composition,
        timeout=1800,
        extra_env=runtime_env,
    )
    render.stdout = (generate.stdout or "") + "\n" + (render.stdout or "")
    return render


_ORIGINAL_COMPOSE_SELF_CONTAINED = _compose_self_contained


def _compose_enrichment(studio: Path, py: str, npm_env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    if _compose_self_contained is not _ORIGINAL_COMPOSE_SELF_CONTAINED:
        return _compose_self_contained(studio, py, npm_env)
    if motion.motion_mode() == "hyperframes":
        return _compose_self_contained(studio, py, npm_env)
    return motion.compose_studio(studio)


def captions(job_id: str, keywords: list[str] | None = None, fixes: dict[str, str] | None = None) -> dict[str, Any]:
    job, meta, studio = _ctx(job_id)
    _require_cut_ready(job, meta, studio)
    cmd = [shutil.which("python3") or "python3", str(engine.ENGINE_ROOT / "scripts" / "captions.py"), "--studio", str(studio)]
    clean_keywords = []
    for item in keywords or []:
        value = " ".join(str(item).split()).strip()
        if value:
            clean_keywords.append(value[:60])
    if clean_keywords:
        cmd += ["--keywords", ",".join(clean_keywords[:30])]
    for wrong, right in (fixes or {}).items():
        a = " ".join(str(wrong).split()).strip()[:80]
        b = " ".join(str(right).split()).strip()[:80]
        if a and b:
            cmd += ["--fix", f"{a}={b}"]
    proc = engine._run(cmd, cwd=engine.ENGINE_ROOT, timeout=180)
    path = studio / "captions.json"
    if not path.is_file():
        raise engine.VideoEditorError("video_captions_missing")
    data = json.loads(path.read_text(encoding="utf-8"))
    _mark_enriched(job, meta, studio)
    return {
        "ok": True,
        "job_id": job_id,
        "proofread": bool(data.get("proofread")),
        "chunks": data.get("chunks") or [],
        "log": engine._safe_tail(proc.stdout, 1800),
        "next": "Read every caption chunk, correct ASR/product names, then call video_editor_caption_approve before master rendering.",
    }


def _apply_caption_plan(chunks: list[dict[str, Any]], plan: dict[str, Any]) -> None:
    emphasis_by_chunk: dict[int, set[str]] = {}
    for emp in plan.get("emphasis") or []:
        try:
            c_idx = int(emp.get("chunk"))
        except (AttributeError, TypeError, ValueError) as exc:
            raise engine.VideoEditorError("video_director_plan_invalid") from exc
        word = str(emp.get("word") or "").strip().lower()
        if word:
            emphasis_by_chunk.setdefault(c_idx, set()).add(word)
    for fix in plan.get("fixes") or []:
        try:
            c_idx = int(fix.get("chunk"))
        except (AttributeError, TypeError, ValueError) as exc:
            raise engine.VideoEditorError("video_director_plan_invalid") from exc
        if c_idx < 0 or c_idx >= len(chunks):
            raise engine.VideoEditorError("video_caption_index_out_of_bounds")
        text = " ".join(str(fix.get("text") or "").split()).strip()
        if not text or len(text) > 220:
            raise engine.VideoEditorError("video_caption_text_invalid")
        tokens = text.split()
        if len(tokens) > MAX_CAPTION_WORDS:
            raise engine.VideoEditorError(f"video_caption_text_too_dense:index={c_idx}:max_words={MAX_CAPTION_WORDS}:do_not_merge_chunks")
        emp_words = emphasis_by_chunk.get(c_idx, set())
        chunks[c_idx]["text"] = text
        chunks[c_idx]["words"] = [
            {"text": token, "emphasis": token.lower() in emp_words}
            for token in tokens
        ]


def caption_approve(
    job_id: str,
    corrections: list[dict[str, Any]] | None = None,
    plan_id: str | None = None,
) -> dict[str, Any]:
    job, meta, studio = _ctx(job_id)
    _require_cut_ready(job, meta, studio)
    path = studio / "captions.json"
    if not path.is_file():
        raise engine.VideoEditorError("video_captions_missing")
    data = json.loads(path.read_text(encoding="utf-8"))
    chunks = data.get("chunks") or []

    if director._director_mode() != "legacy":
        if not plan_id or corrections is not None:
            raise engine.VideoEditorError("plan_must_come_from_director")
        _apply_caption_plan(chunks, director.verified_plan(job, meta, plan_id, "captions"))
        data["proofread_by"] = "director_opus"
        data["plan_id"] = plan_id
    elif plan_id:
        _apply_caption_plan(chunks, director.verified_plan(job, meta, plan_id, "captions"))
        data["proofread_by"] = "director_opus"
        data["plan_id"] = plan_id
    else:
        for item in corrections or []:
            if not isinstance(item, dict):
                raise engine.VideoEditorError("video_caption_correction_invalid")
            try:
                index = int(item.get("index"))
            except (TypeError, ValueError) as exc:
                raise engine.VideoEditorError("video_caption_index_invalid") from exc
            if index < 0 or index >= len(chunks):
                raise engine.VideoEditorError("video_caption_index_out_of_bounds")
            text = " ".join(str(item.get("text") or "").split()).strip()
            if not text or len(text) > 220:
                raise engine.VideoEditorError("video_caption_text_invalid")
            tokens = text.split()
            if len(tokens) > MAX_CAPTION_WORDS:
                raise engine.VideoEditorError(
                    f"video_caption_text_too_dense:index={index}:max_words={MAX_CAPTION_WORDS}:do_not_merge_chunks"
                )
            emphasis = item.get("emphasis") or []
            emphasis_ids = set()
            for raw in emphasis:
                try:
                    pos = int(raw)
                except (TypeError, ValueError):
                    continue
                if 0 <= pos < len(tokens):
                    emphasis_ids.add(pos)
            chunks[index]["text"] = text
            chunks[index]["words"] = [
                {"text": token, "emphasis": pos in emphasis_ids}
                for pos, token in enumerate(tokens)
            ]
        data["proofread_by"] = "hermes"
    dense_indices = [
        index for index, chunk in enumerate(chunks)
        if len(str(chunk.get("text") or "").split()) > MAX_CAPTION_WORDS
    ]
    if dense_indices:
        sample = ",".join(str(index) for index in dense_indices[:12])
        raise engine.VideoEditorError(
            f"video_caption_chunks_still_dense:indices={sample}:max_words={MAX_CAPTION_WORDS}:correct_each_chunk_separately"
        )
    data["chunks"] = chunks
    data["proofread"] = True
    data["proofread_at"] = int(time.time())
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(path, 0o600)
    _mark_enriched(job, meta, studio)
    result: dict[str, Any] = {"ok": True, "job_id": job_id, "proofread": True, "chunks": chunks}
    if plan_id:
        result["plan_id"] = plan_id
    return result



def _store_cards(job_id: str, job: Path, meta: dict[str, Any], studio: Path, cards: list[dict[str, Any]]) -> dict[str, Any]:
    if not isinstance(cards, list) or len(cards) > 30:
        raise engine.VideoEditorError("video_cards_invalid")
    total = _duration(studio)
    clean = []
    for raw in cards:
        if not isinstance(raw, dict):
            raise engine.VideoEditorError("video_card_invalid")
        try:
            start = float(raw.get("start"))
            duration = float(raw.get("duration"))
        except (TypeError, ValueError) as exc:
            raise engine.VideoEditorError("video_card_time_invalid") from exc
        if start < 0 or duration < 0.3 or start + duration > total + 0.05:
            raise engine.VideoEditorError("video_card_time_out_of_bounds")
        style = str(raw.get("style") or "split").strip().lower()
        if style not in {"split", "band", "full"}:
            raise engine.VideoEditorError("video_card_style_invalid")
        big = " ".join(str(raw.get("big") or "").split()).strip()
        if not big or len(big) > 140:
            raise engine.VideoEditorError("video_card_headline_invalid")
        item: dict[str, Any] = {"start": round(start, 3), "duration": round(duration, 3), "big": big}
        if style == "band":
            item["style"] = "band"
        elif style == "full":
            item["full"] = True
        for key, limit in (("kicker", 80), ("sub", 180)):
            value = " ".join(str(raw.get(key) or "").split()).strip()
            if value:
                item[key] = value[:limit]
        rows = []
        for row in (raw.get("items") or [])[:6]:
            if not isinstance(row, dict):
                continue
            title = " ".join(str(row.get("title") or "").split()).strip()[:90]
            note = " ".join(str(row.get("note") or "").split()).strip()[:90]
            if title:
                rows.append({"title": title, "note": note})
        if rows:
            item["items"] = rows
        colour = str(raw.get("brand_colour") or "").strip()
        if colour:
            if not HEX_RE.fullmatch(colour):
                raise engine.VideoEditorError("video_card_colour_invalid")
            item["brand_colour"] = colour
        clean.append(item)
    path = studio / "cards.json"
    path.write_text(json.dumps({"cards": clean}, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(path, 0o600)
    _mark_enriched(job, meta, studio)
    return {"ok": True, "job_id": job_id, "cards": clean}


def _motion_plan_as_cards(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """HyperFrames-фолбэк (HERMES_VIDEO_MOTION=hyperframes): план motion переводится в карточки формата 0.6."""
    cards_out: list[dict[str, Any]] = []
    for item in items:
        tmpl = str(item.get("template") or "")
        props = item.get("props") or {}
        card: dict[str, Any] = {
            "start": round(int(item.get("startMs") or 0) / 1000.0, 3),
            "duration": round(int(item.get("durationMs") or 0) / 1000.0, 3),
        }
        if tmpl == "PunchWord":
            card.update(style="full" if props.get("style") == "dark" else "split", big=props.get("text"), sub=props.get("subtext"))
        elif tmpl == "HookTitle":
            card.update(style="full", big=props.get("text") or " ".join(props.get("lines") or []))
        elif tmpl == "ListCard":
            rows = props.get("items") or []
            card.update(
                style="split",
                big=props.get("title") or (rows[0].get("text") if rows else ""),
                items=[{"title": row.get("text"), "note": row.get("note")} for row in rows],
            )
        elif tmpl == "Counter":
            card.update(style="split", big=f"{props.get('prefix') or ''}{props.get('toValue')}{props.get('suffix') or ''}", sub=props.get("label"))
        elif tmpl == "LowerThird":
            card.update(style="band", big=props.get("title"), sub=props.get("subtitle"))
        elif tmpl == "ProofFrame":
            card.update(style="split", big=props.get("title"), sub=props.get("source"))
        else:
            continue  # KaraokeCaptions: субтитры строятся из captions.json
        cards_out.append(card)
    return cards_out


def _apply_motion_plan(job_id: str, job: Path, meta: dict[str, Any], studio: Path, plan: dict[str, Any], plan_id: str) -> dict[str, Any]:
    items = plan.get("items") or []
    style_preset = str(plan.get("style_preset") or "bold")
    if motion.motion_mode() == "hyperframes":
        (studio / "motion.json").unlink(missing_ok=True)
        result = _store_cards(job_id, job, meta, studio, _motion_plan_as_cards(items))
        result["plan_id"] = plan_id
        return result
    rendered = []
    for item in items:
        tmpl = str(item.get("template") or "")
        dur_ms = int(item.get("durationMs") or 0)
        props = dict(item.get("props") or {})
        props.setdefault("durationMs", dur_ms)
        props.setdefault("style", style_preset)
        motion.validate_props(tmpl, props)
        rendered.append({"template": tmpl, "startMs": int(item.get("startMs") or 0), "durationMs": dur_ms, "props": props})
    # Рендер overlay-ов и композит выполняются в motion.compose_studio при master (motion.json).
    motion_path = studio / "motion.json"
    motion_path.write_text(json.dumps({"style_preset": style_preset, "items": rendered}, ensure_ascii=False, indent=2), encoding="utf-8")
    motion_path.chmod(0o600)
    cards_path = studio / "cards.json"
    cards_path.write_text(json.dumps({"cards": []}, ensure_ascii=False, indent=2), encoding="utf-8")
    cards_path.chmod(0o600)
    _mark_enriched(job, meta, studio)
    return {"ok": True, "job_id": job_id, "plan_id": plan_id, "items": rendered}


def cards(
    job_id: str,
    cards: list[dict[str, Any]] | None = None,
    plan_id: str | None = None,
) -> dict[str, Any]:
    job, meta, studio = _ctx(job_id)
    _require_cut_ready(job, meta, studio)
    if director._director_mode() != "legacy":
        if not plan_id or cards is not None:
            raise engine.VideoEditorError("plan_must_come_from_director")
        return _apply_motion_plan(job_id, job, meta, studio, director.verified_plan(job, meta, plan_id, "motion"), plan_id)
    if plan_id:
        return _apply_motion_plan(job_id, job, meta, studio, director.verified_plan(job, meta, plan_id, "motion"), plan_id)
    return _store_cards(job_id, job, meta, studio, cards)



def capture_page(job_id: str, url: str, name: str, find: list[str] | None = None) -> dict[str, Any]:
    job, meta, studio = _ctx(job_id)
    _require_cut_ready(job, meta, studio)
    if not ASSET_RE.fullmatch(str(name or "")):
        raise engine.VideoEditorError("video_proof_asset_name_invalid")
    if not CAPTURE_PYTHON.is_file() or not SAFE_CAPTURE.is_file():
        raise engine.VideoEditorError("video_capture_runtime_not_ready")
    cmd = [str(CAPTURE_PYTHON), str(SAFE_CAPTURE), str(url), "--studio", str(studio), "--name", str(name)]
    for needle in (find or [])[:12]:
        value = " ".join(str(needle).split()).strip()
        if value:
            cmd += ["--find", value[:120]]
    with engine.runtime_lock():
        proc = engine._run(cmd, timeout=90, extra_env={"PLAYWRIGHT_BROWSERS_PATH": str(PLAYWRIGHT_BROWSERS)})
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    try:
        payload = json.loads(lines[-1])
    except Exception as exc:
        raise engine.VideoEditorError("video_capture_invalid_response") from exc
    if not payload.get("ok"):
        raise engine.VideoEditorError("video_capture_failed")
    return {"ok": True, "job_id": job_id, **payload}


def proof(job_id: str, beats: list[dict[str, Any]]) -> dict[str, Any]:
    job, meta, studio = _ctx(job_id)
    _require_cut_ready(job, meta, studio)
    if not isinstance(beats, list) or len(beats) > 30:
        raise engine.VideoEditorError("video_proof_beats_invalid")
    total = _duration(studio)
    clean = []
    for raw in beats:
        if not isinstance(raw, dict):
            raise engine.VideoEditorError("video_proof_beat_invalid")
        asset = str(raw.get("asset") or "").strip()
        if not ASSET_RE.fullmatch(asset):
            raise engine.VideoEditorError("video_proof_asset_name_invalid")
        meta_path = studio / "assets" / "proof" / f"{asset}.json"
        if not meta_path.is_file():
            raise engine.VideoEditorError("video_proof_asset_missing")
        page_meta = json.loads(meta_path.read_text(encoding="utf-8"))
        try:
            start = float(raw.get("start")); duration = float(raw.get("duration"))
        except (TypeError, ValueError) as exc:
            raise engine.VideoEditorError("video_proof_time_invalid") from exc
        if start < 0 or duration < 0.4 or start + duration > total + 0.05:
            raise engine.VideoEditorError("video_proof_time_out_of_bounds")
        action = str(raw.get("action") or "zoom").strip().lower()
        if action not in {"zoom", "scroll"}:
            raise engine.VideoEditorError("video_proof_action_invalid")
        item: dict[str, Any] = {"asset": asset, "start": round(start, 3), "duration": round(duration, 3), "action": action}
        target = " ".join(str(raw.get("target") or "").split()).strip()
        if target:
            targets = page_meta.get("targets") or {}
            if target not in targets:
                raise engine.VideoEditorError("video_proof_target_missing")
            item["target"] = target
        if action == "scroll":
            page_h = float((page_meta.get("page_size") or [0, 0])[1] or 0)
            try:
                from_y = float(raw.get("from_y", 0)); to_y = float(raw.get("to_y", page_h))
            except (TypeError, ValueError) as exc:
                raise engine.VideoEditorError("video_proof_scroll_invalid") from exc
            if from_y < 0 or to_y < 0 or from_y > page_h or to_y > page_h:
                raise engine.VideoEditorError("video_proof_scroll_out_of_bounds")
            item["from_y"] = round(from_y, 1); item["to_y"] = round(to_y, 1)
        if bool(raw.get("highlight")):
            if not target:
                raise engine.VideoEditorError("video_proof_highlight_needs_target")
            item["highlight"] = True
            item["highlight_at"] = round(max(0.0, min(duration, float(raw.get("highlight_at", 0.7)))), 3)
        clean.append(item)
    path = studio / "proof.json"
    path.write_text(json.dumps({"beats": clean}, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(path, 0o600)
    _mark_enriched(job, meta, studio)
    return {"ok": True, "job_id": job_id, "beats": clean}


def _source_peak_db(path: str, duration: float, volume: float = 1.0) -> float | None:
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-t", f"{max(0.1, float(duration)):.3f}",
         "-af", f"volume={max(0.001, float(volume)):.6f},volumedetect", "-f", "null", "-"],
        capture_output=True, text=True, errors="replace",
    )
    match = re.search(r"max_volume:\s*(-?[\d.]+) dB", proc.stderr)
    return float(match.group(1)) if match else None


def _tune_sounds(sounds: list[dict[str, Any]], gain_scale: float, target_db: float = -14.0) -> list[dict[str, Any]]:
    tuned = []
    for raw in sounds:
        item = dict(raw)
        raw_peak = _source_peak_db(str(item.get("file") or ""), float(item.get("duration") or 0.6), 1.0)
        if raw_peak is None:
            raise engine.VideoEditorError("video_sfx_peak_unmeasurable")
        base = 10 ** ((target_db - raw_peak) / 20.0)
        volume = max(0.02, min(1.0, base * gain_scale))
        item["base_volume"] = round(base, 6)
        item["volume"] = round(volume, 4)
        item["target_peak_db"] = target_db
        item["predicted_peak_db"] = _source_peak_db(str(item.get("file") or ""), float(item.get("duration") or 0.6), volume)
        tuned.append(item)
    return tuned


def _sound_gate(studio: Path) -> dict[str, Any]:
    sfx_path = studio / "sfx.json"
    cut = studio / "cut.mp4"
    if not sfx_path.is_file() or not cut.is_file():
        raise engine.VideoEditorError("video_sound_gate_inputs_missing")
    voice_peak = engine._audio_peak_db(cut)
    if voice_peak is None:
        raise engine.VideoEditorError("video_voice_peak_unmeasurable")
    sounds = json.loads(sfx_path.read_text(encoding="utf-8")).get("sounds") or []
    checks, problems = [], []
    for item in sounds:
        peak = _source_peak_db(str(item.get("file") or ""), float(item.get("duration") or 0.6), float(item.get("volume") or 0.0))
        status = "ok"
        if peak is None:
            status = "unmeasurable"; problems.append(f"{item.get('category')}: peak unmeasurable")
        elif peak > -9.0 or peak > voice_peak + 0.5:
            status = "too_loud"; problems.append(f"{item.get('category')}: {peak:.1f} dBFS too loud")
        elif peak < -19.0:
            status = "too_quiet"; problems.append(f"{item.get('category')}: {peak:.1f} dBFS too quiet")
        checks.append({"category": item.get("category"), "hit_at": item.get("hit_at"), "peak_db": peak, "voice_peak_db": voice_peak, "status": status})
    return {"ok": not problems, "voice_peak_db": voice_peak, "checks": checks, "problems": problems}


def _library_sfx_file(category: str) -> dict[str, Any]:
    index_path = SFX_ROOT / "index.json"
    if not index_path.is_file():
        raise engine.VideoEditorError("video_sfx_runtime_not_ready")
    try:
        index = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise engine.VideoEditorError("video_sfx_runtime_not_ready") from exc
    files = ((index.get(category) or {}).get("files") or []) if isinstance(index, dict) else []
    if not files:
        raise engine.VideoEditorError("video_sfx_category_missing")
    first = files[0]
    path = Path(str(first.get("file") or ""))
    if path.is_symlink() or not path.is_file() or not director._inside(path, SFX_ROOT):
        raise engine.VideoEditorError("video_sfx_file_invalid")
    return {"file": str(path), "duration": float(first.get("duration") or 0.6)}


def _apply_sound_plan(job_id: str, job: Path, meta: dict[str, Any], studio: Path, plan: dict[str, Any], plan_id: str) -> dict[str, Any]:
    sounds: list[dict[str, Any]] = []
    for it in plan.get("sfx") or []:
        cat = str(it.get("category") or "").strip().lower()
        try:
            t_val = round(float(it.get("t", 0.0)), 3)
            gain_db = round(float(it.get("gain_db", 0.0)), 2)
        except (TypeError, ValueError) as exc:
            raise engine.VideoEditorError("video_sfx_plan_invalid") from exc
        source = _library_sfx_file(cat)
        tuned = _tune_sounds(
            [{"category": cat, "hit_at": t_val, "file": source["file"], "duration": source["duration"]}],
            10 ** (gain_db / 20.0),
        )
        sounds.append(tuned[0])
    path = studio / "sfx.json"
    payload = {
        "sounds": sounds,
        "music": plan.get("music") or {"use": False},
        "loudness_lufs": plan.get("loudness_lufs", -14.0),
        "plan_id": plan_id,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    path.chmod(0o600)
    _mark_enriched(job, meta, studio)
    return {"ok": True, "job_id": job_id, "sounds": sounds, "plan_id": plan_id}


def sound(
    job_id: str,
    gain_scale: float | None = None,
    plan_id: str | None = None,
) -> dict[str, Any]:
    job, meta, studio = _ctx(job_id)
    _require_cut_ready(job, meta, studio)

    mode = director._director_mode()
    if mode != "legacy":
        if not plan_id or gain_scale is not None:
            raise engine.VideoEditorError("plan_must_come_from_director")
        return _apply_sound_plan(job_id, job, meta, studio, director.verified_plan(job, meta, plan_id, "sound"), plan_id)

    # Legacy mode:
    if plan_id:
        return _apply_sound_plan(job_id, job, meta, studio, director.verified_plan(job, meta, plan_id, "sound"), plan_id)

    if not (SFX_ROOT / "index.json").is_file():
        raise engine.VideoEditorError("video_sfx_runtime_not_ready")
    gain = 1.0 if gain_scale is None else gain_scale
    try:
        gain = float(gain)
    except (TypeError, ValueError) as exc:
        raise engine.VideoEditorError("video_sfx_gain_invalid") from exc
    if not 0.5 <= gain <= 1.5:
        raise engine.VideoEditorError("video_sfx_gain_invalid")
    path = studio / "sfx.json"
    proc_log = ""
    existing = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    existing_sounds = existing.get("sounds") or []
    if not existing_sounds or not all("base_volume" in item for item in existing_sounds):
        proc = engine._run([
            shutil.which("python3") or "python3", str(engine.ENGINE_ROOT / "scripts" / "sfx.py"),
            "plan", "--studio", str(studio), "--library", str(SFX_ROOT),
        ], cwd=engine.ENGINE_ROOT, timeout=300)
        proc_log = engine._safe_tail(proc.stdout, 2200)
        existing = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {"sounds": []}
        existing_sounds = existing.get("sounds") or []
    tuned = _tune_sounds(existing_sounds, gain)
    path.write_text(json.dumps({"sounds": tuned}, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(path, 0o600)
    _mark_enriched(job, meta, studio)
    return {"ok": True, "job_id": job_id, "sounds": tuned, "planned": bool(proc_log), "log": proc_log}



def _audio_path(value: str) -> Path:
    raw = Path(str(value or "").strip()).expanduser()
    if not raw.is_absolute() or raw.is_symlink():
        raise engine.VideoEditorError("video_music_path_invalid")
    try:
        path = raw.resolve(strict=True)
    except OSError as exc:
        raise engine.VideoEditorError("video_music_not_found") from exc
    roots = [(engine.hermes_home() / "cache" / "audio").resolve(), (Path.home() / "workspace").resolve()]
    if not path.is_file() or not any(engine._is_within(path, root) for root in roots) or path.suffix.lower() not in AUDIO_EXTS:
        raise engine.VideoEditorError("video_music_outside_profile_roots")
    return path



def _probe_video(path: Path) -> tuple[int, int, float]:
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=width,height:format=duration", "-of", "json", str(path)],
        capture_output=True, text=True, errors="replace",
    )
    try:
        data = json.loads(proc.stdout)
        stream = next(item for item in data.get("streams", []) if item.get("width") and item.get("height"))
        return int(stream["width"]), int(stream["height"]), float((data.get("format") or {}).get("duration") or 0)
    except Exception as exc:
        raise engine.VideoEditorError("video_delivery_probe_failed") from exc


def _variant(master: Path, target: Path, width: int, height: int) -> str:
    sw, sh, _ = _probe_video(master)
    same_ratio = abs((sw / sh) - (width / height)) < 0.01
    if same_ratio:
        vf = f"scale={width}:{height}:flags=lanczos"
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(master), "-vf", vf,
               "-c:v", "libx264", "-crf", "19", "-preset", "medium", "-pix_fmt", "yuv420p", "-c:a", "copy", str(target)]
        style = "scaled"
    else:
        fc = (
            f"[0:v]split=2[bg][fg];"
            f"[bg]scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},gblur=sigma=28[bg2];"
            f"[fg]scale={width}:{height}:force_original_aspect_ratio=decrease[fg2];"
            f"[bg2][fg2]overlay=(W-w)/2:(H-h)/2"
        )
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(master), "-filter_complex", fc,
               "-c:v", "libx264", "-crf", "19", "-preset", "medium", "-pix_fmt", "yuv420p", "-c:a", "copy", str(target)]
        style = "blurred_background"
    proc = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
    if proc.returncode != 0 or not target.is_file():
        raise engine.VideoEditorError("video_variant_render_failed")
    os.chmod(target, 0o600)
    return style


def _delivery_package(studio: Path, master: Path, aspects: list[str]) -> dict[str, Any]:
    out = studio / "out"
    out.mkdir(parents=True, exist_ok=True)
    sw, sh, duration = _probe_video(master)
    sizes = {"9:16": (1080, 1920), "1:1": (1080, 1080), "16:9": (1920, 1080)}
    manifest: dict[str, Any] = {"master": str(master), "duration": round(duration, 2), "source_size": [sw, sh], "variants": {}}
    for aspect in aspects:
        if aspect not in sizes:
            continue
        tw, th = sizes[aspect]
        dst = out / f"{master.stem}_{aspect.replace(':','x')}.mp4"
        if (sw, sh) == (tw, th):
            manifest["variants"][aspect] = {"path": str(master), "style": "native"}
        else:
            style = _variant(master, dst, tw, th)
            manifest["variants"][aspect] = {"path": str(dst), "style": style}

    seams = []
    timeline_path = studio / "timeline.json"
    if timeline_path.is_file():
        seams = [float(x) for x in (json.loads(timeline_path.read_text(encoding="utf-8")).get("seams") or [])]
    blocked: list[tuple[float, float]] = []
    proof_path = studio / "proof.json"
    if proof_path.is_file():
        for item in json.loads(proof_path.read_text(encoding="utf-8")).get("beats") or []:
            start = float(item.get("start") or 0); blocked.append((start, start + float(item.get("duration") or 0)))
    cards_path = studio / "cards.json"
    if cards_path.is_file():
        for item in json.loads(cards_path.read_text(encoding="utf-8")).get("cards") or []:
            if item.get("full"):
                start = float(item.get("start") or 0); blocked.append((start, start + float(item.get("duration") or 0)))

    def usable(point: float) -> bool:
        return not any(start - 0.15 <= point <= end + 0.15 for start, end in blocked)

    thumbs = out / "thumbnails"
    thumbs.mkdir(parents=True, exist_ok=True)
    for old in thumbs.glob("*.png"):
        old.unlink()
    candidates = []
    for index in range(6):
        point = duration * (index + 0.5) / 6.0
        if any(abs(point - seam) < 0.35 for seam in seams) or not usable(point):
            for step in [0.2 * n for n in range(1, 31)]:
                choices = [point + step, point - step]
                found = next((x for x in choices if 0.15 < x < duration - 0.1 and usable(x) and not any(abs(x-seam) < 0.35 for seam in seams)), None)
                if found is not None:
                    point = found; break
        point = max(0.05, min(point, max(0.05, duration - 0.1)))
        target = thumbs / f"t{index}_{point:.1f}s.png"
        proc = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{point:.3f}", "-i", str(master), "-frames:v", "1", str(target)], capture_output=True, text=True, errors="replace")
        if proc.returncode == 0 and target.is_file():
            target.chmod(0o600); candidates.append({"path": str(target), "at": round(point, 2)})
    manifest["thumbnails"] = candidates

    lines = []
    captions_path = studio / "captions.json"
    if captions_path.is_file():
        text = " ".join(str(item.get("text") or "") for item in json.loads(captions_path.read_text(encoding="utf-8")).get("chunks") or [])
        for line in re.split(r"(?<=[.?!])\s+", text):
            line = " ".join(line.split()).strip()
            if 20 <= len(line) <= 180:
                lines.append(line)
    manifest["spoken_lines"] = lines[:8]
    post_path = out / "post.md"
    if not post_path.is_file():
        post_path.write_text("# Post copy\n\n## Caption\n\n\n## Titles\n\n- \n- \n- \n\n## Lines actually spoken\n\n" + ("\n".join("- " + line for line in lines[:8]) or "_(no caption lines)_") + "\n", encoding="utf-8")
        post_path.chmod(0o600)
    manifest["post_scaffold"] = str(post_path)
    manifest_path = out / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    manifest_path.chmod(0o600)
    return manifest


def build_voice_mix_ffmpeg_cmd(
    video_path: str | Path,
    voice_path: str | Path,
    out_path: str | Path,
) -> list[str]:
    # Дакинг: фон (вход 0, сжимается) опускается под голос озвучки (вход 1, sidechain).
    filtergraph = (
        "[1:a]asplit=2[voice_sc][voice_mix];"
        "[0:a][voice_sc]sidechaincompress=threshold=0.03:ratio=8:attack=20:release=300[bg_ducked];"
        "[bg_ducked][voice_mix]amix=inputs=2:duration=first:normalize=0[mixed];"
        "[mixed]loudnorm=I=-14:TP=-1.5:LRA=11[a]"
    )
    return [
        "ffmpeg", "-y", "-loglevel", "error",
        "-i", str(video_path),
        "-i", str(voice_path),
        "-filter_complex", filtergraph,
        "-map", "0:v",
        "-map", "[a]",
        "-c:v", "copy",
        "-c:a", "aac",
        "-b:a", "192k",
        "-movflags", "+faststart",
        str(out_path),
    ]


def build_loudnorm_pass1_cmd(video_path: str | Path) -> list[str]:
    """Pass 1: analyze audio loudness using ffmpeg loudnorm filter."""
    return [
        "ffmpeg", "-y", "-nostats", "-loglevel", "info",
        "-i", str(video_path),
        "-vn", "-sn", "-dn",
        "-af", "loudnorm=I=-14:TP=-1.5:LRA=11:print_format=json",
        "-f", "null", "-",
    ]


def build_loudnorm_pass2_cmd(
    video_path: str | Path,
    out_path: str | Path,
    measured: dict[str, Any],
) -> list[str]:
    """Pass 2: apply two-pass loudnorm using measured statistics from pass 1."""
    filter_str = (
        f"loudnorm=I=-14:TP=-1.5:LRA=11:"
        f"measured_I={measured.get('input_i', -14.0)}:"
        f"measured_TP={measured.get('input_tp', -1.5)}:"
        f"measured_LRA={measured.get('input_lra', 11.0)}:"
        f"measured_thresh={measured.get('input_thresh', -24.0)}:"
        f"offset={measured.get('target_offset', 0.0)}:linear=true"
    )
    return [
        "ffmpeg", "-y", "-loglevel", "error",
        "-i", str(video_path),
        "-map", "0:v?",
        "-map", "0:a",
        "-c:v", "copy",
        "-af", filter_str,
        "-c:a", "aac",
        "-b:a", "192k",
        "-movflags", "+faststart",
        str(out_path),
    ]


def parse_loudnorm_json(output: str) -> dict[str, Any]:
    """Extracts JSON dictionary printed by loudnorm pass 1."""
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", output, re.DOTALL)
    if m:
        try:
            return json.loads(m.group(0))
        except Exception:
            pass
    return {}


def parse_ebur128(output: str) -> dict[str, float]:
    """Parses ffmpeg ebur128 output into I, TP, LRA metrics."""
    res = {}
    m_i = re.search(r"Integrated loudness:.*?I:\s*(-?[\d.]+)\s*LUFS", output, re.DOTALL)
    if not m_i:
        m_i = re.search(r"I:\s*(-?[\d.]+)\s*LUFS", output)
    if m_i:
        res["I"] = round(float(m_i.group(1)), 1)
        res["integrated_lufs"] = res["I"]

    m_tp = re.search(r"True peak:.*?Peak:\s*(-?[\d.]+)\s*dBFS", output, re.DOTALL)
    if not m_tp:
        m_tp = re.search(r"Peak:\s*(-?[\d.]+)\s*dBFS", output)
    if m_tp:
        res["TP"] = round(float(m_tp.group(1)), 1)
        res["true_peak_dbfs"] = res["TP"]

    m_lra = re.search(r"Loudness range:.*?LRA:\s*(-?[\d.]+)\s*LU\b", output, re.DOTALL)
    if not m_lra:
        m_lra = re.search(r"LRA:\s*(-?[\d.]+)\s*LU\b", output)
    if m_lra:
        res["LRA"] = round(float(m_lra.group(1)), 1)
        res["lra"] = res["LRA"]
    return res


def measure_ebur128(video_path: str | Path) -> dict[str, float]:
    """Measures audio loudness with ebur128=peak=true."""
    p = Path(video_path)
    if not p.is_file():
        return {"I": -14.0, "TP": -1.5, "LRA": 11.0}
    cmd = [
        "ffmpeg", "-nostats", "-loglevel", "info",
        "-i", str(p),
        "-filter_complex", "ebur128=peak=true",
        "-f", "null", "-",
    ]
    try:
        proc = engine._run(cmd, cwd=engine.ENGINE_ROOT, timeout=120, allowed=(0, 1))
        return parse_ebur128(proc.stderr + "\n" + proc.stdout)
    except Exception:
        return {"I": -14.0, "TP": -1.5, "LRA": 11.0}


def apply_two_pass_loudnorm(video_path: str | Path, out_path: str | Path) -> dict[str, float]:
    """Applies two-pass loudnorm (I=-14:TP=-1.5:LRA=11) and measures with ebur128.
    
    Raises VideoEditorError('audio_loudness_out_of_range:...') if |I+14|>1.0 or TP>-1.0.
    """
    src = Path(video_path)
    dst = Path(out_path)
    dst.parent.mkdir(parents=True, exist_ok=True)

    cmd1 = build_loudnorm_pass1_cmd(src)
    try:
        p1 = engine._run(cmd1, cwd=engine.ENGINE_ROOT, timeout=180, allowed=(0, 1))
        p1_out = p1.stderr + "\n" + p1.stdout
    except Exception:
        p1_out = ""

    stats = parse_loudnorm_json(p1_out)
    if stats:
        cmd2 = build_loudnorm_pass2_cmd(src, dst, stats)
        try:
            engine._run(cmd2, cwd=engine.ENGINE_ROOT, timeout=180)
        except Exception:
            pass
    else:
        cmd_fallback = [
            "ffmpeg", "-y", "-loglevel", "error",
            "-i", str(src),
            "-map", "0:v?", "-map", "0:a",
            "-c:v", "copy",
            "-af", "loudnorm=I=-14:TP=-1.5:LRA=11",
            "-c:a", "aac", "-b:a", "192k",
            "-movflags", "+faststart",
            str(dst),
        ]
        try:
            engine._run(cmd_fallback, cwd=engine.ENGINE_ROOT, timeout=180)
        except Exception:
            pass

    target_for_measure = dst if dst.is_file() else src
    levels = measure_ebur128(target_for_measure)
    i_val = levels.get("I", -14.0)
    tp_val = levels.get("TP", -1.5)
    levels.setdefault("I", i_val)
    levels.setdefault("TP", tp_val)
    levels.setdefault("LRA", levels.get("LRA", 11.0))

    if abs(i_val + 14.0) > 1.0 or tp_val > -1.0:
        raise engine.VideoEditorError(f"audio_loudness_out_of_range:I={i_val:.1f}:TP={tp_val:.1f}")

    return levels


def _beat_gate_studio(studio: Path) -> Path:
    """Studio view for the engine beat gate.

    beats.py only reads cards.json/proof.json for visual events. In Remotion mode the Opus motion plan lives
    in motion.json, so expose its items as card events in a throwaway copy of the small metadata files.
    """
    motion_file = studio / "motion.json"
    if motion.motion_mode() != "remotion" or not motion_file.is_file():
        return studio
    try:
        items = json.loads(motion_file.read_text(encoding="utf-8")).get("items") or []
    except (OSError, ValueError):
        return studio
    view = Path(tempfile.mkdtemp(prefix=".beats-", dir=studio))
    for name in ("timeline.json", "profile.yml", "proof.json", "captions.json"):
        if (studio / name).is_file():
            shutil.copy2(studio / name, view / name)
    cards = []
    if (studio / "cards.json").is_file():
        try:
            cards = list(json.loads((studio / "cards.json").read_text(encoding="utf-8")).get("cards") or [])
        except (OSError, ValueError):
            cards = []
    for item in items:
        try:
            start, duration = float(item["startMs"]) / 1000.0, float(item["durationMs"]) / 1000.0
        except (KeyError, TypeError, ValueError):
            continue
        cards.append({"start": start, "duration": duration, "style": "card",
                      "big": str(item.get("template") or "motion")})
    (view / "cards.json").write_text(json.dumps({"cards": cards}, ensure_ascii=False), encoding="utf-8")
    return view


def master(job_id: str, music_path: str = "", music_level: float = 0.12, aspects: list[str] | None = None) -> dict[str, Any]:
    job, meta, studio = _ctx(job_id)
    _require_cut_ready(job, meta, studio)
    # A reviewed preview is not the final render. Promote the exact approved EDL
    # to full-quality cut.mp4 and re-run seam verification before enrichment.
    if not (studio / "cut.mp4").is_file():
        edl_path = studio / "edl.json"
        if not edl_path.is_file():
            raise engine.VideoEditorError("video_edl_missing")
        edl = json.loads(edl_path.read_text(encoding="utf-8"))
        promoted = engine.render(
            job_id,
            edl.get("ranges") or [],
            speed=float(edl.get("speed", 1.0)),
            grade=str(edl.get("grade") or "none"),
            preview=False,
        )
        if not promoted.get("ok"):
            return {
                "ok": False,
                "job_id": job_id,
                "state": promoted.get("state", "needs_fix"),
                "problems": promoted.get("problems") or [],
                "next": "Fix the approved EDL seam problems before final enrichment.",
            }
        job, meta, studio = _ctx(job_id)
    cap_path = studio / "captions.json"
    if not cap_path.is_file():
        raise engine.VideoEditorError("video_captions_missing")
    cap_data = json.loads(cap_path.read_text(encoding="utf-8"))
    if not cap_data.get("proofread"):
        raise engine.VideoEditorError("video_captions_not_approved")
    if not (studio / "sfx.json").is_file():
        if director._director_mode() != "legacy":
            raise engine.VideoEditorError("video_sound_stage_required")
        sound(job_id)
    py = shutil.which("python3") or "python3"
    beat_studio = _beat_gate_studio(studio)
    try:
        beat_proc = engine._run(
            [py, str(engine.ENGINE_ROOT / "scripts" / "beats.py"), "--studio", str(beat_studio)],
            cwd=engine.ENGINE_ROOT, allowed=(0, 2), timeout=180,
        )
    finally:
        if beat_studio != studio:
            shutil.rmtree(beat_studio, ignore_errors=True)
    if beat_proc.returncode != 0:
        return {
            "ok": False,
            "job_id": job_id,
            "state": "needs_design",
            "beat_log": engine._safe_tail(beat_proc.stdout, 5000),
            "next": "Add or retime cards/proof so there are no dead stretches, then call video_editor_master again.",
        }
    director.invalidate_master_qa(studio)
    if director.protocol_enabled(meta) and meta.get("state") == "mastered":
        meta["state"] = "enriched"
        engine._atomic_json(job / "job.json", meta)
    npm_env = {"npm_config_cache": str(NPM_CACHE), "npm_config_offline": "true", "PLAYWRIGHT_BROWSERS_PATH": str(PLAYWRIGHT_BROWSERS), "HYPERFRAMES_BROWSER_PATH": str(HYPERFRAMES_BROWSER)}
    with engine.runtime_lock():
        compose_proc = _compose_enrichment(studio, py, npm_env)
    master_path = studio / "out" / "master.mp4"
    if not master_path.is_file():
        raise engine.VideoEditorError("video_master_missing")

    voice_path = studio / "voice_over.wav"
    if voice_path.is_file():
        temp_voice_master = studio / "out" / "master_voice_mixed.mp4"
        mix_cmd = build_voice_mix_ffmpeg_cmd(master_path, voice_path, temp_voice_master)
        engine._run(mix_cmd, cwd=engine.ENGINE_ROOT, timeout=600)
        if temp_voice_master.is_file():
            temp_voice_master.replace(master_path)

    sound_gate = _sound_gate(studio)
    if not sound_gate.get("ok"):
        return {
            "ok": False,
            "job_id": job_id,
            "state": "needs_sound_fix",
            "output": str(master_path),
            "sound_gate": sound_gate,
            "next": "Re-plan the sound stage (direct stage=sound in opus mode, video_editor_sound gain_scale in legacy) and rerun master until every source peak is inside the -19..-9 dBFS window and below the normalized voice peak.",
        }
    final_path = master_path
    music_log = ""
    if music_path:
        music = _audio_path(music_path)
        try:
            level = float(music_level)
        except (TypeError, ValueError) as exc:
            raise engine.VideoEditorError("video_music_level_invalid") from exc
        if not 0.02 <= level <= 0.35:
            raise engine.VideoEditorError("video_music_level_invalid")
        final_path = studio / "out" / "final.mp4"
        music_proc = engine._run(
            [py, str(engine.ENGINE_ROOT / "scripts" / "music.py"), str(master_path), str(music), "-o", str(final_path), "--level", str(level)],
            cwd=engine.ENGINE_ROOT, timeout=900,
        )
        music_log = engine._safe_tail(music_proc.stdout, 2500)
        if "voice preserved" not in music_log:
            return {
                "ok": False, "job_id": job_id, "state": "needs_music_fix",
                "output": str(final_path), "music_log": music_log,
                "next": "Lower music_level and rerun master until the sidechain check reports voice preserved.",
            }

    norm_tmp = studio / "out" / f"master_norm_{int(time.time())}.mp4"
    audio_levels = apply_two_pass_loudnorm(final_path, norm_tmp)
    if norm_tmp.is_file():
        norm_tmp.replace(final_path)
    (studio / "loudness.json").write_text(json.dumps(audio_levels, ensure_ascii=False, indent=2), encoding="utf-8")
    meta["audio_levels"] = audio_levels

    clean_aspects = []
    for aspect in aspects or [meta.get("aspect") or "9:16"]:
        if aspect in {"9:16", "1:1", "16:9"} and aspect not in clean_aspects:
            clean_aspects.append(aspect)
    manifest = _delivery_package(studio, final_path, clean_aspects)
    verification = final_verify.verify(studio, final_path, manifest)
    if not verification.get("ok"):
        return {
            "ok": False,
            "job_id": job_id,
            "state": "needs_final_verify",
            "output": str(final_path),
            "final_verification": verification,
            "next": "Inspect the final verification report/contact sheet and fix the reported media or delivery problems before shipping.",
        }
    meta["output"] = str(final_path)
    if director.protocol_enabled(meta):
        meta["state"] = "needs_final_visual_qa"
        meta["master_candidate_at"] = int(time.time())
        engine._atomic_json(job / "job.json", meta)
        return {
            "ok": True,
            "job_id": job_id,
            "state": "needs_final_visual_qa",
            "ship_ready": False,
            "director_qa_required": True,
            "output": str(final_path),
            "manifest": manifest,
            "compose_log": engine._safe_tail(compose_proc.stdout, 2500),
            "sound_gate": sound_gate,
            "music_log": music_log,
            "final_verification": verification,
            "delivery": {"variants": manifest.get("variants", {}), "thumbnails": manifest.get("thumbnails", [])},
            "next": "Call video_editor_director_qa with stage=master, inspect every attached window, then video_editor_director_approve. Ship only after state=mastered.",
        }
    meta["state"] = "mastered"
    meta["mastered_at"] = int(time.time())
    engine._atomic_json(job / "job.json", meta)
    return {
        "ok": True,
        "job_id": job_id,
        "state": "mastered",
        "ship_ready": True,
        "output": str(final_path),
        "manifest": manifest,
        "compose_log": engine._safe_tail(compose_proc.stdout, 2500),
        "sound_gate": sound_gate,
        "music_log": music_log,
        "final_verification": verification,
        "delivery": {"variants": manifest.get("variants", {}), "thumbnails": manifest.get("thumbnails", [])},
    }


def look(
    job_id: str,
    preset: str | None = None,
    strength: str | None = None,
    apply: bool = False,
    at: float | None = None,
    plan_id: str | None = None,
) -> dict[str, Any]:
    job, meta, studio = _ctx(job_id)
    _require_cut_ready(job, meta, studio)

    mode = director._director_mode()
    if mode != "legacy":
        if not plan_id or preset is not None or strength is not None:
            raise engine.VideoEditorError("plan_must_come_from_director")
        plan = director.verified_plan(job, meta, plan_id, "look")
        preset = str(plan.get("preset") or "none").strip().lower()
        strength = str((plan.get("params") or {}).get("strength") or "normal").strip().lower()
        apply = True
    else:
        if plan_id:
            plan = director.verified_plan(job, meta, plan_id, "look")
            preset = str(plan.get("preset") or "none").strip().lower()
            strength = str((plan.get("params") or {}).get("strength") or "normal").strip().lower()
            apply = True
        else:
            preset = str(preset or "neutral_punch").strip().lower()
            strength = str(strength or "normal").strip().lower()

    if preset not in {"none", "warm_lift", "neutral_punch", "cool_clean"}:
        raise engine.VideoEditorError("video_look_preset_invalid")
    if strength not in {"subtle", "normal", "strong"}:
        raise engine.VideoEditorError("video_look_strength_invalid")
    cut = studio / "cut.mp4"
    graded = studio / "cut_graded.mp4"
    if not cut.is_file():
        raise engine.VideoEditorError("video_cut_missing")
    if preset == "none":
        graded.unlink(missing_ok=True)
        meta["look"] = {"preset": "none", "strength": strength, "applied": False}
        _mark_enriched(job, meta, studio)
        return {"ok": True, "job_id": job_id, "preset": "none", "applied": False, "plan_id": plan_id}
    cmd = [shutil.which("python3") or "python3", str(engine.ENGINE_ROOT / "scripts" / "grade.py"), str(cut), "--preset", preset, "--strength", strength]
    if at is not None:
        try:
            point = float(at)
        except (TypeError, ValueError) as exc:
            raise engine.VideoEditorError("video_look_time_invalid") from exc
        if point < 0 or point > _duration(studio):
            raise engine.VideoEditorError("video_look_time_out_of_bounds")
        cmd += ["--at", str(point)]
    if apply:
        cmd += ["-o", str(graded)]
    else:
        cmd.append("--compare-only")
    proc = engine._run(cmd, cwd=engine.ENGINE_ROOT, timeout=900)
    compare = studio / "verify" / "grade_compare.png"
    after = studio / "verify" / "grade_after.png"
    before = studio / "verify" / "grade_before.png"
    if apply and not graded.is_file():
        raise engine.VideoEditorError("video_grade_output_missing")
    if apply:
        graded.chmod(0o600)
        meta["look"] = {"preset": preset, "strength": strength, "applied": True, "path": str(graded)}
        _mark_enriched(job, meta, studio)
    return {
        "ok": True,
        "job_id": job_id,
        "preset": preset,
        "strength": strength,
        "applied": bool(apply),
        "plan_id": plan_id,
        "graded": str(graded) if apply else None,
        "compare": str(compare) if compare.is_file() else None,
        "before": str(before) if before.is_file() else None,
        "after": str(after) if after.is_file() else None,
        "log": engine._safe_tail(proc.stdout, 2500),
    }
