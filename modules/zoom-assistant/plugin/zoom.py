from __future__ import annotations

from datetime import datetime, timezone
import os
import re
import time

import httpx

BASE_URL = "https://gateway.maton.ai/zoom/v2"
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


def _headers() -> dict[str, str]:
    key = (os.getenv("MCP_MATON_API_KEY") or "").strip()
    if not key:
        raise ValueError("maton_key_missing")
    return {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}


def available() -> bool:
    return bool((os.getenv("MCP_MATON_API_KEY") or "").strip())


def _start(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("invalid_start_time") from exc
    if parsed.tzinfo is None:
        raise ValueError("start_timezone_required")
    if parsed.astimezone(timezone.utc) <= datetime.now(timezone.utc):
        raise ValueError("start_must_be_future")
    return parsed


def _topic(title: str, request_id: str) -> str:
    clean = " ".join((title or "").split()).strip()
    if not clean or len(clean) > 160:
        raise ValueError("invalid_topic")
    if not REQUEST_ID_RE.fullmatch(request_id or ""):
        raise ValueError("invalid_request_id")
    tag = (os.getenv("HERMES_ZOOM_TAG") or "HERMES").strip() or "HERMES"
    return f"{clean} [{tag}:{request_id}]"


def _safe(meeting: dict, *, reused: bool) -> dict:
    meeting_id = meeting.get("id")
    join_url = meeting.get("join_url")
    if not meeting_id or not join_url:
        raise ValueError("zoom_response_incomplete")
    return {
        "ok": True,
        "reused": reused,
        "meeting_id": str(meeting_id),
        "join_url": join_url,
        "topic": meeting.get("topic"),
        "start_time": meeting.get("start_time"),
        "duration": meeting.get("duration"),
        "timezone": meeting.get("timezone"),
    }


def check(_: dict | None = None) -> dict:
    try:
        response = httpx.get(f"{BASE_URL}/users/me", headers=_headers(), timeout=30)
    except httpx.TimeoutException as exc:
        raise ValueError("zoom_check_timeout") from exc
    return {"ok": response.status_code == 200, "http_status": response.status_code,
            "external_writes_performed": False}


def _find_existing(client: httpx.Client, topic: str) -> list[dict]:
    matches: list[dict] = []
    token = ""
    for _ in range(5):
        params = {"type": "scheduled", "page_size": 100}
        if token:
            params["next_page_token"] = token
        response = client.get(f"{BASE_URL}/users/me/meetings", headers=_headers(), params=params)
        if response.status_code != 200:
            raise ValueError(f"zoom_list_failed:{response.status_code}")
        payload = response.json() if response.content else {}
        for item in payload.get("meetings", []) if isinstance(payload, dict) else []:
            if item.get("topic") == topic:
                matches.append(item)
        token = str(payload.get("next_page_token") or "") if isinstance(payload, dict) else ""
        if not token:
            break
    return matches


def create(args: dict) -> dict:
    allowed = {"title", "start", "duration", "timezone", "request_id"}
    if set(args) - allowed:
        raise ValueError("invalid_zoom_fields")
    start = _start(str(args.get("start") or ""))
    duration = int(args.get("duration") or 0)
    timezone_name = str(args.get("timezone") or "Europe/Moscow")
    if not 5 <= duration <= 480:
        raise ValueError("invalid_duration")
    if timezone_name != "Europe/Moscow":
        raise ValueError("unsupported_timezone")
    topic = _topic(str(args.get("title") or ""), str(args.get("request_id") or ""))
    body = {
        "topic": topic,
        "type": 2,
        "start_time": start.isoformat(),
        "duration": duration,
        "timezone": timezone_name,
        "settings": {"host_video": False, "participant_video": False,
                     "waiting_room": True, "join_before_host": False},
    }
    with httpx.Client(timeout=40) as client:
        existing = _find_existing(client, topic)
        if len(existing) > 1:
            raise ValueError("duplicate_meetings_detected")
        if existing:
            result = _safe(existing[0], reused=True)
            result["external_writes_performed"] = False
            return result
        created: dict | None = None
        try:
            response = client.post(f"{BASE_URL}/users/me/meetings", headers=_headers(), json=body)
            if response.status_code not in (200, 201):
                raise ValueError(f"zoom_create_failed:{response.status_code}")
            created = response.json()
        except httpx.TimeoutException:
            for _ in range(4):
                time.sleep(3)
                matches = _find_existing(client, topic)
                if len(matches) == 1:
                    created = matches[0]
                    break
                if len(matches) > 1:
                    raise ValueError("duplicate_meetings_detected")
            if created is None:
                raise ValueError("zoom_create_timeout_ambiguous")
        meeting_id = created.get("id") if isinstance(created, dict) else None
        if not meeting_id:
            raise ValueError("zoom_response_incomplete")
        fetched = client.get(f"{BASE_URL}/meetings/{meeting_id}", headers=_headers())
        if fetched.status_code != 200:
            raise ValueError(f"zoom_readback_failed:{fetched.status_code}")
        meeting = fetched.json()
        if meeting.get("topic") != topic or int(meeting.get("duration", 0)) != duration:
            raise ValueError("zoom_readback_mismatch")
        result = _safe(meeting, reused=False)
        result["external_writes_performed"] = True
        return result


CHECK_SCHEMA = {"name": "zoom_check", "description": "Проверить живое подключение Zoom через Maton без изменений.",
    "parameters": {"type": "object", "properties": {}, "additionalProperties": False}}
CREATE_SCHEMA = {"name": "zoom_create", "description": "Создать Zoom-встречу после явного запроса владельца. Возвращает только безопасную join_url; start_url не раскрывается.",
    "parameters": {"type": "object", "properties": {
        "title": {"type": "string"}, "start": {"type": "string", "description": "ISO 8601 с timezone, например 2026-09-12T15:00:00+03:00"},
        "duration": {"type": "integer", "minimum": 5, "maximum": 480},
        "timezone": {"type": "string", "enum": ["Europe/Moscow"]},
        "request_id": {"type": "string", "description": "Уникальный id 8-64 символов для защиты от дублей"}},
        "required": ["title", "start", "duration", "request_id"], "additionalProperties": False}}
