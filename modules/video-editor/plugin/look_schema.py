LOOK_SCHEMA = {
    "name": "video_editor_look",
    "description": "Preview or apply lighting correction and colour grade to the verified cut without overwriting the original. In opus mode pass plan_id from video_editor_direct(stage=look) only (applies the plan). Legacy mode: preview first, inspect the comparison, then apply.",
    "parameters": {
        "type": "object",
        "properties": {
            "job_id": {"type": "string"},
            "plan_id": {"type": "string", "description": "Plan ID from video_editor_direct stage=look (required in opus mode)."},
            "preset": {"type": "string", "enum": ["none", "warm_lift", "neutral_punch", "cool_clean"], "description": "Legacy mode only (default neutral_punch)."},
            "strength": {"type": "string", "enum": ["subtle", "normal", "strong"], "description": "Legacy mode only (default normal)."},
            "apply": {"type": "boolean", "default": False},
            "at": {"type": "number", "minimum": 0, "description": "Optional comparison frame time in output seconds."},
        },
        "required": ["job_id"],
    },
}
