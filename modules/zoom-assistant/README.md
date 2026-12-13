# Zoom Assistant (`modules/zoom-assistant`)

Безопасное создание Zoom-встреч через шлюз Maton (`MCP_MATON_API_KEY`) и автоматическая обработка облачных записей Zoom:
- `plugin/` — инструменты `zoom_check` и `zoom_create` (идемпотентное создание по `request_id` с тегом `[<HERMES_ZOOM_TAG>:<request_id>]`, скрытие приватного `start_url`).
- `libexec/` — `zoom_owner_watcher.py`, `zoom_report_format.py`, `zoom_report_targets.py` для авто-сводок записанных планёрок.
- `systemd/` — шаблоны `vektor-zoom-native@.{service,timer}`.
