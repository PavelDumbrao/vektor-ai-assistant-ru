#!/usr/bin/env python3
"""Executive Operations Ledger (SQLite) for Hermes business owner profiles.

Provides durable storage in ~/.hermes/ceo_ops/ops.db for:
1. Tasks & Delegations (`tasks`): project, assignee, due_date, expected_result,
   deal_stage (none | contract_sent | contract_signed | payment_received),
   clarify_needed, status (open | waiting | done | cancelled), source_ref.
2. Investors & Deals CRM (`investors`): name, contact, track_or_object, amount_rub,
   stage, objections, deal_terms, last_contact, next_contact_date, notes.
3. Meetings & Standups (`meetings`): meeting_date, title, participants,
   decisions, open_questions, summary.
4. Decisions Queue (`decisions`): title, impact_money_or_time, deadline,
   options, recommendation, one_line_question, status (open | resolved).

CLI usage (via execute_code):
  python3 ~/workspace/tools/ceo_ops.py summary
  python3 ~/workspace/tools/ceo_ops.py task-add --title "..." --project "Основной" --assignee "Исполнитель" --due "2026-12-15" --result "..."
  python3 ~/workspace/tools/ceo_ops.py task-list [--status open] [--assignee "..."] [--project "..."]
  python3 ~/workspace/tools/ceo_ops.py task-update --id 1 [--status done] [--deal-stage payment_received] [--note "..."]
  python3 ~/workspace/tools/ceo_ops.py investor-upsert --name "..." [--amount 10000000] [--object "Объект А"] [--stage "Переговоры"] [--next-contact "2026-12-16"]
  python3 ~/workspace/tools/ceo_ops.py investor-list [--due-soon]
  python3 ~/workspace/tools/ceo_ops.py meeting-add --title "..." --participants "..." --decisions "..."
  python3 ~/workspace/tools/ceo_ops.py decision-add --title "..." --impact "..." --deadline "..." --options "..." --recommendation "..." --question "..."
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sqlite3
from pathlib import Path

DB_DIR = Path(os.environ.get("HERMES_CEO_OPS_DIR") or os.path.expanduser("~/.hermes/ceo_ops"))
DB_PATH = DB_DIR / "ops.db"


def connect() -> sqlite3.Connection:
    DB_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    conn = sqlite3.connect(DB_PATH)
    os.chmod(DB_PATH, 0o600)
    conn.row_factory = sqlite3.Row
    conn.create_function("py_cf", 1, lambda s: s.casefold() if isinstance(s, str) else "")
    conn.executescript(
        """
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            project TEXT NOT NULL DEFAULT 'General',
            title TEXT NOT NULL,
            assignee TEXT NOT NULL DEFAULT '',
            due_date TEXT NOT NULL DEFAULT '',
            expected_result TEXT NOT NULL DEFAULT '',
            clarify_needed TEXT NOT NULL DEFAULT '',
            deal_stage TEXT NOT NULL DEFAULT 'none',
            status TEXT NOT NULL DEFAULT 'open',
            confirmation_fact TEXT NOT NULL DEFAULT '',
            source_ref TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS investors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            name TEXT NOT NULL UNIQUE,
            contact TEXT NOT NULL DEFAULT '',
            track_or_object TEXT NOT NULL DEFAULT '',
            amount_rub INTEGER NOT NULL DEFAULT 0,
            stage TEXT NOT NULL DEFAULT 'Лид',
            objections TEXT NOT NULL DEFAULT '',
            deal_terms TEXT NOT NULL DEFAULT '',
            last_contact TEXT NOT NULL DEFAULT '',
            next_contact_date TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS meetings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            meeting_date TEXT NOT NULL,
            title TEXT NOT NULL,
            participants TEXT NOT NULL DEFAULT '',
            decisions TEXT NOT NULL DEFAULT '',
            open_questions TEXT NOT NULL DEFAULT '',
            summary TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS decisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            title TEXT NOT NULL,
            impact_money_or_time TEXT NOT NULL DEFAULT '',
            deadline TEXT NOT NULL DEFAULT '',
            options TEXT NOT NULL DEFAULT '',
            recommendation TEXT NOT NULL DEFAULT '',
            one_line_question TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'open',
            resolution TEXT NOT NULL DEFAULT ''
        );
        """
    )
    return conn


def now_iso() -> str:
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=3))).strftime("%Y-%m-%d %H:%M")


def today_iso() -> str:
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=3))).strftime("%Y-%m-%d")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("summary")

    p_ta = sub.add_parser("task-add")
    p_ta.add_argument("--title", required=True)
    p_ta.add_argument("--project", default="General")
    p_ta.add_argument("--assignee", default="")
    p_ta.add_argument("--due", default="")
    p_ta.add_argument("--result", default="")
    p_ta.add_argument("--clarify", default="")
    p_ta.add_argument("--deal-stage", default="none", choices=["none", "contract_sent", "contract_signed", "payment_received"])
    p_ta.add_argument("--source", default="")

    p_tl = sub.add_parser("task-list")
    p_tl.add_argument("--status", default="open")
    p_tl.add_argument("--assignee", default="")
    p_tl.add_argument("--project", default="")

    p_tu = sub.add_parser("task-update")
    p_tu.add_argument("--id", type=int, required=True)
    p_tu.add_argument("--status", default="")
    p_tu.add_argument("--deal-stage", default="")
    p_tu.add_argument("--due", default="")
    p_tu.add_argument("--assignee", default="")
    p_tu.add_argument("--note", default="")

    p_iu = sub.add_parser("investor-upsert")
    p_iu.add_argument("--name", required=True)
    p_iu.add_argument("--contact", default="")
    p_iu.add_argument("--object", default="")
    p_iu.add_argument("--amount", type=int, default=0)
    p_iu.add_argument("--stage", default="")
    p_iu.add_argument("--objections", default="")
    p_iu.add_argument("--terms", default="")
    p_iu.add_argument("--last-contact", default="")
    p_iu.add_argument("--next-contact", default="")
    p_iu.add_argument("--notes", default="")

    p_il = sub.add_parser("investor-list")
    p_il.add_argument("--due-soon", action="store_true")

    p_ma = sub.add_parser("meeting-add")
    p_ma.add_argument("--date", default="")
    p_ma.add_argument("--title", required=True)
    p_ma.add_argument("--participants", default="")
    p_ma.add_argument("--decisions", default="")
    p_ma.add_argument("--questions", default="")
    p_ma.add_argument("--summary", default="")

    p_ml = sub.add_parser("meeting-list")
    p_ml.add_argument("--limit", type=int, default=5)

    p_da = sub.add_parser("decision-add")
    p_da.add_argument("--title", required=True)
    p_da.add_argument("--impact", default="")
    p_da.add_argument("--deadline", default="")
    p_da.add_argument("--options", default="")
    p_da.add_argument("--recommendation", default="")
    p_da.add_argument("--question", default="")

    p_du = sub.add_parser("decision-resolve")
    p_du.add_argument("--id", type=int, required=True)
    p_du.add_argument("--resolution", required=True)

    args = ap.parse_args()
    conn = connect()
    ts = now_iso()
    td = today_iso()

    if args.cmd == "summary":
        open_tasks = [dict(r) for r in conn.execute("SELECT * FROM tasks WHERE status IN ('open','waiting') ORDER BY CASE WHEN due_date='' THEN '9999' ELSE due_date END, id").fetchall()]
        overdue = [t for t in open_tasks if t["due_date"] and t["due_date"] < td]
        due_today = [t for t in open_tasks if t["due_date"] == td]
        investors = [dict(r) for r in conn.execute("SELECT * FROM investors ORDER BY CASE WHEN next_contact_date='' THEN '9999' ELSE next_contact_date END, id").fetchall()]
        decisions = [dict(r) for r in conn.execute("SELECT * FROM decisions WHERE status='open' ORDER BY CASE WHEN deadline='' THEN '9999' ELSE deadline END, id").fetchall()]
        meetings = [dict(r) for r in conn.execute("SELECT * FROM meetings ORDER BY id DESC LIMIT 3").fetchall()]
        out = {
            "today": td,
            "counts": {
                "open_tasks": len(open_tasks),
                "overdue_tasks": len(overdue),
                "due_today_tasks": len(due_today),
                "investors_total": len(investors),
                "open_decisions": len(decisions),
            },
            "overdue_tasks": overdue,
            "due_today_tasks": due_today,
            "open_tasks": open_tasks[:20],
            "open_decisions": decisions,
            "investors_next_contacts": [i for i in investors if i["next_contact_date"]][:10],
            "recent_meetings": meetings,
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return

    if args.cmd == "task-add":
        cur = conn.execute(
            """INSERT INTO tasks (created_at, updated_at, project, title, assignee, due_date, expected_result, clarify_needed, deal_stage, status, source_ref)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?)""",
            (ts, ts, args.project, args.title, args.assignee, args.due, args.result, args.clarify, args.deal_stage, args.source),
        )
        conn.commit()
        row = dict(conn.execute("SELECT * FROM tasks WHERE id=?", (cur.lastrowid,)).fetchone())
        print(json.dumps({"ok": True, "task": row}, ensure_ascii=False, indent=2))
        return

    if args.cmd == "task-list":
        sql = "SELECT * FROM tasks WHERE 1=1"
        params: list[object] = []
        if args.status and args.status != "all":
            sql += " AND status=?"
            params.append(args.status)
        if args.assignee:
            sql += " AND py_cf(assignee) LIKE ?"
            params.append(f"%{args.assignee.casefold()}%")
        if args.project:
            sql += " AND py_cf(project) LIKE ?"
            params.append(f"%{args.project.casefold()}%")
        sql += " ORDER BY CASE WHEN due_date='' THEN '9999' ELSE due_date END, id"
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return

    if args.cmd == "task-update":
        row = conn.execute("SELECT * FROM tasks WHERE id=?", (args.id,)).fetchone()
        if not row:
            raise SystemExit(f"Task #{args.id} not found")
        cur_d = dict(row)
        status = args.status or cur_d["status"]
        deal_stage = args.deal_stage or cur_d["deal_stage"]
        due = args.due or cur_d["due_date"]
        assignee = args.assignee or cur_d["assignee"]
        fact = (cur_d["confirmation_fact"] + ("\n" if cur_d["confirmation_fact"] and args.note else "") + args.note).strip()
        conn.execute(
            "UPDATE tasks SET updated_at=?, status=?, deal_stage=?, due_date=?, assignee=?, confirmation_fact=? WHERE id=?",
            (ts, status, deal_stage, due, assignee, fact, args.id),
        )
        conn.commit()
        updated = dict(conn.execute("SELECT * FROM tasks WHERE id=?", (args.id,)).fetchone())
        print(json.dumps({"ok": True, "task": updated}, ensure_ascii=False, indent=2))
        return

    if args.cmd == "investor-upsert":
        existing = conn.execute("SELECT * FROM investors WHERE py_cf(name)=py_cf(?)", (args.name,)).fetchone()
        if existing:
            d = dict(existing)
            conn.execute(
                """UPDATE investors SET updated_at=?, contact=?, track_or_object=?, amount_rub=?, stage=?, objections=?, deal_terms=?, last_contact=?, next_contact_date=?, notes=?
                   WHERE id=?""",
                (
                    ts,
                    args.contact or d["contact"],
                    args.object or d["track_or_object"],
                    args.amount if args.amount else d["amount_rub"],
                    args.stage or d["stage"],
                    args.objections or d["objections"],
                    args.terms or d["deal_terms"],
                    args.last_contact or d["last_contact"] or td,
                    args.next_contact or d["next_contact_date"],
                    (d["notes"] + ("\n" if d["notes"] and args.notes else "") + args.notes).strip(),
                    d["id"],
                ),
            )
            iid = d["id"]
        else:
            cur = conn.execute(
                """INSERT INTO investors (created_at, updated_at, name, contact, track_or_object, amount_rub, stage, objections, deal_terms, last_contact, next_contact_date, notes)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (ts, ts, args.name, args.contact, args.object, args.amount, args.stage or "Переговоры", args.objections, args.terms, args.last_contact or td, args.next_contact, args.notes),
            )
            iid = cur.lastrowid
        conn.commit()
        row = dict(conn.execute("SELECT * FROM investors WHERE id=?", (iid,)).fetchone())
        print(json.dumps({"ok": True, "investor": row}, ensure_ascii=False, indent=2))
        return

    if args.cmd == "investor-list":
        rows = [dict(r) for r in conn.execute("SELECT * FROM investors ORDER BY CASE WHEN next_contact_date='' THEN '9999' ELSE next_contact_date END, id").fetchall()]
        if args.due_soon:
            horizon = (dt.date.fromisoformat(td) + dt.timedelta(days=7)).isoformat()
            rows = [r for r in rows if r["next_contact_date"] and r["next_contact_date"] <= horizon]
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return

    if args.cmd == "meeting-add":
        cur = conn.execute(
            """INSERT INTO meetings (created_at, meeting_date, title, participants, decisions, open_questions, summary)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (ts, args.date or td, args.title, args.participants, args.decisions, args.questions, args.summary),
        )
        conn.commit()
        row = dict(conn.execute("SELECT * FROM meetings WHERE id=?", (cur.lastrowid,)).fetchone())
        print(json.dumps({"ok": True, "meeting": row}, ensure_ascii=False, indent=2))
        return

    if args.cmd == "meeting-list":
        rows = [dict(r) for r in conn.execute("SELECT * FROM meetings ORDER BY id DESC LIMIT ?", (args.limit,)).fetchall()]
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return

    if args.cmd == "decision-add":
        cur = conn.execute(
            """INSERT INTO decisions (created_at, updated_at, title, impact_money_or_time, deadline, options, recommendation, one_line_question, status)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open')""",
            (ts, ts, args.title, args.impact, args.deadline, args.options, args.recommendation, args.question),
        )
        conn.commit()
        row = dict(conn.execute("SELECT * FROM decisions WHERE id=?", (cur.lastrowid,)).fetchone())
        print(json.dumps({"ok": True, "decision": row}, ensure_ascii=False, indent=2))
        return

    if args.cmd == "decision-resolve":
        conn.execute("UPDATE decisions SET updated_at=?, status='resolved', resolution=? WHERE id=?", (ts, args.resolution, args.id))
        conn.commit()
        row = dict(conn.execute("SELECT * FROM decisions WHERE id=?", (args.id,)).fetchone())
        print(json.dumps({"ok": True, "decision": row}, ensure_ascii=False, indent=2))
        return


if __name__ == "__main__":
    main()
