# hermes-0.21.0-29112bef-vektor4-modern-tglf1-vtm1-tgrel2-pmfix2-pi2-li2-groupss3-lm2tkq1

Актуальный живой релиз на VPS (снят 2026-12-13). Upstream: `29112bef099274229cadff79cdff7bf7b99c4b77` (tar sha256 `b80dc110dc3f7fcbf7978f5f7c82c99022671acd2cdc7fdbd6ec5bfae6409e2a`), слои: `vektor4-modern-tglf1-vtm1-tgrel2-pmfix2-pi2-li2-groupss3-lm2tkq1`.

- `composite.patch` — полный diff upstream → `hermes-agent/` релиза (56 файлов; исключены `__pycache__`, `*.pyc`, `website/`). Проверено round-trip: `patch -p1 < composite.patch` на чистый upstream даёт идентичные SHA-256 всех файлов релиза (`0` расхождений).
- Включает: мгновенный приём сообщений в Telegram без зависания очереди (`iq1` / `lm2tkq1`), маршрутизацию STT/TTS через локальный Keybroker (`kb2`), жёсткую блокировку смены модели и щит от prompt-injection (`deploy_model_lock_and_pi_shield.py`), полную русскую локализацию статусов/одобрений и fallback голосовых `.ogg -> .mp3` при `Voice_messages_forbidden` (`deploy_russian_localization.py`).
- `runtime.json` — хэши (`code_sha256` `b3d0e3065bf3d791f9d23c9dd75855aad72d00699b25295207786a2efe535fd7`, `dependencies_sha256` `109fd8cd13df8d819a7ffe9aa057f8477ac999c0160de19c7faa9b86f32ab66b`), `parent_release_id` = `hermes-0.21.0-29112bef-vektor4-modern-tglf1-vtm1-tgrel2-pmfix2-pi2-li2-groupss3-lm2-tk2`.
- `code-manifest.json` — sha256 каждого файла дерева релиза.
