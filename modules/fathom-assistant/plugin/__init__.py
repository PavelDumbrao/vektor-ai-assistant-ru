from __future__ import annotations
import json
from . import fathom

RECENT_SCHEMA={"name":"fathom_recent_meetings","description":"Читает недавние встречи и action items Fathom через Maton. Только чтение.","parameters":{"type":"object","properties":{"created_after":{"type":"string"},"created_before":{"type":"string"},"include_action_items":{"type":"boolean","default":True},"max_pages":{"type":"integer","default":2},"limit":{"type":"integer","default":10}},"required":[]}}
SUMMARY_SCHEMA={"name":"fathom_meeting_summary","description":"Получает summary одной записи Fathom по recording_id. Только чтение.","parameters":{"type":"object","properties":{"recording_id":{"type":["integer","string"]},"max_chars":{"type":"integer","default":12000}},"required":["recording_id"]}}
TRANSCRIPT_SCHEMA={"name":"fathom_meeting_transcript","description":"Читает transcript Fathom по recording_id. Только чтение.","parameters":{"type":"object","properties":{"recording_id":{"type":["integer","string"]},"query":{"type":"string"},"max_segments":{"type":"integer","default":80}},"required":["recording_id"]}}
BUNDLE_SCHEMA={"name":"fathom_meeting_bundle","description":"Компактный пакет встречи для качественного саммари: тема, спикеры, таймкоды, action items, Fathom summary и ссылка на запись.","parameters":{"type":"object","properties":{"recording_id":{"type":["integer","string"]}},"required":["recording_id"]}}

def _wrap(fn):
    def handler(args, **_):
        try:
            return json.dumps({"ok":True, **fn(args)}, ensure_ascii=False)
        except Exception as exc:
            return json.dumps({"ok":False,"error":type(exc).__name__,"message":str(exc)}, ensure_ascii=False)
    return handler

def register(ctx) -> None:
    ctx.register_tool(name="fathom_recent_meetings",toolset="fathom_assistant",schema=RECENT_SCHEMA,handler=_wrap(fathom.recent_meetings),check_fn=fathom.available,emoji="🎙️")
    ctx.register_tool(name="fathom_meeting_summary",toolset="fathom_assistant",schema=SUMMARY_SCHEMA,handler=_wrap(fathom.meeting_summary),check_fn=fathom.available,emoji="📝")
    ctx.register_tool(name="fathom_meeting_transcript",toolset="fathom_assistant",schema=TRANSCRIPT_SCHEMA,handler=_wrap(fathom.transcript),check_fn=fathom.available,emoji="🗣️")
    ctx.register_tool(name="fathom_meeting_bundle",toolset="fathom_assistant",schema=BUNDLE_SCHEMA,handler=_wrap(fathom.meeting_bundle),check_fn=fathom.available,emoji="📋")
