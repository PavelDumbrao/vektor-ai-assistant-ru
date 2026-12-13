# Задача: инструмент `custom_overlay` — своя анимация агента как прозрачный слой в свободной зоне

Проект `/opt/vektor-dev/studio` (git, Python 3.12, стандартная библиотека). Создать только `studio/tools/custom.py` и `tests/test_custom.py`; в `studio/tools/server.py` добавить `custom_overlay` в `TOOLS` после `render_graphics`. Ничего не коммитить, пакеты не ставить, в сеть не ходить, рендеры под `nice -n 10`, по одному.

Читай перед работой: `studio/tools/remotion.py` (функции `composite`, `face_overlap`, `build_composite_cmd`, `load_runtime`), `studio/tools/graphics.py` (как инструмент работает с `state`, зонами и ошибками), `studio/tools/common.py`, `studio/state.py`, `docs/SPEC.md` §3.2 (`custom_overlay`).

## Смысл
Режиссёр (Opus) сам пишет композицию Remotion (TSX) для одной вставки: счётчик с особой анимацией, свой заголовок, график. Студия рендерит её в прозрачный слой 1080×1920 и накладывает на последнюю версию ролика **только в свободной зоне**: слой не может закрыть лицо и не может выйти за безопасную зону. Так «своя анимация» остаётся возможной, а раскладку гарантирует студия.

## Вход инструмента
```json
{"name": "counter90", "tsx": "<исходник одного React-компонента по умолчанию экспортирующего композицию>",
 "startMs": 13100, "durationMs": 1800, "zone": "top", "props": {"value": 90}}
```
Схема JSON Schema как в `graphics.py`; `required: ["name","tsx","startMs","durationMs","zone"]`; `zone` enum `top|middle|bottom_safe`; `name` `^[a-z][a-z0-9_-]{1,23}$`.

## Как рендерить
1. Проект на лету в `work/custom/<name>/`: `package.json` (`{"private": true}`), `tsconfig.json` (скопировать из `/opt/video-skills/montage-templates/remotion/tsconfig.json`), `node_modules` → симлинк на `/opt/remotion-runtime/node_modules`, `src/Custom.tsx` = `tsx` из входа (как есть), `src/index.ts`:
   ```ts
   import {registerRoot, Composition} from "remotion"; import React from "react"; import Custom from "./Custom";
   const Root = () => React.createElement(Composition, {id: "Custom", component: Custom, durationInFrames: <frames>, fps: 30, width: 1080, height: 1920, defaultProps: <props>});
   registerRoot(Root);
   ```
   `remotion.config.ts` с `Config.setVideoImageFormat("png")` (нужно для yuva444p10le; см. комментарий в `remotion.py` про `cwd`).
2. Рендер: `nice -n 10 node <remotion из runtime.json> render src/index.ts Custom <out.mov> --codec=prores --prores-profile=4444 --pixel-format=yuva444p10le --browser-executable=<chrome из runtime.json> --concurrency=2 --bundle-cache=false --overwrite` с `cwd` = папка проекта, таймаут 900 с. Ошибку компиляции/рендера вернуть агенту текстом (последние 60 строк stderr) — это его код, пусть чинит.
3. Пиксельная проверка слоя: 5 равномерных кадров `.mov` → альфа (`ffmpeg -vf alphaextract,format=gray`) → bbox пикселей с альфой > 16 (можно через `ffmpeg -f rawvideo` + анализ байтов без numpy). Требования: bbox внутри safe zone (x 84–996, y 210–1610) и внутри полосы `zone` (`top` 210–620, `middle` 620–1150, `bottom_safe` 1500–1610) с допуском 24 px; пустой слой (нет пикселей) — ошибка «слой пустой». Нарушение — ошибка с фактическим bbox и подсказкой «уменьши/сдвинь элемент внутри композиции: холст 1080×1920, рисуй в области x…y…».
4. Композит через `remotion.composite(base, [{"path","startMs","durationMs"}], out)` на последнюю версию из `state` (sha сверить) → `work/<latest>-<name>/<latest>-<name>.mp4`, `words.json` рядом.
5. `remotion.face_overlap(...)` как в `graphics.py`: `> 0.05` → удалить mp4, ошибка со временем и подсказкой свободных зон (взять `face_zones` из уже посчитанного `vision/analysis.json` последней версии, если есть; иначе посчитать `video-vision analyze`).
6. `state.register_artifact(new_name, dst, kind="custom", viewed=False, seams=..., layer=name)`, `state.event("custom_overlay", ...)`, вернуть JSON: `video`, `layer` (mov, bbox по кадрам), `next: "Посмотри: watch(video=...). Проверь слой в полном кадре."`.

## Тесты `tests/test_custom.py`
- Сборка проекта: все файлы на месте, `index.ts` содержит `durationInFrames: 54` для 1800 мс, props подставлены.
- Пиксельная проверка на синтетических `.mov` (сделать ffmpeg’ом: прозрачный холст + цветной прямоугольник в `top` → ok; прямоугольник на y=900 при `zone=top` → ошибка «вне зоны»; полностью прозрачный → «слой пустой»).
- Живой рендер (если `runtime.json` доступен, иначе skip): компонент `export default ({value}) => React.createElement("div", {style: {position: "absolute", left: 200, top: 300, fontSize: 160, color: "yellow", fontWeight: 900}}, String(value) + "%")`, 600 мс → `.mov` есть, формат `prores`/`yuva444p10le`, bbox в `top`. Засечь время.
- Ошибка компиляции (`tsx` = `export default = (`) → `is_error`, текст содержит stderr.

## Готово, когда
`/opt/vclaude/sdk-venv/bin/python -m pytest -q tests/test_custom.py` зелёный; `tool_names()` содержит `mcp__studio__custom_overlay`; в отчёте: файлы, вывод pytest, время живого рендера (сборка webpack + рендер), что не удалось.
