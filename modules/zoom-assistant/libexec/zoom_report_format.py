#!/usr/bin/env python3
"""Управление форматом Zoom-отчётов владельца.

Вызывается агентом владельца (Hermes) по просьбе пользователя:
  zoom_report_format.py get              — показать текущий формат
  zoom_report_format.py set '<json>'     — частично обновить формат (JSON со строки или stdin)
  zoom_report_format.py reset            — вернуть формат по умолчанию

Файл предпочтений: ~/.hermes/zoom-native/report-format.json (0600).
Валидация общая с zoom_owner_watcher.py (единый источник правил).

Формат (hermes.zoom-report-format/v1):
  style               — short | standard | detailed (сжатость пересказа и лимиты списков)
  sections            — {participants, decisions, actions, open_questions}: true/false блоки сообщения
  max_message_chars   — 500..3900, жёсткий лимит длины сообщения
  llm_instructions    — свободные пожелания владельца к пересказу (до 500 символов)
"""
import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path

WATCHER = Path(__file__).resolve().with_name("zoom_owner_watcher.py")
FORMAT_PATH = Path.home() / ".hermes" / "zoom-native" / "report-format.json"


def _watcher():
    spec = importlib.util.spec_from_file_location("zoom_owner_watcher", WATCHER)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _load_current(w):
    try:
        return w._clean_report_format(json.loads(FORMAT_PATH.read_text(encoding="utf-8")))
    except Exception:
        return w.default_report_format()


def _write(payload):
    FORMAT_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".report-format.", dir=str(FORMAT_PATH.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2, sort_keys=True)
            f.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, FORMAT_PATH)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def main(argv):
    if len(argv) < 2 or argv[1] not in ("get", "set", "reset"):
        print(__doc__.strip(), file=sys.stderr)
        return 2
    w = _watcher()
    cmd = argv[1]
    if cmd == "get":
        current = _load_current(w)
        try:
            current["state"] = "ok" if FORMAT_PATH.is_file() else "default"
        except Exception:
            current["state"] = "default"
        print(json.dumps(current, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    if cmd == "reset":
        _write(w.default_report_format())
        print(json.dumps(w.default_report_format(), ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    raw_text = argv[2] if len(argv) > 2 else sys.stdin.read()
    try:
        patch = json.loads(raw_text)
    except (json.JSONDecodeError, TypeError):
        print("invalid: body is not JSON", file=sys.stderr)
        return 1
    merged = _load_current(w)
    if isinstance(patch, dict) and isinstance(patch.get("sections"), dict):
        base_sections = dict(merged["sections"])
        base_sections.update(patch.pop("sections"))
        patch["sections"] = base_sections
    try:
        merged = w._clean_report_format({**merged, **(patch if isinstance(patch, dict) else {})})
    except ValueError as exc:
        print(f"invalid: {exc}", file=sys.stderr)
        return 1
    _write(merged)
    print(json.dumps(merged, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
