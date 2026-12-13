from __future__ import annotations

import json
import threading
import time
from typing import Any

from . import zoom

_contexts: dict[str, dict[str, Any]] = {}
_lock = threading.RLock()


def _platform(value: Any) -> str:
    return str(getattr(value, "value", value) or "").lower()



def _has_workspace_grant(tool_name: str, sender_id: str) -> bool:
    import os
    from pathlib import Path
    if not sender_id or not sender_id.isdigit():
        return False
    try:
        wm_p = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes")).expanduser() / "workspace-members.json"
        if not wm_p.is_file():
            return False
        data = json.loads(wm_p.read_text(encoding="utf-8"))
        now = int(time.time())
        for g in (data.get("grants") or []):
            if str(g.get("member_user_id")) == sender_id and g.get("tool_name") == tool_name and int(g.get("expires_at") or 0) > now:
                return True
    except Exception:
        return False
    return False


def register(ctx) -> None:
    from hermes_cli.config import load_config

    cfg = load_config()
    tg = cfg.get("platforms", {}).get("telegram", {})
    home_id = str(tg.get("home_channel", {}).get("chat_id") or "")
    allowed = {home_id} if home_id else set()
    allowed.update(str(x) for x in tg.get("extra", {}).get("allow_admin_from", []) if x)
    if not allowed:
        raise ValueError("zoom_allowed_users_missing")

    def observe(*, session_id="", turn_id="", sender_id="", platform="", chat_type="",
                raw_user_message=None, user_message=None, is_internal_event=None, **kwargs):
        has_text = any(isinstance(v, str) and v.strip() for v in (raw_user_message, user_message))
        ok = (_platform(platform) == "telegram" and _platform(chat_type) == "dm"
              and str(sender_id) in allowed and is_internal_event is False and has_text)
        with _lock:
            if ok and session_id and turn_id:
                _contexts[str(session_id)] = {"turn": str(turn_id), "expires": time.monotonic() + 1200,
                                              "sender": str(sender_id)}
            elif session_id:
                _contexts.pop(str(session_id), None)
        return None

    def current(session_id: str) -> dict[str, Any]:
        value = _contexts.get(str(session_id), {})
        return value if value.get("expires", 0) > time.monotonic() else {}

    def guard(*, tool_name="", args=None, session_id="", turn_id="", tool_call_id="", **kwargs):
        if tool_name not in {"zoom_check", "zoom_create"}:
            return None
        state = current(str(session_id))
        if not state or state.get("turn") != str(turn_id):
            return {"action": "block", "message": "Zoom доступен только из текущей лички владельца или tech-admin."}
        if tool_name == "zoom_check":
            return None
        if not isinstance(args, dict):
            return {"action": "block", "message": "Некорректные параметры Zoom-встречи."}
        preview = {
            "title": args.get("title"), "start": args.get("start"),
            "duration": args.get("duration"), "timezone": args.get("timezone", "Europe/Moscow")}
        detail = json.dumps(preview, ensure_ascii=False, sort_keys=True)
        return {"action": "approve",
                "rule_key": f"zoom-create:{session_id}:{turn_id}:{tool_call_id}",
                "message": "Создать эту Zoom-встречу?\n" + detail}

    def wrap(function):
        def handler(args, *, session_id="", **kwargs):
            try:
                if not current(str(session_id)):
                    raise ValueError("owner_or_tech_dm_required")
                result = function(args)
                return json.dumps(result, ensure_ascii=False)
            except Exception as exc:
                error = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
                return json.dumps({"ok": False, "error": error}, ensure_ascii=False)
        return handler

    ctx.register_tool(name="zoom_check", toolset="zoom_assistant", schema=zoom.CHECK_SCHEMA,
                      handler=wrap(zoom.check), check_fn=zoom.available, emoji="🔎")
    ctx.register_tool(name="zoom_create", toolset="zoom_assistant", schema=zoom.CREATE_SCHEMA,
                      handler=wrap(zoom.create), check_fn=zoom.available, emoji="🎥")
    ctx.register_hook("pre_llm_call", observe)
    ctx.register_hook("pre_tool_call", guard)
