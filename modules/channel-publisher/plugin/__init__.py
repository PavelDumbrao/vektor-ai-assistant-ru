"""Hermes plugin registration for multi-tenant two-stage Telegram channel-publisher."""
from __future__ import annotations

import json
import re
import threading
import time
from typing import Any, Callable

from . import publisher

_SENDER_CACHE: dict[str, tuple[str, str, float]] = {}
_LOCK = threading.RLock()
_GROUP_SESSION_RE = re.compile(r":group:")
_SENDER_TTL = 1800.0

CHECK_ACCESS_SCHEMA = {
    "name": "channel_check_access",
    "description": (
        "Проверить, добавлен ли бот профиля администратором в целевой Telegram-канал владельца "
        "(HERMES_ALLOWED_CHANNEL) с правом публикации (can_post_messages). Ничего не публикует."
    ),
    "parameters": {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    },
}

STAGE_DRAFT_SCHEMA = {
    "name": "channel_stage_draft",
    "description": (
        "Сохранить черновик поста для привязанного Telegram-канала владельца, проверить лимиты длины Telegram "
        "(4096 для текста, 1024 для caption с фото/видео) и стилевые предупреждения (длинные тире «—»). "
        "Возвращает draft_id и превью для обязательного показа владельцу в личке перед публикацией."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "text": {
                "type": "string",
                "description": "Полный текст поста или подписи к фото/видео для Telegram-канала.",
            },
            "parse_mode": {
                "type": "string",
                "enum": ["HTML", "Markdown", "MarkdownV2", ""],
                "default": "HTML",
                "description": "Режим разметки Telegram (по умолчанию HTML).",
            },
            "media_path": {
                "type": "string",
                "default": "",
                "description": (
                    "Опциональный абсолютный путь к фото (.jpg/.png/.webp) или видео (.mp4/.mov) "
                    "внутри ~/workspace или ~/.hermes."
                ),
            },
        },
        "required": ["text"],
        "additionalProperties": False,
    },
}

PUBLISH_DRAFT_SCHEMA = {
    "name": "channel_publish_draft",
    "description": (
        "Опубликовать ранее сохранённый черновик draft_id в привязанный Telegram-канал владельца. "
        "РАЗРЕШЕНО вызывать с owner_confirmed=True ТОЛЬКО после того, как владелец увидел превью этого черновика "
        "в личке и явно подтвердил публикацию."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "draft_id": {
                "type": "string",
                "description": "Идентификатор черновика из channel_stage_draft (не старше 24 часов).",
            },
            "owner_confirmed": {
                "type": "boolean",
                "default": False,
                "description": "Устанавливать True ТОЛЬКО после прямого подтверждения публикации владельцем профиля.",
            },
        },
        "required": ["draft_id", "owner_confirmed"],
        "additionalProperties": False,
    },
}


def _platform_str(val: Any) -> str:
    return str(getattr(val, "value", val) or "").strip().lower()


def register(ctx: Any) -> None:
    from hermes_cli.config import load_config

    cfg = load_config() or {}
    tg = (cfg.get("platforms") or {}).get("telegram") or {}
    home_id = str((tg.get("home_channel") or {}).get("chat_id") or "").strip()
    allowed_senders = {home_id} if home_id else set()

    def observe_sender(*, session_id: str = "", sender_id: Any = "", chat_type: Any = "", **_: Any) -> None:
        if not session_id:
            return
        now = time.monotonic()
        with _LOCK:
            expired = [k for k, v in _SENDER_CACHE.items() if v[2] < now]
            for k in expired:
                _SENDER_CACHE.pop(k, None)
            _SENDER_CACHE[str(session_id)] = (str(sender_id or "").strip(), _platform_str(chat_type), now + _SENDER_TTL)

    def assert_dm_authorized(session_id: str) -> None:
        if not allowed_senders:
            raise publisher.ChannelPublisherError(
                "owner_not_configured",
                "В config.yaml не задан platforms.telegram.home_channel.chat_id владельца.",
            )
        sid = str(session_id or "")
        if _GROUP_SESSION_RE.search(sid):
            raise publisher.ChannelPublisherError(
                "group_context_forbidden",
                "Управление Telegram-каналом запрещено из групповых чатов.",
            )
        if not sid:
            raise publisher.ChannelPublisherError(
                "session_required",
                "Публикация доступна только из активной ЛС-сессии владельца.",
            )
        with _LOCK:
            cached = _SENDER_CACHE.get(sid)
        if cached is None or cached[2] < time.monotonic():
            raise publisher.ChannelPublisherError(
                "sender_context_missing",
                "Контекст отправителя истёк; повторите запрос в личном чате.",
            )
        sender, chat_type, _ = cached
        if chat_type not in {"dm", "private"}:
            raise publisher.ChannelPublisherError(
                "dm_required",
                "Публикация в канал доступна только из личного диалога владельца.",
            )
        if sender not in allowed_senders:
            raise publisher.ChannelPublisherError(
                "unauthorized_sender",
                "Только владелец профиля может управлять публикациями в канал.",
            )

    def wrap(fn: Callable[[dict[str, Any]], dict[str, Any]]) -> Callable[..., str]:
        def handler(args: dict[str, Any] | None = None, *, session_id: str = "", **_: Any) -> str:
            try:
                assert_dm_authorized(session_id)
                result = fn(args or {})
                return json.dumps(result, ensure_ascii=False)
            except publisher.ChannelPublisherError as exc:
                payload = {"ok": False, "error": exc.code, "message": exc.message, **exc.extra}
                return json.dumps(payload, ensure_ascii=False)
            except Exception as exc:
                return json.dumps(
                    {"ok": False, "error": type(exc).__name__, "message": "Внутренняя ошибка модуля публикации."},
                    ensure_ascii=False,
                )

        return handler

    if hasattr(ctx, "register_hook"):
        ctx.register_hook("pre_llm_call", observe_sender)

    ctx.register_tool(
        name="channel_check_access",
        toolset="channel_publisher",
        schema=CHECK_ACCESS_SCHEMA,
        handler=wrap(publisher.check_access),
        check_fn=publisher.available,
        description="Проверить доступ и права бота профиля в привязанном Telegram-канале.",
        emoji="📡",
    )
    ctx.register_tool(
        name="channel_stage_draft",
        toolset="channel_publisher",
        schema=STAGE_DRAFT_SCHEMA,
        handler=wrap(publisher.stage_draft),
        check_fn=publisher.available,
        description="Сохранить черновик поста для Telegram-канала с проверкой лимитов и стиля.",
        emoji="📝",
    )
    ctx.register_tool(
        name="channel_publish_draft",
        toolset="channel_publisher",
        schema=PUBLISH_DRAFT_SCHEMA,
        handler=wrap(publisher.publish_draft),
        check_fn=publisher.available,
        description="Опубликовать одобренный владельцем черновик в привязанный Telegram-канал.",
        emoji="📢",
    )
