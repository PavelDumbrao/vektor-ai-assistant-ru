"""Safe multi-tenant two-stage publisher for an owner's Telegram channel.

Security guarantees:
- Hard env-pinned target: target channel is read ONLY from HERMES_ALLOWED_CHANNEL
  (and optional HERMES_ALLOWED_CHANNEL_ID) in ~/.hermes/.env / process env.
  No tool accepts an arbitrary chat_id or channel argument from the LLM (anti-PI).
- Bot token is read from TELEGRAM_BOT_TOKEN (or ~/.hermes/.env) and scrubbed from
  every error/log/return path.
- Local Bot API first (TELEGRAM_LOCAL_BOT_API_URL, default http://127.0.0.1:8082),
  with cloud fallback (https://api.telegram.org) ONLY on TCP connection failure
  so local Bot API sessions are never logged out on HTTP 4xx errors.
- Media uploads restricted to regular non-symlink image/video files inside
  ~/workspace or ~/.hermes, bound by SHA-256 at stage time.
- Publication requires owner_confirmed is True and a non-expired (<24h) staged draft.
"""
from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import secrets
import stat
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx

DRAFT_ID_RE = re.compile(r"^draft_[0-9]{8}_[0-9]{6}_[0-9a-f]{8}$")
DRAFT_TTL_SECONDS = 24 * 3600

PHOTO_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp"})
VIDEO_EXTS = frozenset({".mp4", ".mov", ".m4v"})
MAX_PHOTO_BYTES = 10 * 1024 * 1024
MAX_VIDEO_BYTES = 1024 * 1024 * 1024
MAX_TEXT_CHARS = 4096
MAX_CAPTION_CHARS = 1024
ALLOWED_PARSE_MODES = frozenset({"HTML", "Markdown", "MarkdownV2", ""})

FORBIDDEN_HERMES_SUBDIRS = frozenset({
    "plugins",
    "sessions",
    "pairing",
    "auth.json",
    ".env",
    "config.yaml",
    "state.db",
})


class ChannelPublisherError(RuntimeError):
    def __init__(self, code: str, message: str = "", **extra: Any) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.extra = extra


def _profile_roots() -> tuple[Path, Path, Path, Path, Path]:
    hermes_env = (os.environ.get("HERMES_HOME") or "").strip()
    if hermes_env:
        hermes_home = Path(hermes_env).expanduser().resolve()
        profile_home = hermes_home.parent
    else:
        profile_home = Path.home().resolve()
        hermes_home = profile_home / ".hermes"
    workspace_root = profile_home / "workspace"
    state_dir = hermes_home / "channel_publisher"
    return profile_home, hermes_home, workspace_root, state_dir / "drafts", state_dir / "channel_audit.jsonl"


def _read_dotenv_var(key: str) -> str:
    _, hermes_home, _, _, _ = _profile_roots()
    env_file = hermes_home / ".env"
    if not env_file.is_file():
        return ""
    prefix = f"{key}="
    try:
        for line in env_file.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if s.startswith(prefix):
                return s.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        return ""
    return ""


def _get_env(key: str) -> str:
    return (os.environ.get(key) or _read_dotenv_var(key) or "").strip()


def available() -> bool:
    return bool(_get_bot_token(optional=True) and (_get_env("HERMES_ALLOWED_CHANNEL") or _get_env("HERMES_ALLOWED_CHANNEL_ID")))


def _get_bot_token(*, optional: bool = False) -> str:
    token = _get_env("TELEGRAM_BOT_TOKEN")
    if not token and not optional:
        raise ChannelPublisherError("bot_token_missing", "TELEGRAM_BOT_TOKEN не найден в окружении профиля.")
    return token


def _scrub(value: str, token: str) -> str:
    text = str(value or "")
    if token:
        text = text.replace(token, "<REDACTED_BOT_TOKEN>")
    return re.sub(r"\d{8,12}:[A-Za-z0-9_-]{25,60}", "<REDACTED_BOT_TOKEN>", text)


def _resolve_channel_policy() -> tuple[str, int | None]:
    channel = _get_env("HERMES_ALLOWED_CHANNEL")
    raw_id = _get_env("HERMES_ALLOWED_CHANNEL_ID")
    chat_id: int | None = None
    if raw_id:
        try:
            chat_id = int(raw_id)
        except ValueError as exc:
            raise ChannelPublisherError("invalid_channel_id", "HERMES_ALLOWED_CHANNEL_ID должен быть целым числом вида -100...") from exc
    if not channel and chat_id is None:
        raise ChannelPublisherError(
            "channel_not_configured",
            "Целевой канал не задан. Укажите HERMES_ALLOWED_CHANNEL=@channel_username (и опционально HERMES_ALLOWED_CHANNEL_ID) в ~/.hermes/.env.",
        )
    if channel and not channel.startswith("@") and not channel.lstrip("-").isdigit():
        channel = "@" + channel
    return channel or str(chat_id), chat_id


def _matches_policy(actual_chat_id: Any, actual_username: str, expected_channel: str, expected_chat_id: int | None) -> bool:
    norm_user = actual_username.strip().lstrip("@").lower()
    exp_user = expected_channel.strip().lstrip("@").lower() if expected_channel.startswith("@") else ""
    if expected_chat_id is not None and actual_chat_id == expected_chat_id:
        return True
    if exp_user and norm_user == exp_user:
        return True
    if expected_channel.lstrip("-").isdigit() and str(actual_chat_id) == expected_channel:
        return True
    return False


def _normalize_api_root(raw_url: str) -> str:
    clean = raw_url.strip().rstrip("/")
    if clean.endswith("/bot"):
        clean = clean[:-4]
    return clean


def _bot_api_call(
    method: str,
    *,
    data: dict[str, Any] | None = None,
    files: dict[str, Any] | None = None,
    timeout: float = 45.0,
) -> tuple[dict[str, Any], str]:
    token = _get_bot_token()
    local_root = _normalize_api_root(
        os.environ.get("TELEGRAM_LOCAL_BOT_API_URL", "http://127.0.0.1:8082")
    )
    cloud_root = "https://api.telegram.org"

    endpoints = [(local_root, "local"), (cloud_root, "cloud_fallback")]
    last_err = "bot_api_unreachable"

    for root, label in endpoints:
        url = f"{root}/bot{token}/{method}"
        try:
            with httpx.Client(timeout=timeout) as client:
                if files:
                    resp = client.post(url, data=data or {}, files=files)
                else:
                    resp = client.post(url, json=data or {})
            try:
                payload = resp.json()
            except ValueError:
                payload = {"ok": False, "error_code": resp.status_code, "description": "non_json_response"}
            if not isinstance(payload, dict):
                payload = {"ok": False, "error_code": resp.status_code, "description": "invalid_payload"}
            if "description" in payload:
                payload["description"] = _scrub(str(payload["description"]), token)
            return payload, label
        except httpx.ConnectError as exc:
            last_err = _scrub(f"{type(exc).__name__}: local Bot API connection failed", token)
            continue
        except httpx.HTTPError as exc:
            last_err = _scrub(type(exc).__name__, token)
            break

    raise ChannelPublisherError("bot_api_transport_error", f"Ошибка соединения с Telegram Bot API ({last_err}).")


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path, 0o700)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    _ensure_private_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=".draft-", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _append_audit(event: str, details: dict[str, Any]) -> None:
    _, _, _, _, audit_log = _profile_roots()
    _ensure_private_dir(audit_log.parent)
    record = {
        "ts": int(time.time()),
        "iso_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "event": event,
        **details,
    }
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(audit_log), flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        line = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        os.write(fd, line)
        os.fsync(fd)
    finally:
        os.close(fd)


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _validate_media_path(raw_path: str) -> tuple[Path, str, str]:
    _, hermes_home, workspace_root, _, _ = _profile_roots()
    raw = Path(raw_path.strip())
    if not raw.is_absolute():
        raise ChannelPublisherError(
            "media_path_not_absolute",
            f"media_path должен быть абсолютным путём внутри {workspace_root} или {hermes_home}.",
        )
    cur = Path("/")
    for part in raw.parts[1:]:
        cur = cur / part
        try:
            st = cur.lstat()
        except FileNotFoundError as exc:
            raise ChannelPublisherError("media_file_not_found", f"Файл не найден: {raw}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise ChannelPublisherError("media_symlink_rejected", "Симлинки для media_path запрещены.")

    resolved = raw.resolve(strict=True)
    info = resolved.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ChannelPublisherError("media_not_regular_file", "media_path должен указывать на обычный файл.")

    in_workspace = _is_within(resolved, workspace_root)
    in_hermes = _is_within(resolved, hermes_home)
    if not (in_workspace or in_hermes):
        raise ChannelPublisherError(
            "media_outside_allowed_roots",
            f"Медиафайлы разрешены только из {workspace_root} или {hermes_home}.",
        )

    if in_hermes:
        rel_parts = resolved.relative_to(hermes_home).parts
        if rel_parts and rel_parts[0] in FORBIDDEN_HERMES_SUBDIRS:
            raise ChannelPublisherError("media_forbidden_path", "Доступ к служебным файлам .hermes запрещён.")

    ext = resolved.suffix.lower()
    if ext in PHOTO_EXTS:
        media_kind = "photo"
        max_bytes = MAX_PHOTO_BYTES
    elif ext in VIDEO_EXTS:
        media_kind = "video"
        max_bytes = MAX_VIDEO_BYTES
    else:
        raise ChannelPublisherError(
            "media_unsupported_extension",
            f"Неподдерживаемое расширение {ext!r}. Разрешены фото (.jpg/.jpeg/.png/.webp) и видео (.mp4/.mov/.m4v).",
        )

    if info.st_size <= 0 or info.st_size > max_bytes:
        raise ChannelPublisherError(
            "media_invalid_size",
            f"Недопустимый размер медиафайла ({info.st_size} байт).",
        )

    h = hashlib.sha256()
    with resolved.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)

    return resolved, media_kind, h.hexdigest()


def check_access(_args: dict[str, Any] | None = None) -> dict[str, Any]:
    expected_channel, expected_chat_id = _resolve_channel_policy()
    me_payload, api_mode = _bot_api_call("getMe", timeout=15.0)
    if not me_payload.get("ok") or not isinstance(me_payload.get("result"), dict):
        raise ChannelPublisherError(
            "get_me_failed",
            f"Не удалось проверить бота через Bot API: {me_payload.get('description') or 'unknown'}",
        )
    me = me_payload["result"]
    bot_id = int(me["id"])
    bot_username = "@" + str(me.get("username") or "assistant_bot").lstrip("@")

    chat_payload, _ = _bot_api_call("getChat", data={"chat_id": expected_channel}, timeout=15.0)
    if not chat_payload.get("ok") and expected_chat_id is not None:
        chat_payload_num, _ = _bot_api_call("getChat", data={"chat_id": expected_chat_id}, timeout=15.0)
        if chat_payload_num.get("ok"):
            chat_payload = chat_payload_num

    setup_instructions = (
        f"Чтобы включить публикацию в {expected_channel}, добавьте бота {bot_username} "
        f"администратором канала:\n"
        f"1. Откройте канал {expected_channel} в Telegram → Управление каналом → Администраторы.\n"
        f"2. Нажмите «Добавить администратора» и выберите {bot_username}.\n"
        f"3. Включите право «Публикация сообщений» (остальные права можно отключить) и сохраните."
    )

    if not chat_payload.get("ok") or not isinstance(chat_payload.get("result"), dict):
        return {
            "ok": True,
            "ready_to_publish": False,
            "channel": expected_channel,
            "expected_chat_id": expected_chat_id,
            "bot_id": bot_id,
            "bot_username": bot_username,
            "api_mode": api_mode,
            "chat_reachable": False,
            "member_status": "not_accessible",
            "can_post_messages": False,
            "telegram_description": chat_payload.get("description") or "chat not accessible",
            "status_ru": f"Канал {expected_channel} пока недоступен боту {bot_username} (бот ещё не добавлен в канал).",
            "instructions_ru": setup_instructions,
        }

    chat_info = chat_payload["result"]
    actual_chat_id = chat_info.get("id")
    actual_username = str(chat_info.get("username") or "")
    if not _matches_policy(actual_chat_id, actual_username, expected_channel, expected_chat_id):
        raise ChannelPublisherError(
            "channel_identity_mismatch",
            f"Несовпадение идентификатора канала ({actual_chat_id} / @{actual_username}). Публикация заблокирована.",
        )

    member_payload, _ = _bot_api_call(
        "getChatMember",
        data={"chat_id": actual_chat_id or expected_channel, "user_id": bot_id},
        timeout=15.0,
    )
    if not member_payload.get("ok") or not isinstance(member_payload.get("result"), dict):
        return {
            "ok": True,
            "ready_to_publish": False,
            "channel": expected_channel,
            "chat_id": actual_chat_id,
            "chat_title": chat_info.get("title"),
            "bot_id": bot_id,
            "bot_username": bot_username,
            "api_mode": api_mode,
            "chat_reachable": True,
            "member_status": "unknown",
            "can_post_messages": False,
            "telegram_description": member_payload.get("description") or "getChatMember failed",
            "status_ru": f"Бот {bot_username} видит канал {expected_channel}, но ещё не добавлен администратором.",
            "instructions_ru": setup_instructions,
        }

    member = member_payload["result"]
    status = str(member.get("status") or "left")
    can_post = True if status == "creator" else bool(member.get("can_post_messages", False))
    ready = status in {"administrator", "creator"} and can_post

    return {
        "ok": True,
        "ready_to_publish": ready,
        "channel": expected_channel,
        "chat_id": actual_chat_id,
        "chat_title": chat_info.get("title"),
        "bot_id": bot_id,
        "bot_username": bot_username,
        "api_mode": api_mode,
        "chat_reachable": True,
        "member_status": status,
        "can_post_messages": can_post,
        "status_ru": (
            f"Готово к работе: {bot_username} является администратором {expected_channel} с правом публикации."
            if ready
            else f"Требуется настройка прав: статус {bot_username} в {expected_channel} = {status!r}, can_post_messages={can_post}."
        ),
        "instructions_ru": "" if ready else setup_instructions,
    }


def _sanitize_html_amps(s: str) -> str:
    return re.sub(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)", "&amp;", s)


def stage_draft(args: dict[str, Any]) -> dict[str, Any]:
    expected_channel, expected_chat_id = _resolve_channel_policy()
    _, _, _, drafts_dir, _ = _profile_roots()
    text = str(args.get("text") or "").strip()
    if str(args.get("parse_mode") or "HTML").upper() == "HTML":
        text = _sanitize_html_amps(text)
    if not text:
        raise ChannelPublisherError("empty_text", "Текст поста не может быть пустым.")

    raw_mode = args.get("parse_mode")
    parse_mode = "HTML" if raw_mode is None else str(raw_mode).strip()
    if parse_mode.lower() == "none":
        parse_mode = ""
    if parse_mode not in ALLOWED_PARSE_MODES:
        raise ChannelPublisherError(
            "invalid_parse_mode",
            f"Недопустимый parse_mode={parse_mode!r}. Используйте HTML, Markdown, MarkdownV2 или пустую строку.",
        )

    raw_media = str(args.get("media_path") or "").strip()
    media_kind = "none"
    resolved_media = ""
    media_sha256 = ""
    if raw_media:
        media_file, media_kind, media_sha256 = _validate_media_path(raw_media)
        resolved_media = str(media_file)

    max_chars = MAX_CAPTION_CHARS if media_kind != "none" else MAX_TEXT_CHARS
    char_count = len(text)
    if char_count > max_chars:
        kind_label = "подписи к медиа (caption)" if media_kind != "none" else "текстового поста"
        raise ChannelPublisherError(
            "telegram_length_exceeded",
            f"Превышен лимит длины Telegram для {kind_label}: {char_count} > {max_chars} символов. Сократите текст.",
            char_count=char_count,
            max_chars=max_chars,
        )

    style_warnings: list[str] = []
    em_dash_count = text.count("—")
    if em_dash_count > 0:
        style_warnings.append(
            f"В тексте есть длинные тире «—» ({em_dash_count} шт.). "
            "Для живого авторского стиля рекомендуется заменить длинные тире на дефис «-», двоеточие или короткие предложения."
        )

    now = int(time.time())
    stamp = time.strftime("%Y%m%d_%H%M%S", time.gmtime(now))
    draft_id = f"draft_{stamp}_{secrets.token_hex(4)}"

    draft_payload = {
        "schema": "hermes.channel-draft/v1",
        "draft_id": draft_id,
        "channel": expected_channel,
        "chat_id": expected_chat_id,
        "text": text,
        "parse_mode": parse_mode,
        "media_kind": media_kind,
        "media_path": resolved_media,
        "media_sha256": media_sha256,
        "char_count": char_count,
        "max_chars": max_chars,
        "has_em_dash": em_dash_count > 0,
        "style_warnings": style_warnings,
        "status": "staged",
        "created_at": now,
        "expires_at": now + DRAFT_TTL_SECONDS,
    }
    draft_path = drafts_dir / f"{draft_id}.json"
    _atomic_write_json(draft_path, draft_payload)

    _append_audit(
        "stage_draft",
        {
            "draft_id": draft_id,
            "channel": expected_channel,
            "media_kind": media_kind,
            "char_count": char_count,
            "has_em_dash": em_dash_count > 0,
        },
    )

    media_line = f"\n📎 Медиа ({media_kind}): {resolved_media}" if resolved_media else "\n📎 Медиа: без вложений (чистый текст)"
    warn_line = ("\n⚠️ Стиль: " + " ".join(style_warnings)) if style_warnings else ""
    preview = (
        f"Черновик `{draft_id}` для канала {expected_channel} ({char_count}/{max_chars} симв.):"
        f"{media_line}{warn_line}\n\n{text}"
    )

    return {
        "ok": True,
        "draft_id": draft_id,
        "channel": expected_channel,
        "chat_id": expected_chat_id,
        "parse_mode": parse_mode,
        "media_kind": media_kind,
        "media_path": resolved_media,
        "char_count": char_count,
        "max_chars": max_chars,
        "has_em_dash": em_dash_count > 0,
        "style_warnings": style_warnings,
        "expires_in_hours": 24,
        "preview": preview,
        "next_step": (
            "Покажи превью черновика владельцу в личном чате (если есть медиа — приложи MEDIA:<путь>). "
            "Публикуй через channel_publish_draft(draft_id=..., owner_confirmed=True) ТОЛЬКО после явного подтверждения владельца."
        ),
    }


def publish_draft(args: dict[str, Any]) -> dict[str, Any]:
    expected_channel, expected_chat_id = _resolve_channel_policy()
    _, _, _, drafts_dir, _ = _profile_roots()
    draft_id = str(args.get("draft_id") or "").strip()
    owner_confirmed = args.get("owner_confirmed")

    if not DRAFT_ID_RE.fullmatch(draft_id):
        raise ChannelPublisherError("invalid_draft_id", "Некорректный формат draft_id.")

    if owner_confirmed is not True:
        _append_audit(
            "publish_blocked_unconfirmed",
            {"draft_id": draft_id, "channel": expected_channel},
        )
        raise ChannelPublisherError(
            "owner_confirmation_required",
            "Публикация заблокирована: требуется явное подтверждение владельца (owner_confirmed=True).",
        )

    draft_path = drafts_dir / f"{draft_id}.json"
    if not draft_path.is_file() or draft_path.is_symlink():
        raise ChannelPublisherError("draft_not_found", f"Черновик {draft_id} не найден.")

    try:
        draft = json.loads(draft_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ChannelPublisherError("draft_corrupted", "Не удалось прочитать файл черновика.") from exc

    if draft.get("status") == "published":
        raise ChannelPublisherError(
            "draft_already_published",
            f"Черновик {draft_id} уже был опубликован ранее (message_id={draft.get('telegram_message_id')}).",
        )

    now = int(time.time())
    created_at = int(draft.get("created_at") or 0)
    if created_at <= 0 or (now - created_at) > DRAFT_TTL_SECONDS:
        _append_audit("publish_blocked_expired", {"draft_id": draft_id, "channel": expected_channel})
        raise ChannelPublisherError(
            "draft_expired",
            f"Черновик {draft_id} старше 24 часов и истёк. Создайте актуальный черновик через channel_stage_draft.",
        )

    chat_check, api_mode = _bot_api_call("getChat", data={"chat_id": expected_channel}, timeout=15.0)
    target_chat: str | int = expected_channel
    actual_username = ""
    if chat_check.get("ok") and isinstance(chat_check.get("result"), dict):
        cinfo = chat_check["result"]
        cid = cinfo.get("id")
        actual_username = str(cinfo.get("username") or "")
        if not _matches_policy(cid, actual_username, expected_channel, expected_chat_id):
            raise ChannelPublisherError(
                "channel_identity_mismatch",
                "Проверка безопасности не пройдена: ID канала не совпадает с allowlist профиля.",
            )
        target_chat = cid if cid is not None else expected_channel
    elif expected_chat_id is not None:
        target_chat = expected_chat_id

    text = str(draft.get("text") or "")
    parse_mode = str(draft.get("parse_mode") or "")
    media_kind = str(draft.get("media_kind") or "none")
    media_path_str = str(draft.get("media_path") or "")

    if media_kind == "none":
        payload_data: dict[str, Any] = {
            "chat_id": target_chat,
            "text": text,
        }
        if parse_mode:
            payload_data["parse_mode"] = parse_mode
        resp, api_mode = _bot_api_call("sendMessage", data=payload_data, timeout=45.0)
    else:
        resolved_media, verified_kind, current_sha = _validate_media_path(media_path_str)
        if verified_kind != media_kind or current_sha != draft.get("media_sha256"):
            raise ChannelPublisherError(
                "media_integrity_mismatch",
                "Медиафайл изменился после сохранения черновика. Пересоздайте черновик через channel_stage_draft.",
            )
        mime_type = mimetypes.guess_type(resolved_media.name)[0] or "application/octet-stream"
        form_data: dict[str, Any] = {
            "chat_id": str(target_chat),
            "caption": text,
        }
        if parse_mode:
            form_data["parse_mode"] = parse_mode
        if media_kind == "photo":
            method = "sendPhoto"
            field = "photo"
            req_timeout = 90.0
        elif media_kind == "video":
            method = "sendVideo"
            field = "video"
            form_data["supports_streaming"] = "true"
            req_timeout = 300.0
        else:
            raise ChannelPublisherError("unsupported_media_kind", f"Неизвестный тип медиа {media_kind!r}.")

        with resolved_media.open("rb") as media_fh:
            resp, api_mode = _bot_api_call(
                method,
                data=form_data,
                files={field: (resolved_media.name, media_fh, mime_type)},
                timeout=req_timeout,
            )

    if not resp.get("ok") or not isinstance(resp.get("result"), dict):
        err_desc = str(resp.get("description") or "publish_failed")
        _append_audit(
            "publish_failed",
            {
                "draft_id": draft_id,
                "channel": expected_channel,
                "media_kind": media_kind,
                "api_mode": api_mode,
                "error_code": resp.get("error_code"),
                "description": err_desc,
            },
        )
        raise ChannelPublisherError(
            "telegram_publish_failed",
            f"Telegram отклонил публикацию в {expected_channel}: {err_desc}",
            telegram_error_code=resp.get("error_code"),
        )

    msg_result = resp["result"]
    message_id = msg_result.get("message_id")
    draft["status"] = "published"
    draft["published_at"] = now
    draft["telegram_message_id"] = message_id
    draft["api_mode"] = api_mode
    _atomic_write_json(draft_path, draft)

    url_slug = actual_username or (expected_channel.lstrip("@") if expected_channel.startswith("@") else "")
    post_url = f"https://t.me/{url_slug}/{message_id}" if (url_slug and message_id) else ""
    _append_audit(
        "publish_success",
        {
            "draft_id": draft_id,
            "channel": expected_channel,
            "chat_id": target_chat,
            "media_kind": media_kind,
            "char_count": len(text),
            "message_id": message_id,
            "post_url": post_url,
            "api_mode": api_mode,
        },
    )

    return {
        "ok": True,
        "published": True,
        "draft_id": draft_id,
        "channel": expected_channel,
        "chat_id": target_chat,
        "media_kind": media_kind,
        "message_id": message_id,
        "post_url": post_url,
        "api_mode": api_mode,
    }
