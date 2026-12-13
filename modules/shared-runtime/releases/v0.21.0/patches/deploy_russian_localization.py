#!/usr/bin/env python3
"""Deploy 100% Russian localization for all bot UI texts, interactive approval cards,
buttons, callback toasts, slash confirmations, memory/skill write approvals, client team
approvals (workspace-members), locales/ru.yaml, and @ProAIHermesBot default locale.
"""
from __future__ import annotations

import glob
import json
import os
import pwd
import re
import shutil
import subprocess
import time
from pathlib import Path
import yaml

RELEASES = [
    Path("/opt/vektor/releases/hermes-0.21.0-29112bef-vektor3-pavel-tglf2-vtm1-tgrel8-pmfix2-pi2-lm2-tgvid1-kb2-iq1/hermes-agent"),
    Path("/opt/vektor/releases/hermes-0.21.0-29112bef-vektor4-modern-tglf1-vtm1-tgrel2-pmfix2-pi2-li2-groupss3-lm2tkq1/hermes-agent"),
]
ALL_PROFILES = sorted(
    p.name for p in Path("/opt/vektor/profiles").iterdir() if p.is_dir()
) if Path("/opt/vektor/profiles").is_dir() else []
ACTIVE_SERVICES = [
    f"{p}-hermes" for p in ALL_PROFILES
    if subprocess.run(["systemctl", "is-active", "--quiet", f"{p}-hermes"]).returncode == 0
]


def backup_once(path: Path) -> None:
    bak = path.with_name(path.name + ".bak-ruloc-20261213")
    if not bak.exists() and path.exists():
        shutil.copy2(path, bak)


def compile_check(path: Path) -> None:
    subprocess.run(["python3", "-m", "py_compile", str(path)], check=True)


def replace_all_pairs(text: str, pairs: list[tuple[str, str]], label: str) -> str:
    for old, new in pairs:
        if old in text:
            text = text.replace(old, new)
        elif new in text:
            continue
        else:
            print(f"  [note] {label}: pattern already transformed or minor variant: {old[:65]!r}")
    return text


def patch_locales_ru(rel: Path) -> None:
    ru_path = rel / "locales" / "ru.yaml"
    backup_once(ru_path)
    data = yaml.safe_load(ru_path.read_text(encoding="utf-8"))

    # Update remaining English entries in locales/ru.yaml
    gw = data.setdefault("gateway", {})

    ctx = gw.setdefault("context", {})
    ctx.update({
        "header": "🧠 **Контекстное окно**",
        "model": "Модель: `{model}`",
        "window": "Лимит окна: {total} токенов",
        "in_use": "Использовано: {used} / {total} ({pct}%)",
        "headroom": "Свободный запас: {headroom} токенов",
        "threshold": "Автосжатие при: {threshold} ({threshold_pct}%) — осталось {to_go}",
        "over_threshold": "⚠️ **Превышен порог автосжатия ({threshold}, {threshold_pct}%)**",
        "compressions": "Сжатий за сессию: {count}",
        "last_savings": "Последнее сжатие освободило: {savings}% контекста",
        "totals_header": "Итого за сессию (за {calls} обращений к модели)",
        "totals_line": "Вход {input} · Выход {output} · Рассуждения {reasoning}",
        "total_billed": "Суммарно токенов: {total}",
        "throughput_note": "_Суммарный объём за все шаги (на каждом шаге передаётся активное окно диалога)._",
        "estimated": "Оценка контекста: ~{count} токенов в {messages} сообщениях",
        "detail_after_first": "_(Подробная статистика появится после первого ответа ассистента)_",
        "no_data": "Данных о контексте пока нет. Отправьте сообщение, чтобы начать диалог.",
    })

    st = gw.setdefault("status", {})
    st.update({
        "model": "**Модель:** `{model}`",
        "model_provider": "**Модель:** `{model}` ({provider})",
        "context": "**Контекст:** {used} / {total} ({pct}%)",
        "context_used": "**Контекст:** ~{used} токенов",
        "tokens": "**Всего токенов за историю сессии:** {tokens} _(текущее окно — `/context`)_",
        "queued": "**Сообщений в очереди:** {count}",
    })

    res = gw.setdefault("resume", {})
    res["blocked_not_owner"] = "⚠️ Команда /resume отклонена: сессия «**{name}**» принадлежит другому пользователю или чату."
    res["matrix_blocked_no_origin"] = "⚠️ Команда /resume отклонена: у этой сессии не указан исходный чат."
    res["matrix_blocked_other_room"] = "⚠️ Команда /resume отклонена: эта сессия создана в другом чате ({room})."

    kb = gw.setdefault("kanban", {}).setdefault("wake", {})
    kb.update({
        "completed": "завершена",
        "gave_up": "остановлена (исчерпаны попытки)",
        "crashed": "прервалась (воркер завершился); будет повтор",
        "timed_out": "превысила время ожидания; будет повтор",
        "blocked": "заблокирована; требуется внимание",
        "review_requested": "передана на проверку; реализация готова",
        "changes_requested": "требуются правки по итогам проверки",
        "block_loop_detected": "передана на разбор после повторных блокировок",
        "status_default": "статус обновлён",
        "message": "[Задачи] Задача {task_id} — {status}.\nНазвание: {title}\nИсполнитель: @{assignee}\nДоска: {board}\n\nПроверьте результат или выберите следующий шаг.",
        "handoff": "Результат: {summary}",
    })

    fast = gw.setdefault("fast", {})
    fast.update({
        "label_fast": "БЫСТРЫЙ",
        "label_normal": "ОБЫЧНЫЙ",
        "status_fast": "быстрый",
        "status_normal": "обычный",
    })

    appr = data.setdefault("approval", {})
    appr["smart_deny_once_inputs"] = "o,once,д,да,раз"
    appr["smart_deny_deny_inputs"] = "d,deny,н,нет,отмена"

    ru_path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")


def patch_release_localization(rel: Path) -> None:
    print(f"=== Localizing release: {rel.parent.name} ===")
    patch_locales_ru(rel)

    # 1. gateway/platforms/base.py
    bp_path = rel / "gateway" / "platforms" / "base.py"
    backup_once(bp_path)
    bp = bp_path.read_text(encoding="utf-8")
    bp = replace_all_pairs(bp, [
        ('_EA_HEADER: str = "⚠️ Command Approval Required\\n\\n"', '_EA_HEADER: str = "⚠️ Требуется подтверждение действия\\n\\n"'),
        ('_EA_REASON_LABEL: str = "Reason: "', '_EA_REASON_LABEL: str = "Причина: "'),
        ('"\\n\\nSmart DENY: owner override applies to this one operation only."', '"\\n\\nЗащита безопасности: разовое подтверждение владельца действует только на эту операцию."'),
        ('description: str = "dangerous command",', 'description: str = "действие требует подтверждения владельца",'),
        ('"⚠️ Couldn\'t deliver the audio attachment."', '"⚠️ Не удалось доставить аудиовложение."'),
        ('"⚠️ Couldn\'t deliver the video attachment."', '"⚠️ Не удалось доставить видеовложение."'),
        ('f"⚠️ Couldn\'t deliver the file attachment ({file_name})."', 'f"⚠️ Не удалось доставить файл ({file_name})."'),
        ('"⚠️ Couldn\'t deliver the file attachment."', '"⚠️ Не удалось доставить файл."'),
        ('"⚠️ Couldn\'t deliver the image attachment."', '"⚠️ Не удалось доставить изображение."'),
    ], "base.py")
    # Also translate common internal English descriptions inside _format_exec_approval
    if "_RU_EXEC_DESC_MAP" not in bp:
        old_fmt = '        cmd_preview = self._truncate_preview(str(command or ""), self._EA_CMD_BUDGET)'
        new_fmt = (
            '        _RU_EXEC_DESC_MAP = {\n'
            '            "dangerous command": "действие требует подтверждения владельца",\n'
            '            "execute_code": "выполнение Python-скрипта",\n'
            '            "write to protected file": "запись в защищённый файл",\n'
            '        }\n'
            '        description = _RU_EXEC_DESC_MAP.get(str(description or "").strip().lower(), description)\n'
            '        cmd_preview = self._truncate_preview(str(command or ""), self._EA_CMD_BUDGET)'
        )
        assert old_fmt in bp, "cmd_preview anchor missing in base.py"
        bp = bp.replace(old_fmt, new_fmt, 1)
    bp_path.write_text(bp, encoding="utf-8")
    compile_check(bp_path)

    # 2. plugins/platforms/telegram/adapter.py
    ad_path = rel / "plugins" / "platforms" / "telegram" / "adapter.py"
    backup_once(ad_path)
    ad = ad_path.read_text(encoding="utf-8")
    ad = replace_all_pairs(ad, [
        # Update prompt
        ('f"⚕ *Update needs your input:*\\n\\n{prompt}{default_hint}"', 'f"⚕ *Требуется подтверждение:*\\n\\n{prompt}{default_hint}"'),
        ('f" (default: {default})"', 'f" (по умолчанию: {default})"'),
        ('InlineKeyboardButton("✓ Yes", callback_data="update_prompt:y")', 'InlineKeyboardButton("✓ Да", callback_data="update_prompt:y")'),
        ('InlineKeyboardButton("✗ No", callback_data="update_prompt:n")', 'InlineKeyboardButton("✗ Нет", callback_data="update_prompt:n")'),
        # Exec approval header & buttons
        ('_EA_HEADER = "⚠️ <b>Command Approval Required</b>\\n\\n"', '_EA_HEADER = "⚠️ <b>Требуется подтверждение действия</b>\\n\\n"'),
        ('_EA_CODE_CLOSE = "</pre>\\n\\n"', '_EA_CODE_CLOSE = "</pre>\\n\\n"\n    _EA_REASON_LABEL = "<b>Причина:</b> "'),
        ('_EA_SMART_DENY_LINE = "\\n\\n<b>Smart DENY:</b> owner override applies to this one operation only."', '_EA_SMART_DENY_LINE = "\\n\\n<b>Защита безопасности:</b> разовое подтверждение владельца действует только на эту операцию."'),
        ('description: str = "dangerous command",', 'description: str = "действие требует подтверждения владельца",'),
        ('once_label = "✅ Отправить один раз" if one_time_only else "✅ Allow Once"', 'once_label = "✅ Отправить один раз" if one_time_only else "✅ Разрешить один раз"'),
        ('deny_label = "❌ Отмена" if one_time_only else "❌ Deny"', 'deny_label = "❌ Отмена" if one_time_only else "❌ Отклонить"'),
        ('InlineKeyboardButton("✅ Session", callback_data=f"ea:session:{approval_id}")', 'InlineKeyboardButton("✅ На эту сессию", callback_data=f"ea:session:{approval_id}")'),
        ('InlineKeyboardButton("✅ Always", callback_data=f"ea:always:{approval_id}")', 'InlineKeyboardButton("✅ Разрешить всегда", callback_data=f"ea:always:{approval_id}")'),
        # Slash confirm buttons (/new, /reset, /undo)
        ('InlineKeyboardButton("✅ Approve Once", callback_data=f"sc:once:{confirm_id}")', 'InlineKeyboardButton("✅ Подтвердить", callback_data=f"sc:once:{confirm_id}")'),
        ('InlineKeyboardButton("🔒 Always Approve", callback_data=f"sc:always:{confirm_id}")', 'InlineKeyboardButton("🔒 Всегда без спроса", callback_data=f"sc:always:{confirm_id}")'),
        ('InlineKeyboardButton("❌ Cancel", callback_data=f"sc:cancel:{confirm_id}")', 'InlineKeyboardButton("❌ Отмена", callback_data=f"sc:cancel:{confirm_id}")'),
        # Clarify button & callbacks
        ('"✏️ Other (type answer)"', '"✏️ Другой вариант (написать в чат)"'),
        ('await query.answer(text="✏️ Type your answer in the chat.")', 'await query.answer(text="✏️ Напишите ваш ответ сообщением в чат.")'),
        ('<i>Awaiting typed response from {_html.escape(user_display)}…</i>', '<i>Ожидаю ответ в чате от {_html.escape(user_display)}…</i>'),
        ('await query.answer(text="Invalid choice.")', 'await query.answer(text="Некорректный выбор.")'),
        # Navigation & picker toasts
        ('InlineKeyboardButton("◀ Prev",', 'InlineKeyboardButton("◀ Назад",'),
        ('InlineKeyboardButton("Next ▶",', 'InlineKeyboardButton("Далее ▶",'),
        ('InlineKeyboardButton("◀ Back",', 'InlineKeyboardButton("◀ Назад",'),
        ('InlineKeyboardButton("✗ Cancel",', 'InlineKeyboardButton("✗ Отмена",'),
        ('await query.answer(text="Picker expired — run the command again.")', 'await query.answer(text="Меню устарело — вызовите команду заново.")'),
        ('await query.answer(text="Picker expired — use /model again.")', 'await query.answer(text="Меню устарело.")'),
        ('await query.answer(text="Picker expired.")', 'await query.answer(text="Меню устарело.")'),
        ('await query.answer(text="Invalid selection.")', 'await query.answer(text="Некорректный выбор.")'),
        ('await query.answer(text="Invalid page.")', 'await query.answer(text="Некорректная страница.")'),
        ('await query.answer(text="⛔ You are not authorized to change this setting.")', 'await query.answer(text="⛔ У вас нет прав для изменения этой настройки.")'),
        ('await query.answer(text="⚠️ This prompt expired — please /retry.")', 'await query.answer(text="⚠️ Запрос устарел — отправьте /retry.")'),
        # Approval callback resolution toasts & card edits
        ('await query.answer(text="Invalid approval data.")', 'await query.answer(text="Некорректные данные подтверждения.")'),
        ('await query.answer(text="⛔ You are not authorized to approve commands.")', 'await query.answer(text="⛔ Подтверждать действия может только владелец бота.")'),
        ('await query.answer(text="This approval has already been resolved.")', 'await query.answer(text="Этот запрос уже обработан.")'),
        ('await query.answer(text="Invalid approval choice.")', 'await query.answer(text="Некорректный вариант ответа.")'),
        ('"once": "✅ Approved once",', '"once": "✅ Разрешено один раз",'),
        ('"session": "✅ Approved for session",', '"session": "✅ Разрешено на текущую сессию",'),
        ('"always": "✅ Approved permanently",', '"always": "✅ Разрешено постоянно",'),
        ('"always": "🔒 Always approve",', '"always": "🔒 Всегда без спроса",'),
        ('"deny": "❌ Denied",', '"deny": "❌ Отклонено",'),
        ('"cancel": "❌ Cancelled",', '"cancel": "❌ Отменено",'),
        ('label = label_map.get(choice, "Resolved")', 'label = label_map.get(choice, "Обработано")'),
        ('edit_text = f"{label} by {user_display}"', 'edit_text = f"{label} — {user_display}"'),
        ('text=self.format_message(f"{label} by {user_display}")', 'text=self.format_message(f"{label} — {user_display}")'),
        ('label = "⌛ Approval expired"', 'label = "⌛ Срок подтверждения истёк"'),
        (
            'f"{label} — no command was waiting. "\n                        f"It already timed out (and was denied) or was resolved elsewhere."',
            'f"{label} — ожидающих подтверждения действий нет (время ожидания истекло или запрос уже закрыт)."',
        ),
        ('await query.answer(text="⛔ You are not authorized to answer this prompt.")', 'await query.answer(text="⛔ Ответить на этот запрос может только владелец бота.")'),
        ('await query.answer(text="This prompt has already been resolved.")', 'await query.answer(text="Этот запрос уже обработан.")'),
        ('await query.answer(text="⛔ You are not authorized to answer update prompts.")', 'await query.answer(text="⛔ Недостаточно прав для подтверждения.")'),
        ('await query.answer(text="⛔ You are not authorized to act on this email.")', 'await query.answer(text="⛔ Недостаточно прав для действия с письмом.")'),
    ], "adapter.py")
    # Deduplicate _EA_REASON_LABEL if script runs twice
    ad = ad.replace('    _EA_REASON_LABEL = "<b>Причина:</b> "\n    _EA_REASON_LABEL = "<b>Причина:</b> "', '    _EA_REASON_LABEL = "<b>Причина:</b> "')
    ad_path.write_text(ad, encoding="utf-8")
    compile_check(ad_path)

    # 3. gateway/run.py (plain-text Russian approval words, /new & /undo confirm cards, slash access denial, busy/queue notices)
    gr_path = rel / "gateway" / "run.py"
    backup_once(gr_path)
    gr = gr_path.read_text(encoding="utf-8")
    gr = replace_all_pairs(gr, [
        # Russian plain-text approval words
        (
            '_approve_words = {"approve", "yes", "ok", "okay", "confirm", "y", "👍"}',
            '_approve_words = {"approve", "yes", "ok", "okay", "confirm", "y", "👍", "да", "ок", "окей", "разрешить", "разрешаю", "подтвердить", "подтверждаю", "одобрить", "одобряю", "+"}',
        ),
        (
            '_deny_words = {"deny", "no", "reject", "cancel", "n", "👎"}',
            '_deny_words = {"deny", "no", "reject", "cancel", "n", "👎", "нет", "отмена", "отменить", "отклонить", "запретить", "-"}',
        ),
        (
            'elif _raw_text in {"always", "approve always", "always approve"}:',
            'elif _raw_text in {"always", "approve always", "always approve", "всегда", "разрешить всегда", "всегда разрешать"}:',
        ),
        (
            'elif _raw_text in {"session", "approve session", "session approve"}:',
            'elif _raw_text in {"session", "approve session", "session approve", "сессия", "на сессию", "на эту сессию"}:',
        ),
        # /new and /undo detail & confirmation prompt
        (
            '"This starts a fresh session and discards the current "\n                    "conversation history."',
            '"Начнётся новый диалог, а текущая история переписки в этой сессии будет сброшена."',
        ),
        (
            '"This removes the last user/assistant exchange from history."\n                if _undo_n == 1\n                else f"This removes the last {_undo_n} user turns from history."',
            '"Последний обмен сообщениями будет удалён из истории текущего диалога."\n                if _undo_n == 1\n                else f"Последние {_undo_n} шагов будут удалены из истории текущего диалога."',
        ),
        (
            'return f"🟡 /{command} cancelled. Conversation unchanged."',
            'return f"🟡 Команда /{command} отменена. Текущий диалог сохранён."',
        ),
        (
            '"\\n\\nℹ️ Future /clear, /new, /reset, and /undo will run "\n                        "without confirmation. Re-enable via "\n                        "`approvals.destructive_slash_confirm: true` in config.yaml."',
            '"\\n\\nℹ️ Готово: в дальнейшем команды /new, /reset и /undo будут выполняться сразу без дополнительного подтверждения."',
        ),
        (
            '"\\n\\n⚠️ Could not save that preference (config.yaml is not "\n                        "writable), so /clear, /new, /reset, and /undo will ask "\n                        "again next time. To silence it permanently, set "\n                        "`approvals.destructive_slash_confirm: false` in config.yaml."',
            '"\\n\\n⚠️ Действие выполнено, но настройка постоянного отключения подтверждений не была сохранена."',
        ),
        (
            '        prompt_message = (\n'
            '            f"⚠️ **Confirm /{command}**\\n\\n"\n'
            '            f"{detail}\\n\\n"\n'
            '            "Choose:\\n"\n'
            '            "• **Approve Once** — proceed this time only\\n"\n'
            '            "• **Always Approve** — proceed and silence this prompt permanently\\n"\n'
            '            "• **Cancel** — keep current conversation\\n\\n"\n'
            '            f"_Text fallback: reply `{_p}approve`, `{_p}always`, or `{_p}cancel`._"\n'
            '        )',
            '        prompt_message = (\n'
            '            f"⚠️ **Подтвердите команду /{command}**\\n\\n"\n'
            '            f"{detail}\\n\\n"\n'
            '            "Выберите вариант:\\n"\n'
            '            "• **Подтвердить** — выполнить сейчас\\n"\n'
            '            "• **Всегда без спроса** — выполнить и больше не запрашивать подтверждение\\n"\n'
            '            "• **Отмена** — оставить текущий диалог без изменений\\n\\n"\n'
            '            f"_Если кнопки не отображаются, ответьте `{_p}approve`, `{_p}always` или `{_p}cancel`._"\n'
            '        )',
        ),
        # Non-admin slash command denial
        (
            '            suffix = (\n'
            '                "You can run: "\n'
            '                + ", ".join(f"/{c}" for c in allowed_preview[:12])\n'
            '                + ("…" if len(allowed_preview) > 12 else "")\n'
            '                + ". Use /whoami for the full list."\n'
            '            )',
            '            suffix = (\n'
            '                "Доступные вам команды: "\n'
            '                + ", ".join(f"/{c}" for c in allowed_preview[:12])\n'
            '                + ("…" if len(allowed_preview) > 12 else "")\n'
            '                + ". Полный список: /whoami."\n'
            '            )',
        ),
        (
            '            suffix = (\n'
            '                "No slash commands are enabled for non-admins on this "\n'
            '                "platform. Ask an admin to add you to allow_admin_from "\n'
            '                "or to set user_allowed_commands."\n'
            '            )',
            '            suffix = "Для вашего уровня доступа дополнительные команды отключены владельцем бота."',
        ),
        (
            'return f"⛔ /{canonical_cmd} is admin-only here. {suffix}"',
            'return f"⛔ Команда /{canonical_cmd} доступна только владельцу/администратору. {suffix}"',
        ),
        # Busy / steer / redirect / queue notices
        (
            'f"⏳ Gateway {self._status_action_gerund()} — queued for the next turn after it comes back."',
            '"⏳ Ассистент обновляется — ваше сообщение сохранено и будет обработано через пару секунд."',
        ),
        ('status_parts.append(f"{elapsed_min} min elapsed")', 'status_parts.append(f"в работе {elapsed_min} мин")'),
        ('status_parts.append(f"iteration {iteration}/{max_iter}")', 'status_parts.append(f"шаг {iteration}/{max_iter}")'),
        ('status_parts.append(f"running: {current_tool}")', 'status_parts.append(f"выполняется: {current_tool}")'),
        (
            'f"⏩ Steered into current run{status_detail}. "\n                f"Your message arrives after the next tool call."',
            'f"⏩ Уточнение передано в текущую задачу{status_detail}."',
        ),
        (
            'f"↪ Redirected current run{status_detail}. "\n                f"I\'ll adjust using your correction."',
            'f"↪ Принял уточнение на лету{status_detail} — корректирую ход выполнения."',
        ),
        (
            'f"⏳ Subagent working{status_detail} — your message is queued for "\n                f"when it finishes (use /stop to cancel everything)."',
            'f"⏳ Работает фоновый модуль{status_detail} — сообщение поставлено в очередь (для полной отмены: /stop)."',
        ),
        (
            'f"⏳ Compressing context{status_detail} — your message is queued for "\n                f"when it finishes (use /stop to cancel everything)."',
            'f"⏳ Сжимаю историю диалога{status_detail} — отвечу сразу после завершения (для отмены: /stop)."',
        ),
        (
            'f"⏳ Queued for the next turn{status_detail}. "\n                f"I\'ll respond once the current task finishes."',
            'f"⏳ Сообщение в очереди{status_detail} — отвечу сразу после завершения текущей задачи."',
        ),
        (
            'f"⚡ Interrupting current task{status_detail}. "\n                f"I\'ll respond to your message shortly."',
            'f"⚡ Останавливаю текущую задачу{status_detail} и переключаюсь на ваше сообщение."',
        ),
        ('return "Queued for the next turn."', 'return "Принято в очередь на следующий шаг."'),
        ('return f"Queued for the next turn. ({depth} queued)"', 'return f"Принято в очередь ({depth} в ожидании)."'),
    ], "gateway/run.py")
    gr_path.write_text(gr, encoding="utf-8")
    compile_check(gr_path)

    # 4. gateway/slash_commands.py (/whoami)
    sc_path = rel / "gateway" / "slash_commands.py"
    backup_once(sc_path)
    sc = sc_path.read_text(encoding="utf-8")
    sc = replace_all_pairs(sc, [
        (
            'scope = "DM" if chat_type.lower() in {"dm", "direct", "private", ""} else "group/channel"',
            'scope = "личный чат" if chat_type.lower() in {"dm", "direct", "private", ""} else "группа/канал"',
        ),
        (
            '                f"**You** — {platform} ({scope})\\n"\n'
            '                f"User ID: `{user_id}`\\n"\n'
            '                f"Tier: unrestricted (no admin list configured for this scope)\\n"\n'
            '                f"Slash commands: all available"',
            '                f"**Ваш профиль доступа** — {platform} ({scope})\\n"\n'
            '                f"Ваш Telegram ID: `{user_id}`\\n"\n'
            '                f"Уровень доступа: полный\\n"\n'
            '                f"Команды: доступны все штатные команды"',
        ),
        (
            '                f"**You** — {platform} ({scope})\\n"\n'
            '                f"User ID: `{user_id}`\\n"\n'
            '                f"Tier: **admin**\\n"\n'
            '                f"Slash commands: all available"',
            '                f"**Ваш профиль доступа** — {platform} ({scope})\\n"\n'
            '                f"Ваш Telegram ID: `{user_id}`\\n"\n'
            '                f"Уровень доступа: **администратор**\\n"\n'
            '                f"Команды: доступны все разрешённые платформой команды"',
        ),
        ('runnable_str = ", ".join(f"/{c}" for c in runnable) if runnable else "(none)"', 'runnable_str = ", ".join(f"/{c}" for c in runnable) if runnable else "(нет)"'),
        (
            '            f"**You** — {platform} ({scope})\\n"\n'
            '            f"User ID: `{user_id}`\\n"\n'
            '            f"Tier: user\\n"\n'
            '            f"Slash commands you can run: {runnable_str}"',
            '            f"**Ваш профиль доступа** — {platform} ({scope})\\n"\n'
            '            f"Ваш Telegram ID: `{user_id}`\\n"\n'
            '            f"Уровень доступа: **клиент / пользователь**\\n"\n'
            '            f"Доступные команды: {runnable_str}"',
        ),
    ], "gateway/slash_commands.py")
    sc_path.write_text(sc, encoding="utf-8")
    compile_check(sc_path)

    # 5. hermes_cli/write_approval_commands.py (memory & skills approval review commands)
    wa_cmd_path = rel / "hermes_cli" / "write_approval_commands.py"
    backup_once(wa_cmd_path)
    wac = wa_cmd_path.read_text(encoding="utf-8")
    wac = replace_all_pairs(wac, [
        ('return f"{subsystem}.write_approval = {\'on\' if on else \'off\'}"', '_lbl = "Память" if subsystem == "memory" else "Навыки"\n    return f"🔒 Подтверждение записи ({_lbl}): {\'включено\' if on else \'выключено\'}"'),
        ('return f"No pending {subsystem} writes."', 'return "Ожидающих подтверждения записей нет."'),
        ('lines = [f"Pending {subsystem} writes ({len(records)}):"]', 'lines = [f"📝 Ожидают вашего подтверждения ({len(records)}):"]'),
        ('lines.append(f"Apply: {where}   Reject: /{subsystem} reject <id>")', 'lines.append(f"✅ Одобрить: {where}   ❌ Отклонить: /{subsystem} reject <id>")'),
        ('lines.append("Review full diff: /skills diff <id>")', 'lines.append("Посмотреть изменения: /skills diff <id>")'),
        ('return None, f"Usage: /{subsystem} approve|reject <id>  (or \'all\')"', 'return None, f"Использование: /{subsystem} approve|reject <id> (или \'all\' для всех)"'),
    ], "write_approval_commands.py")
    wa_cmd_path.write_text(wac, encoding="utf-8")
    compile_check(wa_cmd_path)

    # 6. agent/onboarding.py & agent/conversation_loop.py
    ob_path = rel / "agent" / "onboarding.py"
    backup_once(ob_path)
    ob = ob_path.read_text(encoding="utf-8")
    ob = replace_all_pairs(ob, [
        (
            '"💡 First-time tip — I queued your message instead of interrupting. "\n            "Send `/busy interrupt` to make new messages stop the current task "\n            "immediately, or `/busy status` to check. This notice won\'t appear again."',
            '"💡 Подсказка: ваше сообщение поставлено в очередь, чтобы не прерывать текущую задачу. Это уведомление показывается только один раз."',
        ),
        (
            '"💡 First-time tip — I steered your message into the current run; "\n            "it will arrive after the next tool call instead of interrupting. "\n            "Send `/busy interrupt` or `/busy queue` to change this, or "\n            "`/busy status` to check. This notice won\'t appear again."',
            '"💡 Подсказка: ваше уточнение подхвачено на лету и добавлено прямо в текущую задачу без ожидания очереди. Это уведомление показывается только один раз."',
        ),
        (
            '"💡 First-time tip — I redirected the current run using your message. "\n            "Completed work stays in context, and `/stop` still cancels the task. "\n            "Send `/busy queue` to wait for a separate turn, or `/busy status` "\n            "to check. This notice won\'t appear again."',
            '"💡 Подсказка: я скорректировал текущую задачу с учётом вашего нового сообщения (для полной отмены используйте `/stop`). Это уведомление показывается только один раз."',
        ),
        (
            '"💡 First-time tip — I just interrupted my current task to answer you. "\n        "Send `/busy queue` to queue follow-ups for after the current task instead, "\n        "`/busy steer` to inject them mid-run without interrupting, or "\n        "`/busy status` to check. This notice won\'t appear again."',
            '"💡 Подсказка: текущая задача приостановлена, чтобы сразу ответить на ваше новое сообщение. Это уведомление показывается только один раз."',
        ),
    ], "agent/onboarding.py")
    ob_path.write_text(ob, encoding="utf-8")
    compile_check(ob_path)

    cl_path = rel / "agent" / "conversation_loop.py"
    backup_once(cl_path)
    cl = cl_path.read_text(encoding="utf-8")
    cl = replace_all_pairs(cl, [
        ('"⚠️ Empty/malformed response — switching to fallback..."', '"⚠️ Пустой ответ провайдера — переключаюсь на резервный канал..."'),
        ('f"⚠️ Max retries ({max_retries}) for invalid responses — trying fallback..."', 'f"⚠️ Превышено число повторов ({max_retries}) — переключаюсь на резервный канал..."'),
        ('"⚠️ Model declined to respond (safety refusal) — trying fallback..."', '"⚠️ Основной канал отклонил запрос — пробую резервный канал..."'),
        ('"⚠️ Billing or credits exhausted — switching to fallback provider..."', '"⚠️ Лимит основного канала исчерпан — переключаюсь на резервный канал..."'),
        ('"⚠️ Provider unreachable — switching to fallback provider..."', '"⚠️ Основной канал временно недоступен — переключаюсь на резервный канал..."'),
        ('"⚠️ Rate limited — switching to fallback provider..."', '"⚠️ Высокая нагрузка на основном канале — переключаюсь на резервный канал..."'),
        ('"⚠️ Provider safety filter blocked this request — trying fallback..."', '"⚠️ Фильтр провайдера отклонил запрос — пробую резервный канал..."'),
        ('"⚠️ TLS certificate verification failed — trying fallback..."', '"⚠️ Ошибка соединения с провайдером — переключаюсь на резервный канал..."'),
        ('f"⚠️ Non-retryable error (HTTP {status_code}) — trying fallback..."', 'f"⚠️ Ошибка провайдера (HTTP {status_code}) — переключаюсь на резервный канал..."'),
        ('f"⚠️ Max retries ({max_retries}) exhausted — trying fallback..."', 'f"⚠️ Попытки подключения ({max_retries}) исчерпаны — переключаюсь на резервный канал..."'),
        ('f"↻ Switched to fallback: {agent.model} "', 'f"↻ Подключён резервный канал: {agent.model} "'),
    ], "agent/conversation_loop.py")
    cl_path.write_text(cl, encoding="utf-8")
    compile_check(cl_path)
    print(f"  -> Release {rel.parent.name} localized and compiled cleanly!")


def patch_plugins_and_manager() -> None:
    print("=== Updating client plugins (workspace-members, maton-onboarding) & @ProAIHermesBot locale ===")
    # 1. Upgrade workspace-members/__init__.py across all 6 profiles with friendly Russian tool names + 1-click Mini App button
    WM_CODE = '''from __future__ import annotations
import json, os, threading, time, urllib.parse, urllib.request
from pathlib import Path

STATE = Path(os.environ.get("HERMES_HOME", str(Path.home()/".hermes"))) / "workspace-members.json"
_lock = threading.RLock()
_actors = {}
CLOUD_BOT_API = "https://api.telegram.org/bot"
FORGE_URL = "https://forge.srv1250550.hstgr.cloud/"

RU_TOOL_LABELS = {
    "execute_code": "Выполнение расчётов и генерация файлов (Python)",
    "write_file": "Запись файла",
    "patch": "Редактирование файла",
    "image_generate": "Генерация изображений",
    "text_to_speech": "Озвучка текста",
    "cronjob": "Напоминания и задачи по расписанию",
    "zoom_create": "Создание Zoom-встречи",
    "zoom_update": "Изменение Zoom-встречи",
    "zoom_delete": "Удаление Zoom-встречи",
    "fathom_list_meetings": "Список записей звонков Fathom",
    "fathom_get_meeting": "Чтение саммари и транскрипта звонка Fathom",
    "channel_prepare_draft": "Подготовка черновика поста в канал",
    "channel_publish_draft": "Публикация поста в Telegram-канал",
    "video_editor_broll": "Генерация AI-видео (B-roll Wan 3.0)",
    "video_editor_modal_render": "Облачный рендер видео (Modal Cloud)",
}


def _ru_tool_name(tool: str) -> str:
    if tool in RU_TOOL_LABELS:
        return f"«{RU_TOOL_LABELS[tool]}» ({tool})"
    if tool.startswith("fin_"):
        return f"«Финансовый модуль CFO» ({tool})"
    if tool.startswith("video_editor_"):
        return f"«Видеостудия монтажа» ({tool})"
    if tool.startswith("mcp_maton_") or tool.startswith("mcp__maton__"):
        return f"«Внешние интеграции Maton / Календарь / Почта» ({tool})"
    return f"«{tool}»"


def _telegram_api_base():
    try:
        import yaml
        cfg = yaml.safe_load((STATE.parent/"config.yaml").read_text(encoding="utf-8")) or {}
        tg = (cfg.get("platforms") or {}).get("telegram") or {}
        base = str((tg.get("extra") or {}).get("base_url") or tg.get("base_url") or "").strip().rstrip("/")
        return base or CLOUD_BOT_API
    except Exception:
        return CLOUD_BOT_API


MEMORY_TOOL_PREFIXES = ("memory", "passive_secretary_")


def _load():
    try:
        d = json.loads(STATE.read_text(encoding="utf-8"))
        return d if d.get("schema") == "hermes.workspace-members/v1" else {}
    except Exception:
        return {}


def _member(d, uid):
    return next((m for m in d.get("members", []) if str(m.get("user_id")) == str(uid)), None)


def _owner(d, uid):
    return str(d.get("owner_user_id") or "") == str(uid)


def _allowed(d, uid, tool):
    if tool.startswith(MEMORY_TOOL_PREFIXES):
        return True
    now = int(time.time())
    return any(
        str(g.get("member_user_id")) == str(uid)
        and g.get("tool_name") == tool
        and int(g.get("expires_at") or 0) > now
        for g in d.get("grants", [])
    )


def _write_pending(d, member, tool):
    with _lock:
        fresh = _load() or d
        pending = fresh.setdefault("pending", [])
        if any(str(x.get("member_user_id")) == str(member["user_id"]) and x.get("tool_name") == tool for x in pending):
            return False
        pending.append({
            "member_user_id": int(member["user_id"]),
            "member_name": str(member.get("name") or "Сотрудник")[:120],
            "tool_name": tool,
            "created_at": int(time.time()),
        })
        tmp = STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(fresh, ensure_ascii=False) + "\\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, STATE)
        return True


def _notify_owner(d, member, tool):
    token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    owner = str(d.get("owner_user_id") or "")
    if not token or not owner:
        return
    m_name = member.get("name") or "Сотрудник команды"
    t_label = _ru_tool_name(tool)
    text = (
        f"🔐 Запрос на одобрение доступа от сотрудника\\n\\n"
        f"Участник: {m_name}\\n"
        f"Действие: {t_label}\\n\\n"
        f"Нажмите кнопку ниже или откройте панель Hermes Forge → раздел «Команда», "
        f"чтобы одобрить доступ на 24 часа либо постоянно."
    )
    payload = {
        "chat_id": owner,
        "text": text,
        "reply_markup": json.dumps({
            "inline_keyboard": [[{"text": "⚙️ Открыть одобрения (Команда)", "url": FORGE_URL}]]
        }, ensure_ascii=False),
    }
    body = urllib.parse.urlencode(payload).encode("utf-8")
    try:
        urllib.request.urlopen(
            urllib.request.Request(f"{_telegram_api_base()}{token}/sendMessage", data=body),
            timeout=8,
        ).read()
    except Exception:
        pass


def _on_message(platform="", user_id="", session_id="", **_):
    if str(platform).lower() == "telegram" and session_id and user_id:
        _actors[str(session_id)] = str(user_id)
    return None


def _pre_tool(tool_name="", session_id="", **_):
    uid = _actors.get(str(session_id or ""))
    d = _load()
    if not uid or not d or _owner(d, uid):
        return None
    m = _member(d, uid)
    if not m:
        return {"action": "block", "message": "⛔ Доступ к этому инструменту закрыт: ваш аккаунт не добавлен в команду ассистента."}
    if str(m.get("status") or "active") != "active":
        return {"action": "block", "message": "⛔ Ваш доступ в команде ассистента временно приостановлен владельцем."}
    if _allowed(d, uid, tool_name):
        return None
    first = _write_pending(d, m, tool_name)
    if first:
        _notify_owner(d, m, tool_name)
    t_label = _ru_tool_name(tool_name)
    return {
        "action": "block",
        "message": f"🔐 Для выполнения действия {t_label} требуется одобрение владельца ассистента. Запрос на подтверждение уже отправлен владельцу в Telegram.",
    }


def register(ctx):
    ctx.register_hook("on_message_received", _on_message)
    ctx.register_hook("pre_tool_call", _pre_tool)
'''

    for prof in ALL_PROFILES:
        pw = pwd.getpwnam(prof)
        wm_p = Path(f"/home/{prof}/.hermes/plugins/workspace-members/__init__.py")
        if wm_p.exists():
            backup_once(wm_p)
            wm_p.write_text(WM_CODE, encoding="utf-8")
            os.chown(wm_p, pw.pw_uid, pw.pw_gid)
            compile_check(wm_p)

        mo_p = Path(f"/home/{prof}/.hermes/plugins/maton-onboarding/__init__.py")
        if mo_p.exists():
            backup_once(mo_p)
            mt = mo_p.read_text(encoding="utf-8")
            mt = mt.replace(
                '"Maton key is configured. In Telegram, ask the assistant which service to connect."',
                '"Ключ Maton подключён. Напишите ассистенту в Telegram, какой сервис нужно привязать (Google Календарь, Почта и др.)."',
            ).replace(
                '"Maton key is not configured. In the owner\'s Telegram DM, send /maton."',
                '"Ключ Maton ещё не настроен. Отправьте команду /maton в личный чат с ботом."',
            )
            mo_p.write_text(mt, encoding="utf-8")
            os.chown(mo_p, pw.pw_uid, pw.pw_gid)
            compile_check(mo_p)

    # 2. @ProAIHermesBot (/opt/proai-hermes-manager/i18n.py & state.json): default to Russian for our clients
    mgr_i18n = Path("/opt/proai-hermes-manager/i18n.py")
    if mgr_i18n.exists():
        backup_once(mgr_i18n)
        itxt = mgr_i18n.read_text(encoding="utf-8")
        itxt = itxt.replace('DEFAULT_LOCALE = "en"', 'DEFAULT_LOCALE = "ru"')
        # In remember_locale, default to "ru" even when Telegram client sends language_code="en" (common on macOS/iOS in Russia); users can still switch via 🌐 Язык
        itxt = itxt.replace(
            'locales[key] = canonical_locale(raw_language) if raw_language else LEGACY_FALLBACK_LOCALE',
            'locales[key] = "ru"',
        )
        mgr_i18n.write_text(itxt, encoding="utf-8")
        compile_check(mgr_i18n)

    mgr_state_p = Path("/var/lib/proai-hermes-manager/state.json")
    if mgr_state_p.exists():
        backup_once(mgr_state_p)
        st_data = json.loads(mgr_state_p.read_text(encoding="utf-8"))
        locs = st_data.get("locales")
        if isinstance(locs, dict):
            updated_cnt = 0
            for uid_k, loc_v in list(locs.items()):
                if loc_v == "en":
                    locs[uid_k] = "ru"
                    updated_cnt += 1
            if updated_cnt:
                mgr_state_p.write_text(json.dumps(st_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                print(f"  -> Switched {updated_cnt} auto-en user locales in @ProAIHermesBot state.json to 'ru'")
    subprocess.run(["systemctl", "restart", "proai-hermes-manager.service"], check=True)
    print("  -> proai-hermes-manager.service restarted cleanly!")


def restart_active_gateways() -> None:
    print("=== Restarting active Hermes gateways ===")
    for svc in ACTIVE_SERVICES:
        subprocess.run(["systemctl", "restart", svc], check=True)
    time.sleep(4)
    for prof in ALL_PROFILES:
        svc = f"{prof}-hermes"
        st = subprocess.run(["systemctl", "is-active", svc], capture_output=True, text=True).stdout.strip()
        expected = "active" if svc in ACTIVE_SERVICES else "inactive"
        print(f"  {svc:24s}: {st} (expected {expected})")
        assert st == expected, f"Unexpected state for {svc}: {st}"


def main() -> None:
    for rel in RELEASES:
        patch_release_localization(rel)
    patch_plugins_and_manager()
    restart_active_gateways()
    print("=== FULL RUSSIAN LOCALIZATION DEPLOYED & VERIFIED ===")




STATUS_PHRASES_RU = 'status:\n- ещё в работе, продолжаю\n- выполняю задачу, шаг ещё идёт\n- шаг занимает чуть больше времени, продолжаю\n- проверяю данные\n- всё в порядке, процесс идёт\n- жду завершения тяжёлого шага\n- на связи, продолжаю сборку\n- даю инструменту спокойно завершиться\n- обрабатываю результат\n- секунду, рендер или запрос ещё выполняется\n- двигаюсь по шагам, прогресс есть\n- жду готовый ответ от сервиса\n- я здесь, проверяю детали\n- выполняется ресурсоёмкий этап\n- собираю точный и полезный результат\n- ответа от внешнего шага пока нет, жду\n- продолжаю проверку\n- жду завершения фоновой операции\n- этому шагу нужна ещё минута\n- процесс движется штатно\n- не завис, продолжаю выполнение\n- жду финальный файл или сводку\n- разбираю объёмный блок данных\n- секунду, длинный этап почти готов\n- ожидаю результат инструмента\n- прохожу тяжёлый этап обработки\n- занимает чуть дольше обычного, всё штатно\n- продолжаю проверку, всё под контролем\n- ещё выполняется\n- дожидаюсь завершения текущего шага\ngeneric:\n- беру в работу\n- секунду\n- уже проверяю\n- одну секунду\n- разбираюсь\n- выполняю по шагам\n- проверяю\n- в работе\n- один момент\n- смотрю детали\n- принял, проверяю\n- минуту, собираю данные\n- смотрю прямо сейчас\n- привожу в порядок\n- проверяю ключевые данные\n- секунду, уже делаю\n- внимательно проверяю\n- сверяю детали\n- собираю решение\n- продолжаю просмотр\n'


def patch_status_phrases_and_voice_fallback(root: Path) -> None:
    """Apply Russian gateway status_phrases.yaml, CONTEXT_OVERFLOW warning, and .ogg->.mp3 voice_messages_forbidden fallback."""
    sp_file = root / "gateway/assets/status_phrases.yaml"
    if sp_file.is_file():
        sp_file.write_text(STATUS_PHRASES_RU, encoding="utf-8")

    cc_file = root / "agent/conversation_compression.py"
    if cc_file.is_file():
        cc_txt = cc_file.read_text(encoding="utf-8")
        cc_txt = re.sub(
            r"CONTEXT_OVERFLOW_BLOCKED_WARNING_TEMPLATE\s*=\s*\([^)]*\)",
            (
                'CONTEXT_OVERFLOW_BLOCKED_WARNING_TEMPLATE = (\n'
                '    "⚠ Контекст диалога превысил порог сжатия "\n'
                '    "(~{tokens:,} токенов >= {threshold:,}), "\n'
                '    "но автосжатие сейчас на короткой паузе ({reason}). "\n'
                '    "Отправьте /new для чистого диалога "\n'
                '    "или /compress для немедленного сжатия."\n'
                ')'
            ),
            cc_txt,
            count=1,
        )
        cc_file.write_text(cc_txt, encoding="utf-8")

    ad_file = root / "plugins/platforms/telegram/adapter.py"
    if ad_file.is_file():
        ad_txt = ad_file.read_text(encoding="utf-8")
        if "voice_messages_forbidden" not in ad_txt.lower():
            needle = '                "[%s] Failed to send Telegram voice/audio, falling back to base adapter: %s",'
            idx = ad_txt.find(needle)
            if idx != -1:
                end_exc = ad_txt.find("exc_info=True,", idx)
                close_paren = ad_txt.find(")", end_exc) if end_exc != -1 else -1
                if close_paren != -1:
                    inject = """
            if "voice_messages_forbidden" in str(e).lower():
                if os.path.splitext(audio_path)[1].lower() in ('.ogg', '.opus'):
                    _mp3_path = os.path.splitext(audio_path)[0] + ".mp3"
                    try:
                        import subprocess as _sp
                        _sp.run(
                            ["/usr/bin/ffmpeg", "-y", "-nostdin", "-loglevel", "error", "-i", audio_path, "-vn", "-c:a", "libmp3lame", "-q:a", "3", _mp3_path],
                            check=True,
                            timeout=25,
                        )
                        return await self.send_voice(chat_id, _mp3_path, caption=caption, reply_to=reply_to, metadata=metadata)
                    except Exception as _conv_err:
                        logger.warning("[%s] Voice->MP3 fallback conversion failed: %s", self.name, _conv_err)"""
                    ad_txt = ad_txt[: close_paren + 1] + inject + ad_txt[close_paren + 1 :]
                    ad_file.write_text(ad_txt, encoding="utf-8")


if __name__ == "__main__":
    main()
