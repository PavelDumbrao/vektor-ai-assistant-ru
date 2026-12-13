---
name: ceo-ops
description: Операционный контур руководителя бизнеса — SQLite-реестр поручений из голосовых (с 3 стадиями сделки), CRM инвесторов и сделок, протоколы планёрок, очередь решений собственника и связка с Zoom/Fathom, видеоредактором и публикацией в Telegram-канал.
---

# CEO Operations (`ceo-ops`)

Используй этот навык для управленческих задач собственника или руководителя бизнеса: фиксация поручений команде из голосовых и чатов, контроль стадий сделок, ведение реестра инвесторов/партнёров, протоколы планёрок и подготовка очереди решений к утреннему/вечернему брифу.

## 1. Операционный реестр (`ceo_ops.py`)

База хранится в `~/.hermes/ceo_ops/ops.db` (переопределяется через `HERMES_CEO_OPS_DIR`). Вызывай через `execute_code`:

- **Сводка для утреннего/вечернего брифа:**
  ```bash
  python3 ~/workspace/tools/ceo_ops.py summary
  ```
- **Записать поручения из голосового или переписки (по одному вызову на каждую задачу):**
  ```bash
  python3 ~/workspace/tools/ceo_ops.py task-add \
    --project "Направление / Проект" \
    --title "Сверить акты и отправить финальный расчёт" \
    --assignee "Имя исполнителя" \
    --due "2026-12-15" \
    --result "Подписанный акт и подтверждение отправки" \
    --clarify "Уточнить сумму за прошлый месяц" \
    --deal-stage "none"
  ```
  Стадии сделки (`--deal-stage`): `none`, `contract_sent` (договор отправлен), `contract_signed` (подписан), `payment_received` (оплата поступила). Никогда не смешивай эти три события.
- **Список и обновление задач:**
  ```bash
  python3 ~/workspace/tools/ceo_ops.py task-list --status open
  python3 ~/workspace/tools/ceo_ops.py task-update --id 1 --deal-stage contract_signed --note "Договор подписан обеими сторонами"
  ```
- **Инвесторы и крупные сделки (следующие касания):**
  ```bash
  python3 ~/workspace/tools/ceo_ops.py investor-upsert \
    --name "Имя Инвестора" \
    --amount 10000000 \
    --object "Проект / Локация" \
    --stage "Расчёт доходности" \
    --objections "Вопрос по сроку окупаемости" \
    --terms "Условия входа и доходность" \
    --next-contact "2026-12-16"
  python3 ~/workspace/tools/ceo_ops.py investor-list --due-soon
  ```
  При назначении `--next-contact` создавай напоминание через `cronjob` на утро этого дня.
- **Планёрки и вопросы на решение руководителя:**
  ```bash
  python3 ~/workspace/tools/ceo_ops.py meeting-add \
    --title "Еженедельная планёрка" \
    --participants "Руководитель, команда направления" \
    --decisions "1. ... 2. ..." \
    --questions "Открытые вопросы к следующей встрече"
  python3 ~/workspace/tools/ceo_ops.py decision-add \
    --title "Согласование сметы подрядчика" \
    --impact "380 000 ₽ и 4 дня графика" \
    --deadline "2026-12-14 18:00" \
    --options "1) Доп. смета текущему подрядчику; 2) Поставка со склада" \
    --recommendation "Вариант 2: экономия бюджета без сдвига срока" \
    --question "Подтверждаем поставку со склада?"
  ```

## 2. Связка с остальными модулями профиля

- **`meetings-calendar-zoom-fathom`** — после разбора встречи через `fathom_meeting_bundle` фиксируй решения и задачи в `ceo_ops.py` (`meeting-add`, `task-add`).
- **`telegram-passive-secretary`** — сверяй контекст договорённостей через `passive_secretary_activity` / `passive_secretary_search` / `business_map_get`.
- **`finance-cfo`** — сверяй поступления и обязательства через `fin_dashboard` / `fin_obligations`.
- **`openmotion-modal` и `video-editor`** — рендер моушн-инфографики в облаке Modal.com и монтаж вертикальных роликов с Director QA (`Opus 5.5`).
- **`visuals-voice-docs-channel`** — генерация визуалов, русская озвучка, документы `.xlsx`/`.docx`/`.pdf` и двухшаговая публикация в привязанный канал через `channel_stage_draft` → `channel_publish_draft`.
