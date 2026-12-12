from __future__ import annotations

import difflib
import json
import logging
import os
from pathlib import Path
import re
from typing import Any

from . import asr_client, director, engine, voice_client

logger = logging.getLogger("video_editor.voice")

VOICE_SCHEMA = {
    "name": "video_editor_voice",
    "description": "Synthesize voice speech using ElevenLabs v4 Turbo with character-level alignment and Whisper verification. For a video job in opus mode pass only plan_id from video_editor_direct(stage='voice'): the plan segments are synthesized and placed on the timeline. Without a video job, text makes a standalone voice reply.",
    "parameters": {
        "type": "object",
        "properties": {
            "job_id": {"type": "string", "description": "Job identifier."},
            "plan_id": {"type": "string", "description": "Plan ID from video_editor_direct stage=voice (required for video jobs in opus mode)."},
            "text": {
                "type": "string",
                "minLength": 1,
                "maxLength": 2500,
                "description": "Text for a standalone voice reply (not for video jobs). Can include English emotional tags like [laughs], [whispers], [excited], [serious], [warm]. SSML tags will be stripped.",
            },
            "voice": {
                "type": "string",
                "description": "Voice ID from catalog. Defaults to Nikolay (3EuKHIEZbSzrHGNmdYsx).",
            },
            "delivery": {
                "type": "string",
                "enum": ["lively", "even"],
                "default": "even",
                "description": "Voice delivery style: lively (stability 0.25) or even (stability 0.55).",
            },
            "verify": {
                "type": "boolean",
                "default": True,
                "description": "Whether to verify synthesized audio with Whisper ASR against input text.",
            },
        },
        "required": ["job_id"],
    },
}

VOICES_SCHEMA = {
    "name": "video_editor_voices",
    "description": "List curated professional voices allowed for speech synthesis.",
    "parameters": {
        "type": "object",
        "properties": {},
    },
}

_HERE = Path(__file__).resolve().parent
# installed: <plugin>/director/voices.json; dev tree: <module>/director/voices.json
CATALOG_PATH = next((p for p in (_HERE / "director_assets" / "voices.json", _HERE.parent / "director" / "voices.json") if p.is_file()), _HERE / "director_assets" / "voices.json")
DEFAULT_VOICE_ID = "3EuKHIEZbSzrHGNmdYsx"


def list_voices(args: dict[str, Any] | None = None) -> dict[str, Any]:
    catalog_file = Path(os.getenv("VEKTOR_VIDEO_VOICES_FILE", str(CATALOG_PATH)))
    if not catalog_file.is_file():
        return {"ok": False, "error": "catalog_missing", "voices": []}
    try:
        raw_catalog = json.loads(catalog_file.read_text(encoding="utf-8"))
        items = raw_catalog if isinstance(raw_catalog, list) else raw_catalog.get("voices", [])
        clean = []
        for item in items:
            if not isinstance(item, dict) or "id" not in item:
                continue
            clean.append({
                "id": str(item["id"]),
                "name": str(item.get("name", "")),
                "lang": str(item.get("lang", "ru")),
                "gender": str(item.get("gender", "")),
                "style": str(item.get("style", "")),
                "default_stability": float(item.get("default_stability", 0.55)),
            })
        return {
            "ok": True,
            "default": DEFAULT_VOICE_ID,
            "voices": clean,
        }
    except Exception as exc:
        return {"ok": False, "error": f"catalog_read_failed:{exc}", "voices": []}


def _strip_audio_tags(text: str) -> str:
    return re.sub(r"\[[a-zA-Z0-9_\s-]+\]", "", text)


def _normalize_words(text: str) -> list[str]:
    cleaned = re.sub(r"[^\w\s]", " ", text.lower(), flags=re.UNICODE)
    return [w for w in cleaned.split() if w]


def verify_transcription(
    original_text: str,
    transcribed_text: str,
) -> tuple[float, list[str]]:
    orig_clean = _strip_audio_tags(original_text)
    orig_words = _normalize_words(orig_clean)
    asr_words = _normalize_words(transcribed_text)

    if not orig_words and not asr_words:
        return 1.0, []
    if not orig_words or not asr_words:
        return 0.0, [f"+ {w}" for w in asr_words] + [f"- {w}" for w in orig_words]

    matcher = difflib.SequenceMatcher(None, orig_words, asr_words)
    ratio = round(matcher.ratio(), 3)
    diff = [op for op in difflib.ndiff(orig_words, asr_words) if op.startswith(("-", "+"))]
    return ratio, diff


def _get_job_studio_path(job_id: str) -> Path:
    raw_home = os.getenv("HERMES_HOME")
    base = Path(raw_home).resolve() if raw_home else (Path.home() / ".hermes").resolve()
    studio = base / "video_editor" / "jobs" / job_id / "studio"
    studio.mkdir(parents=True, exist_ok=True, mode=0o700)
    return studio


def _is_video_job(job_id: str) -> bool:
    try:
        return (engine._job_dir(job_id) / "job.json").is_file()
    except engine.VideoEditorError:
        return False


def _verify_audio(audio_path: Path, text: str, job_id: str) -> tuple[float, list[str], str]:
    """Whisper-проверка аудио против текста. Возвращает (match, differences, error); error непустой при сбое ASR."""
    studio = _get_job_studio_path(job_id)
    try:
        asr_res = asr_client.transcribe(audio_path, studio, language="ru")
        transcript_file = Path(asr_res.get("output", ""))
        if transcript_file.is_file():
            t_data = json.loads(transcript_file.read_text(encoding="utf-8"))
            words = t_data.get("words") or []
            transcribed_text = " ".join(str(w.get("text") or "") for w in words if isinstance(w, dict))
        else:
            transcribed_text = ""
    except Exception as exc:
        return 0.0, [], f"asr_error:{exc}"
    match_ratio, diff = verify_transcription(text, transcribed_text)
    return match_ratio, diff, ""


def _studio_duration_ms(studio: Path) -> int:
    try:
        data = json.loads((studio / "timeline.json").read_text(encoding="utf-8"))
        return int(round(float(data.get("predicted_duration") or 0.0) * 1000))
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return 0


def build_voice_placement_ffmpeg_cmd(items: list[dict[str, Any]], out_path: str | Path) -> list[str]:
    """Собирает озвучку на таймлайн: каждый сегмент сдвигается на place_at_ms, все сегменты сводятся в один WAV."""
    cmd = ["ffmpeg", "-y", "-loglevel", "error"]
    parts: list[str] = []
    labels: list[str] = []
    for idx, item in enumerate(items):
        cmd += ["-i", str(item["path"])]
        parts.append(f"[{idx}:a]adelay={int(item['place_at_ms'])}:all=1,aresample=48000[a{idx}]")
        labels.append(f"[a{idx}]")
    parts.append("".join(labels) + f"amix=inputs={len(items)}:duration=longest:normalize=0[out]")
    cmd += [
        "-filter_complex", ";".join(parts),
        "-map", "[out]",
        "-ac", "2",
        "-ar", "48000",
        "-c:a", "pcm_s16le",
        str(out_path),
    ]
    return cmd


def _synthesize_plan(job_id: str, plan_id: str) -> dict[str, Any]:
    """План стадии voice: синтез сегментов через broker, проверка Whisper и сборка studio/voice_over.wav на таймлайне."""
    from . import enrichment

    job = engine._job_dir(job_id)
    meta = engine._read_meta(job)
    studio = job / "studio"
    if meta.get("state") not in {"verified", "enriched", "needs_final_visual_qa", "mastered"}:
        raise engine.VideoEditorError("video_cut_must_be_verified_first")
    director.require_cut_approval(job, meta, studio)
    plan = director.verified_plan(job, meta, plan_id, "voice")
    segments = plan.get("segments") or []
    out_path = studio / "voice_over.wav"
    if not segments:
        out_path.unlink(missing_ok=True)
        enrichment._mark_enriched(job, meta, studio)
        return {"ok": True, "job_id": job_id, "plan_id": plan_id, "segments": 0, "voice_over": None}

    duration_ms = _studio_duration_ms(studio)
    if duration_ms <= 0:
        raise engine.VideoEditorError("video_timeline_missing")
    placed: list[dict[str, Any]] = []
    for index, seg in enumerate(segments):
        text = str(seg.get("text") or "")
        place_at_ms = int(seg.get("place_at_ms") or 0)
        if place_at_ms < 0 or place_at_ms >= duration_ms:
            raise engine.VideoEditorError("video_voice_out_of_timeline")
        try:
            broker_res = voice_client.synthesize(
                text=text,
                job_id=job_id,
                voice=str(seg.get("voice_id") or "") or None,
                delivery=str(seg.get("delivery") or "even"),
            )
        except voice_client.VoiceError as exc:
            raise engine.VideoEditorError(f"video_voice_synthesis_failed:{exc}") from exc
        audio_path = Path(str(broker_res.get("path") or ""))
        if not audio_path.is_file():
            raise engine.VideoEditorError("video_voice_audio_missing")
        match_ratio, _diff, error = _verify_audio(audio_path, text, job_id)
        if error or match_ratio < 0.95:
            raise engine.VideoEditorError(f"voice_verify_failed:segment={index + 1}:match={match_ratio}")
        placed.append({"path": str(audio_path), "place_at_ms": place_at_ms})

    tmp_path = studio / "voice_over.tmp.wav"
    engine._run(build_voice_placement_ffmpeg_cmd(placed, tmp_path), cwd=engine.ENGINE_ROOT, timeout=600)
    if not tmp_path.is_file():
        raise engine.VideoEditorError("video_voice_placement_failed")
    tmp_path.replace(out_path)
    out_path.chmod(0o600)
    enrichment._mark_enriched(job, meta, studio)
    return {
        "ok": True,
        "job_id": job_id,
        "plan_id": plan_id,
        "segments": len(placed),
        "voice_over": str(out_path),
    }


def synthesize(args: dict[str, Any]) -> dict[str, Any]:
    job_id = str(args.get("job_id") or "").strip()
    if not job_id:
        return {"ok": False, "error": "missing_job_id"}

    plan_id = str(args.get("plan_id") or "").strip()
    if plan_id:
        return _synthesize_plan(job_id, plan_id)

    text = str(args.get("text") or "").strip()
    if not text:
        return {"ok": False, "error": "missing_text"}
    if director._director_mode() != "legacy" and _is_video_job(job_id):
        return {"ok": False, "error": "plan_must_come_from_director"}

    voice = args.get("voice")
    delivery = str(args.get("delivery") or "even").strip().lower()
    verify = bool(args.get("verify", True))

    try:
        broker_res = voice_client.synthesize(
            text=text,
            job_id=job_id,
            voice=str(voice) if voice else None,
            delivery=delivery,
        )
    except voice_client.VoiceError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:
        return {"ok": False, "error": f"synthesis_failed:{exc}"}

    audio_path_str = broker_res.get("path")
    timeline_path_str = broker_res.get("timeline_path")
    if not audio_path_str or not timeline_path_str:
        return {"ok": False, "error": "invalid_broker_response"}

    audio_path = Path(audio_path_str)
    timeline_path = Path(timeline_path_str)

    if not verify:
        return {
            "ok": True,
            "path": str(audio_path),
            "timeline_path": str(timeline_path),
            "duration_s": broker_res.get("duration_s"),
            "chars": broker_res.get("chars"),
            "voice": broker_res.get("voice"),
            "model": broker_res.get("model"),
            "receipt": broker_res.get("receipt"),
            "verified": False,
        }

    match_ratio, diff, error = _verify_audio(audio_path, text, job_id)
    if error:
        # ASR failure during verification
        return {
            "ok": False,
            "error": "voice_verify_failed",
            "reason": error,
            "match": 0.0,
            "path": str(audio_path),
            "timeline_path": str(timeline_path),
        }

    if match_ratio < 0.95:
        return {
            "ok": False,
            "error": "voice_verify_failed",
            "match": match_ratio,
            "differences": diff,
            "path": str(audio_path),
            "timeline_path": str(timeline_path),
        }

    return {
        "ok": True,
        "path": str(audio_path),
        "timeline_path": str(timeline_path),
        "duration_s": broker_res.get("duration_s"),
        "chars": broker_res.get("chars"),
        "voice": broker_res.get("voice"),
        "model": broker_res.get("model"),
        "receipt": broker_res.get("receipt"),
        "verified": True,
        "match": match_ratio,
    }
