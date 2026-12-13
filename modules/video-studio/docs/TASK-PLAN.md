# Задача: `studio/plan.py` — валидатор плана графики и сборщик караоке-чанков

Проект `/opt/vektor-dev/studio` (git, Python 3.12, стандартная библиотека; тесты `/opt/vclaude/sdk-venv/bin/python -m pytest -q tests/test_plan.py`). Ничего не коммитить, пакеты не ставить, в сеть не ходить, другие файлы не менять (кроме создания `studio/plan.py` и `tests/test_plan.py`). Сервер общий, тяжёлых команд в этой задаче нет.

## Что это
Агент-режиссёр пишет план графики для вертикального ролика 1080×1920 (говорящая голова). Студия проверяет план **до** рендера и возвращает понятные ошибки по-русски с подсказками. Шаблоны и их свойства описаны в `/opt/vektor/video-editor/motion/schemas.json` (JSON Schema по шаблонам: HookTitle, KaraokeCaptions, PunchWord, ListCard, Counter, LowerThird, ProofFrame; у каждого `properties` и `required`, у `zone` — `enum`). Зоны холста по вертикали: `top` 210–620, `middle` 620–1150, `captions` 1150–1500, `bottom_safe` 1500–1610 (px от верха). Безопасная зона по x: 84–996.

## Формат плана (вход)
```json
{
  "style": "clean",                       // clean | bold | warm-film
  "captions": {"enabled": true, "emphasis": ["90%", "промпты"]},
  "items": [
    {"template": "HookTitle", "startMs": 0, "durationMs": 2200,
     "props": {"lines": ["ЛЮДИ В 90%", "НЕ УМЕЮТ", "ПИСАТЬ ПРОМПТЫ"], "zone": "top"}},
    {"template": "PunchWord", "startMs": 7400, "durationMs": 1200, "props": {"text": "НЮАНСЫ", "style": "yellow", "zone": "top"}}
  ]
}
```
Контекст проверки (вход):
- `duration_ms` ролика;
- `words`: `[{"text","start","end"}]` в секундах по времени ролика (из `work/<cut>/words.json`);
- `face_zones`: `[{"startMs","endMs","zones":["middle"]}]` — где лицо в это время (из video-vision `face_zones`);
- `font_widths`: необязательный словарь `{символ: ширина в em}`; если нет — считать заглавную кириллицу 0.82 em, строчную 0.62 em, пробел 0.3 em, цифры 0.6 em.

## Публичный API
```python
def validate_plan(plan: dict, *, duration_ms: int, words: list[dict], face_zones: list[dict], schemas: dict | None = None) -> tuple[list[str], dict]
    # -> (errors, normalized_plan). errors пуст — план принят. normalized_plan: items с заполненными props.durationMs, props.style (по умолчанию style плана), zone по умолчанию из схемы; items отсортированы по startMs.
def build_caption_chunks(words: list[dict], *, max_words: int = 4, max_chars: int = 32, max_seconds: float = 2.4, emphasis: list[str] | None = None) -> list[dict]
    # -> чанки формата captions.json конвейера 0.7: {"start","end","duration","text","words":[{"text","emphasis":bool}],"approx_timing":False}
def free_zones(face_zones: list[dict], start_ms: int, end_ms: int, allowed: list[str]) -> list[str]
```

## Правила валидации (каждая — отдельная строка ошибки по-русски, с номером элемента и подсказкой)
1. `template` известен (есть в schemas.json); `props` проходят схему шаблона: обязательные поля, типы, `enum` (писать, какие значения допустимы). `durationMs` в props подставляется из элемента, если его нет.
2. `startMs ≥ 0`, `durationMs ≥ 400`, `startMs + durationMs ≤ duration_ms + 100`.
3. Зона: `props.zone` из enum шаблона; HookTitle и PunchWord — только `top` или `middle`; `captions` — только KaraokeCaptions. Если зона занята лицом на интервале элемента (пересечение с `face_zones`, где `zones` содержит эту зону) — ошибка «закрывает лицо» с подсказкой свободных зон из `free_zones(...)` для этого шаблона; если свободных нет — «сдвинь во времени или убери».
4. Одновременно не больше 2 элементов (без учёта караоке). Пересечение по времени считать по `startMs/durationMs`.
5. HookTitle: не больше одного, `startMs ≤ 500`, `durationMs` 1500–3000, `lines` 1–3 строки, каждая ≤ 14 знаков, заглавными (нормализовать в upper при `normalized_plan`). Текст хука должен состоять из слов, которые есть в `words` (сравнение без регистра и знаков препинания, допускаются числа и «%»); иначе ошибка «в речи этого нет».
6. PunchWord: `text` ≤ 16 знаков, не чаще одного на 8 с (между соседними PunchWord ≥ 8000 мс), слово/число должно звучать в речи в пределах ±1500 мс от `startMs` (по `words`); иначе ошибка с ближайшим совпадением по времени.
7. Counter: `toValue` — число, которое звучит в речи (есть слово с этой цифрой или «%»), иначе ошибка.
8. ListCard: 2–5 пунктов, каждый ≤ 18 знаков.
9. Ширина текста: для HookTitle/PunchWord/ListCard/LowerThird оценить ширину самой длинной строки как `сумма ширин символов × кегль`, кегль: HookTitle 96 px, PunchWord 120 px, ListCard 56 px, LowerThird 60 px (по умолчанию, вынести в константы). Если ширина > 912 px (996−84) — ошибка «не влезает, сократи или разбей».
10. Если `captions.enabled` и есть элемент KaraokeCaptions в `items` — ошибка «караоке добавляет студия, в items его не писать».

## build_caption_chunks
- Идти по словам по порядку; чанк закрывается, когда: достигнут `max_words`, или длина текста > `max_chars`, или длительность > `max_seconds`, или слово заканчивается на `. ! ? …`, или следующее слово начинается после паузы > 0.6 с.
- Предлоги и союзы (`в, во, на, с, со, к, ко, по, о, об, от, до, за, из, у, и, а, но, да, что, как, не, ни, для, при, без, над, под, про, или, чтобы, если, то`) не остаются последним словом чанка: если так выходит — перенести слово в следующий чанк (если чанк станет пустым — оставить как есть).
- `emphasis`: слово помечается `True`, если его нормализованная форма (без знаков, lower) совпадает с одним из `emphasis` (тоже нормализованных).
- `start` = start первого слова, `end` = end последнего, `duration` = разница, округление до 2 знаков.

## Тесты (`tests/test_plan.py`, без ffmpeg и без сети)
- schemas: читать настоящий `/opt/vektor/video-editor/motion/schemas.json`; если файла нет — `pytest.skip`.
- Проверить каждое правило 1–10 минимум одним отрицательным и одним положительным случаем (слова и face_zones придумать прямо в тесте).
- `build_caption_chunks`: ≤4 слов, перенос предлога, разрыв на паузе, emphasis.
- `free_zones`: лицо в middle весь ролик → для HookTitle свободна только `top`.

## Готово, когда
тесты зелёные (`pytest -q tests/test_plan.py`), в отчёте: список файлов, вывод pytest, что не удалось, какие правила трактовал по-своему.
