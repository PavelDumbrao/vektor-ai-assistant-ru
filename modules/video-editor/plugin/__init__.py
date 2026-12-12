from __future__ import annotations

import json
import logging
from typing import Any, Callable

from . import claude_studio, director, engine, enrichment, visual, voice
from .phase2_schemas import (CAPTIONS_SCHEMA, CAPTION_APPROVE_SCHEMA, CARDS_SCHEMA, CAPTURE_SCHEMA, PROOF_SCHEMA, SOUND_SCHEMA, MASTER_SCHEMA)
from .look_schema import LOOK_SCHEMA
from . import cloud_video

logger = logging.getLogger(__name__)

PREPARE_SCHEMA = {
    "name": "video_editor_prepare",
    "description": "Prepare one or more raw talking-head videos for transcript-first editing. Transcribes locally, detects silence cut points, and returns a phrase reading view. Use this before making any cut decisions.",
    "parameters": {
        "type": "object",
        "properties": {
            "sources": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 8, "description": "Absolute local paths from this Hermes profile's cached videos or workspace."},
            "language": {"type": "string", "default": "ru", "description": "Pinned spoken language, e.g. ru or en. Never auto-detect."},
            "pacing": {"type": "string", "enum": ["punchy", "balanced", "restrained"], "default": "punchy"},
            "aspect": {"type": "string", "enum": ["9:16", "1:1", "16:9"], "default": "9:16"},
            "transcription_quality": {"type": "string", "enum": ["fast", "quality"], "default": "fast", "description": "fast uses pinned Whisper small; quality uses pinned Whisper medium and is much slower on CPU."},
            "asr_provider": {"type": "string", "enum": ["auto", "openrouter", "local"], "default": "auto", "description": "auto prefers the shared OpenRouter Whisper Turbo broker and falls back to local whisper.cpp; openrouter requires broker success; local is offline-only."},
        },
        "required": ["sources"],
    },
}

TIMELINE_VIEW_SCHEMA = {
    "name": "video_editor_timeline_view",
    "description": "Attach an on-demand visual timeline to the agent context: sampled real frames, timestamps, nearby transcript and waveform. Use for ambiguous cuts, gesture continuity, framing, blink/thumbnail checks, and rendered-output self-evaluation. This is a drill-down tool, not a full-video frame dump.",
    "parameters": {
        "type": "object",
        "properties": {
            "job_id": {"type": "string"},
            "target": {"type": "string", "description": "A prepared source alias such as source_01, or cut/master/final when that artifact exists."},
            "start": {"type": "number", "minimum": 0},
            "end": {"type": "number", "minimum": 0},
            "frames": {"type": "integer", "minimum": 3, "maximum": 8, "default": 6},
            "question": {"type": "string", "maxLength": 240, "description": "What visual decision to inspect, e.g. whether the hand motion makes this seam look abrupt."},
        },
        "required": ["job_id", "target", "start", "end"],
    },
}


DIRECTOR_QA_SCHEMA = {
    "name": "video_editor_director_qa",
    "description": "Run the mandatory artifact-bound visual director gate. Automatically selects opening/risky seam/final composition windows and attaches all of them natively for review.",
    "parameters": {
        "type": "object",
        "properties": {
            "job_id": {"type": "string"},
            "stage": {"type": "string", "enum": ["cut", "master"], "default": "cut"},
        },
        "required": ["job_id", "stage"],
    },
}

DIRECT_SCHEMA = {
    "name": "video_editor_direct",
    "description": "Opus Director: creative cutting, visual QA and enrichment decisions by Claude Opus 5.5. Stage 'cut' authors EDL. Stage 'qa_cut' and 'qa_master' give visual verdicts. Stages 'captions', 'motion', 'look', 'sound' and 'voice' author signed plans (plan_id) for the matching tool; run them only after the cut is verified.",
    "parameters": {
        "type": "object",
        "properties": {
            "job_id": {"type": "string"},
            "stage": {"type": "string", "enum": ["cut", "qa_cut", "qa_master", "captions", "motion", "look", "sound", "voice"]},
            "brief": {"type": "string", "maxLength": 1000, "description": "Optional customer brief or instructions (<= 1000 chars)."},
        },
        "required": ["job_id", "stage"],
    },
}

DIRECTOR_APPROVE_SCHEMA = {
    "name": "video_editor_director_approve",
    "description": "Approve or reject the visual artifact reviewed by Director QA. In opus mode, takes verdict strictly from plan_id authored by video_editor_direct(qa_cut|qa_master).",
    "parameters": {
        "type": "object",
        "properties": {
            "job_id": {"type": "string"},
            "stage": {"type": "string", "enum": ["cut", "master"]},
            "qa_token": {"type": "string", "minLength": 16, "maxLength": 256},
            "plan_id": {"type": "string", "description": "Plan ID from video_editor_direct stage=qa_cut or qa_master (required in opus mode)."},
            "verdict": {"type": "string", "enum": ["pass", "fix"]},
            "summary": {"type": "string", "minLength": 8, "maxLength": 1200},
            "cloud_critic_acknowledged": {"type": "boolean", "default": False, "description": "Set true only after reading the native Gemini full-video critic report when one was attached by Director QA."},
            "issues": {"type": "array", "maxItems": 12, "items": {
                "type": "object",
                "properties": {
                    "category": {"type": "string", "enum": ["jump_cut", "gesture", "blink", "framing", "caption", "overlay", "composition", "proof", "thumbnail", "audio_visual_sync", "pacing", "hook", "other"]},
                    "severity": {"type": "string", "enum": ["low", "medium", "high"]},
                    "at": {"type": "number", "minimum": 0},
                    "detail": {"type": "string", "maxLength": 360},
                    "action": {"type": "string", "maxLength": 360},
                },
                "required": ["category", "severity", "detail"],
            }},
        },
        "required": ["job_id", "stage", "qa_token"],
    },
}


TAKES_SCHEMA = {
    "name": "video_editor_takes",
    "description": "Read another page of the prepared phrase transcript and silence cut points. Use when the prepare response did not contain enough transcript to plan the full edit.",
    "parameters": {
        "type": "object",
        "properties": {
            "job_id": {"type": "string"},
            "start_line": {"type": "integer", "minimum": 1, "default": 1},
            "limit": {"type": "integer", "minimum": 1, "maximum": 240, "default": 160},
            "source": {"type": "string", "description": "Optional source alias such as source_01 to limit returned cut-point metadata."},
        },
        "required": ["job_id"],
    },
}

RANGE_PROPERTIES = {
    "source": {"type": "string", "description": "Source alias from prepare, e.g. source_01."},
    "start": {"type": "number", "minimum": 0},
    "end": {"type": "number", "minimum": 0},
    "beat": {"type": "string"},
    "reason": {"type": "string"},
    "zoom": {"type": "number", "minimum": 1.0, "maximum": 1.8},
    "zoom_y": {"type": "number", "minimum": 0.0, "maximum": 1.0},
}

RENDER_SCHEMA = {
    "name": "video_editor_render",
    "description": "Render a video edit cut. In default opus mode, renders strictly from plan_id authored by video_editor_direct. In legacy mode, accepts raw ranges.",
    "parameters": {
        "type": "object",
        "properties": {
            "job_id": {"type": "string"},
            "plan_id": {"type": "string", "description": "Plan ID from video_editor_direct stage=cut (required in opus mode)."},
            "ranges": {"type": "array", "minItems": 1, "maxItems": 80, "items": {"type": "object", "properties": RANGE_PROPERTIES, "required": ["source", "start", "end"]}, "description": "Legacy manual EDL ranges (rejected in opus mode)."},
            "speed": {"type": "number", "minimum": 0.75, "maximum": 1.5, "default": 1.0},
            "grade": {"type": "string", "enum": ["none", "neutral_punch", "warm_lift"], "default": "none"},
            "preview": {"type": "boolean", "default": False},
        },
        "required": ["job_id"],
    },
}

STATUS_SCHEMA = {
    "name": "video_editor_status",
    "description": "Return safe job state and local artifact paths for a prepared or rendered video edit.",
    "parameters": {"type": "object", "properties": {"job_id": {"type": "string"}}, "required": ["job_id"]},
}

FEEDBACK_SCHEMA = {
    "name": "video_editor_feedback",
    "description": "Save an explicit owner correction as durable video-editing taste memory for future jobs. Preserve the user's original words in said when available.",
    "parameters": {
        "type": "object",
        "properties": {
            "area": {"type": "string", "enum": ["general", "cutting", "captions", "motion", "sound", "proof", "framing", "hooks"]},
            "instruction": {"type": "string"},
            "said": {"type": "string", "description": "Optional short verbatim user feedback for auditability."},
        },
        "required": ["area", "instruction"],
    },
}


def _visual_guard(args: dict[str, Any]) -> dict[str, Any] | str:
    """Keep successful visual results multimodal; serialize failures safely."""
    try:
        return visual.timeline_view(**args)
    except engine.VideoEditorError as exc:
        logger.warning("video editor visual tool failed: %s", exc)
        return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, separators=(",", ":"))


def _director_guard(args: dict[str, Any]) -> dict[str, Any] | str:
    """Keep successful Director QA packets multimodal; serialize failures."""
    try:
        return director.qa(**args)
    except engine.VideoEditorError as exc:
        logger.warning("video editor director QA failed: %s", exc)
        return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, separators=(",", ":"))



def _guard(fn: Callable[..., dict[str, Any]], args: dict[str, Any]) -> str:
    """Return the JSON-string tool result required by Hermes' agent registry."""
    try:
        result = fn(**args)
    except engine.VideoEditorError as exc:
        logger.warning("video editor tool failed: %s", exc)
        result = {"ok": False, "error": str(exc)}
    return json.dumps(result, ensure_ascii=False, separators=(",", ":"))


def _claude_guard(fn: Callable[[dict[str, Any]], dict[str, Any]], args: dict[str, Any]) -> str:
    try:
        result = fn(args)
    except (claude_studio.ClaudeStudioError, ValueError) as exc:
        logger.warning("claude studio tool failed: %s", exc)
        result = {"ok": False, "error": str(exc)}
    return json.dumps(result, ensure_ascii=False, separators=(",", ":"))


def register(ctx: Any) -> None:
    claude_studio.attach(ctx)
    ctx.register_tool(name="video_editor_prepare", toolset="video_editor", schema=PREPARE_SCHEMA,
                      handler=lambda args, **_: _guard(engine.prepare, args), check_fn=engine.runtime_ready,
                      description="Prepare talking-head footage into transcript + cut points.", emoji="🎬")
    ctx.register_tool(name="video_editor_takes", toolset="video_editor", schema=TAKES_SCHEMA,
                      handler=lambda args, **_: _guard(engine.read_takes, args), check_fn=engine.runtime_ready,
                      description="Page through prepared takes and silence cut points.", emoji="📝")
    ctx.register_tool(name="video_editor_timeline_view", toolset="video_editor", schema=TIMELINE_VIEW_SCHEMA,
                      handler=lambda args, **_: _visual_guard(args), check_fn=engine.runtime_ready,
                      description="Look at sampled real frames plus waveform for a job-local time window.", emoji="👁️", timeout_seconds=120)
    ctx.register_tool(name="video_editor_director_qa", toolset="video_editor", schema=DIRECTOR_QA_SCHEMA,
                      handler=lambda args, **_: _director_guard(args), check_fn=engine.runtime_ready,
                      description="Run mandatory artifact-bound visual Director QA plus optional native full-video critic.", emoji="🎬", timeout_seconds=420)
    ctx.register_tool(name="video_editor_direct", toolset="video_editor", schema=DIRECT_SCHEMA,
                      handler=lambda args, **_: _guard(director.direct, args), check_fn=engine.runtime_ready,
                      description="Opus Director: creative cutting and visual QA decisions by Claude Opus 5.5.", emoji="🎭", timeout_seconds=950)
    ctx.register_tool(name="video_editor_director_approve", toolset="video_editor", schema=DIRECTOR_APPROVE_SCHEMA,
                      handler=lambda args, **_: _guard(director.approve, args), check_fn=engine.runtime_ready,
                      description="Approve or reject the exact visual artifact reviewed by Director QA.", emoji="🧿")
    ctx.register_tool(name="video_editor_render", toolset="video_editor", schema=RENDER_SCHEMA,
                      handler=lambda args, **_: _guard(engine.render, args), check_fn=engine.runtime_ready,
                      description="Render an EDL and verify every edit seam.", emoji="✂️")
    ctx.register_tool(name="video_editor_status", toolset="video_editor", schema=STATUS_SCHEMA,
                      handler=lambda args, **_: _guard(engine.status, args), check_fn=engine.runtime_ready,
                      description="Inspect a video-edit job and its artifacts.", emoji="📦")
    ctx.register_tool(name="video_editor_feedback", toolset="video_editor", schema=FEEDBACK_SCHEMA,
                      handler=lambda args, **_: _guard(engine.feedback, args), check_fn=engine.runtime_ready,
                      description="Persist explicit editing feedback for future videos.", emoji="🧠")
    ctx.register_tool(name="video_editor_captions", toolset="video_editor", schema=CAPTIONS_SCHEMA,
                      handler=lambda args, **_: _guard(enrichment.captions, args), check_fn=engine.runtime_ready,
                      description="Generate output-timeline caption drafts.", emoji="🔤")
    ctx.register_tool(name="video_editor_caption_approve", toolset="video_editor", schema=CAPTION_APPROVE_SCHEMA,
                      handler=lambda args, **_: _guard(enrichment.caption_approve, args), check_fn=engine.runtime_ready,
                      description="Correct and approve captions before final rendering.", emoji="✅")
    ctx.register_tool(name="video_editor_cards", toolset="video_editor", schema=CARDS_SCHEMA,
                      handler=lambda args, **_: _guard(enrichment.cards, args), check_fn=engine.runtime_ready,
                      description="Add timed editorial cards.", emoji="🃏")
    ctx.register_tool(name="video_editor_capture", toolset="video_editor", schema=CAPTURE_SCHEMA,
                      handler=lambda args, **_: _guard(enrichment.capture_page, args), check_fn=engine.runtime_ready,
                      description="Capture a real public page as safe proof B-roll.", emoji="🌐")
    ctx.register_tool(name="video_editor_proof", toolset="video_editor", schema=PROOF_SCHEMA,
                      handler=lambda args, **_: _guard(enrichment.proof, args), check_fn=engine.runtime_ready,
                      description="Place real-page proof B-roll on the timeline.", emoji="🔎")
    ctx.register_tool(name="video_editor_sound", toolset="video_editor", schema=SOUND_SCHEMA,
                      handler=lambda args, **_: _guard(enrichment.sound, args), check_fn=engine.runtime_ready,
                      description="Plan and tune sound effects.", emoji="🔊")
    ctx.register_tool(name="video_editor_look", toolset="video_editor", schema=LOOK_SCHEMA,
                      handler=lambda args, **_: _guard(enrichment.look, args), check_fn=engine.runtime_ready,
                      description="Preview or apply lighting and colour correction.", emoji="💡")
    ctx.register_tool(name="video_editor_master", toolset="video_editor", schema=MASTER_SCHEMA,
                      handler=lambda args, **_: _guard(enrichment.master, args), check_fn=engine.runtime_ready,
                      description="Render the final enriched video package.", emoji="🎞️", timeout_seconds=1200)
    ctx.register_tool(name="video_editor_voice", toolset="video_editor", schema=voice.VOICE_SCHEMA,
                      handler=lambda args, **_: _guard(lambda **kw: voice.synthesize(kw), args), check_fn=engine.runtime_ready,
                      description="Synthesize a Russian voice-over with ElevenLabs v4 Turbo (catalog voices only) and verify it with ASR.", emoji="🎙️", timeout_seconds=300)
    ctx.register_tool(name="video_editor_voices", toolset="video_editor", schema=voice.VOICES_SCHEMA,
                      handler=lambda args, **_: _guard(lambda **kw: voice.list_voices(kw), args), check_fn=engine.runtime_ready,
                      description="List the allowed voice-over voices.", emoji="🗣️")
    ctx.register_tool(name="video_editor_claude", toolset="video_editor", schema=claude_studio.CLAUDE_SCHEMA,
                      handler=lambda args, **_: _claude_guard(claude_studio.start, args), check_fn=claude_studio.available,
                      description="Hand the whole edit to Claude (Opus 5.5) working like a human editor in a sandbox.", emoji="🎬")
    ctx.register_tool(name="video_editor_claude_status", toolset="video_editor", schema=claude_studio.CLAUDE_STATUS_SCHEMA,
                      handler=lambda args, **_: _claude_guard(claude_studio.status, args), check_fn=claude_studio.available,
                      description="What the background Claude editor is doing now, or its finished files.", emoji="⏳", timeout_seconds=660)
    ctx.register_tool(name="video_editor_claude_answer", toolset="video_editor", schema=claude_studio.CLAUDE_ANSWER_SCHEMA,
                      handler=lambda args, **_: _claude_guard(claude_studio.answer, args), check_fn=claude_studio.available,
                      description="Pass the user's reply to the editor's preview questions into the running edit.", emoji="💬")
    cloud_video.register_tools(ctx)
    logger.info("Shared video editor registered (runtime_ready=%s)", engine.runtime_ready())
