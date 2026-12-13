# Channel Publisher (`modules/channel-publisher`)

Безопасный двухэтапный публикатор постов в Telegram-канал владельца профиля Hermes:
- Целевой канал жёстко привязывается через переменные окружения профиля `HERMES_ALLOWED_CHANNEL=@your_channel` и (опционально) `HERMES_ALLOWED_CHANNEL_ID=-100...` в `~/.hermes/.env` — LLM не может подменить `chat_id`.
- Вызов инструментов (`channel_check_access`, `channel_stage_draft`, `channel_publish_draft`) разрешён только из личного диалога владельца (`platforms.telegram.home_channel.chat_id`), черновики и медиа привязаны по SHA-256 и требуют `owner_confirmed=True`.
