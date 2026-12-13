from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .categories import (
    CATEGORIES_BUSINESS,
    CATEGORIES_PERSONAL,
    is_known_category,
    suggest,
)
from .statement_import import OperationType, StatementImportError, parse_statement_file

VALID_KINDS = {"expense", "income", "transfer"}
VALID_SPHERES = {"business", "personal"}
MAX_IMPORT_FILE_BYTES = 8 * 1024 * 1024
ALLOWED_EXTENSIONS = {".csv", ".tsv", ".txt", ".xlsx", ".pdf"}


def get_tz() -> ZoneInfo:
    tz_name = os.environ.get("FINANCE_CFO_TZ", "Europe/Moscow")
    try:
        return ZoneInfo(tz_name)
    except Exception:
        return ZoneInfo("Europe/Moscow")


def get_db_path() -> Path:
    env_db = os.environ.get("FINANCE_CFO_DB")
    if env_db:
        return Path(env_db).resolve()
    hermes_home = os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes"))
    return (Path(hermes_home) / "finance" / "ledger.db").resolve()


def init_db(db_path: Path | None = None) -> sqlite3.Connection:
    target_path = db_path or get_db_path()
    parent_dir = target_path.parent
    parent_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(parent_dir, 0o700)
    except OSError:
        pass

    file_exists = target_path.exists()
    if not file_exists:
        try:
            fd = os.open(str(target_path), os.O_CREAT | os.O_RDWR, 0o600)
            os.close(fd)
        except OSError:
            pass

    try:
        os.chmod(target_path, 0o600)
    except OSError:
        pass

    conn = sqlite3.connect(str(target_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")

    # Check migrations
    cur = conn.cursor()
    cur.execute("PRAGMA user_version;")
    version = cur.fetchone()[0]

    if version == 0:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            occurred_at TEXT NOT NULL,
            day TEXT NOT NULL,
            iso_week TEXT NOT NULL,
            kind TEXT NOT NULL,
            amount_minor INTEGER NOT NULL CHECK (amount_minor > 0),
            currency TEXT NOT NULL DEFAULT 'RUB',
            sphere TEXT NOT NULL,
            category TEXT NOT NULL,
            account TEXT,
            counterparty TEXT,
            note TEXT,
            source TEXT NOT NULL DEFAULT 'manual',
            import_batch_id INTEGER,
            fingerprint TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            deleted_at TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_transactions_day ON transactions(day);
        CREATE INDEX IF NOT EXISTS idx_transactions_iso_week ON transactions(iso_week);
        CREATE INDEX IF NOT EXISTS idx_transactions_sphere ON transactions(sphere);
        CREATE INDEX IF NOT EXISTS idx_transactions_category ON transactions(category);
        CREATE INDEX IF NOT EXISTS idx_transactions_deleted ON transactions(deleted_at);
        CREATE INDEX IF NOT EXISTS idx_transactions_fingerprint ON transactions(fingerprint);

        CREATE TABLE IF NOT EXISTS import_batches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            filename TEXT NOT NULL,
            created_at TEXT NOT NULL,
            status TEXT NOT NULL,
            rows_json TEXT NOT NULL,
            warnings_json TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS budgets (
            sphere TEXT NOT NULL,
            category TEXT NOT NULL,
            monthly_limit_minor INTEGER NOT NULL CHECK (monthly_limit_minor >= 0),
            PRIMARY KEY (sphere, category)
        );

        PRAGMA user_version = 2;
        """)
        conn.commit()
    elif version == 1:
        # Migration v1 -> v2: remove UNIQUE constraint from transactions.fingerprint
        with conn:
            conn.execute("PRAGMA foreign_keys=OFF;")
            conn.executescript("""
            ALTER TABLE transactions RENAME TO transactions_v1;

            CREATE TABLE transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                occurred_at TEXT NOT NULL,
                day TEXT NOT NULL,
                iso_week TEXT NOT NULL,
                kind TEXT NOT NULL,
                amount_minor INTEGER NOT NULL CHECK (amount_minor > 0),
                currency TEXT NOT NULL DEFAULT 'RUB',
                sphere TEXT NOT NULL,
                category TEXT NOT NULL,
                account TEXT,
                counterparty TEXT,
                note TEXT,
                source TEXT NOT NULL DEFAULT 'manual',
                import_batch_id INTEGER,
                fingerprint TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                deleted_at TEXT
            );

            INSERT INTO transactions (
                id, occurred_at, day, iso_week, kind, amount_minor, currency,
                sphere, category, account, counterparty, note, source,
                import_batch_id, fingerprint, created_at, updated_at, deleted_at
            ) SELECT
                id, occurred_at, day, iso_week, kind, amount_minor, currency,
                sphere, category, account, counterparty, note, source,
                import_batch_id, fingerprint, created_at, updated_at, deleted_at
            FROM transactions_v1;

            DROP TABLE transactions_v1;

            CREATE INDEX IF NOT EXISTS idx_transactions_day ON transactions(day);
            CREATE INDEX IF NOT EXISTS idx_transactions_iso_week ON transactions(iso_week);
            CREATE INDEX IF NOT EXISTS idx_transactions_sphere ON transactions(sphere);
            CREATE INDEX IF NOT EXISTS idx_transactions_category ON transactions(category);
            CREATE INDEX IF NOT EXISTS idx_transactions_deleted ON transactions(deleted_at);
            CREATE INDEX IF NOT EXISTS idx_transactions_fingerprint ON transactions(fingerprint);

            PRAGMA user_version = 2;
            """)
            conn.execute("PRAGMA foreign_keys=ON;")

    return conn


def parse_money(val: Any) -> int:
    """Parses amount in rubles to minor units (kopecks, integer > 0).
    Raises ValueError('invalid_amount') if value <= 0 or invalid."""
    if val is None:
        raise ValueError("invalid_amount")
    if isinstance(val, (int, float, Decimal)):
        try:
            d = Decimal(str(val))
        except (InvalidOperation, ValueError):
            raise ValueError("invalid_amount")
    elif isinstance(val, str):
        cleaned = val.strip().replace("\u00a0", "").replace(" ", "")
        if not cleaned:
            raise ValueError("invalid_amount")
        if "," in cleaned and "." in cleaned:
            cleaned = cleaned.replace(",", "")
        elif "," in cleaned:
            cleaned = cleaned.replace(",", ".")
        try:
            d = Decimal(cleaned)
        except (InvalidOperation, ValueError):
            raise ValueError("invalid_amount")
    else:
        raise ValueError("invalid_amount")

    minor = int((d * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if minor <= 0:
        raise ValueError("invalid_amount")
    return minor


def format_money(val: float | int | Decimal, currency: str = "RUB") -> str:
    sym = "₽" if currency == "RUB" else currency
    d = Decimal(str(val)).quantize(Decimal("0.01"))
    rendered = f"{d:,.2f}".replace(",", " ")
    if rendered.endswith(".00"):
        rendered = rendered[:-3]
    else:
        rendered = rendered.replace(".", ",")
    return f"{rendered} {sym}"


def make_fingerprint(
    day: str,
    kind: str,
    amount_minor: int,
    currency: str,
    counterparty: str | None,
    account: str | None,
) -> str:
    norm_day = (day or "").strip()
    norm_kind = (kind or "").strip().lower()
    norm_amount = str(amount_minor)
    norm_currency = (currency or "RUB").strip().upper()
    norm_counterparty = " ".join((counterparty or "").strip().lower().split())
    norm_account = " ".join((account or "").strip().lower().split())
    raw = f"{norm_day}|{norm_kind}|{norm_amount}|{norm_currency}|{norm_counterparty}|{norm_account}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def parse_date_or_now(raw: str | None, tz: ZoneInfo) -> tuple[datetime, str, str]:
    now = datetime.now(tz)
    if not raw:
        dt = now
    else:
        text = str(raw).strip()
        dt = None
        # Try ISO format
        try:
            normalized = text.replace("Z", "+00:00")
            parsed = datetime.fromisoformat(normalized)
            if parsed.tzinfo is None:
                dt = parsed.replace(tzinfo=tz)
            else:
                dt = parsed.astimezone(tz)
        except ValueError:
            pass

        if dt is None:
            for fmt in (
                "%Y-%m-%d %H:%M:%S",
                "%Y-%m-%d %H:%M",
                "%Y-%m-%d",
                "%d.%m.%Y %H:%M:%S",
                "%d.%m.%Y %H:%M",
                "%d.%m.%Y",
            ):
                try:
                    parsed = datetime.strptime(text, fmt)
                    if "%H" not in fmt:
                        parsed = parsed.replace(hour=now.hour, minute=now.minute, second=now.second)
                    dt = parsed.replace(tzinfo=tz)
                    break
                except ValueError:
                    continue

        if dt is None:
            raise ValueError(f"invalid_date: {raw}")

    day_str = dt.strftime("%Y-%m-%d")
    iso_year, iso_week_num, _ = dt.isocalendar()
    iso_week_str = f"{iso_year}-W{iso_week_num:02d}"
    return dt, day_str, iso_week_str


def row_to_dict(row: sqlite3.Row) -> dict:
    amount_minor = row["amount_minor"]
    return {
        "id": row["id"],
        "occurred_at": row["occurred_at"],
        "day": row["day"],
        "iso_week": row["iso_week"],
        "kind": row["kind"],
        "amount": round(amount_minor / 100, 2),
        "amount_minor": amount_minor,
        "currency": row["currency"],
        "sphere": row["sphere"],
        "category": row["category"],
        "account": row["account"],
        "counterparty": row["counterparty"],
        "note": row["note"],
        "source": row["source"],
        "import_batch_id": row["import_batch_id"],
        "fingerprint": row["fingerprint"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "deleted_at": row["deleted_at"],
    }


def add_transactions(
    items: list[dict],
    db_path: Path | None = None,
) -> dict:
    if not isinstance(items, list) or len(items) == 0 or len(items) > 50:
        return {
            "ok": False,
            "error": "invalid_items",
            "message": "Список items должен содержать от 1 до 50 операций",
        }

    tz = get_tz()
    conn = init_db(db_path)
    now_iso = datetime.now(tz).isoformat()

    added: list[dict] = []
    duplicates: list[dict] = []
    days_seen: set[str] = set()

    try:
        with conn:
            for item in items:
                # Validation
                kind = str(item.get("kind") or "").strip().lower()
                if kind not in VALID_KINDS:
                    return {
                        "ok": False,
                        "error": "invalid_kind",
                        "message": f"Некорректный kind '{kind}'. Допустимы: expense, income, transfer",
                    }

                sphere = str(item.get("sphere") or "").strip().lower()
                if sphere not in VALID_SPHERES:
                    return {
                        "ok": False,
                        "error": "invalid_sphere",
                        "message": f"Некорректная сфера '{sphere}'. Допустимы: business, personal",
                    }

                try:
                    amount_minor = parse_money(item.get("amount"))
                except ValueError:
                    return {
                        "ok": False,
                        "error": "invalid_amount",
                        "message": "Сумма должна быть положительным числом",
                    }

                try:
                    dt, day_str, iso_week_str = parse_date_or_now(item.get("date"), tz)
                except ValueError as exc:
                    return {"ok": False, "error": "invalid_date", "message": str(exc)}

                days_seen.add(day_str)
                currency = str(item.get("currency") or "RUB").strip().upper()
                category = str(item.get("category") or "Прочее").strip()
                account = item.get("account")
                counterparty = item.get("counterparty")
                note = item.get("note")
                source = str(item.get("source") or "manual").strip()
                skip_if_duplicate = bool(item.get("skip_if_duplicate", False))

                fp = make_fingerprint(day_str, kind, amount_minor, currency, counterparty, account)

                # Check existing active transactions with the same fingerprint
                existing_rows = conn.execute(
                    "SELECT id, day, kind, amount_minor, category, sphere FROM transactions WHERE fingerprint = ? AND deleted_at IS NULL ORDER BY id ASC",
                    (fp,),
                ).fetchall()
                similar_existing = [r["id"] for r in existing_rows]

                if skip_if_duplicate and similar_existing:
                    duplicates.append({
                        "id": similar_existing[0],
                        "similar_existing": similar_existing,
                        "fingerprint": fp,
                        "day": existing_rows[0]["day"],
                        "kind": existing_rows[0]["kind"],
                        "amount": round(existing_rows[0]["amount_minor"] / 100, 2),
                        "category": existing_rows[0]["category"],
                        "sphere": existing_rows[0]["sphere"],
                    })
                    continue

                new_cat = not is_known_category(sphere, category)

                cur = conn.execute(
                    """
                    INSERT INTO transactions (
                        occurred_at, day, iso_week, kind, amount_minor, currency,
                        sphere, category, account, counterparty, note, source,
                        import_batch_id, fingerprint, created_at, updated_at, deleted_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                    """,
                    (
                        dt.isoformat(),
                        day_str,
                        iso_week_str,
                        kind,
                        amount_minor,
                        currency,
                        sphere,
                        category,
                        account,
                        counterparty,
                        note,
                        source,
                        None,
                        fp,
                        now_iso,
                        now_iso,
                    ),
                )
                tx_id = cur.lastrowid
                added.append({
                    "id": tx_id,
                    "occurred_at": dt.isoformat(),
                    "day": day_str,
                    "kind": kind,
                    "amount": round(amount_minor / 100, 2),
                    "amount_minor": amount_minor,
                    "currency": currency,
                    "sphere": sphere,
                    "category": category,
                    "account": account,
                    "counterparty": counterparty,
                    "note": note,
                    "source": source,
                    "new_category": new_cat,
                    "similar_existing": similar_existing,
                })

            # Calculate day_totals for the day of operation (or today if none)
            target_day = next(iter(days_seen)) if days_seen else datetime.now(tz).strftime("%Y-%m-%d")
            day_rows = conn.execute(
                """
                SELECT kind, SUM(amount_minor) as total_minor
                FROM transactions
                WHERE day = ? AND deleted_at IS NULL AND kind IN ('expense', 'income')
                GROUP BY kind
                """,
                (target_day,),
            ).fetchall()

            day_totals = {"expense": 0.0, "income": 0.0}
            for row in day_rows:
                k = row["kind"]
                tot = round(row["total_minor"] / 100, 2)
                if k in day_totals:
                    day_totals[k] = tot

            return {
                "ok": True,
                "added": added,
                "duplicates": duplicates,
                "day_totals": day_totals,
            }
    finally:
        conn.close()


def import_statement(
    file_path: str,
    default_sphere: str | None = None,
    account: str | None = None,
    db_path: Path | None = None,
) -> dict:
    p = Path(file_path).resolve()
    if not p.is_file():
        return {"ok": False, "error": "file_not_found", "message": f"Файл не найден: {file_path}"}

    suffix = p.suffix.casefold()
    if suffix not in ALLOWED_EXTENSIONS:
        return {
            "ok": False,
            "error": "unsupported_file_type",
            "message": f"Неподдерживаемый тип файла '{suffix}'. Допустимы: CSV, TSV, XLSX, PDF",
        }

    try:
        file_size = p.stat().st_size
        if file_size > MAX_IMPORT_FILE_BYTES:
            return {"ok": False, "error": "file_too_large", "message": "Файл больше 8 МБ"}
        data = p.read_bytes()
    except Exception as exc:
        return {"ok": False, "error": "read_error", "message": str(exc)}

    tz = get_tz()
    try:
        parse_result = parse_statement_file(data, p.name, tz)
    except StatementImportError as exc:
        return {"ok": False, "error": "parse_error", "message": str(exc)}
    except Exception as exc:
        return {"ok": False, "error": "parse_error", "message": f"Ошибка разбора выписки: {exc}"}

    conn = init_db(db_path)
    try:
        rows_data: list[dict] = []
        now_iso = datetime.now(tz).isoformat()
        matched_tx_ids: set[int] = set()

        for idx, row in enumerate(parse_result.rows):
            day_str = row.occurred_at.strftime("%Y-%m-%d")
            iso_year, iso_week_num, _ = row.occurred_at.isocalendar()
            iso_week_str = f"{iso_year}-W{iso_week_num:02d}"
            kind = "income" if row.type == OperationType.INCOME else "expense"
            amount_minor = int((row.amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            currency = row.currency or "RUB"
            counterparty = row.merchant

            # Suggest category and sphere
            search_text = " ".join(filter(None, [row.merchant, row.note]))
            suggested_sph, suggested_cat, conf = suggest(search_text)
            chosen_sphere = default_sphere if (default_sphere and conf < 0.8) else suggested_sph

            fp = make_fingerprint(day_str, kind, amount_minor, currency, counterparty, account)

            # Check duplicate against existing transactions in DB
            # Use matched_tx_ids so multiple identical rows in a single batch can each match
            # a distinct existing transaction in DB, or be marked as new if no more existing match.
            existing_rows = conn.execute(
                "SELECT id FROM transactions WHERE fingerprint = ? AND deleted_at IS NULL ORDER BY id ASC",
                (fp,),
            ).fetchall()

            duplicate_of = None
            for er in existing_rows:
                eid = er["id"]
                if eid not in matched_tx_ids:
                    duplicate_of = eid
                    matched_tx_ids.add(eid)
                    break

            rows_data.append({
                "index": idx,
                "occurred_at": row.occurred_at.isoformat(),
                "date": day_str,
                "iso_week": iso_week_str,
                "kind": kind,
                "amount": float(row.amount),
                "amount_minor": amount_minor,
                "currency": currency,
                "counterparty": counterparty,
                "note": row.note,
                "account": account,
                "sphere": chosen_sphere,
                "category": suggested_cat,
                "suggested_sphere": suggested_sph,
                "suggested_category": suggested_cat,
                "confidence": conf,
                "duplicate_of": duplicate_of,
                "fingerprint": fp,
            })

        # Save to import_batches
        with conn:
            cur = conn.execute(
                """
                INSERT INTO import_batches (filename, created_at, status, rows_json, warnings_json)
                VALUES (?, ?, 'draft', ?, ?)
                """,
                (
                    p.name,
                    now_iso,
                    json.dumps(rows_data, ensure_ascii=False),
                    json.dumps(parse_result.warnings, ensure_ascii=False),
                ),
            )
            batch_id = cur.lastrowid

        total_expense = sum(r["amount"] for r in rows_data if r["kind"] == "expense")
        total_income = sum(r["amount"] for r in rows_data if r["kind"] == "income")
        dup_count = sum(1 for r in rows_data if r["duplicate_of"] is not None)

        totals = {
            "count": len(rows_data),
            "expense": round(total_expense, 2),
            "income": round(total_income, 2),
            "duplicates": dup_count,
        }

        return {
            "ok": True,
            "batch_id": batch_id,
            "rows": rows_data,
            "warnings": parse_result.warnings,
            "totals": totals,
        }
    finally:
        conn.close()


def confirm_import(
    batch_id: int,
    overrides: list[dict] | None = None,
    db_path: Path | None = None,
) -> dict:
    conn = init_db(db_path)
    try:
        row = conn.execute(
            "SELECT id, status, rows_json FROM import_batches WHERE id = ?",
            (batch_id,),
        ).fetchone()

        if not row:
            return {"ok": False, "error": "batch_not_found", "message": f"Пакет #{batch_id} не найден"}
        if row["status"] != "draft":
            return {
                "ok": False,
                "error": "invalid_status",
                "message": f"Пакет #{batch_id} уже имеет статус '{row['status']}'",
            }

        rows = json.loads(row["rows_json"])
        overrides_by_index: dict[int, dict] = {}
        if overrides:
            for ov in overrides:
                if isinstance(ov, dict) and "index" in ov:
                    overrides_by_index[int(ov["index"])] = ov

        tz = get_tz()
        now_iso = datetime.now(tz).isoformat()
        inserted_count = 0
        skipped_count = 0

        with conn:
            for r in rows:
                idx = r.get("index")
                ov = overrides_by_index.get(idx, {})

                if ov.get("skip"):
                    skipped_count += 1
                    continue
                if r.get("duplicate_of") is not None:
                    skipped_count += 1
                    continue

                sphere = ov.get("sphere") or r.get("sphere") or "personal"
                if sphere not in VALID_SPHERES:
                    sphere = "personal"
                category = ov.get("category") or r.get("category") or "Прочее"
                fp = r["fingerprint"]

                conn.execute(
                    """
                    INSERT INTO transactions (
                        occurred_at, day, iso_week, kind, amount_minor, currency,
                        sphere, category, account, counterparty, note, source,
                        import_batch_id, fingerprint, created_at, updated_at, deleted_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                    """,
                    (
                        r["occurred_at"],
                        r["date"],
                        r["iso_week"],
                        r["kind"],
                        r["amount_minor"],
                        r["currency"],
                        sphere,
                        category,
                        r.get("account"),
                        r.get("counterparty"),
                        r.get("note"),
                        "statement",
                        batch_id,
                        fp,
                        now_iso,
                        now_iso,
                    ),
                )
                inserted_count += 1

            conn.execute(
                "UPDATE import_batches SET status = 'confirmed' WHERE id = ?",
                (batch_id,),
            )

        return {
            "ok": True,
            "batch_id": batch_id,
            "status": "confirmed",
            "inserted_count": inserted_count,
            "skipped_count": skipped_count,
        }
    finally:
        conn.close()


def discard_import(batch_id: int, db_path: Path | None = None) -> dict:
    conn = init_db(db_path)
    try:
        row = conn.execute(
            "SELECT id, status FROM import_batches WHERE id = ?",
            (batch_id,),
        ).fetchone()
        if not row:
            return {"ok": False, "error": "batch_not_found", "message": f"Пакет #{batch_id} не найден"}

        with conn:
            conn.execute(
                "UPDATE import_batches SET status = 'discarded' WHERE id = ?",
                (batch_id,),
            )

        return {"ok": True, "batch_id": batch_id, "status": "discarded"}
    finally:
        conn.close()


def get_report(
    period: str,
    date_str: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    sphere: str = "all",
    db_path: Path | None = None,
) -> dict:
    tz = get_tz()
    now = datetime.now(tz)

    if date_str:
        try:
            base_date = date.fromisoformat(str(date_str).strip()[:10])
        except ValueError:
            return {"ok": False, "error": "invalid_date", "message": "Некорректная дата (ожидается YYYY-MM-DD)"}
    else:
        base_date = now.date()

    if period == "day":
        start_date = base_date
        end_date = base_date
        prev_start = base_date - timedelta(days=1)
        prev_end = base_date - timedelta(days=1)
        period_title = f"день ({start_date.strftime('%d.%m.%Y')})"
    elif period == "week":
        # ISO week: Monday to Sunday
        start_date = base_date - timedelta(days=base_date.weekday())
        end_date = start_date + timedelta(days=6)
        prev_start = start_date - timedelta(days=7)
        prev_end = end_date - timedelta(days=7)
        period_title = f"неделю ({start_date.strftime('%d.%m')} – {end_date.strftime('%d.%m.%Y')})"
    elif period == "month":
        start_date = date(base_date.year, base_date.month, 1)
        # Next month start minus 1 day
        if base_date.month == 12:
            next_m = date(base_date.year + 1, 1, 1)
        else:
            next_m = date(base_date.year, base_date.month + 1, 1)
        end_date = next_m - timedelta(days=1)

        # Previous month
        if base_date.month == 1:
            prev_m_start = date(base_date.year - 1, 12, 1)
        else:
            prev_m_start = date(base_date.year, base_date.month - 1, 1)
        prev_start = prev_m_start
        prev_end = start_date - timedelta(days=1)
        period_title = f"месяц ({start_date.strftime('%m.%Y')})"
    elif period == "custom":
        if not date_from or not date_to:
            return {
                "ok": False,
                "error": "missing_dates",
                "message": "Для custom периода требуются date_from и date_to",
            }
        try:
            start_date = date.fromisoformat(str(date_from).strip()[:10])
            end_date = date.fromisoformat(str(date_to).strip()[:10])
        except ValueError:
            return {"ok": False, "error": "invalid_date", "message": "Некорректные даты периода"}

        if start_date > end_date:
            start_date, end_date = end_date, start_date
        duration = (end_date - start_date).days + 1
        prev_end = start_date - timedelta(days=1)
        prev_start = prev_end - timedelta(days=duration - 1)
        period_title = f"период ({start_date.strftime('%d.%m.%Y')} – {end_date.strftime('%d.%m.%Y')})"
    else:
        return {
            "ok": False,
            "error": "invalid_period",
            "message": f"Некорректный период '{period}'. Допустимы: day, week, month, custom",
        }

    s_cur = start_date.strftime("%Y-%m-%d")
    e_cur = end_date.strftime("%Y-%m-%d")
    s_prev = prev_start.strftime("%Y-%m-%d")
    e_prev = prev_end.strftime("%Y-%m-%d")

    conn = init_db(db_path)
    try:
        # Aggregates for current period by sphere and kind (exclude transfers!)
        rows_cur = conn.execute(
            """
            SELECT sphere, kind, SUM(amount_minor) as total_minor, COUNT(*) as cnt
            FROM transactions
            WHERE day >= ? AND day <= ? AND deleted_at IS NULL AND kind IN ('expense', 'income')
            GROUP BY sphere, kind
            """,
            (s_cur, e_cur),
        ).fetchall()

        spheres_data: dict[str, dict[str, float]] = {
            "personal": {"income": 0.0, "expense": 0.0, "net": 0.0},
            "business": {"income": 0.0, "expense": 0.0, "net": 0.0},
        }

        for r in rows_cur:
            sph = r["sphere"]
            kd = r["kind"]
            tot = round(r["total_minor"] / 100, 2)
            if sph in spheres_data:
                spheres_data[sph][kd] = tot

        for sph in ("personal", "business"):
            spheres_data[sph]["net"] = round(spheres_data[sph]["income"] - spheres_data[sph]["expense"], 2)

        total_income = round(spheres_data["personal"]["income"] + spheres_data["business"]["income"], 2)
        total_expense = round(spheres_data["personal"]["expense"] + spheres_data["business"]["expense"], 2)
        total_net = round(total_income - total_expense, 2)

        totals = {
            "income": total_income,
            "expense": total_expense,
            "net": total_net,
        }

        # Aggregates for previous period
        rows_prev = conn.execute(
            """
            SELECT sphere, kind, SUM(amount_minor) as total_minor
            FROM transactions
            WHERE day >= ? AND day <= ? AND deleted_at IS NULL AND kind IN ('expense', 'income')
            GROUP BY sphere, kind
            """,
            (s_prev, e_prev),
        ).fetchall()

        prev_spheres: dict[str, dict[str, float]] = {
            "personal": {"income": 0.0, "expense": 0.0, "net": 0.0},
            "business": {"income": 0.0, "expense": 0.0, "net": 0.0},
        }
        for r in rows_prev:
            sph = r["sphere"]
            kd = r["kind"]
            tot = round(r["total_minor"] / 100, 2)
            if sph in prev_spheres:
                prev_spheres[sph][kd] = tot

        for sph in ("personal", "business"):
            prev_spheres[sph]["net"] = round(prev_spheres[sph]["income"] - prev_spheres[sph]["expense"], 2)

        prev_total_income = round(prev_spheres["personal"]["income"] + prev_spheres["business"]["income"], 2)
        prev_total_expense = round(prev_spheres["personal"]["expense"] + prev_spheres["business"]["expense"], 2)
        prev_total_net = round(prev_total_income - prev_total_expense, 2)

        # Comparison based on selected sphere filter
        if sphere in ("business", "personal"):
            cur_exp = spheres_data[sphere]["expense"]
            cur_inc = spheres_data[sphere]["income"]
            cur_nt = spheres_data[sphere]["net"]
            prv_exp = prev_spheres[sphere]["expense"]
            prv_inc = prev_spheres[sphere]["income"]
            prv_nt = prev_spheres[sphere]["net"]
        else:
            cur_exp = total_expense
            cur_inc = total_income
            cur_nt = total_net
            prv_exp = prev_total_expense
            prv_inc = prev_total_income
            prv_nt = prev_total_net

        delta_exp = round(cur_exp - prv_exp, 2)
        pct_exp = round((delta_exp / prv_exp) * 100, 1) if prv_exp > 0 else None

        delta_inc = round(cur_inc - prv_inc, 2)
        pct_inc = round((delta_inc / prv_inc) * 100, 1) if prv_inc > 0 else None

        delta_nt = round(cur_nt - prv_nt, 2)
        pct_nt = round((delta_nt / abs(prv_nt)) * 100, 1) if prv_nt != 0 else None

        comparison = {
            "previous_period": {"start": s_prev, "end": e_prev},
            "expense": {"current": cur_exp, "previous": prv_exp, "delta": delta_exp, "percent": pct_exp},
            "income": {"current": cur_inc, "previous": prv_inc, "delta": delta_inc, "percent": pct_inc},
            "net": {"current": cur_nt, "previous": prv_nt, "delta": delta_nt, "percent": pct_nt},
        }

        # Expense category breakdown
        cat_filter_sql = ""
        cat_params: list[Any] = [s_cur, e_cur]
        if sphere in ("business", "personal"):
            cat_filter_sql = " AND sphere = ?"
            cat_params.append(sphere)

        cat_rows = conn.execute(
            f"""
            SELECT category, sphere, SUM(amount_minor) as total_minor, COUNT(*) as cnt
            FROM transactions
            WHERE day >= ? AND day <= ? AND deleted_at IS NULL AND kind = 'expense' {cat_filter_sql}
            GROUP BY category, sphere
            ORDER BY total_minor DESC
            """,
            cat_params,
        ).fetchall()

        by_category: list[dict] = []
        base_cat_expense = cur_exp if cur_exp > 0 else total_expense
        for r in cat_rows:
            amt = round(r["total_minor"] / 100, 2)
            share = round((amt / base_cat_expense) * 100, 1) if base_cat_expense > 0 else 0.0
            by_category.append({
                "category": r["category"],
                "sphere": r["sphere"],
                "amount": amt,
                "count": r["cnt"],
                "share_percent": share,
            })

        # Top 5 largest expenses
        top_rows = conn.execute(
            f"""
            SELECT id, day, occurred_at, category, sphere, amount_minor, counterparty, note
            FROM transactions
            WHERE day >= ? AND day <= ? AND deleted_at IS NULL AND kind = 'expense' {cat_filter_sql}
            ORDER BY amount_minor DESC
            LIMIT 5
            """,
            cat_params,
        ).fetchall()

        top_expenses: list[dict] = []
        for r in top_rows:
            top_expenses.append({
                "id": r["id"],
                "day": r["day"],
                "amount": round(r["amount_minor"] / 100, 2),
                "category": r["category"],
                "sphere": r["sphere"],
                "counterparty": r["counterparty"],
                "note": r["note"],
            })

        # Breakdown by days for week / month
        by_days: list[dict] = []
        if period in ("week", "month"):
            days_query = conn.execute(
                f"""
                SELECT day, kind, SUM(amount_minor) as total_minor
                FROM transactions
                WHERE day >= ? AND day <= ? AND deleted_at IS NULL AND kind IN ('expense', 'income') {cat_filter_sql}
                GROUP BY day, kind
                ORDER BY day
                """,
                cat_params,
            ).fetchall()

            day_map: dict[str, dict[str, float]] = {}
            for r in days_query:
                d = r["day"]
                if d not in day_map:
                    day_map[d] = {"expense": 0.0, "income": 0.0}
                day_map[d][r["kind"]] = round(r["total_minor"] / 100, 2)

            # Generate continuous list of days in period
            curr_d = start_date
            while curr_d <= end_date:
                d_str = curr_d.strftime("%Y-%m-%d")
                val = day_map.get(d_str, {"expense": 0.0, "income": 0.0})
                by_days.append({
                    "day": d_str,
                    "expense": val["expense"],
                    "income": val["income"],
                })
                curr_d += timedelta(days=1)

        # Budgets for month
        budgets_report: list[dict] = []
        if period == "month":
            b_filter = ""
            b_params: list[Any] = []
            if sphere in ("business", "personal"):
                b_filter = " WHERE sphere = ?"
                b_params.append(sphere)

            b_rows = conn.execute(
                f"SELECT sphere, category, monthly_limit_minor FROM budgets {b_filter} ORDER BY sphere, category",
                b_params,
            ).fetchall()

            for b in b_rows:
                b_sph = b["sphere"]
                b_cat = b["category"]
                b_limit_minor = b["monthly_limit_minor"]

                spent_row = conn.execute(
                    """
                    SELECT SUM(amount_minor) as total_minor
                    FROM transactions
                    WHERE day >= ? AND day <= ? AND sphere = ? AND category = ?
                      AND kind = 'expense' AND deleted_at IS NULL
                    """,
                    (s_cur, e_cur, b_sph, b_cat),
                ).fetchone()

                spent_minor = spent_row["total_minor"] or 0
                b_limit = round(b_limit_minor / 100, 2)
                b_spent = round(spent_minor / 100, 2)
                b_rem = round(b_limit - b_spent, 2)
                b_pct = round((b_spent / b_limit) * 100, 1) if b_limit > 0 else 0.0

                budgets_report.append({
                    "sphere": b_sph,
                    "category": b_cat,
                    "limit": b_limit,
                    "spent": b_spent,
                    "remaining": b_rem,
                    "percent": b_pct,
                    "over": b_rem < 0,
                })

        # Generate Russian compact summary text
        text_lines: list[str] = [
            f"📊 Финансовый отчёт за {period_title}",
            f"Границы: {s_cur} – {e_cur}",
        ]
        if sphere != "all":
            text_lines.append(f"Сфера: {sphere}")

        text_lines.extend([
            f"• Доходы: {format_money(cur_inc)}",
            f"• Расходы: {format_money(cur_exp)}",
            f"• Сальдо: {format_money(cur_nt)}",
        ])

        if sphere == "all":
            text_lines.extend([
                "",
                f"🏢 Бизнес: Доход {format_money(spheres_data['business']['income'])}, Расход {format_money(spheres_data['business']['expense'])}, Сальдо {format_money(spheres_data['business']['net'])}",
                f"👤 Личное: Доход {format_money(spheres_data['personal']['income'])}, Расход {format_money(spheres_data['personal']['expense'])}, Сальдо {format_money(spheres_data['personal']['net'])}",
            ])

        if pct_exp is not None:
            exp_cmp_str = f"{'+' if delta_exp >= 0 else ''}{format_money(delta_exp)} ({'+' if pct_exp >= 0 else ''}{pct_exp}%)"
        else:
            exp_cmp_str = f"{'+' if delta_exp >= 0 else ''}{format_money(delta_exp)} (прошлый период: нет данных)"

        if pct_inc is not None:
            inc_cmp_str = f"{'+' if delta_inc >= 0 else ''}{format_money(delta_inc)} ({'+' if pct_inc >= 0 else ''}{pct_inc}%)"
        else:
            inc_cmp_str = f"{'+' if delta_inc >= 0 else ''}{format_money(delta_inc)} (прошлый период: нет данных)"

        text_lines.extend([
            "",
            "Сравнение с прошлым периодом:",
            f"• Расходы: {exp_cmp_str}",
            f"• Доходы: {inc_cmp_str}",
        ])

        if by_category:
            text_lines.append("\nТоп категорий расходов:")
            for item in by_category[:5]:
                text_lines.append(f"• {item['category']}: {format_money(item['amount'])} ({item['share_percent']}%)")

        if top_expenses:
            text_lines.append("\nКрупнейшие траты:")
            for item in top_expenses[:3]:
                desc = item['counterparty'] or item['category']
                text_lines.append(f"• {desc}: {format_money(item['amount'])} ({item['day']})")

        if budgets_report:
            text_lines.append("\nБюджеты:")
            for b in budgets_report:
                status = "⚠️ ПЕРЕРАСХОД" if b['over'] else f"остаток {format_money(b['remaining'])}"
                text_lines.append(f"• {b['category']}: {format_money(b['spent'])} из {format_money(b['limit'])} ({b['percent']}%, {status})")

        text_summary = "\n".join(text_lines)

        return {
            "ok": True,
            "period": period,
            "period_start": s_cur,
            "period_end": e_cur,
            "previous_period_start": s_prev,
            "previous_period_end": e_prev,
            "spheres": spheres_data,
            "totals": totals,
            "comparison": comparison,
            "by_category": by_category,
            "top_expenses": top_expenses,
            "by_days": by_days,
            "budgets": budgets_report,
            "text": text_summary,
        }
    finally:
        conn.close()


def list_transactions(
    date_from: str | None = None,
    date_to: str | None = None,
    sphere: str | None = None,
    category: str | None = None,
    kind: str | None = None,
    query: str | None = None,
    limit: int = 50,
    db_path: Path | None = None,
) -> dict:
    conn = init_db(db_path)
    try:
        where_clauses = ["deleted_at IS NULL"]
        params: list[Any] = []

        if date_from:
            where_clauses.append("day >= ?")
            params.append(str(date_from).strip())
        if date_to:
            where_clauses.append("day <= ?")
            params.append(str(date_to).strip())
        if sphere:
            where_clauses.append("sphere = ?")
            params.append(str(sphere).strip())
        if category:
            where_clauses.append("category = ?")
            params.append(str(category).strip())
        if kind:
            where_clauses.append("kind = ?")
            params.append(str(kind).strip().lower())
        if query:
            q = f"%{str(query).strip()}%"
            where_clauses.append("(counterparty LIKE ? OR note LIKE ? OR category LIKE ?)")
            params.extend([q, q, q])

        lim = max(1, min(int(limit), 100))
        params.append(lim)

        sql = f"""
            SELECT * FROM transactions
            WHERE {" AND ".join(where_clauses)}
            ORDER BY occurred_at DESC, id DESC
            LIMIT ?
        """

        rows = conn.execute(sql, params).fetchall()
        items = [row_to_dict(r) for r in rows]
        return {"ok": True, "count": len(items), "items": items}
    finally:
        conn.close()


def update_transaction(
    tx_id: int,
    fields: dict,
    db_path: Path | None = None,
) -> dict:
    conn = init_db(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM transactions WHERE id = ? AND deleted_at IS NULL",
            (tx_id,),
        ).fetchone()

        if not row:
            return {"ok": False, "error": "not_found", "message": f"Операция #{tx_id} не найдена"}

        current = dict(row)
        tz = get_tz()

        if "amount" in fields:
            try:
                current["amount_minor"] = parse_money(fields["amount"])
            except ValueError:
                return {"ok": False, "error": "invalid_amount", "message": "Сумма должна быть положительной"}

        if "kind" in fields:
            k = str(fields["kind"]).strip().lower()
            if k not in VALID_KINDS:
                return {"ok": False, "error": "invalid_kind", "message": "Недопустимый kind"}
            current["kind"] = k

        if "sphere" in fields:
            s = str(fields["sphere"]).strip().lower()
            if s not in VALID_SPHERES:
                return {"ok": False, "error": "invalid_sphere", "message": "Недопустимая сфера"}
            current["sphere"] = s

        if "category" in fields:
            current["category"] = str(fields["category"]).strip()

        if "date" in fields:
            try:
                dt, day_str, iso_week_str = parse_date_or_now(fields["date"], tz)
                current["occurred_at"] = dt.isoformat()
                current["day"] = day_str
                current["iso_week"] = iso_week_str
            except ValueError as exc:
                return {"ok": False, "error": "invalid_date", "message": str(exc)}

        if "account" in fields:
            current["account"] = fields["account"]
        if "counterparty" in fields:
            current["counterparty"] = fields["counterparty"]
        if "note" in fields:
            current["note"] = fields["note"]

        new_fp = make_fingerprint(
            current["day"],
            current["kind"],
            current["amount_minor"],
            current["currency"],
            current["counterparty"],
            current["account"],
        )

        now_iso = datetime.now(tz).isoformat()
        with conn:
            conn.execute(
                """
                UPDATE transactions SET
                    occurred_at = ?,
                    day = ?,
                    iso_week = ?,
                    kind = ?,
                    amount_minor = ?,
                    currency = ?,
                    sphere = ?,
                    category = ?,
                    account = ?,
                    counterparty = ?,
                    note = ?,
                    fingerprint = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    current["occurred_at"],
                    current["day"],
                    current["iso_week"],
                    current["kind"],
                    current["amount_minor"],
                    current["currency"],
                    current["sphere"],
                    current["category"],
                    current["account"],
                    current["counterparty"],
                    current["note"],
                    new_fp,
                    now_iso,
                    tx_id,
                ),
            )

        updated_row = conn.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
        return {"ok": True, "transaction": row_to_dict(updated_row)}
    finally:
        conn.close()


def delete_transaction(tx_id: int, db_path: Path | None = None) -> dict:
    conn = init_db(db_path)
    try:
        row = conn.execute(
            "SELECT id FROM transactions WHERE id = ? AND deleted_at IS NULL",
            (tx_id,),
        ).fetchone()

        if not row:
            return {"ok": False, "error": "not_found", "message": f"Операция #{tx_id} не найдена"}

        tz = get_tz()
        now_iso = datetime.now(tz).isoformat()

        with conn:
            conn.execute(
                "UPDATE transactions SET deleted_at = ?, updated_at = ? WHERE id = ?",
                (now_iso, now_iso, tx_id),
            )

        return {"ok": True, "id": tx_id, "deleted": True}
    finally:
        conn.close()


def set_budget(
    sphere: str,
    category: str,
    monthly_limit: Any,
    db_path: Path | None = None,
) -> dict:
    sph = str(sphere or "").strip().lower()
    if sph not in VALID_SPHERES:
        return {"ok": False, "error": "invalid_sphere", "message": "Сфера должна быть business или personal"}

    cat = str(category or "").strip()
    if not cat:
        return {"ok": False, "error": "invalid_category", "message": "Категория не может быть пустой"}

    # If limit is 0 or parsed minor is 0 -> delete
    is_zero = False
    if monthly_limit == 0 or monthly_limit == "0" or monthly_limit == 0.0:
        is_zero = True
    else:
        try:
            limit_minor = parse_money(monthly_limit)
        except ValueError:
            # Check if it was 0 with formatting
            cleaned = str(monthly_limit).replace(" ", "").replace(",", ".")
            try:
                if Decimal(cleaned) == 0:
                    is_zero = True
                else:
                    return {"ok": False, "error": "invalid_amount", "message": "Некорректная сумма лимита"}
            except Exception:
                return {"ok": False, "error": "invalid_amount", "message": "Некорректная сумма лимита"}

    conn = init_db(db_path)
    try:
        with conn:
            if is_zero:
                conn.execute("DELETE FROM budgets WHERE sphere = ? AND category = ?", (sph, cat))
                return {"ok": True, "sphere": sph, "category": cat, "deleted": True}

            conn.execute(
                """
                INSERT INTO budgets (sphere, category, monthly_limit_minor)
                VALUES (?, ?, ?)
                ON CONFLICT(sphere, category) DO UPDATE SET monthly_limit_minor = excluded.monthly_limit_minor
                """,
                (sph, cat, limit_minor),
            )

        return {
            "ok": True,
            "sphere": sph,
            "category": cat,
            "monthly_limit": round(limit_minor / 100, 2),
            "monthly_limit_minor": limit_minor,
        }
    finally:
        conn.close()


def get_categories(db_path: Path | None = None) -> dict:
    conn = init_db(db_path)
    try:
        rows = conn.execute(
            """
            SELECT DISTINCT sphere, category
            FROM transactions
            WHERE deleted_at IS NULL
            ORDER BY sphere, category
            """
        ).fetchall()

        used_personal: set[str] = set()
        used_business: set[str] = set()
        for r in rows:
            sph = r["sphere"]
            cat = r["category"]
            if sph == "personal":
                used_personal.add(cat)
            elif sph == "business":
                used_business.add(cat)

        return {
            "ok": True,
            "categories": {
                "personal": CATEGORIES_PERSONAL,
                "business": CATEGORIES_BUSINESS,
            },
            "used": {
                "personal": sorted(used_personal),
                "business": sorted(used_business),
            },
        }
    finally:
        conn.close()
