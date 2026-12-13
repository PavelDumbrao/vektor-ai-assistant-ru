"""Harness rules the agent cannot talk its way around: no freehand pixels, no building on a video it has not watched."""
from __future__ import annotations

from . import config, state

GATED_TOOLS = {"mcp__studio__deliver", "mcp__studio__render_graphics", "mcp__studio__master"}


def _deny(reason: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


async def pre_tool_use(input_data, tool_use_id, context) -> dict:
    name = input_data.get("tool_name", "")
    tool_input = input_data.get("tool_input") or {}
    if name == "Bash":
        cmd = str(tool_input.get("command", ""))
        for pat in config.FORBIDDEN_BASH:
            if pat in cmd:
                state.event("denied_bash", pattern=pat, command=cmd[:300])
                return _deny(f"Студия: пиксели создаются только инструментами студии, не руками ({pat}). "
                             f"Разрешено в Bash: {config.ALLOWED_BASH_HINT}. Для нарезки — cut, для графики — "
                             "render_graphics, для итогового файла — master/deliver.")
        if " out/" in cmd or cmd.startswith("out/") or "> out/" in cmd:
            return _deny("Студия: в out/ пишут только master и deliver.")
    if name in GATED_TOOLS:
        missing = state.unviewed()
        if missing:
            state.event("denied_unwatched", tool=name, missing=missing[:6])
            return _deny("Студия: сначала посмотри последнюю версию видео. Не открыты листы: "
                         + ", ".join(missing[:6]) + ". Открой их инструментом Read и только потом продолжай.")
    return {}


async def post_tool_use(input_data, tool_use_id, context) -> dict:
    if input_data.get("tool_name") == "Read":
        path = str((input_data.get("tool_input") or {}).get("file_path", ""))
        if path.lower().endswith((".jpg", ".jpeg", ".png")):
            state.mark_seen(path)
    return {}
