#!/usr/bin/env python3
"""Smart Billing-Pause Responder & Prodamus Dual-Channel Auto-Unlock Daemon (`proai-hermes-billing.service`).

1. Watches `/etc/proai-hermes-forge/billing.json` every 2 seconds.
2. For every profile with `status == "paused"`:
   - Ensures `<profile>-hermes.service` is stopped (0 RUB LLM/TTS/RAM usage; 100% data preserved).
   - Runs a lightweight Telegram Bot API `getUpdates` poller on that profile's bot token.
   - Replies politely to any message/command from the owner with a clear status card and 1-click
     Prodamus payment button (`5 000 ₽ / мес`) + Hermes Forge training & bot ownership panel button.
   - Immediately releases `getUpdates` within <=1.5s when `status` changes to `"active"`, so
     `<profile>-hermes.service` starts cleanly without 409 Conflict!
3. Every 15 seconds checks `proai-stack-postgres-1` (`events` table `prodamus_unknown_webhook`)
   as a 100% bulletproof secondary webhook channel alongside direct `POST /v1/webhooks/prodamus`,
   and checks `paid_until` expirations every 60 seconds.
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, "/opt/proai-hermes-manager")
import hermes_billing as hb

RUNNING = True


def _stop_handler(*_):
    global RUNNING
    RUNNING = False


def _read_profile_bot_token_and_allowed(profile: str) -> tuple[str, set[int]]:
    env_p = Path(f"/home/{profile}/.hermes/.env")
    if not env_p.is_file():
        return "", set()
    tok = ""
    allowed: set[int] = set()
    for raw in env_p.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if line.startswith("TELEGRAM_BOT_TOKEN="):
            tok = line.split("=", 1)[1].strip().strip('"').strip("'")
        elif line.startswith("TELEGRAM_ALLOWED_USERS="):
            vals = line.split("=", 1)[1].strip().strip('"').strip("'")
            for part in vals.split(","):
                part = part.strip()
                if part.isdigit():
                    allowed.add(int(part))
    return tok, allowed



def _profile_bot_api_base(profile: str) -> str:
    cfg_p = Path(f"/home/{profile}/.hermes/config.yaml")
    if cfg_p.is_file():
        try:
            raw = cfg_p.read_text(encoding="utf-8", errors="ignore")
            m = re.search(r"base_url:\s*(http://127\.0\.0\.1:\d+/bot)", raw)
            if m:
                return m.group(1).rstrip("/")
        except Exception:
            pass
    return "https://api.telegram.org/bot"


class PausedBotWorker(threading.Thread):
    def __init__(self, profile: str, token: str):
        super().__init__(daemon=True, name=f"paused-{profile}")
        self.profile = profile
        self.token = token
        self.stop_event = threading.Event()
        self.offset = 0

    def stop(self) -> None:
        self.stop_event.set()

    def _api(self, method: str, payload: dict, timeout: int = 8) -> dict:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"{_profile_bot_api_base(self.profile)}{self.token}/{method}",
            data=raw,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _reply_pause_card(self, chat_id: int) -> None:
        bdata = hb.load_billing()
        pinfo = (bdata.get("profiles") or {}).get(self.profile) or {}
        tg_id = int(pinfo.get("owner_telegram_id") or chat_id)
        bot_uname = str(pinfo.get("bot_username") or "")
        link = ((pinfo.get("active_link") or {}).get("payment_url") or "").strip()
        if not link and tg_id > 0:
            try:
                link_obj = hb.ensure_profile_payment_link(self.profile, tg_id, bot_username=bot_uname)
                link = link_obj.get("payment_url", "")
            except Exception:
                link = ""

        text = (
            "⏸ <b>Подписка на вашего персонального ИИ-ассистента приостановлена</b>\n\n"
            "Вся ваша память, база переписок, финансовый учёт, документы и настройки <b>полностью сохранены</b>, "
            "а сам агент обновлён до актуальной декабрьской версии Hermes.\n\n"
            "• Мгновенный приём голосовых и уточнений на ходу без очереди\n"
            "• Пассивный секретарь Telegram Business + поиск по перепискам\n"
            "• Финансовый модуль (CFO), чеки, выписки и отчёты\n"
            "• Zoom и Fathom сводки, календарь, документы Word/PDF\n"
            "• ИИ-видеоредактор, студия визуалов и обучающие видеоуроки\n\n"
            f"💳 Ежемесячное обслуживание: <b>{hb.MONTH_PRICE_RUB:,} ₽ / мес</b>.\n".replace(",", " ")
            + "Сразу после оплаты по кнопке ниже агент автоматически включится в течение нескольких секунд."
        )
        kb = []
        if link:
            kb.append([{"text": "💳 Оплатить подписку — 5 000 ₽ / мес", "url": link}])
        kb.append([{"text": "🎛 Панель, обучение и владение ботом", "url": hb.MANAGER_BOT_URL}])
        try:
            self._api("sendMessage", {
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
                "reply_markup": {"inline_keyboard": kb},
            })
        except Exception:
            pass

    def run(self) -> None:
        # Ensure webhook is clear so long-poll works
        try:
            self._api("deleteWebhook", {"drop_pending_updates": False}, timeout=6)
        except Exception:
            pass

        while RUNNING and not self.stop_event.is_set():
            try:
                res = self._api(
                    "getUpdates",
                    {"offset": self.offset, "timeout": 2, "allowed_updates": ["message", "callback_query"]},
                    timeout=6,
                )
                if not res.get("ok"):
                    time.sleep(2.0)
                    continue
                _, allowed = _read_profile_bot_token_and_allowed(self.profile)
                bdata = hb.load_billing()
                owner_id = int(((bdata.get("profiles") or {}).get(self.profile) or {}).get("owner_telegram_id") or 0)
                if owner_id:
                    allowed.add(owner_id)

                for upd in res.get("result") or []:
                    self.offset = max(self.offset, int(upd["update_id"]) + 1)
                    msg = upd.get("message") or {}
                    cb = upd.get("callback_query") or {}
                    if msg:
                        chat = msg.get("chat") or {}
                        sender = msg.get("from") or {}
                        uid = int(sender.get("id") or 0)
                        if chat.get("type") == "private" and (not allowed or uid in allowed):
                            self._reply_pause_card(int(chat["id"]))
                    elif cb:
                        uid = int((cb.get("from") or {}).get("id") or 0)
                        chat_id = int(((cb.get("message") or {}).get("chat") or {}).get("id") or uid)
                        try:
                            self._api("answerCallbackQuery", {"callback_query_id": cb["id"]})
                        except Exception:
                            pass
                        if not allowed or uid in allowed:
                            self._reply_pause_card(chat_id)
            except Exception:
                if self.stop_event.wait(2.0):
                    break


def _poll_proai_stack_pg_events() -> None:
    """Secondary fallback: inspect `proai-stack-postgres-1` table `events` for `prodamus_unknown_webhook`
    where `club-api.proaicommunity.online/webhooks/prodamus` already verified Prodamus HMAC-SHA256."""
    bdata = hb.load_billing()
    last_id = int(bdata.get("last_pg_event_id") or 0)
    sql = (
        f"SELECT id, props::text FROM events "
        f"WHERE name = 'prodamus_unknown_webhook' AND id > {last_id} "
        f"ORDER BY id ASC LIMIT 30;"
    )
    cmd = [
        "docker", "exec", "proai-stack-postgres-1",
        "sh", "-c", f'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -t -A -F "\t" -c "{sql}"',
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=10, check=False)
    if r.returncode != 0 or not r.stdout.strip():
        return
    max_seen = last_id
    for line in r.stdout.splitlines():
        line = line.strip()
        if not line or "\t" not in line:
            continue
        id_s, props_s = line.split("\t", 1)
        if not id_s.isdigit():
            continue
        ev_id = int(id_s)
        max_seen = max(max_seen, ev_id)
        try:
            props = json.loads(props_s)
        except Exception:
            continue
        payload = props.get("payload") if isinstance(props.get("payload"), dict) else props
        if isinstance(payload, dict):
            try:
                hb.fulfill_prodamus_order(payload)
            except Exception:
                pass
    if max_seen > last_id:
        with hb._FileLock(hb.BILLING_LOCK):
            d = hb.load_billing()
            d["last_pg_event_id"] = max(int(d.get("last_pg_event_id") or 0), max_seen)
            hb.save_billing(d)


def _check_expirations() -> None:
    now = int(time.time())
    bdata = hb.load_billing()
    for profile, pinfo in list((bdata.get("profiles") or {}).items()):
        if profile in hb.EXEMPT_PROFILES:
            continue
        status = pinfo.get("status")
        paid_until = int(pinfo.get("paid_until") or 0)
        tg_id = int(pinfo.get("owner_telegram_id") or 0)
        bot_uname = str(pinfo.get("bot_username") or "")
        # Only auto-pause if paid_until was explicitly set (>0) and has now expired
        if status == "active" and paid_until > 0 and now > paid_until and tg_id > 0:
            try:
                hb.pause_profile(profile, tg_id, bot_username=bot_uname, reason="subscription_expired")
            except Exception:
                pass


def main() -> None:
    signal.signal(signal.SIGTERM, _stop_handler)
    signal.signal(signal.SIGINT, _stop_handler)

    # Seed last_pg_event_id on first boot so we only process new events going forward
    bdata = hb.load_billing()
    if int(bdata.get("last_pg_event_id") or 0) == 0:
        cmd = [
            "docker", "exec", "proai-stack-postgres-1",
            "sh", "-c", 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -t -A -c "SELECT COALESCE(MAX(id), 0) FROM events;"',
        ]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=10, check=False)
        if r.returncode == 0 and r.stdout.strip().isdigit():
            with hb._FileLock(hb.BILLING_LOCK):
                d = hb.load_billing()
                if int(d.get("last_pg_event_id") or 0) == 0:
                    d["last_pg_event_id"] = int(r.stdout.strip())
                    hb.save_billing(d)

    workers: dict[str, tuple[str, PausedBotWorker]] = {}
    last_pg_poll = 0.0
    last_exp_check = 0.0

    while RUNNING:
        try:
            bdata = hb.load_billing()
            desired_paused: dict[str, str] = {}
            for profile, pinfo in (bdata.get("profiles") or {}).items():
                if profile in hb.EXEMPT_PROFILES:
                    continue
                if pinfo.get("status") == "paused":
                    tok, _ = _read_profile_bot_token_and_allowed(profile)
                    if tok:
                        desired_paused[profile] = tok
                        # Ensure main hermes service stays stopped while paused
                        st = subprocess.run(
                            ["/usr/bin/systemctl", "is-active", f"{profile}-hermes.service"],
                            capture_output=True, text=True, timeout=5, check=False,
                        ).stdout.strip()
                        if st == "active":
                            subprocess.run(["/usr/bin/systemctl", "stop", f"{profile}-hermes.service"], timeout=15, check=False)

            # Stop workers for profiles no longer paused or whose token changed (e.g. rebind!)
            for prof in list(workers.keys()):
                old_tok, worker = workers[prof]
                if prof not in desired_paused or desired_paused[prof] != old_tok or not worker.is_alive():
                    worker.stop()
                    worker.join(timeout=3.0)
                    del workers[prof]

            # Start workers for newly paused profiles
            for prof, tok in desired_paused.items():
                if prof not in workers:
                    w = PausedBotWorker(prof, tok)
                    w.start()
                    workers[prof] = (tok, w)

            now = time.monotonic()
            if now - last_pg_poll >= 15.0:
                last_pg_poll = now
                _poll_proai_stack_pg_events()

            if now - last_exp_check >= 60.0:
                last_exp_check = now
                _check_expirations()

        except Exception as exc:
            print(f"billing_daemon loop error: {type(exc).__name__}", flush=True)

        time.sleep(1.5)

    for _, (_, w) in list(workers.items()):
        w.stop()
        w.join(timeout=3.0)


if __name__ == "__main__":
    main()
