#!/usr/bin/env python3
from __future__ import annotations

import argparse
import fcntl
import importlib.util
import json
import os
import re
import tempfile
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml


PROFILE_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
MAX_PER_RUN = 3
MAX_MESSAGE_CHARS = 3900


def load_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        values[key] = value
    return values


def resolve_value(value: Any, env: dict[str, str]) -> str:
    text = str(value or "").strip()
    match = re.fullmatch(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", text)
    if match:
        return env.get(match.group(1), "").strip()
    return text


def load_fathom_plugin(home: Path):
    path = home / "plugins" / "fathom-assistant" / "fathom.py"
    if not path.is_file():
        raise RuntimeError("fathom_plugin_missing")
    spec = importlib.util.spec_from_file_location("hermes_fathom_owner_watcher", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("fathom_plugin_load_failed")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def clean_markdown(text: str) -> str:
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = text.replace("**", "").replace("__", "")
    text = re.sub(r"\s+", " ", text).strip()
    return text


def summary_bullets(summary: str, limit: int = 5) -> list[str]:
    blocks = re.split(r"(?m)^##\s+", summary or "")
    preferred: list[str] = []
    fallback: list[str] = []
    for block in blocks:
        lines = block.splitlines()
        heading = lines[0].strip().lower() if lines else ""
        bullets = []
        for line in lines[1:]:
            stripped = line.strip()
            if stripped.startswith(("- ", "* ")):
                value = clean_markdown(stripped[2:])
                if value:
                    bullets.append(value)
        if any(word in heading for word in ("основные", "вывод", "решени", "summary", "key")):
            preferred.extend(bullets)
        fallback.extend(bullets)
    result = preferred or fallback
    unique: list[str] = []
    for item in result:
        if item not in unique:
            unique.append(item)
        if len(unique) >= limit:
            break
    return unique


def build_message(bundle: dict[str, Any]) -> str:
    title = str(bundle.get("title") or "Zoom-встреча").strip()
    speakers = [str(x).strip() for x in (bundle.get("speakers") or []) if str(x).strip()]
    summary = str(bundle.get("summary") or "")
    bullets = summary_bullets(summary)
    actions = [x for x in (bundle.get("action_items") or []) if isinstance(x, dict)]
    url = str(bundle.get("recording_url") or "").strip()

    parts = [f"🎙 Встреча разобрана\n{title}"]
    if bullets:
        parts.append("Главное:\n" + "\n".join(f"• {x}" for x in bullets))
    if actions:
        rows = []
        for item in actions[:8]:
            description = clean_markdown(str(item.get("description") or ""))
            if not description:
                continue
            assignee = clean_markdown(str(item.get("assignee") or "")) or "не назначен"
            mark = "✅" if item.get("completed") else "☐"
            rows.append(f"{mark} {assignee}: {description}")
        if rows:
            parts.append("Задачи:\n" + "\n".join(rows))
    if speakers:
        parts.append("Участники: " + ", ".join(speakers[:8]))
    if url:
        parts.append("Запись: " + url)
    message = "\n\n".join(parts)
    if len(message) > MAX_MESSAGE_CHARS:
        message = message[: MAX_MESSAGE_CHARS - 1].rstrip() + "…"
    return message


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass


# 2026-11-06: bots on the local Bot API server must never be called through the cloud API:
# one cloud request logs the bot into the cloud and breaks update delivery to the local server.
CLOUD_BOT_API = "https://api.telegram.org/bot"
TELEGRAM_API_BASE = CLOUD_BOT_API


def set_telegram_api_base(telegram: dict) -> None:
    global TELEGRAM_API_BASE
    telegram = telegram or {}
    TELEGRAM_API_BASE = str((telegram.get("extra") or {}).get("base_url") or telegram.get("base_url") or "").strip().rstrip("/") or CLOUD_BOT_API


def send_telegram(bot_token: str, owner_id: int, text: str) -> None:
    body = urllib.parse.urlencode(
        {
            "chat_id": str(owner_id),
            "text": text,
            "disable_web_page_preview": "true",
        }
    ).encode()
    request = urllib.request.Request(
        f"{TELEGRAM_API_BASE}{bot_token}/sendMessage",
        data=body,
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        payload = json.load(response)
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        raise RuntimeError("telegram_send_failed")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--send-latest", action="store_true")
    args = parser.parse_args()

    if not PROFILE_RE.fullmatch(args.profile):
        raise SystemExit("invalid_profile")

    home = Path("/home") / args.profile / ".hermes"
    if not home.is_dir():
        raise SystemExit("profile_home_missing")

    env = load_env(home / ".env")
    for key, value in env.items():
        os.environ.setdefault(key, value)
    os.environ.update(
        {
            "HOME": str(home.parent),
            "USER": args.profile,
            "LOGNAME": args.profile,
            "HERMES_HOME": str(home),
        }
    )

    config = yaml.safe_load((home / "config.yaml").read_text()) or {}
    telegram = ((config.get("platforms") or {}).get("telegram") or {})
    set_telegram_api_base(telegram)
    bot_token = resolve_value(telegram.get("token"), env)
    if not bot_token:
        bot_token = env.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not bot_token:
        raise SystemExit("telegram_bot_token_missing")

    settings = json.loads(
        (home / "plugins" / "passive-secretary" / "settings.json").read_text()
    )
    owners = settings.get("owner_telegram_user_ids") or []
    if len(owners) != 1:
        raise SystemExit("exactly_one_owner_required")
    owner_id = int(owners[0])

    if args.dry_run:
        fathom = load_fathom_plugin(home)
        if not fathom.available():
            raise SystemExit("fathom_unavailable")
        meetings = fathom.list_meetings(max_pages=1)
        meetings = [
            m for m in meetings
            if isinstance(m, dict) and m.get("recording_id")
        ]
        meetings.sort(key=lambda x: str(x.get("created_at") or ""))
        candidates = meetings[-1:] if args.send_latest else meetings[-MAX_PER_RUN:]
        for meeting in candidates:
            recording_id = str(meeting["recording_id"])
            bundle = fathom.meeting_bundle({"recording_id": recording_id})
            message = build_message(bundle)
            print(
                json.dumps(
                    {
                        "recording_id": recording_id,
                        "title": bundle.get("title"),
                        "message_chars": len(message),
                        "action_items": len(bundle.get("action_items") or []),
                        "transcript_segments": bundle.get("transcript_segments"),
                    },
                    ensure_ascii=False,
                )
            )
        print(f"DRY_RUN_OK candidates={len(candidates)}")
        return 0

    state_dir = home / "fathom-watch"
    state_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(state_dir, 0o700)
    lock_path = state_dir / "watcher.lock"
    state_path = state_dir / "state.json"

    with lock_path.open("a+") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

        fathom = load_fathom_plugin(home)
        if not fathom.available():
            raise SystemExit("fathom_unavailable")

        meetings = fathom.list_meetings(max_pages=1)
        meetings = [m for m in meetings if isinstance(m, dict) and m.get("recording_id")]
        meetings.sort(key=lambda x: str(x.get("created_at") or ""))

        if state_path.is_file():
            state = json.loads(state_path.read_text())
        else:
            state = {"schema_version": 1, "processed_recording_ids": []}
        processed = {str(x) for x in state.get("processed_recording_ids") or []}

        if not state_path.is_file() and not args.send_latest:
            processed.update(str(m["recording_id"]) for m in meetings)
            state["processed_recording_ids"] = sorted(processed)
            state["last_checked_at"] = datetime.now(timezone.utc).isoformat()
            atomic_write_json(state_path, state)
            print(f"BOOTSTRAP_SEEDED count={len(processed)}")
            return 0

        if args.send_latest:
            candidates = meetings[-1:] if meetings else []
        else:
            candidates = [m for m in meetings if str(m["recording_id"]) not in processed]
            candidates = candidates[:MAX_PER_RUN]

        sent = 0
        for meeting in candidates:
            recording_id = str(meeting["recording_id"])
            bundle = fathom.meeting_bundle({"recording_id": recording_id})
            if not str(bundle.get("summary") or "").strip():
                continue
            if int(bundle.get("transcript_segments") or 0) <= 0:
                continue
            message = build_message(bundle)
            if args.dry_run:
                print(
                    json.dumps(
                        {
                            "recording_id": recording_id,
                            "title": bundle.get("title"),
                            "message_chars": len(message),
                            "action_items": len(bundle.get("action_items") or []),
                            "transcript_segments": bundle.get("transcript_segments"),
                        },
                        ensure_ascii=False,
                    )
                )
                continue
            send_telegram(bot_token, owner_id, message)
            processed.add(recording_id)
            sent += 1
            state["processed_recording_ids"] = sorted(processed)
            state["last_sent_recording_id"] = recording_id
            state["last_sent_at"] = datetime.now(timezone.utc).isoformat()
            atomic_write_json(state_path, state)

        if args.dry_run:
            print(f"DRY_RUN_OK candidates={len(candidates)}")
            return 0

        state["processed_recording_ids"] = sorted(processed)
        state["last_checked_at"] = datetime.now(timezone.utc).isoformat()
        atomic_write_json(state_path, state)
        print(f"OK candidates={len(candidates)} sent={sent}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
