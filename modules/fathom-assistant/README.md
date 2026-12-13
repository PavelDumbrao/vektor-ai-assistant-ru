# Fathom Assistant (`modules/fathom-assistant`)

Интеграция записей и транскриптов созвонов Fathom для профилей Hermes:
- `plugin/` — инструменты `fathom_recent_meetings`, `fathom_meeting_summary`, `fathom_meeting_transcript`, `fathom_meeting_bundle` (ключ `FATHOM_API_KEY` хранится в `~/.hermes/.env`).
- `libexec/fathom_owner_watcher.py` + `systemd/vektor-fathom-owner-watcher@.{service,timer}` — фоновый наблюдатель новых завершённых встреч с доставкой сводки владельцу профиля.
