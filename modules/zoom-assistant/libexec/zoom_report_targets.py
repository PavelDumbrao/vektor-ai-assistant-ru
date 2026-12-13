#!/usr/bin/env python3
"""Куда и кому отправлять командный разбор задач по Zoom-встречам.

Вызывается агентом владельца (Hermes) по явной просьбе владельца в личном диалоге:
  zoom_report_targets.py get                 — показать текущие цели и team-маппинг
  zoom_report_targets.py set "<json>"        — обновить groups/team (списки заменяются целиком)
  zoom_report_targets.py reset               — убрать группы и team
  zoom_report_targets.py discover            — найти группы, где бот видел активность (getUpdates)
  zoom_report_targets.py verify [chat_id...] — проверить, что бот состоит в чате и может писать
  zoom_report_targets.py test <chat_id>      — отправить тестовый разбор задач в чат

Файл: ~/.hermes/zoom-native/report-targets.json (0600). Валидация общая с zoom_owner_watcher.py.

Формат (hermes.zoom-targets/v1):
  groups — до 5 шт: {chat_id: int, title: str, enabled: bool}; пост «Задачи по встрече»
           с упоминаниями уходит только в чаты из этого списка и только если у встречи есть задачи.
  team   — до 20 шт: {zoom_name: str, username? | telegram_user_id?, display?};
           owner из задач сопоставляется с zoom_name (безрегистра, по подстроке), упоминание:
           @username либо tg://user?id=... (HTML). Без сопоставления — «ответственный не указан».
"""
import importlib.util
import json
import os
import sys
import tempfile
import urllib.request
from pathlib import Path

WATCHER = Path(__file__).resolve().with_name("zoom_owner_watcher.py")
TARGETS_PATH = Path.home() / ".hermes" / "zoom-native" / "report-targets.json"


def _watcher():
    spec = importlib.util.spec_from_file_location("zoom_owner_watcher", WATCHER)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _env():
    env = {}
    p = Path.home() / ".hermes" / ".env"
    if p.is_file():
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    return env


# 2026-11-06: bots on the local Bot API server must never be called through the cloud API:
# one cloud request logs the bot into the cloud and breaks update delivery to the local server.
API_BASE = "https://api.telegram.org/bot"


def _bot_token(w):
    global API_BASE
    home = Path.home() / ".hermes"
    try:
        import yaml
        cfg = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8")) or {}
        API_BASE = w.telegram_api_base((cfg.get("platforms") or {}).get("telegram") or {})
    except Exception:
        API_BASE = w.CLOUD_BOT_API
    try:
        token, _ = w.owner_context(home, _env())
    except Exception:
        token = str(_env().get("TELEGRAM_BOT_TOKEN") or "").strip()
    if not token:
        raise SystemExit("telegram_bot_token_missing")
    return token


def _tg(token, method, payload=None):
    import urllib.parse
    data = urllib.parse.urlencode(payload).encode() if payload else None
    req = urllib.request.Request(f"{API_BASE}{token}/{method}", data=data, method="POST")
    with urllib.request.urlopen(req, timeout=20) as r:
        body = json.load(r)
    if not isinstance(body, dict) or body.get("ok") is not True:
        raise RuntimeError(f"telegram_{method}_failed: {json.dumps(body, ensure_ascii=False)[:200]}")
    return body.get("result")


def _load_current(w):
    try:
        return w._clean_report_targets(json.loads(TARGETS_PATH.read_text(encoding="utf-8")))
    except Exception:
        return w.default_report_targets()


def _write(payload):
    TARGETS_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".report-targets.", dir=str(TARGETS_PATH.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2, sort_keys=True)
            f.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, TARGETS_PATH)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def _cmd_discover(w, token):
    if API_BASE != w.CLOUD_BOT_API:
        print("discover_unavailable: бот работает через локальный Bot API; getUpdates отнял бы обновления у запущенного Hermes.")
        print("Подсказка: возьмите chat_id группы из сессии Hermes и проверьте его командой verify.")
        return 1
    try:
        updates = _tg(token, "getUpdates", {"limit": 100}) or []
    except RuntimeError as exc:
        print(f"discover_unavailable: {exc}")
        print("Подсказка: если бот работает через webhook, getUpdates недоступен — возьмите chat_id из сессии Hermes и проверьте через verify.")
        return 1
    chats, order = {}, []
    for u in updates:
        for key in ("message", "channel_post", "my_chat_member"):
            item = u.get(key) or {}
            chat = item.get("chat") or {}
            cid = chat.get("id")
            ctype = str(chat.get("type") or "")
            if isinstance(cid, int) and ctype in ("group", "supergroup") and cid not in chats:
                chats[cid] = {"chat_id": cid, "title": str(chat.get("title") or "")[:128], "type": ctype}
                order.append(cid)
    if not order:
        print("Групп не найдено в недавних обновлениях. Напишите что-нибудь в группе с ботом и повторите, либо возьмите chat_id из сессии Hermes.")
        return 0
    print(json.dumps([chats[cid] for cid in order], ensure_ascii=False, indent=2))
    return 0


def _cmd_verify(w, token, chat_ids):
    me = _tg(token, "getMe")
    rows = []
    for cid in chat_ids:
        try:
            cid = int(cid)
        except (TypeError, ValueError):
            rows.append({"chat_id": cid, "ok": False, "error": "chat_id_not_int"})
            continue
        try:
            chat = _tg(token, "getChat", {"chat_id": cid})
            member = _tg(token, "getChatMember", {"chat_id": cid, "user_id": me["id"]})
            status = str(member.get("status") or "")
            rows.append({"chat_id": cid, "ok": status in ("member", "administrator", "creator"),
                         "title": str(chat.get("title") or chat.get("first_name") or ""), "bot_status": status})
        except RuntimeError as exc:
            rows.append({"chat_id": cid, "ok": False, "error": str(exc)[:160]})
    print(json.dumps(rows, ensure_ascii=False, indent=2))
    return 0 if all(r.get("ok") for r in rows) else 1


def _cmd_test(w, token, chat_id, targets):
    try:
        chat_id = int(chat_id)
    except (TypeError, ValueError):
        print("invalid: chat_id_not_int", file=sys.stderr)
        return 1
    meeting = {"topic": "Тестовая встреча", "uuid": "test", "start_time": "2026-01-01T10:00:00Z",
               "share_url": "https://example.com/rec/test"}
    summary = {"brief": "Тест доставки.", "decisions": [], "actions": [
        {"owner": (targets["team"][0]["zoom_name"] if targets["team"] else None),
         "action": "Проверить доставку командного разбора", "deadline": None}]}
    msg = w.build_group_message(meeting, summary, targets)
    if not msg:
        print("invalid: no_actions_and_no_team — добавьте team через set, чтобы проверить упоминания", file=sys.stderr)
        return 1
    try:
        _tg(token, "sendMessage", {"chat_id": chat_id, "text": msg, "parse_mode": "HTML", "disable_web_page_preview": "true"})
    except RuntimeError as exc:
        print(f"send_failed: {exc}", file=sys.stderr)
        return 1
    print("sent")
    return 0


def main(argv):
    if len(argv) < 2 or argv[1] not in ("get", "set", "reset", "discover", "verify", "test"):
        print(__doc__.strip(), file=sys.stderr)
        return 2
    w = _watcher()
    cmd = argv[1]
    if cmd == "get":
        current = _load_current(w)
        current["state"] = "ok" if TARGETS_PATH.is_file() else "default"
        print(json.dumps(current, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    if cmd == "reset":
        _write(w.default_report_targets())
        print(json.dumps(w.default_report_targets(), ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    if cmd == "discover":
        return _cmd_discover(w, _bot_token(w))
    if cmd == "verify":
        if len(argv) < 3:
            current = _load_current(w)
            ids = [str(g["chat_id"]) for g in current["groups"]]
            if not ids:
                print("verify: нет chat_id — укажите аргументами или сначала set groups", file=sys.stderr)
                return 2
        else:
            ids = argv[2:]
        return _cmd_verify(w, _bot_token(w), ids)
    if cmd == "test":
        if len(argv) < 3:
            print("test: укажите chat_id", file=sys.stderr)
            return 2
        return _cmd_test(w, _bot_token(w), argv[2], _load_current(w))
    raw_text = argv[2] if len(argv) > 2 else sys.stdin.read()
    try:
        patch = json.loads(raw_text)
    except (json.JSONDecodeError, TypeError):
        print("invalid: body is not JSON", file=sys.stderr)
        return 1
    merged = _load_current(w)
    try:
        merged = w._clean_report_targets({**merged, **(patch if isinstance(patch, dict) else {})})
    except ValueError as exc:
        print(f"invalid: {exc}", file=sys.stderr)
        return 1
    _write(merged)
    print(json.dumps(merged, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
