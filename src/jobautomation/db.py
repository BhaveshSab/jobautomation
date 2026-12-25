"""SQLite storage: leads + small key/value ledger (Hunter credits, run stats)."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS leads (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  company TEXT NOT NULL DEFAULT '',
  domain TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL DEFAULT '',
  source_url TEXT NOT NULL DEFAULT '',
  role TEXT NOT NULL DEFAULT '',
  remote INTEGER NOT NULL DEFAULT 0,
  stipend_signal INTEGER NOT NULL DEFAULT 0,
  unpaid_signal INTEGER NOT NULL DEFAULT 0,
  intern INTEGER NOT NULL DEFAULT 0,
  funded INTEGER NOT NULL DEFAULT 0,
  funding_summary TEXT NOT NULL DEFAULT '',
  stack_hits TEXT NOT NULL DEFAULT '',
  contact_name TEXT NOT NULL DEFAULT '',
  contact_first TEXT NOT NULL DEFAULT '',
  contact_last TEXT NOT NULL DEFAULT '',
  contact_role TEXT NOT NULL DEFAULT '',
  contact_email TEXT NOT NULL DEFAULT '',
  verify_status TEXT NOT NULL DEFAULT 'unknown',
  verify_detail TEXT NOT NULL DEFAULT '',
  score INTEGER NOT NULL DEFAULT 0,
  raw_text TEXT NOT NULL DEFAULT '',
  pub_date TEXT NOT NULL DEFAULT '',
  fit TEXT NOT NULL DEFAULT '',
  subject TEXT NOT NULL DEFAULT '',
  body TEXT NOT NULL DEFAULT '',
  matched_project TEXT NOT NULL DEFAULT '',
  resume_track TEXT NOT NULL DEFAULT '',
  one_line_hook TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'discovered',
  followup_stage INTEGER NOT NULL DEFAULT 0,
  sent_at TEXT NOT NULL DEFAULT '',
  last_error TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_leads_domain_email ON leads(domain, contact_email);
CREATE INDEX IF NOT EXISTS ix_leads_status ON leads(status);
CREATE INDEX IF NOT EXISTS ix_leads_domain ON leads(domain);

CREATE TABLE IF NOT EXISTS kv (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS followups (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  lead_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
  stage INTEGER NOT NULL,
  subject TEXT NOT NULL,
  body TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending_approval',
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  sent_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_followups_status ON followups(status);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def month_key() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


class Database:
    def __init__(self, path: str):
        self.path = str(Path(path).expanduser())
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self):
        self.conn.close()

    # ---------- leads ----------
    def lead_exists(self, domain: str, email: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM leads WHERE domain = ? AND contact_email = ? LIMIT 1",
            (domain or "", email or ""),
        ).fetchone()
        return row is not None

    def domain_seen(self, domain: str) -> bool:
        if not domain:
            return False
        row = self.conn.execute(
            "SELECT 1 FROM leads WHERE domain = ? LIMIT 1", (domain,)).fetchone()
        return row is not None

    def insert_lead(self, lead) -> Optional[int]:
        row = lead.to_row()
        row.pop("id", None)
        cols = ", ".join(row)
        placeholders = ", ".join(["?"] * len(row))
        try:
            cur = self.conn.execute(
                f"INSERT INTO leads ({cols}) VALUES ({placeholders})", list(row.values()))
            self.conn.commit()
            return int(cur.lastrowid)
        except sqlite3.IntegrityError:
            return None

    def get_lead(self, lead_id: int):
        return self.conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()

    def list_leads(self, status: str | None = None, limit: int = 100):
        if status:
            return self.conn.execute(
                "SELECT * FROM leads WHERE status = ? ORDER BY score DESC, id DESC LIMIT ?",
                (status, limit)).fetchall()
        return self.conn.execute(
            "SELECT * FROM leads ORDER BY id DESC LIMIT ?", (limit,)).fetchall()

    def update_lead(self, lead_id: int, **fields):
        if not fields:
            return
        fields["updated_at"] = utcnow()
        sets = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(f"UPDATE leads SET {sets} WHERE id = ?", [*fields.values(), lead_id])
        self.conn.commit()

    def mark_replied_by_email(self, email: str) -> int:
        cur = self.conn.execute(
            "UPDATE leads SET status='replied', updated_at=? WHERE contact_email = ? AND status='sent'",
            (utcnow(), email))
        self.conn.commit()
        return cur.rowcount

    def counts_by_status(self) -> dict[str, int]:
        rows = self.conn.execute("SELECT status, COUNT(*) c FROM leads GROUP BY status").fetchall()
        return {r["status"]: r["c"] for r in rows}

    def drafts_made_today(self) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) c FROM leads WHERE date(created_at) = date('now') AND "
            "status IN ('pending_approval','approved','sent','gmail_draft','skipped') AND subject != ''",
        ).fetchone()
        return int(row["c"])

    def sends_made_today(self) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) c FROM leads WHERE date(sent_at) = date('now') AND status IN ('sent','gmail_draft')",
        ).fetchone()
        return int(row["c"])


    # ---------- followups ----------
    def insert_followup(self, lead_id: int, stage: int, subject: str, body: str) -> int:
        cur = self.conn.execute(
            "INSERT INTO followups(lead_id, stage, subject, body) VALUES (?,?,?,?)",
            (lead_id, stage, subject, body))
        self.conn.commit()
        return int(cur.lastrowid)

    def pending_followups(self) -> list:
        return self.conn.execute(
            "SELECT f.*, l.company, l.contact_email, l.contact_name, l.domain, l.resume_track "
            "FROM followups f JOIN leads l ON l.id = f.lead_id "
            "WHERE f.status = 'pending_approval' ORDER BY f.id").fetchall()

    def update_followup(self, followup_id: int, **fields):
        if not fields:
            return
        sets = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(f"UPDATE followups SET {sets} WHERE id = ?",
                          [*fields.values(), followup_id])
        self.conn.commit()

    def followups_due(self, limit: int = 20) -> list:
        return self.conn.execute(
            "SELECT * FROM leads WHERE status = 'sent' AND followup_stage < 2 AND sent_at != '' ORDER BY sent_at").fetchall()

    # ---------- kv ledger ----------
    def kv_get(self, key: str, default: str = "0") -> str:
        row = self.conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def kv_incr(self, key: str, delta: int = 1) -> int:
        cur = int(self.kv_get(key, "0")) + delta
        self.conn.execute(
            "INSERT INTO kv(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(cur)))
        self.conn.commit()
        return cur

    def hunter_credits_used_this_month(self, kind: str = "finder") -> int:
        return int(self.kv_get(f"hunter_{kind}_{month_key()}", "0"))

    def hunter_credit_spend(self, kind: str, n: int = 1) -> int:
        return self.kv_incr(f"hunter_{kind}_{month_key()}", n)
