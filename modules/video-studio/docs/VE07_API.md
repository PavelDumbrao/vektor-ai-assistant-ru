# Карта API видеоредактора 0.7 (для «рук» Студии)

Составлено аудитором 23.10.2026 по коду `/opt/vektor-dev/ve07/plugin/` (`P`), `/opt/vektor-dev/ve07/director/` (`D`), брокерам `/opt/vektor/video-editor/broker/` (`B`), движку `/opt/vektor/video-editor/engine/<sha>/` (`E`). Только чтение.

## Главное для Студии
- Обработчики — обычные функции с kwargs (`voice.synthesize(args: dict)` — исключение). Hermes нужен только для регистрации.
- В opus-режиме `render`, `caption_approve`, `cards`, `sound`, `look`, `voice` принимают **только `plan_id`** подписанного плана от брокера режиссёра (HMAC, ключ root-only, подпись проверяется через `POST /v1/verify`). Явные EDL/параметры отклоняются. Для Студии это значит: **переиспользовать движок и шаблоны, а не гейты плагина** — скрипты `E/scripts/{transcribe,pack,render,verify,silences,captions,beats,grade,music,sfx,compose}.py`, Remotion-шаблоны и `motion.py` (compose) с runtime `/opt/vektor/video-editor/motion/runtime.json`.
- Плагин работает от Unix-пользователя профиля: `HERMES_HOME` (`~/.hermes`), токены `$HERMES_HOME/video_editor/{director,voice,asr,critic}_token` (0600, owner = euid), картинки для Opus брокер берёт только из `<home>/.hermes/video_editor/jobs/<job>` (≤16 шт., ≤1.5 MiB, jpg/png).
- Lock: `/opt/vektor/video-editor/runtime.lock`, flock, реэнтрантный, ожидание 900 с.
- ffmpeg из PATH; Whisper `E/../bin/whisper-cli` (обёртка) с `models/ggml-{small,medium}.bin`; Remotion: `motion/runtime.json` (`remotion`, `chrome`, `bundle`), запуск `nice node <cli.js> render`; video-vision: `/opt/vektor/video-vision/venv/bin/python`, lib из `VIDEO_VISION_RUNTIME_JSON`.
- `runtime.json` движка плагин не читает (пути жёсткие в `P/engine.py:21-29`).

## Обработчики (кратко)
| Функция | Вход | Пишет | Гейт |
|---|---|---|---|
| `engine.prepare` (`P/engine.py:392`) | sources[1..8], language, pacing, aspect, transcription_quality, asr_provider | `sources/`, `studio/{profile.yml,taste.md,takes.md,silences/,transcripts/}` | → prepared |
| `engine.render` (`:601`) | plan_id (opus) / ranges (legacy), speed, grade, preview | `edl.json`, `cut.mp4`, `verify/report.json`, `vision/cut_analysis.json`; **сбрасывает всё после cut** (`P/director.py:238-249`) | → needs_visual_qa |
| `visual.timeline_view` (`P/visual.py:297`) | target, start, end, frames≤8 | `studio/visual/timeline_*.jpg` | окно ≤30 с |
| `enrichment.captions` (`:156`) | keywords, fixes | `captions.json` | cut verified |
| `enrichment.caption_approve` (`:219`) | plan_id | `captions.json` proofread | ≤4 слов в чанке |
| `enrichment.cards` (`:411`) | plan_id (motion) | `motion.json` (validate_props) | |
| `enrichment.sound` (`:603`) | plan_id | `sfx.json` | |
| `enrichment.look` (`:1152`) | plan_id, apply | `cut_graded.mp4` / `verify/grade_*.png` | |
| `enrichment.master` (`:986`) | music_path, music_level, aspects | `out/master.mp4`, варианты, миниатюры, `manifest.json`, `verify/final_report.json`, `loudness.json` | возвращает `ok:false` при провале, не исключение |
| `director.qa/direct/approve` (`P/director.py:529/650/1137`) | stage, brief / qa_token, plan_id | `director/plan_*.json`, `verify/director_*.json`, `review_sheets/`, `cuts_strip.jpg` | состояния по стадиям |
| `voice.synthesize` (`P/voice.py:242`) | dict: plan_id или text, voice, delivery | `studio/voice_over.wav` | Whisper-проверка ≥0.95 |

Состояния: preparing → prepared → (render) needs_visual_qa → (approve cut) verified → (enrichment) enriched → (master) needs_final_visual_qa → (approve master) mastered; fix на master → enriched; fix на cut → needs_fix + `invalidate_enrichment`.

## Грабли
1. Цепочка жёсткая: prepare → direct(cut) → render(plan_id) → qa(cut) → direct(qa_cut) → approve → enrichment → master → qa(master) → direct(qa_master) → approve.
2. Любой `render` удаляет cut.mp4, captions, cards, proof, sfx, timeline, composition, out, verify.
3. `_guard` ловит только `VideoEditorError`; при прямом вызове возможны TypeError/ValueError/JSONDecodeError.
4. **Брокер режиссёра не передаёт в промпт** `windows`, `storyboard_note`, `timeline_rule`, `output_duration`, `auto_findings`, `face_zones`, `face_track`, `qa_token`, `attempt` (`B/director_broker.py:461-639`): читаются только `taste, brief, sources, takes, silences, duration, chunks, templates, voices, sfx_catalog, audio_levels, face_zone, face_timeline, seams`. Валидатор `auto_findings` использует (`D/schemas.py:407-408`). **Это баг конвейера 0.7: часть QA-контекста до Opus не доходит.**
5. Тело `/v1/direct` ≤64 KiB (413 `request_too_large`); ~38 байт/с речи → 20-минутное видео близко к лимиту.
6. Таймаут клиента Opus 900 с, брокер может сделать до 3×(2 попытки × 2 ключа × 180 с) — худший случай больше.
7. Брокер: ≤2 одновременных вызовов Opus, ожидание 120 с, иначе 503 `director_busy`.
8. Subprocess без таймаута: `P/engine.py:570,587`, `P/final_verify.py:16,54,68,81`, `P/enrichment.py:666,696,753`.
9. `master` 1200 с (инструмент) vs hyperframes 1800 с внутри.
10. `prepare` удаляет job-папки старше 168 ч по mtime.
11. `approve` в opus-режиме игнорирует аргументы verdict/summary/issues: берёт их из плана.
12. `timeline_view`/`qa` возвращают multimodal с base64; для ручного вызова брать `meta.image_path`.

## Открытые вопросы
- Размер тела `/v1/direct` на длинном видео; размеры `sheet_*.jpg` относительно 1.5 MiB.
- Нужен ли `/opt/video-skills/fonts-venv/bin/python` в `P/motion.py:76`.
- Чинить ли контекст QA (п. 4) в конвейере 0.7 — решение архитектора.
