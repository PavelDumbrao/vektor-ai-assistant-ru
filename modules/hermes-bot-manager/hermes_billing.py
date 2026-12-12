#!/usr/bin/env python3
"""Prodamus billing, Smart Billing-Pause, and Bot Ownership Rebind engine for Hermes Forge.

Security invariants:
- Never prints or logs secret tokens/keys (`PRODAMUS_SECRET_KEY`, `TELEGRAM_BOT_TOKEN`).
- Atomic JSON writes with `0600` permissions and `fcntl.flock` lock file.
- Verifies Prodamus webhook HMAC-SHA256 signatures using PHP-compatible recursive key sort,
  raw UTF-8 Cyrillic (`ensure_ascii=False`), and escaped slashes (`/` -> `\\/`).
"""
from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import hmac
import json
import os
import pwd
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

FORGE_ETC = Path("/etc/proai-hermes-forge")
BILLING_PATH = FORGE_ETC / "billing.json"
BILLING_LOCK = FORGE_ETC / ".billing.lock"
MANAGER_STATE_PATH = Path("/opt/proai-hermes-manager/state/state.json")
MANAGER_ENV_PATH = Path("/etc/proai-hermes-manager.env")
PROAI_STACK_ENV = Path("/opt/proai-stack/.env")

PAYFORM_DEFAULT = "https://proaicommunity.payform.ru/"
FORGE_WEBHOOK_URL = "https://forge.srv1250550.hstgr.cloud/v1/webhooks/prodamus"
MANAGER_BOT_URL = "https://t.me/ProAIHermesBot"
PAVEL_ID = 450206471

TRIAL_PRICE_RUB = 1490
MONTH_PRICE_RUB = 5000

TRIAL_PRODUCT_NAME = "Персональный ИИ-ассистент Hermes — пробный первый месяц"
MONTH_PRODUCT_NAME = "Персональный ИИ-ассистент Hermes — подписка на 1 месяц"

EXEMPT_PROFILES = frozenset({"pavel", "h5774831837"})
PROFILE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,39}$")
TOKEN_RE = re.compile(r"^\d{5,}:[A-Za-z0-9_-]{20,}$")


def _read_env_var(path: Path, key: str) -> str:
    if not path.is_file():
        return ""
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() == key:
            return v.strip().strip('"').strip("'")
    return ""


def prodamus_payform_url() -> str:
    url = _read_env_var(PROAI_STACK_ENV, "PRODAMUS_PAYFORM_URL") or PAYFORM_DEFAULT
    return url.rstrip("/") + "/"


def prodamus_secret_key() -> str:
    sec = _read_env_var(PROAI_STACK_ENV, "PRODAMUS_SECRET_KEY")
    if len(sec) < 32:
        raise RuntimeError("prodamus_secret_missing_or_placeholder")
    return sec


def manager_bot_token() -> str:
    tok = _read_env_var(MANAGER_ENV_PATH, "TELEGRAM_BOT_TOKEN")
    if not TOKEN_RE.fullmatch(tok):
        raise RuntimeError("manager_bot_token_missing")
    return tok


def tg_send(bot_token: str, chat_id: int, text: str, reply_markup: dict | None = None) -> bool:
    payload: dict[str, Any] = {
        "chat_id": int(chat_id),
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{bot_token}/sendMessage",
        data=raw,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return bool(data.get("ok"))
    except Exception:
        return False


class _FileLock:
    def __init__(self, path: Path):
        self.path = path
        self.fd: int | None = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.fd is not None:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            finally:
                os.close(self.fd)
                self.fd = None


def load_billing() -> dict[str, Any]:
    if not BILLING_PATH.is_file():
        return {"schema_version": 1, "profiles": {}, "trials": {}, "processed_orders": {}, "last_pg_event_id": 0}
    try:
        data = json.loads(BILLING_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("profiles", {})
            data.setdefault("trials", {})
            data.setdefault("processed_orders", {})
            data.setdefault("last_pg_event_id", 0)
            return data
    except Exception:
        pass
    return {"schema_version": 1, "profiles": {}, "trials": {}, "processed_orders": {}, "last_pg_event_id": 0}


def save_billing(data: dict[str, Any]) -> None:
    FORGE_ETC.mkdir(parents=True, exist_ok=True, mode=0o700)
    raw = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".billing.", dir=str(FORGE_ETC))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, BILLING_PATH)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


# --- Prodamus PHP bracket parser & HMAC-SHA256 signature verification ---

def _assign_php_path(root: dict[str, Any], keys: list[str], value: str) -> None:
    cur: Any = root
    for i, k in enumerate(keys):
        is_last = (i == len(keys) - 1)
        if is_last:
            if isinstance(cur, dict):
                cur[k] = str(value)
        else:
            if k not in cur or not isinstance(cur[k], dict):
                cur[k] = {}
            cur = cur[k]


def _normalize_php_structure(obj: Any) -> Any:
    """Convert numeric-keyed dicts {'0': ..., '1': ...} to lists when consecutive 0..N-1,
    stringify leaf values, and recursively sort dict keys — matching Prodamus PHP json_encode."""
    if isinstance(obj, dict):
        keys = list(obj.keys())
        if keys and all(k.isdigit() for k in keys):
            int_keys = sorted(int(k) for k in keys)
            if int_keys == list(range(len(int_keys))):
                return [_normalize_php_structure(obj[str(i)]) for i in int_keys]
        return {k: _normalize_php_structure(obj[k]) for k in sorted(keys)}
    if isinstance(obj, list):
        return [_normalize_php_structure(x) for x in obj]
    if obj is None:
        return ""
    return str(obj)


def parse_prodamus_body(raw_body: bytes, content_type: str) -> dict[str, Any]:
    ct = (content_type or "").lower()
    text = raw_body.decode("utf-8", errors="replace")
    if "application/json" in ct:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else {}
    pairs = urllib.parse.parse_qsl(text, keep_blank_values=True)
    tree: dict[str, Any] = {}
    for full_key, val in pairs:
        m = re.match(r"^([^\[\]]+)((?:\[[^\[\]]*\])*)$", full_key)
        if not m:
            tree[full_key] = str(val)
            continue
        head, rest = m.group(1), m.group(2)
        if not rest:
            tree[head] = str(val)
        else:
            subkeys = [s for s in re.findall(r"\[([^\[\]]*)\]", rest)]
            _assign_php_path(tree, [head] + subkeys, str(val))
    norm = _normalize_php_structure(tree)
    return norm if isinstance(norm, dict) else {}


def compute_prodamus_signature(data: dict[str, Any], secret: str) -> str:
    cleaned = {k: v for k, v in data.items() if k not in ("signature", "Sign")}
    norm = _normalize_php_structure(cleaned)
    encoded = json.dumps(norm, ensure_ascii=False, separators=(",", ":")).replace("/", "\\/")
    return hmac.new(secret.encode("utf-8"), encoded.encode("utf-8"), hashlib.sha256).hexdigest()


def verify_prodamus_webhook(headers: Any, raw_body: bytes) -> dict[str, Any]:
    sign_hdr = ""
    for h_name in ("Sign", "sign", "X-Prodamus-Sign"):
        v = headers.get(h_name)
        if v:
            sign_hdr = str(v).strip().lower()
            break
    payload = parse_prodamus_body(raw_body, headers.get("Content-Type", ""))
    body_sign = str(payload.get("signature") or "").strip().lower()
    provided = sign_hdr or body_sign
    if not provided or not re.fullmatch(r"[0-9a-f]{64}", provided):
        raise ValueError("prodamus_signature_missing")
    expected = compute_prodamus_signature(payload, prodamus_secret_key()).lower()
    if not hmac.compare_digest(provided, expected):
        raise ValueError("prodamus_signature_invalid")
    return payload


# --- Prodamus Payment Link Creation & Verification ---

def create_prodamus_link(
    *,
    plan: str,
    tg_id: int,
    profile: str = "",
    bot_username: str = "",
    verify_html: bool = True,
) -> dict[str, Any]:
    if plan == "trial1490":
        amount = TRIAL_PRICE_RUB
        product_name = TRIAL_PRODUCT_NAME
        slug_target = f"u{int(tg_id)}"
        url_success = MANAGER_BOT_URL
    elif plan == "month5000":
        if not PROFILE_RE.fullmatch(profile):
            raise ValueError("invalid_profile")
        amount = MONTH_PRICE_RUB
        product_name = MONTH_PRODUCT_NAME
        slug_target = f"{profile}_{int(tg_id)}"
        clean_bot = (bot_username or "").strip().lstrip("@")
        url_success = f"https://t.me/{clean_bot}" if clean_bot else MANAGER_BOT_URL
    else:
        raise ValueError("unknown_plan")

    ts = int(time.time())
    order_id = f"HermesSub_{plan}_{slug_target}_{ts}"
    customer_extra = f"hermes_{plan}_{slug_target}"

    form_payload = {
        "do": "link",
        "order_id": order_id,
        "customer_extra": customer_extra,
        "products[0][name]": product_name,
        "products[0][price]": str(amount),
        "products[0][quantity]": "1",
        "products[0][type]": "service",
        "urlSuccess": url_success,
        "urlReturn": MANAGER_BOT_URL,
        "urlNotification": FORGE_WEBHOOK_URL,
    }
    encoded = urllib.parse.urlencode(form_payload).encode("utf-8")
    req = urllib.request.Request(
        prodamus_payform_url(),
        data=encoded,
        headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "HermesForgeBilling/1.0"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        link = resp.read().decode("utf-8", errors="replace").strip()
        status = resp.getcode()
    if status != 200 or not link.startswith("https://"):
        raise RuntimeError(f"prodamus_link_failed:{status}")

    verified = False
    if verify_html:
        vreq = urllib.request.Request(link, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(vreq, timeout=20) as vresp:
            raw_html = vresp.read()
            html_cp = raw_html.decode("cp1251", errors="replace")
            html_utf = raw_html.decode("utf-8", errors="replace")
            combined = html_cp + "\n" + html_utf
            verified = (str(amount) in combined) and (order_id in combined)
            if not verified:
                raise RuntimeError(f"prodamus_link_verification_failed:{order_id}")

    return {
        "plan": plan,
        "amount_rub": amount,
        "product_name": product_name,
        "order_id": order_id,
        "customer_extra": customer_extra,
        "payment_url": link,
        "created_at": ts,
        "verified": verified,
    }


def ensure_profile_payment_link(profile: str, tg_id: int, bot_username: str = "", force_new: bool = False) -> dict[str, Any]:
    with _FileLock(BILLING_LOCK):
        data = load_billing()
        pinfo = data["profiles"].setdefault(profile, {
            "profile": profile,
            "owner_telegram_id": int(tg_id),
            "bot_username": (bot_username or "").lstrip("@"),
            "status": "active",
            "paid_until": 0,
            "tariff_rub": MONTH_PRICE_RUB,
        })
        if bot_username:
            pinfo["bot_username"] = bot_username.lstrip("@")
        pinfo["owner_telegram_id"] = int(tg_id)
        existing = pinfo.get("active_link") or {}
        if not force_new and existing.get("payment_url", "").startswith("https://") and existing.get("amount_rub") == MONTH_PRICE_RUB:
            save_billing(data)
            return existing
    link_obj = create_prodamus_link(plan="month5000", tg_id=tg_id, profile=profile, bot_username=bot_username)
    with _FileLock(BILLING_LOCK):
        data = load_billing()
        pinfo = data["profiles"].setdefault(profile, {})
        pinfo["owner_telegram_id"] = int(tg_id)
        if bot_username:
            pinfo["bot_username"] = bot_username.lstrip("@")
        pinfo["active_link"] = link_obj
        save_billing(data)
    return link_obj


def ensure_trial_payment_link(tg_id: int, force_new: bool = False) -> dict[str, Any]:
    key = str(int(tg_id))
    with _FileLock(BILLING_LOCK):
        data = load_billing()
        tinfo = data["trials"].setdefault(key, {"telegram_id": int(tg_id), "status": "pending", "paid_until": 0})
        existing = tinfo.get("active_link") or {}
        if not force_new and existing.get("payment_url", "").startswith("https://") and existing.get("amount_rub") == TRIAL_PRICE_RUB:
            save_billing(data)
            return existing
    link_obj = create_prodamus_link(plan="trial1490", tg_id=tg_id)
    with _FileLock(BILLING_LOCK):
        data = load_billing()
        tinfo = data["trials"].setdefault(key, {"telegram_id": int(tg_id), "status": "pending", "paid_until": 0})
        tinfo["active_link"] = link_obj
        save_billing(data)
    return link_obj


# --- Systemd Pause / Resume & Order Fulfillment ---

def _systemctl(action: str, unit: str) -> None:
    subprocess.run(["/usr/bin/systemctl", action, unit], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=25, check=False)


def pause_profile(profile: str, tg_id: int, bot_username: str = "", reason: str = "subscription_required") -> dict[str, Any]:
    if profile in EXEMPT_PROFILES:
        raise ValueError("cannot_pause_exempt_profile")
    link_obj = ensure_profile_payment_link(profile, tg_id, bot_username=bot_username)
    for unit in (
        f"{profile}-hermes.service",
        f"vektor-living-memory@{profile}.timer",
        f"vektor-zoom-native@{profile}.timer",
    ):
        _systemctl("stop", unit)
        _systemctl("reset-failed", unit)

    now = int(time.time())
    with _FileLock(BILLING_LOCK):
        data = load_billing()
        pinfo = data["profiles"].setdefault(profile, {})
        pinfo.update({
            "profile": profile,
            "owner_telegram_id": int(tg_id),
            "bot_username": (bot_username or pinfo.get("bot_username") or "").lstrip("@"),
            "status": "paused",
            "paused_at": now,
            "pause_reason": reason,
            "tariff_rub": MONTH_PRICE_RUB,
            "active_link": link_obj,
            "updated_at": now,
        })
        save_billing(data)
    return pinfo


def resume_profile(profile: str, days: int = 30, order_num: str = "manual_admin", amount_rub: int = 0) -> dict[str, Any]:
    now = int(time.time())
    with _FileLock(BILLING_LOCK):
        data = load_billing()
        pinfo = data["profiles"].setdefault(profile, {"profile": profile})
        base_ts = max(now, int(pinfo.get("paid_until") or 0))
        paid_until = base_ts + int(days) * 86400
        pinfo["status"] = "active"
        pinfo["paid_until"] = paid_until
        pinfo["resumed_at"] = now
        pinfo["last_order_num"] = order_num
        pinfo["updated_at"] = now
        # Clear used link so next cycle creates a fresh unique order_id
        if order_num != "manual_admin":
            pinfo.pop("active_link", None)
        save_billing(data)

    # Give billing_daemon 2.0s to detect status=="active" and drop its getUpdates long-poll cleanly
    time.sleep(2.2)
    _systemctl("start", f"{profile}-hermes.service")
    for t_unit in (f"vektor-living-memory@{profile}.timer", f"vektor-zoom-native@{profile}.timer"):
        if Path(f"/etc/systemd/system/timers.target.wants/{t_unit}").exists():
            _systemctl("start", t_unit)

    tg_id = int(pinfo.get("owner_telegram_id") or 0)
    bot_uname = str(pinfo.get("bot_username") or "")
    until_str = dt.datetime.fromtimestamp(paid_until).strftime("%d.%m.%Y")
    try:
        mgr_tok = manager_bot_token()
        if tg_id > 0:
            tg_send(
                mgr_tok,
                tg_id,
                (
                    f"✅ <b>Подписка активирована до {until_str}!</b>\n\n"
                    f"Ваш персональный ИИ-ассистент <b>@{bot_uname or profile}</b> снова в онлайне со всей памятью, документами и новыми модулями."
                ),
                reply_markup={"inline_keyboard": [
                    [{"text": f"🤖 Открыть @{bot_uname}", "url": f"https://t.me/{bot_uname}"}] if bot_uname else [],
                    [{"text": "🎛 Панель и обучение Hermes Forge", "url": MANAGER_BOT_URL}],
                ]},
            )
        tg_send(
            mgr_tok,
            PAVEL_ID,
            (
                f"💰 <b>Hermes активирован: {profile}</b> (@{bot_uname})\n"
                f"Владелец: <code>{tg_id}</code>\n"
                f"Основание: <code>{order_num}</code> ({amount_rub} ₽)\n"
                f"Оплачено до: <b>{until_str}</b>"
            ),
        )
    except Exception:
        pass
    return pinfo


def _authorize_trial_user_in_manager(tg_id: int) -> None:
    if not MANAGER_STATE_PATH.is_file():
        return
    try:
        st = json.loads(MANAGER_STATE_PATH.read_text(encoding="utf-8"))
        st.setdefault("denied_users", {}).pop(str(tg_id), None)
        st.setdefault("allowed_users", {})[str(tg_id)] = {
            "added_by": "prodamus_trial1490",
            "added_at": int(time.time()),
        }
        raw = json.dumps(st, ensure_ascii=False, indent=2) + "\n"
        fd, tmp = tempfile.mkstemp(prefix=".mgrstate.", dir=str(MANAGER_STATE_PATH.parent))
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, MANAGER_STATE_PATH)
    except Exception:
        pass


def fulfill_prodamus_order(payload: dict[str, Any]) -> dict[str, Any]:
    pay_status = str(payload.get("payment_status") or "").strip().lower()
    order_num = str(payload.get("order_num") or payload.get("order_id") or "").strip()
    extra = str(payload.get("customer_extra") or "").strip()
    raw_sum = str(payload.get("sum") or "0").replace(",", ".").strip()
    try:
        paid_sum = float(raw_sum)
    except ValueError:
        paid_sum = 0.0

    # Match HermesSub_<plan>_<target>_<ts> or hermes_<plan>_<target>
    m = re.match(r"^HermesSub_(trial1490|month5000)_(.+)_(\d{9,12})$", order_num)
    plan = ""
    target = ""
    if m:
        plan, target = m.group(1), m.group(2)
    else:
        m2 = re.match(r"^hermes_(trial1490|month5000)_(.+)$", extra)
        if m2:
            plan, target = m2.group(1), m2.group(2)

    if not plan:
        return {"handled": False, "reason": "not_hermes_order"}
    if pay_status != "success":
        return {"handled": True, "activated": False, "reason": f"payment_status={pay_status}"}

    dedup_key = order_num or f"{extra}:{payload.get('order_id')}"
    with _FileLock(BILLING_LOCK):
        data = load_billing()
        if dedup_key in data["processed_orders"]:
            return {"handled": True, "activated": False, "reason": "already_processed"}

    if plan == "month5000":
        if paid_sum < MONTH_PRICE_RUB - 5:
            return {"handled": True, "activated": False, "reason": f"underpaid:{paid_sum}"}
        # target is <profile>_<tg_id>
        pm = re.match(r"^([a-z0-9][a-z0-9_-]{1,39})_(\d{5,20})$", target)
        if not pm:
            return {"handled": False, "reason": "invalid_month_target"}
        profile, tg_id = pm.group(1), int(pm.group(2))
        with _FileLock(BILLING_LOCK):
            data = load_billing()
            data["processed_orders"][dedup_key] = {"plan": plan, "profile": profile, "tg_id": tg_id, "sum": paid_sum, "at": int(time.time())}
            save_billing(data)
        pinfo = resume_profile(profile, days=30, order_num=dedup_key, amount_rub=int(round(paid_sum)))
        return {"handled": True, "activated": True, "plan": plan, "profile": profile, "paid_until": pinfo.get("paid_until")}

    if plan == "trial1490":
        if paid_sum < TRIAL_PRICE_RUB - 5:
            return {"handled": True, "activated": False, "reason": f"underpaid:{paid_sum}"}
        tm = re.match(r"^u(\d{5,20})$", target)
        if not tm:
            return {"handled": False, "reason": "invalid_trial_target"}
        tg_id = int(tm.group(1))
        now = int(time.time())
        paid_until = now + 30 * 86400
        with _FileLock(BILLING_LOCK):
            data = load_billing()
            data["processed_orders"][dedup_key] = {"plan": plan, "tg_id": tg_id, "sum": paid_sum, "at": now}
            data["trials"][str(tg_id)] = {
                "telegram_id": tg_id,
                "status": "paid",
                "paid_at": now,
                "paid_until": paid_until,
                "order_num": dedup_key,
            }
            save_billing(data)
        _authorize_trial_user_in_manager(tg_id)
        try:
            mgr_tok = manager_bot_token()
            until_str = dt.datetime.fromtimestamp(paid_until).strftime("%d.%m.%Y")
            tg_send(
                mgr_tok,
                tg_id,
                (
                    f"🎉 <b>Оплата {TRIAL_PRICE_RUB} ₽ прошла успешно!</b>\n\n"
                    f"Доступ к Hermes Forge открыт на 30 дней (до {until_str}, далее продление {MONTH_PRICE_RUB} ₽/мес).\n"
                    "Нажмите кнопку ниже, чтобы за 1 минуту создать вашего персонального AI-сотрудника прямо в вашем Telegram-аккаунте:"
                ),
                reply_markup={"inline_keyboard": [
                    [{"text": "⚡ Создать AI-ассистента", "callback_data": "create"}],
                    [{"text": "🎓 Видеоуроки и обучение", "callback_data": "training"}],
                ]},
            )
            tg_send(
                mgr_tok,
                PAVEL_ID,
                f"🚀 <b>Новый тест-драйв Hermes ({TRIAL_PRICE_RUB} ₽)!</b>\nTelegram ID: <code>{tg_id}</code>\nЗаказ: <code>{dedup_key}</code>",
            )
        except Exception:
            pass
        return {"handled": True, "activated": True, "plan": plan, "tg_id": tg_id, "paid_until": paid_until}

    return {"handled": False, "reason": "unmatched"}


def get_profile_billing_public(profile: str) -> dict[str, Any]:
    data = load_billing()
    pinfo = data.get("profiles", {}).get(profile) or {}
    if profile in EXEMPT_PROFILES:
        return {
            "profile": profile,
            "status": "exempt",
            "tariff_rub": 0,
            "trial_price_rub": TRIAL_PRICE_RUB,
            "month_price_rub": MONTH_PRICE_RUB,
            "paid_until": 0,
            "payment_url": "",
        }
    status = str(pinfo.get("status") or "active")
    paid_until = int(pinfo.get("paid_until") or 0)
    link = (pinfo.get("active_link") or {}).get("payment_url") or ""
    return {
        "profile": profile,
        "status": status,
        "tariff_rub": MONTH_PRICE_RUB,
        "trial_price_rub": TRIAL_PRICE_RUB,
        "month_price_rub": MONTH_PRICE_RUB,
        "paid_until": paid_until,
        "paid_until_date": dt.datetime.fromtimestamp(paid_until).strftime("%d.%m.%Y") if paid_until > 0 else "",
        "payment_url": link,
    }


def rebind_existing_profile_bot(profile: str, new_token: str, bot_id: int, bot_username: str, bot_name: str) -> dict[str, Any]:
    """Hot-swap an existing profile's Telegram bot token to a newly created client-owned Managed Bot,
    preserving 100% of the profile's memory, Postgres DB, Finance CFO, Fathom, Zoom, and settings."""
    if not PROFILE_RE.fullmatch(profile):
        raise ValueError("invalid_profile")
    if not TOKEN_RE.fullmatch(new_token):
        raise ValueError("invalid_bot_token")
    entry = pwd.getpwnam(profile)
    uid, gid = entry.pw_uid, entry.pw_gid
    env_p = Path(entry.pw_dir) / ".hermes" / ".env"
    if not env_p.is_file() or env_p.is_symlink():
        raise RuntimeError("profile_env_missing")

    # Configure BotFather-equivalent descriptions via Bot API on the new client-owned bot
    clean_uname = bot_username.strip().lstrip("@").lower()
    for method, params in (
        ("setMyShortDescription", {"short_description": f"{bot_name} — персональный ИИ-ассистент Hermes (память, чаты, финансы, Zoom, документы, видео)."}),
        ("setMyDescription", {"description": f"Персональный ИИ-сотрудник {bot_name} на базе Hermes Forge.\n\n• Память и рабочие чаты Telegram Business\n• Финансы и чеки (CFO)\n• Документы Word/PDF, Календарь, Zoom и Fathom\n• Видеоредактор и студия визуалов"}),
    ):
        try:
            enc = urllib.parse.urlencode(params).encode("utf-8")
            urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:8082/bot{new_token}/{method}", data=enc, method="POST"), timeout=10).read()
        except Exception:
            pass

    # Backup old .env and write new TELEGRAM_BOT_TOKEN atomically
    env_txt = env_p.read_text(encoding="utf-8")
    bak_p = env_p.parent / f".env.bak-rebind-{int(time.time())}"
    bak_p.write_text(env_txt, encoding="utf-8")
    os.chmod(bak_p, 0o600)
    os.chown(bak_p, uid, gid)

    if re.search(r"^TELEGRAM_BOT_TOKEN=", env_txt, flags=re.M):
        new_env_txt = re.sub(r"^TELEGRAM_BOT_TOKEN=.*$", f"TELEGRAM_BOT_TOKEN={new_token}", env_txt, flags=re.M)
    else:
        new_env_txt = env_txt.rstrip("\n") + f"\nTELEGRAM_BOT_TOKEN={new_token}\n"

    fd, tmp_env = tempfile.mkstemp(prefix=".env.rebind.", dir=str(env_p.parent))
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(new_env_txt)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp_env, 0o600)
    os.chown(tmp_env, uid, gid)
    os.replace(tmp_env, env_p)

    # Ensure Local Bot API ingress symlink, POSIX ACLs, and tenant SHA256 match new_token
    try:
        import hashlib
        bot_dir = Path(f"/opt/telegram-transcriber-bot/data/bot-api/{new_token}")
        bot_dir.mkdir(parents=True, exist_ok=True)
        try:
            t_ent = pwd.getpwnam("transcriber")
            os.chown(bot_dir, t_ent.pw_uid, t_ent.pw_gid)
        except Exception:
            pass
        subprocess.run(["setfacl", "-R", "-m", f"u:{profile}:rX", str(bot_dir)], check=False)
        subprocess.run(["setfacl", "-R", "-d", "-m", f"u:{profile}:rX", str(bot_dir)], check=False)
        ing_dir = Path("/opt/vektor/telegram-ingress")
        ing_dir.mkdir(parents=True, exist_ok=True)
        sym = ing_dir / profile
        tmp_sym = ing_dir / f".{profile}.tmp"
        if tmp_sym.exists() or tmp_sym.is_symlink():
            tmp_sym.unlink()
        tmp_sym.symlink_to(bot_dir)
        os.replace(tmp_sym, sym)
        t_sha = hashlib.sha256(new_token.encode("utf-8")).hexdigest()
        drop_d = Path(f"/etc/systemd/system/{profile}-hermes.service.d")
        drop_d.mkdir(parents=True, exist_ok=True)
        (drop_d / "telegram-large-file.conf").write_text(
            f"[Service]\nBindReadOnlyPaths=/opt/vektor/telegram-ingress/{profile}:/run/hermes-telegram-local\n"
            f"Environment=HERMES_TELEGRAM_LOCAL_MOUNT=/run/hermes-telegram-local\n"
            f"Environment=HERMES_TELEGRAM_TENANT_SHA256={t_sha}\n",
            encoding="utf-8",
        )
        subprocess.run(["systemctl", "daemon-reload"], check=False)
    except Exception:
        pass

    # Update billing.json bot_username
    with _FileLock(BILLING_LOCK):
        bdata = load_billing()
        pinfo = bdata["profiles"].setdefault(profile, {"profile": profile})
        pinfo["bot_username"] = clean_uname
        pinfo["bot_id"] = int(bot_id)
        # Refresh payment link urlSuccess if paused
        pinfo.pop("active_link", None)
        is_paused = (pinfo.get("status") == "paused")
        tg_id = int(pinfo.get("owner_telegram_id") or 0)
        save_billing(bdata)

    if is_paused and tg_id > 0:
        ensure_profile_payment_link(profile, tg_id, bot_username=clean_uname, force_new=True)
    elif not is_paused:
        _systemctl("restart", f"{profile}-hermes.service")

    return {"profile": profile, "bot_id": int(bot_id), "bot_username": clean_uname, "paused": is_paused}
