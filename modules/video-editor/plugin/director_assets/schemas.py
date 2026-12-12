"""Director stage schemas and validation."""
from __future__ import annotations

import difflib
import json
from pathlib import Path
import re
from typing import Any

VALID_STAGES = {"cut", "qa_cut", "qa_master", "captions", "motion", "look", "sound", "voice"}
VALID_QA_VERDICTS = {"pass", "fix"}
VALID_QA_SEVERITIES = {"low", "mid", "medium", "high"}
VALID_QA_CATEGORIES = {
    "jump_cut", "gesture", "blink", "framing", "caption", "overlay",
    "composition", "proof", "thumbnail", "audio_visual_sync", "pacing", "hook", "other",
    "text_overlaps_text", "graphics_cover_face", "text_cut_by_frame_edge", "outside_reels_safe_zone",
    "caption_readability", "filler_at_start", "dead_or_black_frames", "seam_glitch", "audio_level_ok", "hook_in_first_2_5s",
}

# Hard block only for pure fillers; "так", "значит", "смотрите" are often meaningful and stay a soft rule (EDITOR_BIBLE).
FILLER_WORDS = {
    "ну", "вот", "эм", "э", "ээ", "ммм", "понимаете", "короче", "типа",
}

VALID_ZONES = {"top", "middle", "captions", "bottom_safe"}
VALID_FACE_ZONES = {"top", "middle", "bottom"}

REQUIRED_CHECKLIST_COMMON = [
    "text_overlaps_text",
    "graphics_cover_face",
    "text_cut_by_frame_edge",
    "outside_reels_safe_zone",
    "caption_readability",
    "filler_at_start",
    "dead_or_black_frames",
    "audio_level_ok",
    "hook_in_first_2_5s",
]


def validate_cut_plan(plan: Any, context: dict[str, Any] | None = None) -> tuple[bool, str, dict[str, Any]]:
    if not isinstance(plan, dict):
        return False, "Plan must be a JSON object", {}

    raw_edl = plan.get("edl")
    if not isinstance(raw_edl, list) or not (1 <= len(raw_edl) <= 80):
        return False, "EDL must be a non-empty list with at most 80 segments", {}

    sources_info: dict[str, Any] = {}
    if context and isinstance(context.get("sources"), dict):
        sources_info = context["sources"]

    clean_edl: list[dict[str, Any]] = []
    # Track segments per source to check non-overlap
    source_segments: dict[str, list[tuple[float, float]]] = {}

    for index, seg in enumerate(raw_edl):
        if not isinstance(seg, dict):
            return False, f"Segment #{index + 1} is not an object", {}

        source = str(seg.get("source") or seg.get("alias") or "").strip()
        if not source:
            return False, f"Segment #{index + 1} has missing or empty source alias", {}

        if sources_info and source not in sources_info:
            return False, f"Segment #{index + 1} source alias {source!r} is not in available sources", {}

        try:
            start = float(seg.get("start"))
            end = float(seg.get("end"))
        except (TypeError, ValueError):
            return False, f"Segment #{index + 1} start/end must be valid numbers", {}

        if start < 0:
            return False, f"Segment #{index + 1} start must be non-negative", {}
        if end <= start:
            return False, f"Segment #{index + 1} start ({start}) must be strictly less than end ({end})", {}
        if end - start < 0.10:
            return False, f"Segment #{index + 1} duration ({end - start:.3f}s) is too short (min 0.10s)", {}

        if sources_info and source in sources_info:
            try:
                duration = float(sources_info[source].get("duration") or 0.0)
                if duration > 0 and end > duration + 0.05:
                    return False, f"Segment #{index + 1} end ({end}) exceeds source duration ({duration})", {}
            except (TypeError, ValueError):
                pass

        item: dict[str, Any] = {
            "source": source,
            "start": round(start, 3),
            "end": round(end, 3),
        }
        for key in ("beat", "reason"):
            val = str(seg.get(key) or "").strip()
            if val:
                item[key] = val[:240]

        if seg.get("zoom") is not None:
            try:
                zoom = float(seg["zoom"])
                if not (1.0 <= zoom <= 1.8):
                    return False, f"Segment #{index + 1} zoom must be between 1.0 and 1.8", {}
                item["zoom"] = round(zoom, 3)
            except (TypeError, ValueError):
                return False, f"Segment #{index + 1} zoom must be a valid number", {}

        if seg.get("zoom_y") is not None:
            try:
                zoom_y = float(seg["zoom_y"])
                if not (0.0 <= zoom_y <= 1.0):
                    return False, f"Segment #{index + 1} zoom_y must be between 0.0 and 1.0", {}
                item["zoom_y"] = round(zoom_y, 3)
            except (TypeError, ValueError):
                return False, f"Segment #{index + 1} zoom_y must be a valid number", {}

        clean_edl.append(item)
        source_segments.setdefault(source, []).append((item["start"], item["end"]))

    # Check non-overlapping and sorting within each source
    for source, intervals in source_segments.items():
        # Check intervals don't overlap within the same source
        # Sort intervals by start time
        sorted_intervals = sorted(intervals, key=lambda x: x[0])
        for i in range(len(sorted_intervals) - 1):
            if sorted_intervals[i][1] > sorted_intervals[i + 1][0]:
                return False, f"Segments in source {source!r} overlap: [{sorted_intervals[i][0]}, {sorted_intervals[i][1]}] and [{sorted_intervals[i + 1][0]}, {sorted_intervals[i + 1][1]}]", {}

    # If single source, entire timeline should be sorted
    if len(source_segments) == 1:
        for i in range(len(clean_edl) - 1):
            if clean_edl[i]["start"] >= clean_edl[i + 1]["start"]:
                return False, f"Single-source EDL segments must be sorted chronologically: segment #{i + 1} start={clean_edl[i]['start']} >= segment #{i + 2} start={clean_edl[i + 1]['start']}", {}

    raw_hook = plan.get("hook")
    if not isinstance(raw_hook, dict):
        return False, "Hook must be a JSON object with start, end, and text", {}

    try:
        hook_start = float(raw_hook.get("start"))
        hook_end = float(raw_hook.get("end"))
    except (TypeError, ValueError):
        return False, "Hook start/end must be valid numbers", {}

    if hook_start < 0 or hook_end <= hook_start:
        return False, "Hook start must be >= 0 and end > start", {}

    hook_text = " ".join(str(raw_hook.get("text") or "").split()).strip()
    if not hook_text:
        return False, "Hook text cannot be empty", {}

    if clean_edl and context:
        first_seg = clean_edl[0]
        first_start = first_seg["start"]
        first_end = first_seg["end"]
        first_words: list[str] = []

        ctx_words = context.get("words")
        if isinstance(ctx_words, list):
            for w in ctx_words:
                if isinstance(w, dict) and "start" in w and "end" in w:
                    w_start = float(w["start"])
                    if first_start - 0.05 <= w_start <= first_end:
                        txt = str(w.get("text") or "").strip()
                        if txt:
                            first_words.append(txt)
                            if len(first_words) >= 2:
                                break

        if len(first_words) < 2 and context.get("takes"):
            takes_str = str(context["takes"])
            for line in takes_str.splitlines():
                m = re.search(r"\[([\d.]+)\s*-\s*([\d.]+)\]\s*(.*)", line)
                if m:
                    t_start = float(m.group(1))
                    t_end = float(m.group(2))
                    if max(first_start, t_start) < min(first_end, t_end) + 0.05:
                        for tok in m.group(3).split():
                            first_words.append(tok)
                            if len(first_words) >= 2:
                                break
                    if len(first_words) >= 2:
                        break

        if len(first_words) < 2 and hook_text:
            first_words = hook_text.split()[:2]

        clean_first_words = [re.sub(r"[^\wа-яА-ЯёЁ]", "", w).lower() for w in first_words[:2]]
        clean_first_words = [w for w in clean_first_words if w]
        for w in clean_first_words[:1]:  # only the very first word is a hard rule
            if w in FILLER_WORDS:
                return False, f"edl_starts_with_filler:{w}", {}

    face_zone = str(plan.get("face_zone") or "top").strip().lower()
    if face_zone not in VALID_FACE_ZONES:
        face_zone = "top"

    raw_face_timeline = plan.get("face_timeline")
    clean_face_timeline = []
    if isinstance(raw_face_timeline, list):
        for index, item in enumerate(raw_face_timeline):
            if isinstance(item, dict):
                try:
                    s_ms = int(item.get("startMs", 0))
                    e_ms = int(item.get("endMs", 0))
                    z_val = str(item.get("zone") or face_zone).strip().lower()
                    if z_val in VALID_FACE_ZONES and e_ms > s_ms:
                        clean_face_timeline.append({
                            "startMs": s_ms,
                            "endMs": e_ms,
                            "zone": z_val,
                        })
                except (TypeError, ValueError):
                    pass

    if not clean_face_timeline and clean_edl:
        duration_ms = int(clean_edl[-1]["end"] * 1000)
        clean_face_timeline = [{"startMs": 0, "endMs": duration_ms, "zone": face_zone}]

    notes = " ".join(str(plan.get("notes") or "").split()).strip()

    normalized = {
        "edl": clean_edl,
        "ranges": clean_edl,
        "hook": {
            "start": round(hook_start, 3),
            "end": round(hook_end, 3),
            "text": hook_text[:240],
        },
        "face_zone": face_zone,
        "face_timeline": clean_face_timeline,
        "notes": notes[:2000],
    }
    return True, "", normalized


def _issue_matches_checklist(issue: dict[str, Any], key: str, total_failures: int = 1, total_issues: int = 1) -> bool:
    if total_issues == 1 and total_failures == 1 and issue.get("fix"):
        return True
    cat = str(issue.get("category") or "").strip().lower()
    if cat == key or key in cat:
        return True
    prob = str(issue.get("problem") or "").lower()
    fix = str(issue.get("fix") or "").lower()
    text = f"{prob} {fix}"
    if key.lower() in text or key.replace("_", " ") in text:
        return True
    key_words = {
        "text_overlaps_text": ["overlap", "наез", "перекрыв", "текст"],
        "graphics_cover_face": ["cover_face", "лицо", "face", "закрыв"],
        "text_cut_by_frame_edge": ["cut", "edge", "край", "срезан", "граница"],
        "outside_reels_safe_zone": ["safe_zone", "safe", "безопасн", "safezone"],
        "caption_readability": ["caption", "титр", "читаем", "субтитр"],
        "filler_at_start": ["filler", "паразит", "начал", "ну ", "вот "],
        "dead_or_black_frames": ["dead", "black", "черн", "пуст"],
        "seam_glitch": ["seam", "glitch", "стык", "склейк"],
        "audio_level_ok": ["audio", "loudness", "звук", "громкост", "lufs"],
        "hook_in_first_2_5s": ["hook", "хук"],
    }
    for kw in key_words.get(key, []):
        if kw in text or kw in cat:
            return True
    return False


def validate_qa_plan(plan: Any, context: dict[str, Any] | None = None, stage: str | None = None) -> tuple[bool, str, dict[str, Any]]:
    if not isinstance(plan, dict):
        return False, "Plan must be a JSON object", {}

    verdict = str(plan.get("verdict") or "").strip().lower()
    if verdict not in VALID_QA_VERDICTS:
        return False, f"Verdict must be 'pass' or 'fix', got {verdict!r}", {}

    summary = " ".join(str(plan.get("summary") or "").split()).strip()
    if not (8 <= len(summary) <= 1200):
        return False, f"Summary length must be between 8 and 1200 characters, got {len(summary)}", {}

    raw_issues = plan.get("issues")
    if raw_issues is None:
        raw_issues = []
    if not isinstance(raw_issues, list) or len(raw_issues) > 12:
        return False, "Issues must be a list of at most 12 items", {}

    clean_issues: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_issues):
        if not isinstance(raw, dict):
            return False, f"Issue #{index + 1} is not an object", {}

        sev = str(raw.get("severity") or "medium").strip().lower()
        if sev == "mid":
            sev = "medium"
        if sev not in {"low", "medium", "high"}:
            return False, f"Issue #{index + 1} severity must be low, mid/medium, or high, got {sev!r}", {}

        problem = " ".join(str(raw.get("problem") or raw.get("detail") or "").split()).strip()
        if not problem or len(problem) > 360:
            return False, f"Issue #{index + 1} problem/detail must be 1-360 characters", {}

        fix = " ".join(str(raw.get("fix") or raw.get("action") or "").split()).strip()
        if not fix or len(fix) > 360:
            return False, f"Issue #{index + 1} fix/action must be 1-360 characters", {}

        raw_t = raw.get("t") if raw.get("t") is not None else raw.get("at")
        t_val: float | None = None
        if raw_t is not None:
            try:
                t_val = round(max(0.0, float(raw_t)), 3)
            except (TypeError, ValueError):
                return False, f"Issue #{index + 1} timestamp must be a valid number", {}

        category = str(raw.get("category") or "other").strip().lower()
        if category not in VALID_QA_CATEGORIES:
            category = "other"

        clean_item: dict[str, Any] = {
            "t": t_val if t_val is not None else 0.0,
            "at": t_val if t_val is not None else 0.0,
            "severity": sev,
            "problem": problem,
            "fix": fix,
            "detail": problem,
            "action": fix,
            "category": category,
        }
        clean_issues.append(clean_item)

    effective_stage = stage or (context or {}).get("stage")
    required_keys = list(REQUIRED_CHECKLIST_COMMON)
    if effective_stage == "qa_cut":
        required_keys.append("seam_glitch")
    elif effective_stage is None and isinstance(plan.get("checklist"), dict) and "seam_glitch" in plan["checklist"]:
        required_keys.append("seam_glitch")

    checklist_raw = plan.get("checklist")
    if not isinstance(checklist_raw, dict):
        return False, "Checklist must be a JSON object", {}

    for req_key in required_keys:
        if req_key not in checklist_raw:
            return False, f"Checklist missing required item '{req_key}'", {}

    clean_checklist: dict[str, Any] = {}
    failing_keys: list[str] = []

    for k, item in checklist_raw.items():
        if not isinstance(item, dict):
            return False, f"Checklist item '{k}' must be an object", {}
        ok_val = item.get("ok")
        if not isinstance(ok_val, bool):
            return False, f"Checklist item '{k}' ok must be a boolean", {}
        ev_raw = item.get("evidence")
        if ev_raw is None:
            ev_raw = []
        if not isinstance(ev_raw, list):
            return False, f"Checklist item '{k}' evidence must be a list", {}
        clean_ev = [str(e).strip() for e in ev_raw if str(e).strip()]
        note = " ".join(str(item.get("note") or "").split()).strip()

        clean_checklist[k] = {
            "ok": ok_val,
            "evidence": clean_ev,
            "note": note,
        }
        if not ok_val:
            failing_keys.append(k)

    af = (context or {}).get("auto_findings") if isinstance(context, dict) else None
    if isinstance(af, dict):
        black = af.get("black_segments")
        dob = clean_checklist.get("dead_or_black_frames")
        if black == [] and dob is not None and dob["ok"] is False:
            return False, ("Machine blackdetect found NO black frames in the video. Dark cells after the last frame of a "
                           "storyboard sheet are empty grid cells, not frames — set dead_or_black_frames ok=true "
                           "unless a frozen/dead picture is visible inside the video duration."), {}
        try:
            face_ov = float(af.get("face_overlap") or 0.0)
        except (TypeError, ValueError):
            face_ov = None
        gcf = clean_checklist.get("graphics_cover_face")
        if face_ov is not None and face_ov < 0.05 and gcf is not None and gcf["ok"] is False and stage == "qa_master":
            return False, (f"Machine face detector measured max graphics/face overlap {face_ov:.1%} (< 5%) for every overlay. "
                           "Re-check with the full-resolution crops; mark graphics_cover_face ok=true unless the face is "
                           "visibly covered."), {}

    if verdict == "pass" and failing_keys:
        return False, f"Verdict cannot be 'pass' when checklist has failing items: {', '.join(failing_keys)}", {}

    for k in failing_keys:
        item = clean_checklist[k]
        if not item["evidence"]:
            return False, f"Checklist item '{k}' is failed but has no evidence timestamps", {}
        if not any(_issue_matches_checklist(iss, k, len(failing_keys), len(clean_issues)) for iss in clean_issues):
            # Opus described the failure in the checklist but worded the issue differently: keep the finding,
            # do not reject the whole review over wording (22.10 qa_cut stalled 3 times on this).
            fix_text = " ".join(str((checklist_raw.get(k) or {}).get("fix") or item["note"] or "").split())
            try:
                t_val = float(str(item["evidence"][0]).replace("s", "").split("-")[0])
            except (ValueError, IndexError):
                t_val = 0.0
            clean_issues.append({"t": t_val, "at": t_val, "severity": "medium", "category": "other",
                                 "problem": item["note"] or k, "detail": item["note"] or k,
                                 "fix": fix_text or f"fix {k}", "action": fix_text or f"fix {k}"})

    if verdict == "pass" and any(item["severity"] in {"medium", "high"} for item in clean_issues):
        return False, "Verdict cannot be 'pass' when medium or high severity issues are present", {}

    if verdict == "pass" and context and isinstance(context.get("auto_findings"), dict):
        auto_findings = context["auto_findings"]
        max_fo = 0.0
        try:
            if "face_overlap" in auto_findings:
                max_fo = max(max_fo, float(auto_findings["face_overlap"] or 0.0))
            if isinstance(auto_findings.get("overlays"), dict):
                max_fo = max(max_fo, float(auto_findings["overlays"].get("max_face_overlap") or 0.0))
            for it in auto_findings.get("items") or []:
                if isinstance(it, dict):
                    max_fo = max(max_fo, float(it.get("max_face_overlap") or it.get("face_overlap") or 0.0))
        except (ValueError, TypeError):
            pass
        if max_fo > 0.05:
            return False, f"Verdict cannot be 'pass' when auto_findings has face overlap > 5% ({max_fo * 100:.1f}%)", {}

        black_segs = auto_findings.get("black_segments") or auto_findings.get("black_frames") or []
        if black_segs:
            return False, f"Verdict cannot be 'pass' when auto_findings has black frames: {black_segs}", {}

    out_dur = None
    try:
        out_dur = float((context or {}).get("output_duration") or 0.0) or None
    except (TypeError, ValueError):
        out_dur = None
    if out_dur:
        def _ts(value):
            try:
                return float(str(value).strip().lower().rstrip("s").split("-")[0].split("–")[0])
            except ValueError:
                return None
        stamps = [i.get("t") for i in clean_issues]
        stamps += [_ts(e) for item in clean_checklist.values() for e in item["evidence"]]
        beyond = sorted({round(s, 2) for s in stamps if s is not None and s > out_dur + 0.5})
        if beyond:
            seams = (context or {}).get("seams") or []
            return False, (
                f"Timestamps {beyond} are beyond the output video ({out_dur:.2f} s). Report OUTPUT-video seconds "
                f"as printed on the storyboard, not source times. Seams in output time: {seams}"), {}

    normalized = {
        "verdict": verdict,
        "summary": summary,
        "checklist": clean_checklist,
        "issues": clean_issues,
    }
    return True, "", normalized


VALID_LOOK_PRESETS = {"none", "warm_lift", "neutral_punch", "cool_clean"}
VALID_LOOK_STRENGTHS = {"subtle", "normal", "strong"}

VALID_SFX_CATEGORIES = {
    "pop", "whoosh_light", "keyboard", "click", "shutter", "ding", "whoosh_deep",
    "swoosh", "glitch", "rewind", "impact", "riser", "record_scratch", "heartbeat",
    "clock", "notification", "paper", "crowd", "hiss",
}

VALID_MOTION_TEMPLATES = {
    "HookTitle", "KaraokeCaptions", "PunchWord", "ListCard", "Counter", "LowerThird", "ProofFrame"
}
VALID_MOTION_PRESETS = {"clean", "bold", "warm-film"}
# Пути, которые агент не может задавать через план: imageSrc открывал бы произвольные локальные/сетевые файлы в Remotion.
MOTION_FORBIDDEN_PROPS = {"imageSrc"}


def _timeline_ms(context: dict[str, Any] | None) -> int:
    try:
        return int(round(float((context or {}).get("duration") or 0.0) * 1000))
    except (TypeError, ValueError):
        return 0


def _check_json_schema(value: Any, node: dict[str, Any], path: str) -> str:
    """Подмножество JSON Schema draft-07 из motion/schemas.json. Возвращает текст ошибки или пустую строку."""
    expected = node.get("type")
    if expected == "string" and not isinstance(value, str):
        return f"{path} must be a string"
    if expected == "number" and (isinstance(value, bool) or not isinstance(value, (int, float))):
        return f"{path} must be a number"
    if expected == "boolean" and not isinstance(value, bool):
        return f"{path} must be a boolean"
    if expected == "array" and not isinstance(value, list):
        return f"{path} must be an array"
    if expected == "object" and not isinstance(value, dict):
        return f"{path} must be an object"
    if "enum" in node and value not in node["enum"]:
        return f"{path} must be one of {node['enum']}"
    if isinstance(value, str):
        if len(value) < int(node.get("minLength", 0)) or len(value) > int(node.get("maxLength", len(value))):
            return f"{path} length is out of bounds"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in node and value < node["minimum"]:
            return f"{path} is below {node['minimum']}"
        if "maximum" in node and value > node["maximum"]:
            return f"{path} is above {node['maximum']}"
    if isinstance(value, list):
        if len(value) < int(node.get("minItems", 0)) or len(value) > int(node.get("maxItems", len(value))):
            return f"{path} item count is out of bounds"
        if isinstance(node.get("items"), dict):
            for idx, item in enumerate(value):
                error = _check_json_schema(item, node["items"], f"{path}[{idx}]")
                if error:
                    return error
    if isinstance(value, dict) and ("properties" in node or expected == "object"):
        props_def = node.get("properties") or {}
        for key in node.get("required") or []:
            if key not in value:
                return f"{path}.{key} is required"
        if node.get("additionalProperties") is False:
            extra = sorted(set(value) - set(props_def))
            if extra:
                return f"{path}.{extra[0]} is not allowed"
        for key, sub in value.items():
            if key in props_def:
                error = _check_json_schema(sub, props_def[key], f"{path}.{key}")
                if error:
                    return error
    return ""


def validate_captions_plan(plan: Any, context: dict[str, Any] | None = None) -> tuple[bool, str, dict[str, Any]]:
    if not isinstance(plan, dict):
        return False, "Plan must be a JSON object", {}

    fixes_raw = plan.get("fixes")
    if fixes_raw is None:
        fixes_raw = []
    if not isinstance(fixes_raw, list):
        return False, "Fixes must be a list", {}

    chunks_context = []
    if context and isinstance(context.get("chunks"), list):
        chunks_context = context["chunks"]

    clean_fixes: list[dict[str, Any]] = []
    for index, f in enumerate(fixes_raw):
        if not isinstance(f, dict):
            return False, f"Fix #{index + 1} must be an object", {}
        try:
            chunk_idx = int(f.get("chunk"))
        except (TypeError, ValueError):
            return False, f"Fix #{index + 1} chunk must be an integer", {}
        if chunk_idx < 0:
            return False, f"Fix #{index + 1} chunk index must be non-negative", {}
        text = " ".join(str(f.get("text") or "").split()).strip()
        if not text or len(text) > 300:
            return False, f"Fix #{index + 1} text must be 1-300 characters", {}

        if not chunks_context or chunk_idx >= len(chunks_context):
            return False, f"Fix #{index + 1} chunk {chunk_idx} is outside the caption chunks", {}

        # Rule: <= 4 words modified per chunk compared to original chunk
        orig_text = str(chunks_context[chunk_idx].get("text") or "")
        orig_words = orig_text.split()
        new_words = text.split()
        matcher = difflib.SequenceMatcher(None, orig_words, new_words)
        diff_count = sum(max(tag_end - tag_start, new_end - new_start)
                         for tag, tag_start, tag_end, new_start, new_end in matcher.get_opcodes()
                         if tag != "equal")
        if diff_count > 4:
            return False, f"Fix #{index + 1} changes {diff_count} words in chunk #{chunk_idx} (max 4 allowed)", {}

        clean_fixes.append({"chunk": chunk_idx, "text": text})

    emphasis_raw = plan.get("emphasis")
    if emphasis_raw is None:
        emphasis_raw = []
    if not isinstance(emphasis_raw, list):
        return False, "Emphasis must be a list", {}

    clean_emphasis: list[dict[str, Any]] = []
    for index, emp in enumerate(emphasis_raw):
        if not isinstance(emp, dict):
            return False, f"Emphasis #{index + 1} must be an object", {}
        try:
            chunk_idx = int(emp.get("chunk"))
        except (TypeError, ValueError):
            return False, f"Emphasis #{index + 1} chunk must be an integer", {}
        if not chunks_context or not 0 <= chunk_idx < len(chunks_context):
            return False, f"Emphasis #{index + 1} chunk {chunk_idx} is outside the caption chunks", {}
        word = str(emp.get("word") or "").strip()
        if not word:
            return False, f"Emphasis #{index + 1} word cannot be empty", {}
        clean_emphasis.append({"chunk": chunk_idx, "word": word})

    notes = " ".join(str(plan.get("notes") or "").split()).strip()

    normalized = {
        "fixes": clean_fixes,
        "emphasis": clean_emphasis,
        "notes": notes[:2000],
    }
    return True, "", normalized


def _load_motion_schemas() -> dict[str, Any]:
    here = Path(__file__).resolve().parent
    for p in (here / "motion_schemas.json", here.parent / "motion" / "schemas.json"):
        if p.is_file():
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                pass
    return {}


def validate_motion_plan(plan: Any, context: dict[str, Any] | None = None) -> tuple[bool, str, dict[str, Any]]:
    if not isinstance(plan, dict):
        return False, "Plan must be a JSON object", {}

    style_preset = str(plan.get("style_preset") or "bold").strip().lower()
    if style_preset not in VALID_MOTION_PRESETS:
        return False, f"Invalid style_preset '{style_preset}', must be one of {sorted(VALID_MOTION_PRESETS)}", {}

    items_raw = plan.get("items")
    if not isinstance(items_raw, list) or len(items_raw) > 30:
        return False, "Items must be a list of at most 30 items", {}

    motion_schemas = _load_motion_schemas()
    if not motion_schemas:
        return False, "Motion schemas (motion_schemas.json) are unavailable", {}
    timeline_ms = _timeline_ms(context)

    clean_items: list[dict[str, Any]] = []
    typography_starts: list[int] = []

    for index, item in enumerate(items_raw):
        if not isinstance(item, dict):
            return False, f"Item #{index + 1} is not an object", {}
        tmpl = str(item.get("template") or "").strip()
        if tmpl not in VALID_MOTION_TEMPLATES:
            return False, f"Item #{index + 1} invalid template '{tmpl}', must be one of {sorted(VALID_MOTION_TEMPLATES)}", {}

        try:
            start_ms = int(item.get("startMs", 0))
            dur_ms = int(item.get("durationMs", 0))
        except (TypeError, ValueError):
            return False, f"Item #{index + 1} startMs/durationMs must be valid integers", {}

        if start_ms < 0:
            return False, f"Item #{index + 1} startMs must be non-negative", {}
        if dur_ms < 100:
            return False, f"Item #{index + 1} durationMs must be at least 100 ms", {}
        if timeline_ms and start_ms >= timeline_ms:
            return False, f"Item #{index + 1} starts after the timeline end ({timeline_ms} ms)", {}

        # HookTitle rule: hook in first 2-2.5s (startMs <= 2500)
        if tmpl == "HookTitle" and start_ms > 2500:
            return False, f"HookTitle startMs ({start_ms}) exceeds 2500 ms limit from EDITOR_BIBLE", {}

        # Typography (PunchWord): duration 0.6-1.8s
        if tmpl == "PunchWord":
            if not (600 <= dur_ms <= 1800):
                return False, f"PunchWord durationMs ({dur_ms}) must be between 600 and 1800 ms per EDITOR_BIBLE", {}
            typography_starts.append(start_ms)

        props = item.get("props")
        if not isinstance(props, dict):
            return False, f"Item #{index + 1} props must be an object", {}
        props = dict(props)
        if "durationMs" in props and props["durationMs"] != dur_ms:
            return False, f"Item #{index + 1} props.durationMs must equal durationMs", {}
        props.setdefault("durationMs", dur_ms)

        zone = str(props.get("zone") or "").strip().lower()
        if not zone:
            if tmpl == "KaraokeCaptions":
                zone = "captions"
            elif tmpl == "LowerThird":
                zone = "top"
            elif tmpl in {"HookTitle", "PunchWord"}:
                zone = "top"
            else:
                zone = "middle"

        if tmpl == "KaraokeCaptions":
            zone = "captions"

        props["zone"] = zone

        if zone not in VALID_ZONES:
            return False, f"Item #{index + 1} ({tmpl}) invalid zone '{zone}', must be one of {sorted(VALID_ZONES)}", {}

        # Rule (c): element in zone captions except Karaoke
        if tmpl != "KaraokeCaptions" and zone == "captions":
            return False, f"Item #{index + 1} ({tmpl}) cannot be placed in captions zone (reserved for Karaoke)", {}

        if tmpl in {"HookTitle", "PunchWord"} and zone not in {"top", "middle"}:
            return False, f"Item #{index + 1} ({tmpl}) zone must be 'top' or 'middle', got '{zone}'", {}

        forbidden = sorted(MOTION_FORBIDDEN_PROPS & set(props))
        if forbidden:
            return False, f"Item #{index + 1} prop '{forbidden[0]}' is not allowed in planned motion", {}
        tmpl_schema = motion_schemas.get(tmpl)
        if not isinstance(tmpl_schema, dict):
            return False, f"Item #{index + 1} template '{tmpl}' has no schema in motion_schemas.json", {}
        error = _check_json_schema(props, tmpl_schema, "props")
        if error:
            return False, f"Item #{index + 1} ({tmpl}) props invalid: {error}", {}

        reason = " ".join(str(item.get("reason") or "").split()).strip()
        clean_items.append({
            "template": tmpl,
            "startMs": start_ms,
            "durationMs": dur_ms,
            "props": props,
            "reason": reason[:300],
        })

    # Typography frequency: EDITOR_BIBLE allows one typography insert per 8-10 s (start to start).
    typography_starts.sort()
    for prev_start, next_start in zip(typography_starts, typography_starts[1:]):
        if next_start - prev_start < 8000:
            return False, "Typography elements are too frequent (at least 8 s between PunchWord starts per EDITOR_BIBLE)", {}

    # Rule (a): two elements in the same zone with overlapping intervals
    for i in range(len(clean_items)):
        for j in range(i + 1, len(clean_items)):
            it1 = clean_items[i]
            it2 = clean_items[j]
            z1 = it1["props"]["zone"]
            z2 = it2["props"]["zone"]
            if z1 == z2:
                s1, e1 = it1["startMs"], it1["startMs"] + it1["durationMs"]
                s2, e2 = it2["startMs"], it2["startMs"] + it2["durationMs"]
                if max(s1, s2) < min(e1, e2):
                    return False, (
                        f"Zone conflict: items #{i + 1} ({it1['template']}) and #{j + 1} ({it2['template']}) "
                        f"overlap in zone '{z1}' between {max(s1, s2)} and {min(e1, e2)} ms"
                    ), {}

    # Rule (b): any element in speaker face zone (per face_zones or face_timeline) on overlapping interval
    face_zones_list: list[dict[str, Any]] = []
    if context and isinstance(context.get("face_zones"), list):
        face_zones_list = context["face_zones"]

    if face_zones_list:
        for idx, it in enumerate(clean_items):
            it_zone = it["props"]["zone"]
            s_it, e_it = it["startMs"], it["startMs"] + it["durationMs"]
            for f_seg in face_zones_list:
                if not isinstance(f_seg, dict):
                    continue
                try:
                    f_start = int(f_seg.get("startMs", 0))
                    f_end = int(f_seg.get("endMs", timeline_ms or 999999999))
                except (TypeError, ValueError):
                    continue
                if max(s_it, f_start) < min(e_it, f_end):
                    zones = [str(z).strip().lower() for z in f_seg.get("zones", [])]
                    conflict = (it_zone in zones) or (it_zone in {"bottom_safe", "captions"} and "bottom" in zones)
                    if conflict:
                        occupied: set[str] = set()
                        for s2 in face_zones_list:
                            if not isinstance(s2, dict):
                                continue
                            try:
                                s2_start = int(s2.get("startMs", 0))
                                s2_end = int(s2.get("endMs", timeline_ms or 999999999))
                            except (TypeError, ValueError):
                                continue
                            if max(s_it, s2_start) < min(e_it, s2_end):
                                for z in s2.get("zones", []):
                                    z_norm = str(z).strip().lower()
                                    occupied.add(z_norm)
                                    if z_norm == "bottom":
                                        occupied.update({"bottom_safe", "captions"})
                        tmpl_name = it["template"]
                        zone_enum = (((motion_schemas.get(tmpl_name) or {}).get("properties") or {})
                                     .get("zone") or {}).get("enum") or ["top", "middle", "captions", "bottom_safe"]
                        allowed = [z for z in zone_enum if z != "captions" or tmpl_name == "KaraokeCaptions"]
                        if tmpl_name in {"HookTitle", "PunchWord"}:
                            allowed = [z for z in allowed if z in {"top", "middle"}]
                        free_zones = [z for z in allowed if z not in occupied]
                        hint = (f"allowed free zones for {tmpl_name}: {free_zones}" if free_zones else
                                f"no allowed zone is free for {tmpl_name} on this interval — shift it in time "
                                "to a moment where the face is elsewhere, or drop it")
                        return False, (
                            f"Face collision: item #{idx + 1} ({tmpl_name}) in zone '{it_zone}' "
                            f"covers speaker face zone on interval {max(s_it, f_start)}-{min(e_it, f_end)} ms; {hint}"
                        ), {}
    else:
        face_timeline: list[dict[str, Any]] = []
        if context:
            if isinstance(context.get("face_timeline"), list):
                face_timeline = context["face_timeline"]
            elif context.get("face_zone"):
                face_timeline = [{"startMs": 0, "endMs": timeline_ms or 999999999, "zone": str(context["face_zone"]).strip().lower()}]

        for idx, it in enumerate(clean_items):
            it_zone = it["props"]["zone"]
            s_it, e_it = it["startMs"], it["startMs"] + it["durationMs"]
            for f_seg in face_timeline:
                if not isinstance(f_seg, dict):
                    continue
                f_zone = str(f_seg.get("zone") or "").strip().lower()
                try:
                    f_start = int(f_seg.get("startMs", 0))
                    f_end = int(f_seg.get("endMs", timeline_ms or 999999999))
                except (TypeError, ValueError):
                    continue
                if max(s_it, f_start) < min(e_it, f_end):
                    conflict = (it_zone == f_zone) or (f_zone == "bottom" and it_zone in {"bottom_safe", "captions"})
                    if conflict:
                        occupied = {f_zone}
                        if f_zone == "bottom":
                            occupied.update({"bottom_safe", "captions"})
                        all_known = ["top", "middle", "captions", "bottom_safe"]
                        free_zones = [z for z in all_known if z not in occupied]
                        return False, (
                            f"Face collision: item #{idx + 1} ({it['template']}) in zone '{it_zone}' "
                            f"covers speaker face zone '{f_zone}' between {max(s_it, f_start)} and {min(e_it, f_end)} ms; "
                            f"free zones: {free_zones}"
                        ), {}

    # Rule (d): max 2 concurrent visible graphic elements at any point in time
    time_points = set()
    for it in clean_items:
        time_points.add(it["startMs"])
        time_points.add(it["startMs"] + it["durationMs"])
    sorted_points = sorted(time_points)
    for p_idx in range(len(sorted_points) - 1):
        mid = (sorted_points[p_idx] + sorted_points[p_idx + 1]) / 2.0
        active_items = [it for it in clean_items if it["startMs"] <= mid < it["startMs"] + it["durationMs"]]
        if len(active_items) > 2:
            names = [it["template"] for it in active_items]
            return False, f"Too many concurrent graphical elements ({len(active_items)} > 2) at {int(mid)} ms: {', '.join(names)}", {}

    normalized = {
        "style_preset": style_preset,
        "items": clean_items,
    }
    return True, "", normalized


def validate_look_plan(plan: Any, context: dict[str, Any] | None = None) -> tuple[bool, str, dict[str, Any]]:
    if not isinstance(plan, dict):
        return False, "Plan must be a JSON object", {}

    preset = str(plan.get("preset") or "").strip().lower()
    if preset not in VALID_LOOK_PRESETS:
        return False, f"Invalid preset '{preset}', must be one of {sorted(VALID_LOOK_PRESETS)}", {}

    raw_params = plan.get("params") or {}
    clean_params: dict[str, Any] = {}
    if isinstance(raw_params, dict):
        if "strength" in raw_params:
            strength = str(raw_params["strength"]).strip().lower()
            if strength not in VALID_LOOK_STRENGTHS:
                return False, f"Invalid strength '{strength}', must be one of {sorted(VALID_LOOK_STRENGTHS)}", {}
            clean_params["strength"] = strength

    reason = " ".join(str(plan.get("reason") or "").split()).strip()
    normalized = {
        "preset": preset,
        "params": clean_params,
        "reason": reason[:400],
    }
    return True, "", normalized


def validate_sound_plan(plan: Any, context: dict[str, Any] | None = None) -> tuple[bool, str, dict[str, Any]]:
    if not isinstance(plan, dict):
        return False, "Plan must be a JSON object", {}

    timeline_ms = _timeline_ms(context)
    sfx_raw = plan.get("sfx")
    if sfx_raw is None:
        sfx_raw = []
    if not isinstance(sfx_raw, list) or len(sfx_raw) > 40:
        return False, "SFX must be a list of at most 40 items", {}

    clean_sfx = []
    for index, it in enumerate(sfx_raw):
        if not isinstance(it, dict):
            return False, f"SFX item #{index + 1} is not an object", {}
        try:
            t_val = round(float(it.get("t")), 3)
        except (TypeError, ValueError):
            return False, f"SFX item #{index + 1} time 't' must be a valid number", {}
        if t_val < 0:
            return False, f"SFX item #{index + 1} time 't' must be non-negative", {}
        if timeline_ms and t_val * 1000 >= timeline_ms:
            return False, f"SFX item #{index + 1} time 't' is outside the timeline", {}

        cat = str(it.get("category") or "").strip().lower()
        if cat not in VALID_SFX_CATEGORIES:
            return False, f"SFX item #{index + 1} category '{cat}' not found in SFX library", {}

        try:
            gain = round(float(it.get("gain_db", 0.0)), 2)
        except (TypeError, ValueError):
            return False, f"SFX item #{index + 1} gain_db must be a number", {}
        if not (-30.0 <= gain <= 6.0):
            return False, f"SFX item #{index + 1} gain_db ({gain}) must be between -30.0 and +6.0 dB", {}

        clean_sfx.append({"t": t_val, "category": cat, "gain_db": gain})

    music_raw = plan.get("music") or {}
    if not isinstance(music_raw, dict):
        music_raw = {}
    use_music = bool(music_raw.get("use", False))
    music_reason = " ".join(str(music_raw.get("reason") or "").split()).strip()

    try:
        loudness = float(plan.get("loudness_lufs", -14.0))
    except (TypeError, ValueError):
        loudness = -14.0

    normalized = {
        "sfx": clean_sfx,
        "music": {"use": use_music, "reason": music_reason[:400]},
        "loudness_lufs": round(loudness, 1),
    }
    return True, "", normalized


def _load_allowed_voices() -> set[str]:
    here = Path(__file__).resolve().parent
    for p in (here / "voices.json", here.parent / "director" / "voices.json"):
        if p.is_file():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                items = data if isinstance(data, list) else data.get("voices", [])
                return {str(item["id"]) for item in items if isinstance(item, dict) and "id" in item}
            except Exception:
                pass
    return set()


def validate_voice_plan(plan: Any, context: dict[str, Any] | None = None) -> tuple[bool, str, dict[str, Any]]:
    if not isinstance(plan, dict):
        return False, "Plan must be a JSON object", {}

    segments_raw = plan.get("segments")
    if segments_raw is None:
        segments_raw = []
    if not isinstance(segments_raw, list) or len(segments_raw) > 20:
        return False, "Segments must be a list of at most 20 items", {}

    brief = ""
    if context and context.get("brief"):
        brief = str(context["brief"]).lower()

    voice_keywords = ("озвучк", "голос", "закадр", "voice", "voiceover", "диктор", "tts")
    voice_requested = any(kw in brief for kw in voice_keywords)
    if not voice_requested and len(segments_raw) > 0:
        return False, "Voice segments must be empty because voiceover was not requested in brief", {}

    allowed_voices = _load_allowed_voices()
    if segments_raw and not allowed_voices:
        return False, "Voice catalog (voices.json) is unavailable", {}
    timeline_ms = _timeline_ms(context)
    clean_segments = []
    for index, seg in enumerate(segments_raw):
        if not isinstance(seg, dict):
            return False, f"Segment #{index + 1} is not an object", {}
        text = " ".join(str(seg.get("text") or "").split()).strip()
        if not text or len(text) > 2500:
            return False, f"Segment #{index + 1} text must be 1-2500 characters", {}

        voice_id = str(seg.get("voice_id") or "").strip()
        if allowed_voices and voice_id not in allowed_voices:
            return False, f"Segment #{index + 1} voice_id '{voice_id}' not found in curated voices.json", {}

        delivery = str(seg.get("delivery") or "even").strip().lower()
        if delivery not in {"lively", "even"}:
            return False, f"Segment #{index + 1} delivery must be 'lively' or 'even'", {}

        try:
            place_at_ms = int(seg.get("place_at_ms", 0))
        except (TypeError, ValueError):
            return False, f"Segment #{index + 1} place_at_ms must be an integer", {}
        if place_at_ms < 0:
            return False, f"Segment #{index + 1} place_at_ms must be non-negative", {}
        if timeline_ms and place_at_ms >= timeline_ms:
            return False, f"Segment #{index + 1} place_at_ms is outside the timeline", {}

        purpose = " ".join(str(seg.get("purpose") or "").split()).strip()
        clean_segments.append({
            "text": text,
            "voice_id": voice_id,
            "delivery": delivery,
            "place_at_ms": place_at_ms,
            "purpose": purpose[:300],
        })

    normalized = {
        "segments": clean_segments,
    }
    return True, "", normalized


def validate_stage_plan(stage: str, plan: Any, context: dict[str, Any] | None = None) -> tuple[bool, str, dict[str, Any]]:
    stage = str(stage or "").strip().lower()
    if stage == "cut":
        return validate_cut_plan(plan, context)
    elif stage in {"qa_cut", "qa_master"}:
        return validate_qa_plan(plan, context, stage=stage)
    elif stage == "captions":
        return validate_captions_plan(plan, context)
    elif stage == "motion":
        return validate_motion_plan(plan, context)
    elif stage == "look":
        return validate_look_plan(plan, context)
    elif stage == "sound":
        return validate_sound_plan(plan, context)
    elif stage == "voice":
        return validate_voice_plan(plan, context)
    return False, f"Unknown stage {stage!r}", {}
