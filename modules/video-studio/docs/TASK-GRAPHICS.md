# Задача: `studio/tools/remotion.py` + инструмент `render_graphics` — графика поверх нарезки шаблонами Remotion

Проект `/opt/vektor-dev/studio` (git, Python 3.12, стандартная библиотека; тесты `/opt/vclaude/sdk-venv/bin/python -m pytest -q tests/test_remotion.py`). Создать только `studio/tools/remotion.py`, `studio/tools/graphics.py`, `tests/test_remotion.py`; в `studio/tools/server.py` добавить `render_graphics` в `TOOLS` после `sound`. Ничего не коммитить, пакеты не ставить, в сеть не ходить. Сервер общий: рендеры под `nice -n 10`, по одному.

Читай перед работой: `studio/tools/cut.py`, `studio/tools/sound.py`, `studio/tools/common.py`, `studio/state.py`, `studio/plan.py` (валидатор плана и `build_caption_chunks`), `docs/SPEC.md` §3.2.

## Рантайм шаблонов (готов, только чтение)
- `/opt/vektor/video-editor/motion/runtime.json`: ключи `remotion` (путь к `remotion-cli.js`), `chrome` (chrome-headless-shell), `bundle` (каталог собранного бандла с `index.html`), `fonts`.
- `/opt/vektor/video-editor/motion/schemas.json`: JSON Schema свойств шаблонов `HookTitle, KaraokeCaptions, PunchWord, ListCard, Counter, LowerThird, ProofFrame` (`additionalProperties: false`). Холст 1080×1920, 30 fps, длительность композиции = `durationMs`.
- Команда рендера одного слоя (прозрачный ProRes 4444):
  ```
  nice -n 10 node <remotion> render <bundle> <Template> <out.mov> --props=<props.json> --codec=prores --prores-profile=4444 --pixel-format=yuva444p10le --browser-executable=<chrome> --concurrency=2 --overwrite
  ```
  `props.json` = `props` элемента плана + обязательно `durationMs`. Таймаут 600 с. Повторный рендер того же (template, props) не делать: имя файла `<Template>_<sha12(props)>.mov`, если есть — переиспользовать.
- Композит: `ffmpeg -nostdin -y -i base.mp4 -i a.mov -i b.mov … -filter_complex "[0:v]scale=1080:1920:force_original_aspect_ratio=decrease:flags=lanczos,pad=1080:1920:(ow-iw)/2:(oh-ih)/2,setsar=1[base];[1:v]setpts=PTS-STARTPTS+<startSec>/TB[o1];[base][o1]overlay=0:0:enable='between(t,<start>,<end>)':eof_action=pass[v1];[v1][o2]…" -map "[vN]" -map 0:a? -r 30 -c:v libx264 -crf 18 -preset medium -pix_fmt yuv420p -c:a aac -b:a 192k -ar 48000 -movflags +faststart out.mp4`, таймаут 900 с.
- KaraokeCaptions: `props = {"words": [{"text","startMs","endMs"}], "durationMs", "zone": "captions", "style", "positionY"?}`, времена **относительно начала слоя**, не больше 200 слов на слой. Длинные ролики делить на несколько слоёв по чанкам так, чтобы в каждом ≤180 слов и границы слоёв проходили между чанками.
- Проверка «слой закрывает лицо»: `/usr/local/bin/video-vision analyze <out.mp4> --out <dir> --overlays <overlays.json> --canvas 1080x1920` → в `analysis.json` поле `overlays.max_face_overlap` (доля площади лица под графикой) и `overlays.items[]` с `max_face_overlap`/`max_overlap_t` по слоям. Формат `overlays.json` смотри в `/opt/vektor/video-vision/lib/video_vision/overlays.py` (список слоёв с `path` к `.mov`, `startMs`, `name`, `durationMs`). Порог 0.05. Таймаут 600 с.

## Что сделать
### `studio/tools/remotion.py` (чистые функции, без состояния Студии)
```python
def load_runtime() -> dict                       # runtime.json + проверка, что bundle/index.html, remotion, chrome существуют
def render_overlay(template: str, props: dict, out_dir: Path, runtime: dict | None = None) -> Path   # .mov; кэш по sha
def composite(base: Path, overlays: list[dict], out: Path) -> Path   # overlays: [{"path","startMs","durationMs"}]
def build_render_cmd(...)-> list[str]; def build_composite_cmd(...) -> list[str]    # для тестов, без запуска
def caption_layers(chunks: list[dict], style: str, duration_ms: int, max_words: int = 180) -> list[dict]
    # чанки из plan.build_caption_chunks (start/end в секундах, words[{text,emphasis}]) + слова с таймингами из words.json
    # -> элементы вида {"template":"KaraokeCaptions","startMs","durationMs","props":{...}} с относительными временами слов.
    # Тайминги слов брать из words.json (start/end секунд) по порядку; если слово чанка не найдено — делить чанк равномерно.
def face_overlap(video: Path, overlays: list[dict], out_dir: Path) -> dict   # video-vision --overlays → {"max": float, "items":[{"name","startMs","max_face_overlap","max_overlap_t"}]}
```
### `studio/tools/graphics.py` — инструмент `render_graphics`
Схема (JSON Schema, как в `cut.py`): `{"plan": object (план по формату docs/TASK-PLAN.md), "name": string?}`; `required: ["plan"]`.
Шаги:
1. Последняя версия из `state` (как `_latest()` в `sound.py`); файл сверить по sha (`state.sha`), иначе ошибка «изменён вне студии».
2. Слова: `work/<latest>/words.json` (как `watch.words_for`), длительность — `video_info`.
3. Зоны лица: запустить `video-vision analyze <latest> --out work/<name>/vision` (или взять уже готовый `analysis.json`, если он есть для этого sha в `work/watch/<sha>/vision`… если нет — считать) → `face_zones`.
4. `plan.validate_plan(...)` → при ошибках вернуть их текстом (`is_error=True`), ничего не рендерить.
5. Если `plan.captions.enabled` (по умолчанию True): `plan.build_caption_chunks(words, emphasis=...)` → `caption_layers(...)`; добавить к элементам.
6. Для каждого элемента `render_overlay` → `work/<name>/overlays/`; собрать `overlays.json`.
7. `composite` → `work/<name>/<name>.mp4`; скопировать `words.json` рядом.
8. `face_overlap(...)`: если `max > 0.05` → удалить итоговый mp4, вернуть ошибку со списком слоёв и секунд, которые закрывают лицо, и подсказкой «перенеси в зону … или сдвинь во времени». Иначе `state.register_artifact(name, dst, kind="graphics", viewed=False, items=...)` и `state.event("render_graphics", ...)`.
9. Вернуть JSON: `video`, `layers` (имя, startMs, durationMs, mov), `face_overlap_max`, `next: "Посмотри ролик: watch(video=...). Проверь каждый текст в полном кадре."`.
Имя версии по умолчанию `<latest>-gfx` (`cut-sound-gfx`), чтобы версии не затирались.

### Тесты `tests/test_remotion.py` (без Remotion и без сети, ffmpeg можно)
- `build_render_cmd`/`build_composite_cmd` — точный состав аргументов (флаги выше, порядок слоёв, `enable='between(t,…)'`, `-map 0:a?`).
- `caption_layers`: 2 чанка → один слой с относительными `startMs`; 400 слов → несколько слоёв, границы между чанками, в каждом ≤180 слов.
- `composite` на синтетике: base `testsrc2=size=720x1280:d=2` + один «слой» — прозрачный `.mov` сделать ffmpeg’ом (`color=c=red@0.0:s=1080x1920:d=1,format=yuva444p10le` → `prores_ks -profile:v 4444`), проверить, что результат 1080×1920, 2 с, есть видео и (если у базы есть аудио) аудио.
- `render_overlay`: если `/opt/vektor/video-editor/motion/runtime.json` недоступен — `pytest.skip`; иначе один живой рендер `PunchWord` 600 мс (`{"text":"ТЕСТ","style":"yellow","zone":"top"}`) под `nice`, проверить, что `.mov` существует и ffprobe даёт `yuva444p10le`/prores, и что повторный вызов не рендерит заново (mtime не изменился).

## Готово, когда
тесты зелёные; `python3 -c "from studio.tools.server import tool_names; print(tool_names())"` показывает `mcp__studio__render_graphics`; в отчёте: файлы, вывод pytest, время живого рендера PunchWord, что не удалось и почему.
