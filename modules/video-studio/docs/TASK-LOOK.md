# Задача: инструмент `look` — цветокоррекция пресетами конвейера 0.7

Проект `/opt/vektor-dev/studio` (git, Python 3.12, стандартная библиотека). Создать только `studio/tools/look.py` и `tests/test_look.py`; в `studio/tools/server.py` добавить `look` в `TOOLS` между `sound` и `render_graphics`. Ничего не коммитить, пакеты не ставить, в сеть не ходить, ffmpeg под `nice -n 10`.

Читай перед работой: `studio/tools/sound.py` (образец инструмента над последней версией), `studio/tools/common.py`, `studio/state.py`.

## Откуда брать цвет
Конвейер 0.7 умеет пресеты `none | neutral_punch | warm_lift` со `strength` 0..1: код в `/opt/vektor-dev/ve07/plugin/enrichment.py` (функция `look`, ~строка 1152) и скрипт движка `grade.py` в `/opt/vektor/video-editor/engine/*/scripts/grade.py`. Найди точную цепочку ffmpeg-фильтров для каждого пресета и `strength` и **перенеси её в `look.py` как чистую функцию** `grade_filter(preset: str, strength: float) -> str` (без импорта кода конвейера). Если в скрипте есть сравнение «до/после» (кадры `grade_before/after.png`), повтори: инструмент должен отдать два кадра для просмотра.

## Инструмент `look`
Схема: `{"type":"object","required":["preset"],"properties":{"preset":{"type":"string","enum":["neutral_punch","warm_lift"]},"strength":{"type":"number","description":"0.2–1.0, по умолчанию 0.6"},"preview_only":{"type":"boolean","description":"только сравнение кадров без новой версии"}}}`.
Поведение:
1. Последняя версия из `state` (как `_latest()` в `sound.py`), sha сверить, иначе ошибка «изменён вне студии».
2. `preview_only`: взять кадр на 35% длительности, сделать `work/<name>-look/compare.png` (слева до, справа после, `hstack`), вернуть путь и подсказку «открой через Read; если нравится — вызови look без preview_only».
3. Иначе: `ffmpeg -nostdin -y -i <src> -vf "<grade_filter>" -c:v libx264 -crf 18 -preset medium -pix_fmt yuv420p -c:a copy -movflags +faststart <dst>` в `work/<name>-look/<name>-look.mp4`, скопировать `words.json` рядом, `state.register_artifact(new_name, dst, kind="look", viewed=bool(art.get("viewed")), seams=art.get("seams"), preset=preset, strength=strength)` (цвет не меняет раскладку, просмотр заново не нужен), `state.event("look", ...)`, вернуть JSON с `video`, `preset`, `strength`, `compare` (путь к `compare.png`) и `next`.
4. Таймаут ffmpeg 1800 с. Ошибки по-русски.

## Тесты `tests/test_look.py` (ffmpeg можно, Remotion не нужен)
- `grade_filter` даёт непустую строку для обоих пресетов и меняется от `strength` (0.3 vs 1.0 не равны); `strength` вне 0.2–1.0 → `ValueError`.
- На синтетике `testsrc2=size=360x640:d=1` + тишина: применить `warm_lift` 0.8 → файл существует, та же длительность ±0.1 с, средний цвет кадра отличается от исходного (сравнить через `ffmpeg -vf signalstats` или PIL, если PIL доступен в `/opt/vclaude/sdk-venv`; иначе через `ffmpeg … -f rawvideo` и среднее по байтам).
- Гейт «изменён вне студии»: подменить файл последней версии и убедиться, что `look` возвращает `is_error`.

## Готово, когда
`/opt/vclaude/sdk-venv/bin/python -m pytest -q tests/test_look.py` зелёный; `tool_names()` содержит `mcp__studio__look`; в отчёте: откуда взята цепочка фильтров (file:line), сами цепочки для обоих пресетов, вывод pytest, что не удалось.
