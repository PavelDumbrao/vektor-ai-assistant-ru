# Задача: модуль `studio/measure.py` — машинные замеры видео одним вызовом

Проект `/opt/vektor-dev/studio` (git, Python 3.12, без внешних зависимостей кроме стандартной библиотеки; ffmpeg/ffprobe и внешние скрипты вызываются через `subprocess`). Ничего не коммитить, пакеты не ставить, в сеть не ходить, другие папки не трогать.

## Что сделать
Перенести из `/opt/vclaude/broker.py` функции `_probe`, `_vertical`, `_machine`, `_words` (и логику `textedge` из `/opt/vclaude/textedge.py`, которую `_machine` вызывает как подпроцесс) в чистый модуль `studio/measure.py` с такими публичными функциями:

```python
def probe(path: Path) -> dict            # ffprobe -show_streams -show_format как dict
def is_vertical(path: Path) -> bool      # с учётом тега поворота 90/270
def transcript(video: Path, out_dir: Path, model: Path = WHISPER_MODEL) -> dict
    # whisper-cli large-v3-turbo q8, -ml 1 -sow, язык ru → {"words":[{text,start,end}], "lines":[...], "text": str}
    # пишет out_dir/words.json и out_dir/transcript.txt
def measure(video: Path, out_dir: Path, source: Path | None = None) -> dict
    # возвращает {"ok": bool, "issues": [str], "metrics": {...}} — всё, что сейчас делает _machine:
    # размер vs целевой по ориентации исходника, кодеки, LUFS/true peak (ebur128), чёрные и замёрзшие кадры,
    # лицо (video-vision analyze → face_frames, face_zones), крупный текст у края (textedge раз в секунду),
    # плюс НОВОЕ: "face_lost" — если передан source: доля кадров с лицом в результате / в исходнике < 0.9 → issue
    # «лицо пропало или закрыто». Для этого прогнать video-vision и на source (кэшировать результат в out_dir/vv_source).
```

Тексты issues — по-русски, как в `broker.py` (это читает агент-монтажёр). CLI: `python3 -m studio.measure <video> --out <dir> [--source <src>] [--transcript]` печатает JSON.

Константы путей (не менять): `WHISPER_MODEL=/opt/vclaude/cache/whisper-cpp/ggml-large-v3-turbo-q8_0.bin`, `VIDEO_VISION=/usr/local/bin/video-vision`, `VV_PYTHON=/opt/vektor/video-vision/venv/bin/python`, textedge — скопировать `/opt/vclaude/textedge.py` в `studio/tools/textedge.py` и вызывать его через `VV_PYTHON -I`.

## Тесты (`tests/test_measure.py`, pytest, без сети и без Whisper)
Синтетические ролики через ffmpeg в `tmp_path`:
1. `testsrc2=size=1080x1920:rate=30:duration=3` + `anullsrc` → `measure` без `source`: размер верный, `issues` не содержит «Размер».
2. Тот же, но 720×1280 и `source` вертикальный 1080×1920 → issue про размер.
3. Ролик с чёрным сегментом (`color=black` 1 с + testsrc2 2 с через `concat`) → issue «Чёрные кадры».
4. Ролик с крупным текстом, обрезанным краем (`drawtext` с `x=-200`, шрифт `/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf`, размер 160) → issue про текст у края; тот же текст по центру → без этого issue. Если PP-OCR на синтетике ведёт себя нестабильно — пометить тест `xfail` с причиной, не подгонять пороги.
5. Громкость: `sine=frequency=440` с `volume=-30dB` → issue про громкость; после `loudnorm=I=-14:TP=-1.5` → без него.
`face_lost` и Whisper покрыть только проверкой, что функции существуют и корректно обрабатывают отсутствие лица (`source` без лиц → без issue).

Запуск тестов: `cd /opt/vektor-dev/studio && python3 -m pytest -q tests`. Если pytest не установлен в системном python, использовать `/opt/vektor-dev/ve07/.testvenv/bin/python -m pytest`.

## Готово, когда
- `python3 -m studio.measure /home/pavel/.hermes/video_editor/jobs/14b5b61db8b2/studio/out/master.mp4 --out /tmp/m1 --source /home/pavel/.hermes/video_editor/jobs/14b5b61db8b2/sources/source_01.mov` печатает JSON с `ok: true` (этот ролик чистый);
- тесты зелёные;
- в ответе: список файлов, вывод тестов, что не удалось и почему.
