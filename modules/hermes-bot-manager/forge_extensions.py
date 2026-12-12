#!/usr/bin/env python3
"""Telegram UX extensions for @ProAIHermesBot (`proai-hermes-manager`):
- Self-serve 1 490 ₽ first-month trial funnel (`buy_trial_1490`) -> 5 000 ₽/мес renewal
- Smart Billing-Pause management & live status (`/billing`, `/pause`, `/resume`, `/paylink`, `sub_menu`)
- Training blocks & cached HD video guides (`training`, `guide:1`, `guide:2`)
- Bot Ownership Transfer & Self-Service Rebind inside Hermes Forge (`bot_ownership`, `rebind_start`, `request_botfather_transfer`)
"""
from __future__ import annotations

import html
import json
import mimetypes
import os
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable

import hermes_billing as hb

PAVEL_ID = 450206471
GUIDE_CACHE_FILE = Path("/etc/proai-hermes-forge/guide_file_ids.json")
GUIDES = {
    "1": {
        "path": Path("/opt/proai-hermes-forge-api/static/guides/telegram-business.mp4"),
        "caption": (
            "🎬 <b>Урок 1 (01:55): Подключение Telegram Business и пассивного секретаря</b>\n\n"
            "Пошагово: куда нажать в настройках Telegram, чтобы агент читал рабочие чаты в фоне, "
            "помнил договорённости и не отключался из-за лишних галочек прав."
        ),
    },
    "2": {
        "path": Path("/opt/proai-hermes-forge-api/static/guides/maton-setup.mp4"),
        "caption": (
            "🎬 <b>Урок 2 (02:15): Подключение Календаря, Почты, Zoom и Fathom через Maton</b>\n\n"
            "Пошагово: как за 2 минуты получить ключ Maton API и вставить его во вкладку «Секреты» панели Hermes Forge."
        ),
    },
}


def extra_menu_rows(forge_webapp_url: str) -> list[list[dict[str, Any]]]:
    return [
        [{"text": "🎓 Обучение и видеоуроки", "callback_data": "training"}],
        [
            {"text": "💳 Подписка", "callback_data": "sub_menu"},
            {"text": "👑 Владение ботом", "callback_data": "bot_ownership"},
        ],
    ]


def find_user_profile_entry(user_id: int, state: dict) -> dict[str, Any] | None:
    for section in ("managed", "imported"):
        for bid, item in (state.get(section) or {}).items():
            if isinstance(item, dict) and int(item.get("owner_user_id") or item.get("owner_id") or 0) == int(user_id):
                if item.get("profile_status") != "offboarded":
                    return {**item, "_section": section, "_key": str(bid)}
    return None


def resolve_target_profile(raw_target: str, state: dict) -> tuple[str, int, str]:
    """Resolve profile name or Telegram ID to (profile, owner_tg_id, bot_username)."""
    t = (raw_target or "").strip().lstrip("@").lower()
    for section in ("managed", "imported"):
        for _, item in (state.get(section) or {}).items():
            if not isinstance(item, dict):
                continue
            prof = str(item.get("profile") or "")
            oid = int(item.get("owner_user_id") or item.get("owner_id") or 0)
            uname = str(item.get("username") or "").lower()
            if t in {prof.lower(), str(oid), uname}:
                return prof, oid, uname
    # Fallback to billing.json
    bdata = hb.load_billing()
    for prof, pinfo in (bdata.get("profiles") or {}).items():
        oid = int(pinfo.get("owner_telegram_id") or 0)
        uname = str(pinfo.get("bot_username") or "").lower()
        if t in {prof.lower(), str(oid), uname}:
            return prof, oid, uname
    raise ValueError(f"Профиль '{raw_target}' не найден")


def show_trial_offer(send_fn: Callable, chat_id: int, forge_webapp_url: str) -> None:
    text = (
        "⛔ Доступ закрыт.\n\n<b>⚡ Hermes Forge — персональный AI-сотрудник в вашем Telegram</b>\n\n"
        "Создаётся прямо в вашем Telegram-аккаунте с изолированной базой данных и полным комплектом рабочих модулей:\n"
        "• <b>Мгновенный приём голосовых и задач на ходу</b> без ожидания в очереди\n"
        "• <b>Пассивный секретарь Telegram Business</b> — помнит переписки, людей и договорённости\n"
        "• <b>Финансовый модуль (CFO)</b> — учёт бизнес/личное голосом, чеками и выписками\n"
        "• <b>Документы Word/PDF, Календарь, Почта, Zoom и Fathom</b>\n"
        "• <b>ИИ-видеоредактор, студия визуалов и обучающие видеоуроки</b>\n\n"
        f"🔥 <b>Тариф «Тест-драйв 1-й месяц»: {hb.TRIAL_PRICE_RUB:,} ₽</b> (далее {hb.MONTH_PRICE_RUB:,} ₽ / мес).\n".replace(",", " ")
        + "Сразу после оплаты бот автоматически откроет создание вашего AI-ассистента."
    )
    kb = {
        "inline_keyboard": [
            [{"text": "🚀 Попробовать 1-й месяц — 1 490 ₽", "callback_data": "buy_trial_1490"}],
            [{"text": "🎓 Обучение и видеоуроки", "callback_data": "training"}],
            [{"text": "🎛 Открыть панель Hermes Forge", "web_app": {"url": forge_webapp_url}}],
        ]
    }
    send_fn(chat_id, text, kb)


def show_training(send_fn: Callable, chat_id: int, forge_webapp_url: str, main_menu_kb: dict) -> None:
    text = (
        "<b>🎓 Обучающий центр Hermes Forge (декабрьское обновление)</b>\n\n"
        "<b>1. Голос и задачи на лету (без очереди):</b>\n"
        "Отправляйте голосовые и сразу досылайте уточнения вдогонку — агент схватывает их мгновенно прямо в текущем шаге.\n\n"
        "<b>2. Пассивный секретарь Telegram Business:</b>\n"
        "Читает рабочие чаты в фоне (без автоответов от вашего имени). Спрашивайте: <i>«Что обещали по договору на этой неделе?»</i> → смотрите <b>Видеоурок 1</b> ниже.\n\n"
        "<b>3. Финансовый директор (CFO):</b>\n"
        "Пишите голосом <i>«Оплатил подрядчику 45 000 с бизнеса»</i>, кидайте фото чека или банковскую выписку — агент ведёт баланс и строит отчёты.\n\n"
        "<b>4. Календарь, Почта, Zoom и Fathom:</b>\n"
        "Создаёт встречи в Zoom, достаёт транскрипты и саммари созвонов из Fathom, ведёт авто-карту бизнеса → смотрите <b>Видеоурок 2</b> ниже.\n\n"
        "<b>5. Чистые документы Word/PDF и ИИ-медиастудия:</b>\n"
        "Готовит договоры/приказы <code>.docx</code> с вашим авторством, режет вертикальные видео с титрами и генерирует карточки по референсам."
    )
    kb = {
        "inline_keyboard": [
            [{"text": "🎬 Видеоурок 1: Telegram Business (01:55)", "callback_data": "guide:1"}],
            [{"text": "🎬 Видеоурок 2: Календарь, Zoom и Fathom (02:15)", "callback_data": "guide:2"}],
            [{"text": "🎛 Открыть панель Hermes Forge", "web_app": {"url": forge_webapp_url}}],
            [{"text": "⬅️ В главное меню", "callback_data": "back_main"}],
        ]
    }
    send_fn(chat_id, text, kb)


def _load_guide_cache() -> dict[str, str]:
    if GUIDE_CACHE_FILE.is_file():
        try:
            return json.loads(GUIDE_CACHE_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def _save_guide_cache(cache: dict[str, str]) -> None:
    GUIDE_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    GUIDE_CACHE_FILE.write_text(json.dumps(cache, indent=2) + "\n", encoding="utf-8")
    os.chmod(GUIDE_CACHE_FILE, 0o600)


def send_video_guide(bot_token: str, chat_id: int, guide_id: str, send_fn: Callable) -> None:
    g = GUIDES.get(guide_id)
    if not g or not g["path"].is_file():
        send_fn(chat_id, "Видеоурок временно обновляется, откройте вкладку «Обучение» в панели Hermes Forge.")
        return
    cache = _load_guide_cache()
    cached_fid = cache.get(guide_id)
    if cached_fid:
        payload = json.dumps({
            "chat_id": chat_id,
            "video": cached_fid,
            "caption": g["caption"],
            "parse_mode": "HTML",
            "supports_streaming": True,
        }).encode("utf-8")
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{bot_token}/sendVideo",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                res = json.loads(r.read().decode("utf-8"))
                if res.get("ok"):
                    return
        except Exception:
            pass

    # Upload MP4 via multipart/form-data on first send and cache file_id
    send_fn(chat_id, "⏳ Загружаю HD-видеоинструкцию в чат (5–10 секунд)…")
    boundary = f"----HermesGuide{uuid.uuid4().hex}"
    parts: list[bytes] = []
    for k, v in (("chat_id", str(chat_id)), ("caption", g["caption"]), ("parse_mode", "HTML"), ("supports_streaming", "true")):
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode("utf-8"))
    fname = g["path"].name
    mime = mimetypes.guess_type(fname)[0] or "video/mp4"
    video_bytes = g["path"].read_bytes()
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"video\"; filename=\"{fname}\"\r\nContent-Type: {mime}\r\n\r\n".encode("utf-8")
        + video_bytes
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{bot_token}/sendVideo",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=120) as r:
        res = json.loads(r.read().decode("utf-8"))
    vid_obj = (res.get("result") or {}).get("video") or {}
    fid = vid_obj.get("file_id")
    if fid:
        cache[guide_id] = fid
        _save_guide_cache(cache)


def show_subscription_menu(send_fn: Callable, chat_id: int, user_id: int, state: dict, forge_webapp_url: str) -> None:
    entry = find_user_profile_entry(user_id, state)
    if not entry:
        show_trial_offer(send_fn, chat_id, forge_webapp_url)
        return
    prof = str(entry["profile"])
    uname = str(entry.get("username") or "")
    pub = hb.get_profile_billing_public(prof)
    st = pub["status"]
    if st == "exempt":
        send_fn(chat_id, f"✅ Профиль <b>@{uname}</b> активен и подключён к выделенному контуру Hermes Forge.", {"inline_keyboard": [[{"text": "⬅️ В главное меню", "callback_data": "back_main"}]]})
        return

    link_obj = hb.ensure_profile_payment_link(prof, user_id, bot_username=uname)
    pay_url = link_obj["payment_url"]
    if st == "paused":
        status_line = "⏸ <b>Приостановлена (ожидает оплаты на следующий месяц)</b>"
    else:
        until = pub.get("paid_until_date") or "текущий период"
        status_line = f"🟢 <b>Активна</b> ({until})"

    text = (
        f"<b>💳 Подписка на персонального AI-ассистента @{html.escape(uname)}</b>\n\n"
        f"Статус: {status_line}\n"
        f"Тариф продления: <b>{hb.MONTH_PRICE_RUB:,} ₽ / месяц</b>\n\n".replace(",", " ")
        + "В подписку входит выделенный изолированный контур на сервере, все 10 рабочих модулей Hermes, "
        "голосовое распознавание, генерация визуалов, рендер видео и обновления платформы.\n\n"
        "После оплаты по кнопке ниже доступ включается и продлевается на 30 дней <b>автоматически</b>."
    )
    kb = {
        "inline_keyboard": [
            [{"text": "💳 Оплатить 5 000 ₽ / мес (Prodamus)", "url": pay_url}],
            [{"text": "🎛 Открыть панель Hermes Forge", "web_app": {"url": forge_webapp_url}}],
            [{"text": "⬅️ В главное меню", "callback_data": "back_main"}],
        ]
    }
    send_fn(chat_id, text, kb)


def show_bot_ownership_menu(send_fn: Callable, chat_id: int, user_id: int, state: dict) -> None:
    entry = find_user_profile_entry(user_id, state)
    if not entry:
        send_fn(chat_id, "Сначала создайте AI-ассистента — он сразу будет выпущен напрямую в вашем Telegram-аккаунте.")
        return
    prof = str(entry["profile"])
    uname = str(entry.get("username") or "")
    section = entry.get("_section")
    if section == "managed":
        text = (
            f"<b>👑 Владение ботом @{html.escape(uname)}</b>\n\n"
            "✅ Этот бот уже создан через Hermes Forge <b>напрямую в вашем Telegram-аккаунте</b> (вы — его владелец в @BotFather).\n\n"
            "Если захотите выпустить новый `@username_bot` на свой аккаунт и перенести на него всю память текущего агента — нажмите кнопку ниже."
        )
    else:
        text = (
            f"<b>👑 Передача бота в ваш Telegram-аккаунт (@{html.escape(uname)})</b>\n\n"
            "В Hermes Forge доступно <b>2 способа</b> закрепить бота за вашим личным Telegram-аккаунтом без потери памяти, переписок и настроек:\n\n"
            "<b>Способ 1 — Мгновенно через Hermes Forge (1 минута):</b>\n"
            "Нажмите «⚡ Выпустить своего бота в моём аккаунте» — Telegram создаст бота напрямую в вашем личном аккаунте (как в BotFather), "
            f"а сервер автоматически переключит ваш профиль <code>{html.escape(prof)}</code> со всей историей на вашего бота.\n\n"
            f"<b>Способ 2 — Сохранить текущий адрес @{html.escape(uname)}:</b>\n"
            "Нажмите «🔁 Передать права на текущий @бот через BotFather» — Павел получит запрос и подтвердит передачу прав (Transfer Ownership) в @BotFather прямо на ваш аккаунт."
        )
    rows_kb = [[{"text": "⚡ Выпустить нового бота в моём аккаунте", "callback_data": "rebind_start"}]]
    if section != "managed":
        rows_kb.append([{"text": f"🔁 Передать права на @{uname} через BotFather", "callback_data": "request_botfather_transfer"}])
    rows_kb.append([{"text": "⬅️ В главное меню", "callback_data": "back_main"}])
    kb = {"inline_keyboard": rows_kb}
    send_fn(chat_id, text, kb)


def try_rebind_managed_bot(
    api_fn: Callable,
    send_fn: Callable,
    update: dict,
    state: dict,
    save_state_fn: Callable,
    main_menu_kb: dict,
) -> bool:
    """Intercept `managed_bot` update when an existing client requested bot ownership rebind."""
    event = update.get("managed_bot") or {}
    user = event.get("user") or {}
    bot = event.get("bot") or {}
    owner_id = int(user.get("id") or 0)
    bot_id = int(bot.get("id") or 0)
    if not owner_id or not bot_id:
        return False

    rebind_map = state.get("rebind_requests") or {}
    req_info = rebind_map.get(str(owner_id))
    if not isinstance(req_info, dict) or not req_info.get("profile"):
        return False

    profile = str(req_info["profile"])
    uname = str(bot.get("username") or "").strip().lstrip("@").lower()
    bot_name = str(bot.get("first_name") or uname)[:64]

    try:
        token = api_fn("getManagedBotToken", {"user_id": bot_id}, timeout=15)
        try:
            api_fn("setManagedBotAccessSettings", {
                "user_id": bot_id,
                "is_access_restricted": True,
                "added_user_ids": [PAVEL_ID],
            })
        except Exception:
            pass

        reb = hb.rebind_existing_profile_bot(profile, token, bot_id, uname, bot_name)

        # Update state.json: move/update entry under managed/imported cleanly
        for sec in ("imported", "managed"):
            sec_dict = state.get(sec) or {}
            for k in list(sec_dict.keys()):
                if isinstance(sec_dict[k], dict) and sec_dict[k].get("profile") == profile:
                    del sec_dict[k]
        state.setdefault("managed", {})[str(bot_id)] = {
            "owner_user_id": owner_id,
            "owner_id": owner_id,
            "bot_id": bot_id,
            "username": uname,
            "name": bot_name,
            "profile": profile,
            "profile_status": "active",
            "source": "rebound_managed",
            "updated_at": int(time.time()),
        }
        state.get("rebind_requests", {}).pop(str(owner_id), None)
        state.get("drafts", {}).pop(str(owner_id), None)
        save_state_fn(state)

        pause_note = (
            "\n\n⏸ Для запуска агента завершите оплату ежемесячной подписки (5 000 ₽/мес) в разделе «💳 Подписка»."
            if reb.get("paused") else "\n\n🟢 Агент уже перезапущен и отвечает в вашем новом боте!"
        )
        send_fn(
            owner_id,
            (
                f"👑 <b>Готово! Бот @{html.escape(uname)} создан в вашем аккаунте и подключён!</b>\n\n"
                f"Профиль <code>{html.escape(profile)}</code> со всей вашей памятью, базой переписок, документами и настройками "
                f"переведён на вашего собственного бота.{pause_note}"
            ),
            main_menu_kb,
        )
        send_fn(
            PAVEL_ID,
            f"👑 <b>Rebind выполнен:</b> клиент <code>{owner_id}</code> перевёл профиль <code>{profile}</code> на собственный бот <b>@{html.escape(uname)}</b>.",
        )
        return True
    except Exception as exc:
        send_fn(PAVEL_ID, f"⚠️ Ошибка rebind для <code>{profile}</code> (user {owner_id}): <code>{html.escape(str(exc)[:140])}</code>")
        return False


def handle_admin_billing_command(
    command: str,
    parts: list[str],
    chat_id: int,
    state: dict,
    send_fn: Callable,
    main_menu_kb: dict,
) -> bool:
    if command == "/billing":
        bdata = hb.load_billing()
        rows = []
        for section in ("imported", "managed"):
            for _, it in (state.get(section) or {}).items():
                if not isinstance(it, dict) or it.get("profile_status") == "offboarded":
                    continue
                prof = str(it.get("profile") or "")
                if not prof or prof in hb.EXEMPT_PROFILES:
                    continue
                oid = int(it.get("owner_user_id") or 0)
                uname = str(it.get("username") or "")
                pub = hb.get_profile_billing_public(prof)
                st = pub["status"]
                icon = "⏸ PAUSED" if st == "paused" else "🟢 ACTIVE"
                until = f" (до {pub['paid_until_date']})" if pub.get("paid_until_date") else ""
                rows.append(f"• <b>{prof}</b> (@{uname}, <code>{oid}</code>) — {icon}{until}")
        body = "\n".join(rows) or "Нет клиентских профилей."
        msg = (
            "<b>💳 Биллинг Hermes Forge</b>\n"
            f"Тарифы: 1-й мес <b>{hb.TRIAL_PRICE_RUB} ₽</b> → далее <b>{hb.MONTH_PRICE_RUB} ₽/мес</b>\n\n"
            f"{body}\n\n"
            "Команды:\n"
            "<code>/pause PROFILE</code> — поставить на биллинг-паузу\n"
            "<code>/resume PROFILE [ДНЕЙ]</code> — включить профиль\n"
            "<code>/paylink PROFILE [5000|1490]</code> — ссылка Prodamus"
        )
        send_fn(chat_id, msg, main_menu_kb)
        return True

    if command == "/pause":
        if len(parts) < 2:
            send_fn(chat_id, "Формат: <code>/pause PROFILE_OR_TG_ID</code>", main_menu_kb)
            return True
        try:
            prof, oid, uname = resolve_target_profile(parts[1], state)
            pinfo = hb.pause_profile(prof, oid, bot_username=uname)
            url = (pinfo.get("active_link") or {}).get("payment_url", "")
            send_fn(
                chat_id,
                f"⏸ Профиль <b>{prof}</b> (@{uname}) переведён в режим <b>умной биллинг-паузы</b>.\n"
                f"Сервис остановлен (расход 0 ₽), автоответчик в боте включён.\nСсылка 5 000 ₽: {url}",
                main_menu_kb,
            )
        except Exception as exc:
            send_fn(chat_id, f"Ошибка /pause: <code>{html.escape(str(exc))}</code>", main_menu_kb)
        return True

    if command == "/resume":
        if len(parts) < 2:
            send_fn(chat_id, "Формат: <code>/resume PROFILE_OR_TG_ID [ДНЕЙ]</code>", main_menu_kb)
            return True
        days = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 30
        try:
            prof, _, uname = resolve_target_profile(parts[1], state)
            pinfo = hb.resume_profile(prof, days=days, order_num="manual_admin", amount_rub=0)
            send_fn(chat_id, f"🟢 Профиль <b>{prof}</b> (@{uname}) активирован на {days} дн.", main_menu_kb)
        except Exception as exc:
            send_fn(chat_id, f"Ошибка /resume: <code>{html.escape(str(exc))}</code>", main_menu_kb)
        return True

    if command == "/paylink":
        if len(parts) < 2:
            send_fn(chat_id, "Формат: <code>/paylink PROFILE_OR_TG_ID [5000|1490]</code>", main_menu_kb)
            return True
        amt = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 5000
        try:
            if amt == 1490 and parts[1].isdigit():
                lobj = hb.ensure_trial_payment_link(int(parts[1]), force_new=True)
                send_fn(chat_id, f"🔗 Пробный 1-й месяц (1 490 ₽) для <code>{parts[1]}</code>:\n{lobj['payment_url']}", main_menu_kb)
            else:
                prof, oid, uname = resolve_target_profile(parts[1], state)
                lobj = hb.ensure_profile_payment_link(prof, oid, bot_username=uname, force_new=True)
                send_fn(chat_id, f"🔗 Подписка 5 000 ₽/мес для <b>{prof}</b> (@{uname}):\n{lobj['payment_url']}", main_menu_kb)
        except Exception as exc:
            send_fn(chat_id, f"Ошибка /paylink: <code>{html.escape(str(exc))}</code>", main_menu_kb)
        return True

    return False


def show_costs_analytics(send_fn: Callable, chat_id: int, period: str = "month") -> None:
    p_labels = {
        "day": "За сегодня (с 00:00 МСК)",
        "week": "За 7 дней",
        "month": "За 30 дней",
        "all": "За всё время",
    }
    try:
        raw = urllib.request.urlopen(f"http://127.0.0.1:21000/analytics?period={period}", timeout=10).read().decode("utf-8")
        data = json.loads(raw)
    except Exception as exc:
        send_fn(chat_id, f"⚠️ Не удалось получить аналитику себестоимости: <code>{html.escape(str(exc)[:100])}</code>")
        return

    t = data.get("totals") or {}
    lines = [
        f"📊 <b>Аналитика себестоимости Hermes — {p_labels.get(period, period)}</b>",
        "",
        f"💵 <b>Живой расход с балансов:</b> <code>${t.get('cash_cost_usd', 0):.4f}</code> (~<b>{t.get('cash_cost_rub', 0):.1f} ₽</b>)",
        f"♾ <b>Из подписки UnoRouter:</b> <code>${t.get('subscription_equiv_usd', 0):.4f}</code> <i>(0 ₽ доплат)</i>",
        f"🧮 <b>Токены:</b> <code>{t.get('total_tokens', 0):,}</code> <i>(вход {t.get('prompt_tokens', 0):,} · выход {t.get('completion_tokens', 0):,})</i>",
        f"🎙 <b>Голос:</b> TTS <code>{t.get('tts_chars', 0):,}</code> симв. · STT <code>{t.get('stt_calls', 0)}</code> ГС",
        f"🎨 <b>Медиа и облако:</b> картинки <code>{t.get('images', 0)}</code> · B-roll Wan3 <code>{t.get('video_broll_sec', 0)}с</code> · Modal <code>{t.get('modal_render_sec', 0)}с</code>",
        "",
        "👥 <b>Расход по профилям:</b>",
    ]
    for c in (data.get("by_client") or [])[:10]:
        lines.append(
            f"• <b>{html.escape(str(c.get('label')))}</b>: "
            f"<b>{c.get('cash_cost_rub', 0):.1f} ₽</b> (<code>${c.get('cash_cost_usd', 0):.3f}</code>) "
            f"| <code>{c.get('total_tokens', 0):,}</code> tok"
            + (f" | img:{c.get('images')}" if c.get("images") else "")
            + (f" | vid:{c.get('video_broll_sec')}s" if c.get("video_broll_sec") else "")
            + (f" | modal:{c.get('modal_render_sec')}s" if c.get("modal_render_sec") else "")
        )
    models = data.get("by_model") or []
    if models:
        lines.append("")
        lines.append("🧠 <b>Топ моделей и провайдеров:</b>")
        for m in models[:7]:
            sub_tag = " [подписка]" if m.get("subscription_equiv_usd", 0) > 0 and m.get("cash_cost_usd", 0) == 0 else ""
            lines.append(
                f"• <code>{html.escape(str(m.get('key'))[:44])}</code>: "
                f"<code>${m.get('cash_cost_usd', 0):.3f}</code>{sub_tag} ({m.get('requests', 0)} запр., {m.get('total_tokens', 0):,} tok)"
            )
    if data.get("unpriced_models"):
        lines.append("")
        lines.append(f"ℹ️ <i>Без тарифа (считаются токены): {', '.join(data['unpriced_models'][:5])}</i>")

    kb = {
        "inline_keyboard": [
            [
                {"text": ("✅ Сегодня" if period == "day" else "📅 Сегодня"), "callback_data": "costs:day"},
                {"text": ("✅ 7 дней" if period == "week" else "📆 7 дней"), "callback_data": "costs:week"},
            ],
            [
                {"text": ("✅ 30 дней" if period == "month" else "🗓 30 дней"), "callback_data": "costs:month"},
                {"text": ("✅ Всё время" if period == "all" else "📈 Всё время"), "callback_data": "costs:all"},
            ],
            [{"text": "⬅️ В главное меню", "callback_data": "back_main"}],
        ]
    }
    send_fn(chat_id, "\n".join(lines), kb)
