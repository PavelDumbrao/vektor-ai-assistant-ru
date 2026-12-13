from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

from .ledger import (
    add_transactions,
    confirm_import,
    delete_transaction,
    discard_import,
    get_categories,
    get_report,
    import_statement,
    list_transactions,
    set_budget,
    update_transaction,
)

# --- Sender Tracking & Access Gate ---

_SENDER_CACHE: dict[str, tuple[int, str, float]] = {}
_SENDER_LOCK = threading.Lock()
_SESSION_TAIL = re.compile(r":(?:dm|group):(-?\d+)$")
DEFAULT_SENDER_TTL = 900.0  # 900 seconds


def learn_sender(**kw: Any) -> None:
    """Hook 'pre_llm_call' callback.
    Learns sender info for session_id: (sender_id: int, chat_type: str, expires: float).
    TTL = 900s, thread-safe, cleans expired entries.
    Never returns anything and never raises exceptions.
    """
    try:
        session_id = kw.get("session_id")
        sender_id = kw.get("sender_id")
        if not session_id or sender_id is None:
            return

        try:
            sender_int = int(sender_id)
        except (ValueError, TypeError):
            return

        chat_type = str(kw.get("chat_type") or "").strip().lower()
        now = time.time()
        expires = now + DEFAULT_SENDER_TTL

        with _SENDER_LOCK:
            # Clean expired entries
            expired_keys = [k for k, v in _SENDER_CACHE.items() if v[2] < now]
            for k in expired_keys:
                _SENDER_CACHE.pop(k, None)
            _SENDER_CACHE[str(session_id)] = (sender_int, chat_type, expires)
    except Exception:
        pass


def get_configured_owner_ids() -> set[str] | None:
    """Reads configured owner telegram user IDs from environment or settings.json."""
    raw = os.environ.get("FINANCE_CFO_OWNER_TELEGRAM_USER_IDS") or os.environ.get(
        "OWNER_TELEGRAM_USER_IDS"
    )
    if not raw:
        settings_file = Path(__file__).parent / "settings.json"
        if settings_file.is_file():
            try:
                data = json.loads(settings_file.read_text(encoding="utf-8"))
                val = data.get("owner_telegram_user_ids")
                if val:
                    raw = val
            except Exception:
                pass

    if not raw:
        return None

    result: set[str] = set()
    if isinstance(raw, list):
        for item in raw:
            s = str(item).strip()
            if s:
                result.add(s)
    elif isinstance(raw, (int, str)):
        for part in str(raw).split(","):
            s = part.strip()
            if s:
                result.add(s)

    return result or None


def extract_telegram_user_id(kwargs: dict) -> str | None:
    """Extracts telegram user ID from kwargs if available."""
    for key in ("session_id", "session_key", "sender_id", "user_id"):
        val = kwargs.get(key)
        if val is None:
            continue
        text = str(val).strip()
        m = _SESSION_TAIL.search(text)
        if m:
            tail = text[m.start():]
            if ":group:" not in tail:
                return m.group(1)
        if key in ("user_id", "sender_id") and text.isdigit():
            return text
    return None


def check_access(kwargs: dict) -> tuple[bool, str | None]:
    r"""Checks if access is allowed according to Hermes producer audit:
    - owner_ids not set -> allow.
    - Sender found by session_id in cache:
        if chat_type not in ('', 'dm', 'private') -> forbidden (group chats prohibited);
        if sender in owner_ids -> allow;
        else -> forbidden.
    - Sender not found in cache: fallback regex :dm:(\d+)$ in session_id
        (group -> forbidden). If no match -> allow (CLI/cron sessions).
    """
    owner_ids = get_configured_owner_ids()
    if not owner_ids:
        return True, None

    session_id = str(kwargs.get("session_id") or kwargs.get("session_key") or "")
    now = time.time()
    sender_info: tuple[int, str, float] | None = None

    if session_id:
        with _SENDER_LOCK:
            cached = _SENDER_CACHE.get(session_id)
            if cached:
                if cached[2] >= now:
                    sender_info = cached
                else:
                    _SENDER_CACHE.pop(session_id, None)

    # 1. Sender found in session cache
    if sender_info is not None:
        sender_int, chat_type, _ = sender_info
        if chat_type not in ("", "dm", "private"):
            return False, "forbidden"
        if str(sender_int) in owner_ids:
            return True, None
        return False, "forbidden"

    # 2. Sender not found in cache: fallback regex in session_id
    if session_id:
        m = _SESSION_TAIL.search(session_id)
        if m:
            tail = session_id[m.start():]
            if ":group:" in tail:
                return False, "forbidden"
            user_id_str = m.group(1)
            if user_id_str in owner_ids:
                return True, None
            return False, "forbidden"

    # 3. No sender information -> allow for CLI/cron
    return True, None


# --- Schemas ---

DESC_FIN_ADD = (
    "Добавить финансовую операцию (расход, доход, перевод). Обязательно вызывать для каждой названной траты "
    "или дохода из текста, голоса и фото чека. Если сфера неочевидна, сначала коротко спроси «Бизнес или личное?». "
    "При наличии в ответе similar_existing обязательно спроси: «Похоже, такая же операция уже есть (дата, сумма). "
    "Это новая или повтор?» и удали через fin_delete при повторе."
)

DESC_IMPORT_STATEMENT = (
    "Загрузить и распарсить банковскую выписку (CSV, TSV, XLSX, PDF). Выписку всегда сохранять сначала в черновик, "
    "показать пользователю сводку импорта и сомнительные строки, и проводить через fin_confirm_import только после явного подтверждения."
)

DESC_REPORT = (
    "Сформировать финансовый отчёт за день, неделю, месяц или кастомный период. Брать цифры только из инструмента, "
    "никогда не выдумывать. Сформировать выводы фин-директора: динамика к прошлому периоду, контроль бюджетов, "
    "раздельные итоги по бизнесу и личному, 1–3 конкретные рекомендации."
)

SCHEMAS: dict[str, dict[str, Any]] = {
    "fin_add": {
        "name": "fin_add",
        "description": DESC_FIN_ADD,
        "parameters": {
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "description": "Список операций (от 1 до 50)",
                    "items": {
                        "type": "object",
                        "properties": {
                            "date": {"type": "string", "description": "Дата операции (YYYY-MM-DD или ISO)"},
                            "amount": {"description": "Сумма операции (число или строка вида '1 850,50')"},
                            "kind": {"type": "string", "enum": ["expense", "income", "transfer"], "description": "Тип операции"},
                            "currency": {"type": "string", "default": "RUB", "description": "Валюта (по умолчанию RUB)"},
                            "sphere": {"type": "string", "enum": ["business", "personal"], "description": "Сфера учёта"},
                            "category": {"type": "string", "description": "Категория операции"},
                            "account": {"type": "string", "description": "Счёт или банк"},
                            "counterparty": {"type": "string", "description": "Контрагент или магазин"},
                            "note": {"type": "string", "description": "Примечание"},
                            "source": {"type": "string", "enum": ["text", "photo", "voice", "statement", "manual"], "description": "Источник данных"},
                            "skip_if_duplicate": {"type": "boolean", "default": False, "description": "Не добавлять операцию, если найдена активная с таким же fingerprint"},
                        },
                        "required": ["amount", "kind", "sphere", "category"],
                    },
                }
            },
            "required": ["items"],
        },
    },
    "fin_import_statement": {
        "name": "fin_import_statement",
        "description": DESC_IMPORT_STATEMENT,
        "parameters": {
            "type": "object",
            "properties": {
                "file_path": {"type": "string", "description": "Локальный путь к файлу выписки"},
                "default_sphere": {"type": "string", "enum": ["business", "personal"], "description": "Сфера по умолчанию"},
                "account": {"type": "string", "description": "Название счёта / банка"},
            },
            "required": ["file_path"],
        },
    },
    "fin_confirm_import": {
        "name": "fin_confirm_import",
        "description": "Подтвердить пакет импорта выписки, применить корректировки и сохранить операции",
        "parameters": {
            "type": "object",
            "properties": {
                "batch_id": {"type": "integer", "description": "ID пакета импорта"},
                "overrides": {
                    "type": "array",
                    "description": "Корректировки строк перед сохранением",
                    "items": {
                        "type": "object",
                        "properties": {
                            "index": {"type": "integer", "description": "Индекс строки в пакете"},
                            "sphere": {"type": "string", "enum": ["business", "personal"]},
                            "category": {"type": "string"},
                            "skip": {"type": "boolean", "description": "Пропустить эту строку"},
                        },
                        "required": ["index"],
                    },
                },
            },
            "required": ["batch_id"],
        },
    },
    "fin_discard_import": {
        "name": "fin_discard_import",
        "description": "Отклонить и удалить черновик выписки",
        "parameters": {
            "type": "object",
            "properties": {
                "batch_id": {"type": "integer", "description": "ID пакета импорта"},
            },
            "required": ["batch_id"],
        },
    },
    "fin_report": {
        "name": "fin_report",
        "description": DESC_REPORT,
        "parameters": {
            "type": "object",
            "properties": {
                "period": {"type": "string", "enum": ["day", "week", "month", "custom"], "description": "Тип периода"},
                "date": {"type": "string", "description": "Опорная дата (YYYY-MM-DD)"},
                "date_from": {"type": "string", "description": "Начало периода для custom (YYYY-MM-DD)"},
                "date_to": {"type": "string", "description": "Конец периода для custom (YYYY-MM-DD)"},
                "sphere": {"type": "string", "enum": ["all", "business", "personal"], "default": "all", "description": "Сфера учёта"},
            },
            "required": ["period"],
        },
    },
    "fin_list": {
        "name": "fin_list",
        "description": "Получить список финансовых операций с фильтрацией по дате, сфере, категории, типу и поиском",
        "parameters": {
            "type": "object",
            "properties": {
                "date_from": {"type": "string", "description": "Дата от (YYYY-MM-DD)"},
                "date_to": {"type": "string", "description": "Дата до (YYYY-MM-DD)"},
                "sphere": {"type": "string", "enum": ["business", "personal"]},
                "category": {"type": "string"},
                "kind": {"type": "string", "enum": ["expense", "income", "transfer"]},
                "query": {"type": "string", "description": "Поиск по контрагенту/примечанию"},
                "limit": {"type": "integer", "default": 50, "description": "Лимит записей (до 100)"},
            },
        },
    },
    "fin_update": {
        "name": "fin_update",
        "description": "Редактировать поля существующей финансовой операции по ID",
        "parameters": {
            "type": "object",
            "properties": {
                "id": {"type": "integer", "description": "ID операции"},
                "fields": {
                    "type": "object",
                    "properties": {
                        "amount": {"description": "Новая сумма"},
                        "kind": {"type": "string", "enum": ["expense", "income", "transfer"]},
                        "sphere": {"type": "string", "enum": ["business", "personal"]},
                        "category": {"type": "string"},
                        "date": {"type": "string"},
                        "account": {"type": "string"},
                        "counterparty": {"type": "string"},
                        "note": {"type": "string"},
                    },
                },
            },
            "required": ["id", "fields"],
        },
    },
    "fin_delete": {
        "name": "fin_delete",
        "description": "Удалить финансовую операцию по ID (мягкое удаление)",
        "parameters": {
            "type": "object",
            "properties": {
                "id": {"type": "integer", "description": "ID операции"},
            },
            "required": ["id"],
        },
    },
    "fin_budget_set": {
        "name": "fin_budget_set",
        "description": "Установить или удалить месячный лимит бюджета по категории (лимит 0 удаляет бюджет)",
        "parameters": {
            "type": "object",
            "properties": {
                "sphere": {"type": "string", "enum": ["business", "personal"], "description": "Сфера"},
                "category": {"type": "string", "description": "Категория"},
                "monthly_limit": {"description": "Месячный лимит (число или 0 для удаления)"},
            },
            "required": ["sphere", "category", "monthly_limit"],
        },
    },
    "fin_categories": {
        "name": "fin_categories",
        "description": "Получить справочник стандартных категорий по сферам и фактически использованных",
        "parameters": {
            "type": "object",
            "properties": {},
        },
    },
}

# --- Handlers ---


def _handle_add(args: dict, **kwargs) -> str:
    allowed, _ = check_access(kwargs)
    if not allowed:
        return json.dumps({"ok": False, "error": "forbidden", "message": "Доступ запрещён"}, ensure_ascii=False)
    try:
        items = (args or {}).get("items")
        if not items or not isinstance(items, list):
            return json.dumps(
                {"ok": False, "error": "invalid_items", "message": "Параметр items обязателен (список операций)"},
                ensure_ascii=False,
            )
        res = add_transactions(items)
        return json.dumps(res, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"ok": False, "error": "internal_error", "message": str(exc)}, ensure_ascii=False)


def _handle_import_statement(args: dict, **kwargs) -> str:
    allowed, _ = check_access(kwargs)
    if not allowed:
        return json.dumps({"ok": False, "error": "forbidden", "message": "Доступ запрещён"}, ensure_ascii=False)
    try:
        args = args or {}
        file_path = args.get("file_path")
        if not file_path:
            return json.dumps(
                {"ok": False, "error": "missing_file_path", "message": "Параметр file_path обязателен"},
                ensure_ascii=False,
            )
        default_sphere = args.get("default_sphere")
        account = args.get("account")
        res = import_statement(file_path, default_sphere=default_sphere, account=account)
        return json.dumps(res, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"ok": False, "error": "internal_error", "message": str(exc)}, ensure_ascii=False)


def _handle_confirm_import(args: dict, **kwargs) -> str:
    allowed, _ = check_access(kwargs)
    if not allowed:
        return json.dumps({"ok": False, "error": "forbidden", "message": "Доступ запрещён"}, ensure_ascii=False)
    try:
        args = args or {}
        batch_id = args.get("batch_id")
        if batch_id is None:
            return json.dumps(
                {"ok": False, "error": "missing_batch_id", "message": "Параметр batch_id обязателен"},
                ensure_ascii=False,
            )
        overrides = args.get("overrides")
        res = confirm_import(int(batch_id), overrides=overrides)
        return json.dumps(res, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"ok": False, "error": "internal_error", "message": str(exc)}, ensure_ascii=False)


def _handle_discard_import(args: dict, **kwargs) -> str:
    allowed, _ = check_access(kwargs)
    if not allowed:
        return json.dumps({"ok": False, "error": "forbidden", "message": "Доступ запрещён"}, ensure_ascii=False)
    try:
        args = args or {}
        batch_id = args.get("batch_id")
        if batch_id is None:
            return json.dumps(
                {"ok": False, "error": "missing_batch_id", "message": "Параметр batch_id обязателен"},
                ensure_ascii=False,
            )
        res = discard_import(int(batch_id))
        return json.dumps(res, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"ok": False, "error": "internal_error", "message": str(exc)}, ensure_ascii=False)


def _handle_report(args: dict, **kwargs) -> str:
    allowed, _ = check_access(kwargs)
    if not allowed:
        return json.dumps({"ok": False, "error": "forbidden", "message": "Доступ запрещён"}, ensure_ascii=False)
    try:
        args = args or {}
        period = args.get("period")
        if not period:
            return json.dumps(
                {"ok": False, "error": "missing_period", "message": "Параметр period обязателен"},
                ensure_ascii=False,
            )
        date_val = args.get("date")
        date_from = args.get("date_from")
        date_to = args.get("date_to")
        sphere = args.get("sphere", "all")
        res = get_report(period, date_str=date_val, date_from=date_from, date_to=date_to, sphere=sphere)
        return json.dumps(res, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"ok": False, "error": "internal_error", "message": str(exc)}, ensure_ascii=False)


def _handle_list(args: dict, **kwargs) -> str:
    allowed, _ = check_access(kwargs)
    if not allowed:
        return json.dumps({"ok": False, "error": "forbidden", "message": "Доступ запрещён"}, ensure_ascii=False)
    try:
        args = args or {}
        res = list_transactions(
            date_from=args.get("date_from"),
            date_to=args.get("date_to"),
            sphere=args.get("sphere"),
            category=args.get("category"),
            kind=args.get("kind"),
            query=args.get("query"),
            limit=args.get("limit", 50),
        )
        return json.dumps(res, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"ok": False, "error": "internal_error", "message": str(exc)}, ensure_ascii=False)


def _handle_update(args: dict, **kwargs) -> str:
    allowed, _ = check_access(kwargs)
    if not allowed:
        return json.dumps({"ok": False, "error": "forbidden", "message": "Доступ запрещён"}, ensure_ascii=False)
    try:
        args = args or {}
        tx_id = args.get("id")
        fields = args.get("fields")
        if tx_id is None or not isinstance(fields, dict):
            return json.dumps(
                {"ok": False, "error": "invalid_arguments", "message": "Параметры id и fields (объект) обязательны"},
                ensure_ascii=False,
            )
        res = update_transaction(int(tx_id), fields)
        return json.dumps(res, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"ok": False, "error": "internal_error", "message": str(exc)}, ensure_ascii=False)


def _handle_delete(args: dict, **kwargs) -> str:
    allowed, _ = check_access(kwargs)
    if not allowed:
        return json.dumps({"ok": False, "error": "forbidden", "message": "Доступ запрещён"}, ensure_ascii=False)
    try:
        args = args or {}
        tx_id = args.get("id")
        if tx_id is None:
            return json.dumps(
                {"ok": False, "error": "missing_id", "message": "Параметр id обязателен"},
                ensure_ascii=False,
            )
        res = delete_transaction(int(tx_id))
        return json.dumps(res, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"ok": False, "error": "internal_error", "message": str(exc)}, ensure_ascii=False)


def _handle_budget_set(args: dict, **kwargs) -> str:
    allowed, _ = check_access(kwargs)
    if not allowed:
        return json.dumps({"ok": False, "error": "forbidden", "message": "Доступ запрещён"}, ensure_ascii=False)
    try:
        args = args or {}
        sphere = args.get("sphere")
        category = args.get("category")
        monthly_limit = args.get("monthly_limit")
        if not sphere or not category or monthly_limit is None:
            return json.dumps(
                {
                    "ok": False,
                    "error": "invalid_arguments",
                    "message": "Параметры sphere, category, monthly_limit обязательны",
                },
                ensure_ascii=False,
            )
        res = set_budget(sphere, category, monthly_limit)
        return json.dumps(res, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"ok": False, "error": "internal_error", "message": str(exc)}, ensure_ascii=False)


def _handle_categories(args: dict, **kwargs) -> str:
    allowed, _ = check_access(kwargs)
    if not allowed:
        return json.dumps({"ok": False, "error": "forbidden", "message": "Доступ запрещён"}, ensure_ascii=False)
    try:
        res = get_categories()
        return json.dumps(res, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"ok": False, "error": "internal_error", "message": str(exc)}, ensure_ascii=False)


# Tool definitions: (name, handler, emoji, description)
TOOLS_METADATA: list[tuple[str, Any, str, str]] = [
    (
        "fin_add",
        _handle_add,
        "💰",
        DESC_FIN_ADD,
    ),
    (
        "fin_import_statement",
        _handle_import_statement,
        "📄",
        DESC_IMPORT_STATEMENT,
    ),
    (
        "fin_confirm_import",
        _handle_confirm_import,
        "✅",
        "Подтвердить пакет импорта выписки с опциональными изменениями",
    ),
    (
        "fin_discard_import",
        _handle_discard_import,
        "❌",
        "Отклонить черновик выписки",
    ),
    (
        "fin_report",
        _handle_report,
        "📊",
        DESC_REPORT,
    ),
    (
        "fin_list",
        _handle_list,
        "🔍",
        "Список операций с фильтрами по дате, сфере, категории, типу и поиску",
    ),
    (
        "fin_update",
        _handle_update,
        "✏️",
        "Редактировать поля финансовой операции",
    ),
    (
        "fin_delete",
        _handle_delete,
        "🗑️",
        "Удалить операцию по ID (мягкое удаление)",
    ),
    (
        "fin_budget_set",
        _handle_budget_set,
        "🎯",
        "Установить месячный лимит бюджета (0 для удаления)",
    ),
    (
        "fin_categories",
        _handle_categories,
        "📂",
        "Справочник категорий по сферам и список использованных",
    ),
]


def register(ctx: Any) -> None:
    """Hermes plugin registration hook."""
    try:
        if hasattr(ctx, "register_hook"):
            ctx.register_hook("pre_llm_call", learn_sender)
    except Exception:
        pass

    try:
        if hasattr(ctx, "register_skill"):
            skill_path = Path(__file__).parent / "skills" / "finance-cfo" / "SKILL.md"
            ctx.register_skill(
                name="finance-cfo",
                path=skill_path,
                description="Личный финансовый директор владельца профиля (бизнес + личное)",
            )
    except Exception:
        pass

    for name, handler, emoji, desc in TOOLS_METADATA:
        schema = SCHEMAS[name]
        ctx.register_tool(
            name=name,
            toolset="finance_cfo",
            schema=schema,
            handler=handler,
            description=desc,
            emoji=emoji,
        )
