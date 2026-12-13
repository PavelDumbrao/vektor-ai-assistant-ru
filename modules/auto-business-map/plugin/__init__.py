from __future__ import annotations
import json
from . import business_map

SCHEMA={
  "name":"business_map_get",
  "description":"Read the owner's current Auto Business Map. Use for broad company context, domains, people, projects, systems and risks; confirm concrete facts in Passive Secretary.",
  "parameters":{"type":"object","properties":{
    "section":{"type":"string","enum":["overview","domains","people","projects","systems","risks","sources","all"],"default":"overview"},
    "query":{"type":"string","maxLength":120,"description":"Optional human keyword filter."}
  },"additionalProperties":False}
}

def handler(args, **_):
    try: return json.dumps({"ok":True,"map":business_map.get_map(args or {})},ensure_ascii=False)
    except Exception as exc: return json.dumps({"ok":False,"error":type(exc).__name__},ensure_ascii=False)

def register(ctx) -> None:
    ctx.register_tool(name="business_map_get",toolset="auto_business_map",schema=SCHEMA,handler=handler,check_fn=business_map.available,emoji="🗺️")
