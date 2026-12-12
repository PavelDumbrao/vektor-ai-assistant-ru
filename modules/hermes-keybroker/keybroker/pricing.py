"""Central Cost & Token Analytics Engine for ProAI Hermes Fleet."""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

PRICING_PATH = Path("/etc/proai-keybroker/pricing.json")


def load_pricing() -> dict[str, Any]:
    if PRICING_PATH.is_file():
        try:
            return json.loads(PRICING_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"usd_to_rub": 100.0, "timezone_offset_hours": 3, "client_labels": {}, "llm_rates_per_1m": {}, "unit_rates": {}}


def ensure_external_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS external_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            client TEXT NOT NULL,
            source TEXT NOT NULL,
            category TEXT NOT NULL,
            provider TEXT,
            model TEXT,
            prompt_tokens INT DEFAULT 0,
            completion_tokens INT DEFAULT 0,
            chars INT DEFAULT 0,
            audio_sec REAL DEFAULT 0,
            video_sec REAL DEFAULT 0,
            render_sec REAL DEFAULT 0,
            cost_usd REAL DEFAULT 0,
            status INT DEFAULT 200
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ext_ts_client ON external_events(ts, client)")
    conn.commit()


def record_external_event(conn: sqlite3.Connection, ev: dict[str, Any]) -> int:
    ensure_external_table(conn)
    cur = conn.execute(
        """
        INSERT INTO external_events
        (ts, client, source, category, provider, model, prompt_tokens, completion_tokens, chars, audio_sec, video_sec, render_sec, cost_usd, status)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            float(ev.get("ts") or time.time()),
            str(ev.get("client") or "unknown").strip()[:40],
            str(ev.get("source") or "external").strip()[:40],
            str(ev.get("category") or "other").strip()[:40],
            str(ev.get("provider") or "").strip()[:60],
            str(ev.get("model") or "").strip()[:80],
            int(ev.get("prompt_tokens") or 0),
            int(ev.get("completion_tokens") or 0),
            int(ev.get("chars") or 0),
            float(ev.get("audio_sec") or 0.0),
            float(ev.get("video_sec") or 0.0),
            float(ev.get("render_sec") or 0.0),
            float(ev.get("cost_usd") or 0.0),
            int(ev.get("status") or 200),
        ),
    )
    conn.commit()
    return int(cur.lastrowid or 0)


def period_start_ts(period: str, now_ts: float | None = None, tz_hours: int = 3) -> float:
    now = now_ts if now_ts is not None else time.time()
    tz = dt.timezone(dt.timedelta(hours=tz_hours))
    local_now = dt.datetime.fromtimestamp(now, tz=tz)
    if period == "day":
        midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        return midnight.timestamp()
    if period == "week":
        return now - 7 * 86400.0
    if period == "month":
        return now - 30 * 86400.0
    return 0.0


def build_analytics(conn: sqlite3.Connection, period: str = "month", client_filter: str | None = None) -> dict[str, Any]:
    ensure_external_table(conn)
    cfg = load_pricing()
    fx = float(cfg.get("usd_to_rub") or 100.0)
    tz_h = int(cfg.get("timezone_offset_hours") or 3)
    tz = dt.timezone(dt.timedelta(hours=tz_h))
    labels = cfg.get("client_labels") or {}
    llm_rates = cfg.get("llm_rates_per_1m") or {}
    ur = cfg.get("unit_rates") or {}

    now_ts = time.time()
    start_ts = period_start_ts(period, now_ts, tz_h)

    def _new_bucket(cid: str) -> dict[str, Any]:
        return {
            "client": cid,
            "label": labels.get(cid, cid),
            "requests": 0,
            "llm_requests": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "tts_chars": 0,
            "stt_calls": 0,
            "images": 0,
            "video_broll_sec": 0.0,
            "modal_render_sec": 0.0,
            "cash_cost_usd": 0.0,
            "cash_cost_rub": 0.0,
            "subscription_equiv_usd": 0.0,
        }

    by_client: dict[str, dict[str, Any]] = {}
    by_model: dict[str, dict[str, Any]] = {}
    daily_map: dict[str, dict[str, Any]] = {}
    unpriced: set[str] = set()

    def _day_key(ts_val: float) -> str:
        return dt.datetime.fromtimestamp(ts_val, tz=tz).strftime("%Y-%m-%d")

    def _add(cid: str, day_k: str, model_key: str, *, reqs: int = 0, llm_reqs: int = 0, p_tok: int = 0, c_tok: int = 0,
             chars: int = 0, stt: int = 0, imgs: int = 0, v_sec: float = 0.0, m_sec: float = 0.0,
             cash_usd: float = 0.0, sub_usd: float = 0.0) -> None:
        b = by_client.setdefault(cid, _new_bucket(cid))
        b["requests"] += reqs
        b["llm_requests"] += llm_reqs
        b["prompt_tokens"] += p_tok
        b["completion_tokens"] += c_tok
        b["total_tokens"] += (p_tok + c_tok)
        b["tts_chars"] += chars
        b["stt_calls"] += stt
        b["images"] += imgs
        b["video_broll_sec"] = round(b["video_broll_sec"] + v_sec, 2)
        b["modal_render_sec"] = round(b["modal_render_sec"] + m_sec, 2)
        b["cash_cost_usd"] += cash_usd
        b["subscription_equiv_usd"] += sub_usd

        if model_key:
            mb = by_model.setdefault(model_key, {
                "key": model_key, "requests": 0, "prompt_tokens": 0, "completion_tokens": 0,
                "total_tokens": 0, "units": 0.0, "cash_cost_usd": 0.0, "subscription_equiv_usd": 0.0,
            })
            mb["requests"] += reqs
            mb["prompt_tokens"] += p_tok
            mb["completion_tokens"] += c_tok
            mb["total_tokens"] += (p_tok + c_tok)
            mb["units"] = round(mb["units"] + chars + stt + imgs + v_sec + m_sec, 2)
            mb["cash_cost_usd"] += cash_usd
            mb["subscription_equiv_usd"] += sub_usd

        db = daily_map.setdefault(day_k, {"day": day_k, "total_tokens": 0, "cash_cost_usd": 0.0, "subscription_equiv_usd": 0.0, "requests": 0})
        db["requests"] += reqs
        db["total_tokens"] += (p_tok + c_tok)
        db["cash_cost_usd"] += cash_usd
        db["subscription_equiv_usd"] += sub_usd

    # 1. Aggregate keybroker `requests` table (only successful/billable < 400 responses)
    where_sql = "WHERE status >= 200 AND status < 400 AND ts >= ?"
    params: list[Any] = [start_ts]
    if client_filter:
        where_sql += " AND client = ?"
        params.append(client_filter)

    rows = conn.execute(
        f"""
        SELECT client, route, kind, path, COALESCE(model, ''), CAST(ts / 3600 AS INT) * 3600 as hr_ts,
               COUNT(*), COALESCE(SUM(prompt_tokens), 0), COALESCE(SUM(completion_tokens), 0),
               COALESCE(SUM(chars), 0), COALESCE(SUM(req_bytes), 0), COALESCE(SUM(resp_bytes), 0)
        FROM requests
        {where_sql}
        GROUP BY client, route, kind, path, COALESCE(model, ''), hr_ts
        """,
        params,
    ).fetchall()

    for cid, route, kind, path, mdl, hr_ts, cnt, p_tok, c_tok, chars, req_b, resp_b in rows:
        if not cid or route == "/saver/mcp":
            continue
        day_k = _day_key(float(hr_ts or now_ts))
        p_tok = int(p_tok or 0)
        c_tok = int(c_tok or 0)
        chars = int(chars or 0)
        cnt = int(cnt or 0)

        if kind == "openai":
            # If historical rows had 0 tokens due to missing stream_options, estimate conservatively from bytes so historical analytics isn't blank
            if p_tok == 0 and c_tok == 0 and (req_b > 0 or resp_b > 0) and path.endswith(("/chat/completions", "/responses", "/messages")):
                p_tok = max(1, int(req_b // 6))
                c_tok = max(1, int(resp_b // 14))
            rate = llm_rates.get(f"{route}|{mdl}") or llm_rates.get(f"{route}|*")
            if rate:
                cost = (p_tok * float(rate["in"]) + c_tok * float(rate["out"])) / 1_000_000.0
                is_sub = bool(rate.get("sub"))
                m_lbl = f"{mdl or 'llm'} ({rate.get('provider', route)})"
                _add(cid, day_k, m_lbl, reqs=cnt, llm_reqs=cnt, p_tok=p_tok, c_tok=c_tok,
                     cash_usd=(0.0 if is_sub else cost), sub_usd=(cost if is_sub else 0.0))
            else:
                if mdl:
                    unpriced.add(f"{route}|{mdl}")
                _add(cid, day_k, f"{mdl or 'unknown'} ({route})", reqs=cnt, llm_reqs=cnt, p_tok=p_tok, c_tok=c_tok)
        elif kind == "elevenlabs":
            if path.startswith("/elevenlabs/v1/text-to-speech") or "/text-to-speech/" in path:
                eff_chars = chars if chars > 0 else max(10, int(req_b // 3))
                cost = (eff_chars / 1000.0) * float(ur.get("tts_per_1k_chars_usd", 0.045))
                _add(cid, day_k, "eleven_v4_turbo (Vibi TTS)", reqs=cnt, chars=eff_chars, cash_usd=cost)
        elif kind == "stt":
            cost = cnt * float(ur.get("stt_per_call_usd", 0.0004))
            _add(cid, day_k, f"{mdl or 'whisper-large-v3-turbo'} (OpenRouter STT)", reqs=cnt, stt=cnt, cash_usd=cost)
        elif route == "/grsai":
            if path.endswith("/nano-banana"):
                cost = cnt * float(ur.get("grsai_nano_banana_3_usd", 0.028))
                _add(cid, day_k, "nano-banana-3 (Grsai Image)", reqs=cnt, imgs=cnt, cash_usd=cost)
            elif path.endswith("/completions"):
                cost = cnt * float(ur.get("grsai_gpt_image_25_usd", 0.014))
                _add(cid, day_k, "gpt-image-2.5 (Grsai Image)", reqs=cnt, imgs=cnt, cash_usd=cost)
        elif route == "/lingsuan-image" and "/images/" in path:
            cost = cnt * float(ur.get("lingsuan_gpt_image_26_usd", 0.035))
            _add(cid, day_k, "gpt-image-2.6 (Lingsuan Image)", reqs=cnt, imgs=cnt, cash_usd=cost)

    # 2. Aggregate `external_events` table (Video brokers :8777..:8782, Modal render, Wan 3.0 B-roll)
    ext_where = "WHERE status < 400 AND ts >= ?"
    ext_params: list[Any] = [start_ts]
    if client_filter:
        ext_where += " AND client = ?"
        ext_params.append(client_filter)

    for row in conn.execute(
        f"""
        SELECT client, source, category, COALESCE(provider,''), COALESCE(model,''), ts,
               prompt_tokens, completion_tokens, chars, audio_sec, video_sec, render_sec, cost_usd
        FROM external_events
        {ext_where}
        """,
        ext_params,
    ):
        cid, src, cat, prov, mdl, ts_v, p_tok, c_tok, chars, a_sec, v_sec, r_sec, c_usd = row
        day_k = _day_key(float(ts_v or now_ts))
        is_sub = "unorouter" in prov.lower()
        m_lbl = f"{mdl or cat} ({prov or src})"
        _add(
            cid, day_k, m_lbl, reqs=1,
            llm_reqs=(1 if (p_tok or c_tok) else 0),
            p_tok=int(p_tok or 0), c_tok=int(c_tok or 0),
            chars=int(chars or 0),
            stt=(1 if cat == "video_asr" else 0),
            v_sec=float(v_sec or 0.0),
            m_sec=float(r_sec or 0.0),
            cash_usd=(0.0 if is_sub else float(c_usd or 0.0)),
            sub_usd=(float(c_usd or 0.0) if is_sub else 0.0),
        )

    # Finalize rounding & totals
    totals = _new_bucket("ALL")
    totals["label"] = "Весь флот Hermes"
    clients_out = []
    for cid, b in by_client.items():
        for k in ("requests", "llm_requests", "prompt_tokens", "completion_tokens", "total_tokens", "tts_chars", "stt_calls", "images"):
            totals[k] += b[k]
        totals["video_broll_sec"] = round(totals["video_broll_sec"] + b["video_broll_sec"], 2)
        totals["modal_render_sec"] = round(totals["modal_render_sec"] + b["modal_render_sec"], 2)
        totals["cash_cost_usd"] += b["cash_cost_usd"]
        totals["subscription_equiv_usd"] += b["subscription_equiv_usd"]

        b["cash_cost_rub"] = round(b["cash_cost_usd"] * fx, 2)
        b["cash_cost_usd"] = round(b["cash_cost_usd"], 4)
        b["subscription_equiv_usd"] = round(b["subscription_equiv_usd"], 4)
        clients_out.append(b)

    totals["cash_cost_rub"] = round(totals["cash_cost_usd"] * fx, 2)
    totals["cash_cost_usd"] = round(totals["cash_cost_usd"], 4)
    totals["subscription_equiv_usd"] = round(totals["subscription_equiv_usd"], 4)

    clients_out.sort(key=lambda x: (x["cash_cost_usd"] + x["subscription_equiv_usd"], x["total_tokens"]), reverse=True)
    models_out = []
    for mb in by_model.values():
        mb["cash_cost_rub"] = round(mb["cash_cost_usd"] * fx, 2)
        mb["cash_cost_usd"] = round(mb["cash_cost_usd"], 4)
        mb["subscription_equiv_usd"] = round(mb["subscription_equiv_usd"], 4)
        models_out.append(mb)
    models_out.sort(key=lambda x: (x["cash_cost_usd"] + x["subscription_equiv_usd"], x["total_tokens"]), reverse=True)

    daily_out = []
    for dk in sorted(daily_map.keys())[-14:]:
        d_item = daily_map[dk]
        d_item["cash_cost_rub"] = round(d_item["cash_cost_usd"] * fx, 2)
        d_item["cash_cost_usd"] = round(d_item["cash_cost_usd"], 4)
        d_item["subscription_equiv_usd"] = round(d_item["subscription_equiv_usd"], 4)
        daily_out.append(d_item)

    return {
        "ok": True,
        "period": period,
        "start_ts": int(start_ts),
        "generated_at": int(now_ts),
        "usd_to_rub": fx,
        "pricing_file": str(PRICING_PATH),
        "unpriced_models": sorted(unpriced),
        "totals": totals,
        "by_client": clients_out,
        "by_model": models_out[:25],
        "daily_series": daily_out,
    }
