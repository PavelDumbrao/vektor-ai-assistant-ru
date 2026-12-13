# Vektor Video Studio (`modules/video-studio`)

Автономная студия режиссуры и монтажа на базе Claude Agent SDK (`Opus 5.5`, локальный демон `vclaude-studio` на `127.0.0.1:8783`) с поддержкой OpenMotion / HyperFrames / Remotion и пиксельными гейтами контроля качества.

- `studio/` — сервис очереди задач, раннер в `bwrap`-песочнице, хуки контроля («не смотрел кадры — не сдал»), валидатор плана монтажа и инструменты (`probe`, `watch`, `cut`, `render_graphics`, `custom_overlay`, `look`, `sound`, `preview`, `deliver`).
- `vclaude/` — локальный прокси ключей `keyproxy.py` (`lift_tool_result_images` для сохранения мультимодальных кадров внутри `tool_result`), `textedge.py` и инструкции агента `agent/{CLAUDE.md,REVIEW.md}`.
- `presets/` — пресеты стилей вертикального монтажа.
- `systemd/` — unit-файлы `vclaude-studio.service` и `vclaude-keyproxy.service`.
