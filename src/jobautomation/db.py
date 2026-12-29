"""SQLite storage: leads (granular states, company cooldown), follow-ups, watermarks and credit ledgers.

Migrations are idempotent ALTER TABLE / CREATE TABLE statements — existing
jobautomation.db files upgrade in place without losing any history.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from .config import resolve_path
from .textutil import canonical_company_domain

log = logging.getLogger("jobauto.db")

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
  status TEXT NOT NULL DEFAULT 'new',
  followup_stage INTEGER NOT NULL DEFAULT 0,
  sent_at TEXT NOT NULL DEFAULT '',
  last_error TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at TEXT NOT NULL DEFAULT (datetime('now')),
  company_domain TEXT NOT NULL DEFAULT '',
  lane TEXT NOT NULL DEFAULT 'cold',
  application_link TEXT NOT NULL DEFAULT '',
  first_seen_at TEXT NOT NULL DEFAULT '',
  last_attempt_at TEXT NOT NULL DEFAULT '',
  retry_count INTEGER NOT NULL DEFAULT 0,
  drafted_at TEXT NOT NULL DEFAULT '',
  verified_at TEXT NOT NULL DEFAULT '',
  pub_date_is_updated INTEGER NOT NULL DEFAULT 0,
  sources TEXT NOT NULL DEFAULT '',
  candidate_emails TEXT NOT NULL DEFAULT '[]',
  decision_makers TEXT NOT NULL DEFAULT '[]',
  site_text TEXT NOT NULL DEFAULT '',
  site_fetched INTEGER NOT NULL DEFAULT 0,
  work_mode TEXT NOT NULL DEFAULT 'unclear',
  remote_india_eligible INTEGER,
  pay_status TEXT NOT NULL DEFAULT 'unknown',
  pay_evidence TEXT NOT NULL DEFAULT '',
  funding_stage TEXT NOT NULL DEFAULT 'unknown',
  funding_days_ago INTEGER,
  funding_tier INTEGER NOT NULL DEFAULT 0,
  funding_pub_date TEXT NOT NULL DEFAULT '',
  score_lane TEXT NOT NULL DEFAULT '',
  score_breakdown TEXT NOT NULL DEFAULT '',
  is_genuine INTEGER,
  genuineness_confidence INTEGER NOT NULL DEFAULT 0,
  classification_json TEXT NOT NULL DEFAULT '',
  email_provider TEXT NOT NULL DEFAULT '',
  email_verifier TEXT NOT NULL DEFAULT '',
  email_verification_status TEXT NOT NULL DEFAULT '',
  manual_override INTEGER NOT NULL DEFAULT 0,
  gmail_draft_id TEXT NOT NULL DEFAULT '',
  gmail_message_id TEXT NOT NULL DEFAULT '',
  gmail_thread_id TEXT NOT NULL DEFAULT '',
  attach_resume INTEGER NOT NULL DEFAULT 1,
  personalization_evidence TEXT NOT NULL DEFAULT '',
  apply_deadline TEXT NOT NULL DEFAULT '',
  linkedin_comment TEXT NOT NULL DEFAULT '',
  linkedin_dm TEXT NOT NULL DEFAULT '',
  linkedin_connect_note TEXT NOT NULL DEFAULT '',
  finder_attempts TEXT NOT NULL DEFAULT '[]',
  verifier_attempts TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS ix_leads_status ON leads(status);
CREATE INDEX IF NOT EXISTS ix_leads_domain ON leads(domain);

CREATE TABLE IF NOT EXISTS autofill_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  url TEXT NOT NULL DEFAULT '',
  domain TEXT NOT NULL DEFAULT '',
  job_id TEXT NOT NULL DEFAULT '',
  landing_rounds INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'landing',
  filled_count INTEGER NOT NULL DEFAULT 0,
  needs_review_count INTEGER NOT NULL DEFAULT 0,
  qa_lint_warnings TEXT NOT NULL DEFAULT '',
  error TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL DEFAULT ''
);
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
CREATE UNIQUE INDEX IF NOT EXISTS ux_followups_lead_stage ON followups(lead_id, stage);

CREATE TABLE IF NOT EXISTS manual_jobs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  dedupe_key TEXT NOT NULL UNIQUE,
  title TEXT NOT NULL DEFAULT '',
  company TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL DEFAULT '',
  source_url TEXT NOT NULL DEFAULT '',
  application_link TEXT NOT NULL DEFAULT '',
  raw_text TEXT NOT NULL DEFAULT '',
  pub_date TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS referral_campaigns (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  company_name TEXT NOT NULL DEFAULT '',
  linkedin_company_slug TEXT NOT NULL DEFAULT '',
  company_domain TEXT NOT NULL DEFAULT '',
  role_title TEXT NOT NULL DEFAULT '',
  job_id TEXT NOT NULL DEFAULT '',
  job_url TEXT NOT NULL DEFAULT '',
  jd_excerpt TEXT NOT NULL DEFAULT '',
  pec_search_page INTEGER NOT NULL DEFAULT 1,
  other_search_page INTEGER NOT NULL DEFAULT 1,
  pass0_search_page INTEGER NOT NULL DEFAULT 1,
  pec_exhausted INTEGER NOT NULL DEFAULT 0,
  other_exhausted INTEGER NOT NULL DEFAULT 0,
  pass0_exhausted INTEGER NOT NULL DEFAULT 0,
  batch_count INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'active',
  last_error TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS referral_prospects (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  campaign_id INTEGER NOT NULL REFERENCES referral_campaigns(id) ON DELETE CASCADE,
  batch_number INTEGER NOT NULL DEFAULT 1,
  full_name TEXT NOT NULL DEFAULT '',
  linkedin_url TEXT NOT NULL DEFAULT '',
  headline TEXT NOT NULL DEFAULT '',
  current_title TEXT NOT NULL DEFAULT '',
  school_raw TEXT NOT NULL DEFAULT '',
  graduation_year TEXT NOT NULL DEFAULT '',
  degree_level TEXT NOT NULL DEFAULT 'unknown',
  is_pec_alumni INTEGER NOT NULL DEFAULT 0,
  is_existing_connection INTEGER NOT NULL DEFAULT 0,
  tier TEXT NOT NULL DEFAULT '3_peer',
  priority_score INTEGER NOT NULL DEFAULT 0,
  score_reason TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'queued',
  connect_note_draft TEXT NOT NULL DEFAULT '',
  email_lookup_status TEXT NOT NULL DEFAULT 'not_requested',
  email TEXT NOT NULL DEFAULT '',
  gmail_draft_id TEXT NOT NULL DEFAULT '',
  dm_draft TEXT NOT NULL DEFAULT '',
  followup_draft TEXT NOT NULL DEFAULT '',
  dm_template_variant TEXT NOT NULL DEFAULT '',
  dm_needs_human INTEGER NOT NULL DEFAULT 0,
  has_existing_thread INTEGER NOT NULL DEFAULT 0,
  prior_campaign_touch_at TEXT,
  requested_at TEXT,
  accepted_at TEXT,
  dm_sent_at TEXT,
  last_error TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL DEFAULT '',
  UNIQUE(campaign_id, linkedin_url)
);
CREATE INDEX IF NOT EXISTS ix_referral_prospects_campaign ON referral_prospects(campaign_id, status);
CREATE INDEX IF NOT EXISTS ix_referral_prospects_slug ON referral_prospects(linkedin_url);
CREATE TABLE IF NOT EXISTS referral_action_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  prospect_id INTEGER,
  campaign_id INTEGER,
  action TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_referral_action_log_day ON referral_action_log(action, created_at);
CREATE TABLE IF NOT EXISTS ats_discovered (
  ats TEXT NOT NULL,
  slug TEXT NOT NULL,
  company TEXT NOT NULL DEFAULT '',
  domain TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL DEFAULT '',
  discovered_at TEXT NOT NULL DEFAULT '',
  last_checked_at TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (ats, slug)
);

-- Breaker/health ledger for external providers (part of the spec's 401/402/403/429/504 handling).
-- One row per provider (e.g. 'myemailverifier', 'jooble', 'hunter:key3'). Health survives restarts.
CREATE TABLE IF NOT EXISTS provider_status (
  provider TEXT PRIMARY KEY,
  state TEXT NOT NULL DEFAULT 'ok',           -- ok | disabled | cooldown
  cooldown_until TEXT NOT NULL DEFAULT '',    -- ISO-8601 UTC; '' = no active cooldown
  consecutive_failures INTEGER NOT NULL DEFAULT 0,
  last_status_code INTEGER,
  last_error TEXT NOT NULL DEFAULT '',
  last_checked_at TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL DEFAULT ''
);
"""

# (column, DDL definition) for idempotent upgrades of older jobautomation.db files
_MIGRATION_COLS = [
    ("source_url", "TEXT NOT NULL DEFAULT ''"),
    ("status", "TEXT NOT NULL DEFAULT 'new'"),
    ("contact_email", "TEXT NOT NULL DEFAULT ''"),
    ("verify_status", "TEXT NOT NULL DEFAULT 'unknown'"),
    ("verify_detail", "TEXT NOT NULL DEFAULT ''"),
    ("score", "INTEGER NOT NULL DEFAULT 0"),
    ("company_domain", "TEXT NOT NULL DEFAULT ''"),
    ("lane", "TEXT NOT NULL DEFAULT 'cold'"),
    ("application_link", "TEXT NOT NULL DEFAULT ''"),
    ("first_seen_at", "TEXT NOT NULL DEFAULT ''"),
    ("last_attempt_at", "TEXT NOT NULL DEFAULT ''"),
    ("retry_count", "INTEGER NOT NULL DEFAULT 0"),
    ("drafted_at", "TEXT NOT NULL DEFAULT ''"),
    ("verified_at", "TEXT NOT NULL DEFAULT ''"),
    ("pub_date_is_updated", "INTEGER NOT NULL DEFAULT 0"),
    ("sources", "TEXT NOT NULL DEFAULT ''"),
    ("candidate_emails", "TEXT NOT NULL DEFAULT '[]'"),
    ("decision_makers", "TEXT NOT NULL DEFAULT '[]'"),
    ("site_text", "TEXT NOT NULL DEFAULT ''"),
    ("site_fetched", "INTEGER NOT NULL DEFAULT 0"),
    ("work_mode", "TEXT NOT NULL DEFAULT 'unclear'"),
    ("remote_india_eligible", "INTEGER"),
    ("pay_status", "TEXT NOT NULL DEFAULT 'unknown'"),
    ("pay_evidence", "TEXT NOT NULL DEFAULT ''"),
    ("funding_stage", "TEXT NOT NULL DEFAULT 'unknown'"),
    ("funding_days_ago", "INTEGER"),
    ("funding_tier", "INTEGER NOT NULL DEFAULT 0"),
    ("funding_pub_date", "TEXT NOT NULL DEFAULT ''"),
    ("score_lane", "TEXT NOT NULL DEFAULT ''"),
    ("score_breakdown", "TEXT NOT NULL DEFAULT ''"),
    ("is_genuine", "INTEGER"),
    ("genuineness_confidence", "INTEGER NOT NULL DEFAULT 0"),
    ("classification_json", "TEXT NOT NULL DEFAULT ''"),
    ("email_provider", "TEXT NOT NULL DEFAULT ''"),
    ("email_verifier", "TEXT NOT NULL DEFAULT ''"),
    ("email_verification_status", "TEXT NOT NULL DEFAULT ''"),
    ("manual_override", "INTEGER NOT NULL DEFAULT 0"),
    ("gmail_draft_id", "TEXT NOT NULL DEFAULT ''"),
    ("gmail_message_id", "TEXT NOT NULL DEFAULT ''"),
    ("gmail_thread_id", "TEXT NOT NULL DEFAULT ''"),
    ("attach_resume", "INTEGER NOT NULL DEFAULT 1"),
    ("personalization_evidence", "TEXT NOT NULL DEFAULT ''"),
    ("apply_deadline", "TEXT NOT NULL DEFAULT ''"),
    ("linkedin_comment", "TEXT NOT NULL DEFAULT ''"),
    ("linkedin_dm", "TEXT NOT NULL DEFAULT ''"),
    ("linkedin_connect_note", "TEXT NOT NULL DEFAULT ''"),
    ("finder_attempts", "TEXT NOT NULL DEFAULT '[]'"),
    ("verifier_attempts", "TEXT NOT NULL DEFAULT '[]'"),
    ("audit_json", "TEXT NOT NULL DEFAULT ''"),
    ("audit_summary", "TEXT NOT NULL DEFAULT ''"),
    ("review_blocked", "INTEGER NOT NULL DEFAULT 0"),
]


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def month_key() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


# Daily caps roll over at midnight IST (Asia/Kolkata, UTC+05:30).
IST = timezone(timedelta(hours=5, minutes=30))


def ist_today() -> str:
    """Current date in IST (Asia/Kolkata) — used for daily provider ledgers."""
    return datetime.now(IST).strftime("%Y-%m-%d")


def _parse_dt(s: str) -> datetime | None:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (ValueError, TypeError):
        return None


class Database:
    def __init__(self, path: str):
        # Resolve relative DB path against repo root, never CWD
        self.path = path if path == ":memory:" else resolve_path(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        try:
            # Background batch thread + Telegram loop share the DB file: wait for locks instead of failing,
            # and use WAL so readers never block the writer (and vice versa).
            self.conn.execute("PRAGMA busy_timeout = 15000")
            if self.path != ":memory:":
                self.conn.execute("PRAGMA journal_mode = WAL")
        except sqlite3.Error:
            pass
        self.conn.executescript(SCHEMA)
        self._migrate()
        self._lead_columns = {
            r["name"] for r in self.conn.execute("PRAGMA table_info(leads)").fetchall()
        }
        self.conn.commit()

    def _migrate(self):
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(leads)").fetchall()}
        for name, ddl in _MIGRATION_COLS:
            if name not in cols:
                self.conn.execute(f"ALTER TABLE leads ADD COLUMN {name} {ddl}")
        # Old unique (domain, contact_email) index blocked multiple contacts and stored ''
        # collisions per domain; cooldown logic replaces it cleanly.
        self.conn.execute("DROP INDEX IF EXISTS ux_leads_domain_email")
        self.conn.execute("CREATE INDEX IF NOT EXISTS ix_leads_domain_email ON leads(domain, contact_email)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS ix_leads_company_domain ON leads(company_domain, status)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS ix_leads_source_url ON leads(source_url)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS ix_leads_contact_email ON leads(contact_email)")
        try:
            self.conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS ux_followups_lead_stage ON followups(lead_id, stage)")
        except sqlite3.IntegrityError:
            # legacy DBs may hold duplicate (lead_id, stage) rows — collapse to the earliest
            self.conn.execute(
                "DELETE FROM followups WHERE id NOT IN (SELECT MIN(id) FROM followups GROUP BY lead_id, stage)")
            self.conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS ux_followups_lead_stage ON followups(lead_id, stage)")
            import logging
            logging.getLogger("jobauto.db").warning(
                "collapsed duplicate followups rows into UNIQUE(lead_id, stage)")

        # Referral tables pre-date the last_error column on very early schemas —
        # add it idempotently so resume_campaign/pause_campaign never hit OperationalError.
        for _t, _c in (("referral_campaigns", "last_error"), ("referral_prospects", "last_error")):
            existing = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({_t})").fetchall()}
            if existing and _c not in existing:
                self.conn.execute(f"ALTER TABLE {_t} ADD COLUMN {_c} TEXT NOT NULL DEFAULT ''")

        # Backfill denormalized columns on legacy rows without losing history
        rows = self.conn.execute(
            "SELECT id, domain, source, created_at, verify_status FROM leads "
            "WHERE company_domain = '' OR first_seen_at = '' OR sources = '' OR email_verification_status = ''"
        ).fetchall()
        for r in rows:
            cdom = canonical_company_domain(r["domain"] or "")
            self.conn.execute(
                "UPDATE leads SET "
                "company_domain = CASE WHEN company_domain='' THEN ? ELSE company_domain END, "
                "first_seen_at = CASE WHEN first_seen_at='' THEN ? ELSE first_seen_at END, "
                "sources = CASE WHEN sources='' THEN ? ELSE sources END, "
                "email_verification_status = CASE WHEN email_verification_status='' THEN ? ELSE email_verification_status END "
                "WHERE id = ?",
                (cdom, r["created_at"] or utcnow(), r["source"] or "", r["verify_status"] or "unknown", r["id"]),
            )
        # Backfill verifier label where unambiguous, and normalize legacy catch-all spellings
        self.conn.execute("UPDATE leads SET email_verifier='mx_only' WHERE email_verifier='' AND verify_status='mx_ok'")
        self.conn.execute("UPDATE leads SET email_verifier='hunter_finder' WHERE email_verifier='' AND email_provider='hunter' AND verify_status='valid'")
        self.conn.execute("UPDATE leads SET verify_status='catch_all' WHERE verify_status IN ('accept-all','accept_all')")
        self.conn.execute("UPDATE leads SET email_verification_status='catch_all' WHERE email_verification_status IN ('accept-all','accept_all')")
        self.conn.commit()

    def close(self):
        self.conn.close()

    # ---------- leads ----------
    def lead_exists(self, domain: str, email: str) -> bool:
        if not email:
            return False
        cdom = canonical_company_domain(domain or "")
        row = self.conn.execute(
            "SELECT 1 FROM leads WHERE (company_domain = ? OR domain = ?) AND lower(contact_email) = lower(?) LIMIT 1",
            (cdom, domain or "", email or ""),
        ).fetchone()
        return row is not None

    def domain_seen(self, domain: str) -> bool:
        cdom = canonical_company_domain(domain or "")
        if not cdom:
            return False
        row = self.conn.execute(
            "SELECT 1 FROM leads WHERE (company_domain = ? OR domain = ?) AND status NOT IN ('failed_fetch') LIMIT 1",
            (cdom, domain or ""),
        ).fetchone()
        return row is not None

    def is_company_on_cooldown(self, domain: str, cooldown_days: int = 90) -> tuple[bool, str]:
        """True only when this startup is already being actively contacted, in the draft queue,
        or already enriched in the pool — never because of a rejected or failed_fetch row."""
        cdom = canonical_company_domain(domain or "")
        if not cdom:
            return False, ""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=max(1, cooldown_days))).isoformat(timespec="seconds")
        rows = self.conn.execute(
            "SELECT status, updated_at, sent_at, last_error FROM leads WHERE company_domain = ? OR domain = ?",
            (cdom, cdom),
        ).fetchall()
        for r in rows:
            st = r["status"]
            ts = r["sent_at"] or r["updated_at"]
            dt = _parse_dt(ts)
            if st in ("sent", "replied", "bounced", "approved", "pending_approval", "drafted", "gmail_draft"):
                # Drafts queued/sent never go stale within cooldown window unless very old draft (>cooldown)
                if st in ("drafted", "pending_approval") or dt is None or dt >= datetime.fromisoformat(cutoff):
                    return True, f"already {st} within company cooldown"
            elif st == "enriched" and (dt is None or dt >= datetime.fromisoformat(cutoff)):
                return True, "already enriched in pool (draft from pool first)"
            elif st == "held_accept_all":
                hold_cutoff = datetime.now(timezone.utc) - timedelta(days=min(14, max(1, cooldown_days)))
                if dt is None or dt >= hold_cutoff:
                    return True, "held_accept_all recently (manual review pending)"
        return False, ""

    def email_bounced(self, email: str) -> bool:
        if not email:
            return False
        row = self.conn.execute(
            "SELECT 1 FROM leads WHERE lower(contact_email) = lower(?) AND status = 'bounced' LIMIT 1",
            (email,),
        ).fetchone()
        return row is not None

    def recent_verified_email(self, email: str, max_age_days: int = 30) -> Optional[sqlite3.Row]:
        """Reuse a recent upstream verification of the same address -> 0 extra Hunter/verifier credits."""
        if not email:
            return None
        cutoff = (datetime.now(timezone.utc) - timedelta(days=max(1, max_age_days))).isoformat(timespec="seconds")
        return self.conn.execute(
            "SELECT contact_email, verify_status, verify_detail, email_provider, email_verifier, verified_at FROM leads "
            "WHERE lower(contact_email) = lower(?) AND verify_status IN ('valid','catch_all','accept_all') AND verified_at != '' "
            "AND julianday(verified_at) >= julianday(?) ORDER BY julianday(verified_at) DESC LIMIT 1",
            (email, cutoff),
        ).fetchone()

    def find_leads_by_domain(self, domain: str, statuses: tuple | None = None, limit: int = 50):
        cdom = canonical_company_domain(domain or "")
        if not cdom:
            return []
        if statuses:
            ph = ",".join("?" * len(statuses))
            return self.conn.execute(
                f"SELECT * FROM leads WHERE company_domain = ? AND status IN ({ph}) ORDER BY id DESC LIMIT ?",
                (cdom, *statuses, limit),
            ).fetchall()
        return self.conn.execute(
            "SELECT * FROM leads WHERE company_domain = ? ORDER BY id DESC LIMIT ?",
            (cdom, limit),
        ).fetchall()

    def find_by_source_url(self, source_url: str):
        if not source_url:
            return None
        return self.conn.execute(
            "SELECT * FROM leads WHERE source_url = ? ORDER BY id DESC LIMIT 1", (source_url,)
        ).fetchone()

    def backlog_for_drafting(self, min_score: int = 0, limit: int = 100):
        """Already-enriched, verified leads that have not been drafted yet — free to draft next."""
        return self.conn.execute(
            "SELECT * FROM leads WHERE status IN ('enriched','verified') AND contact_email != '' "
            "AND subject = '' AND score >= ? ORDER BY funding_tier DESC, score DESC, id DESC LIMIT ?",
            (min_score, limit),
        ).fetchall()

    def insert_lead(self, lead) -> Optional[int]:
        row = lead.to_row()
        row.pop("id", None)
        cdom = row.get("company_domain") or canonical_company_domain(row.get("domain", ""))
        row["company_domain"] = cdom
        if not row.get("first_seen_at"):
            row["first_seen_at"] = utcnow()
        if not row.get("sources") and row.get("source"):
            row["sources"] = row["source"]
        if not row.get("email_verification_status"):
            row["email_verification_status"] = row.get("verify_status") or "unknown"
        row["created_at"] = utcnow()
        row["updated_at"] = row["created_at"]
        allowed = self._lead_columns
        row = {k: v for k, v in row.items() if k in allowed}
        cols = ", ".join(row)
        placeholders = ", ".join(["?"] * len(row))
        try:
            cur = self.conn.execute(
                f"INSERT INTO leads ({cols}) VALUES ({placeholders})", list(row.values()))
            self.conn.commit()
            lead.id = int(cur.lastrowid)
            return lead.id
        except sqlite3.IntegrityError as e:
            log.warning("insert_lead integrity error (company=%s email=%s): %s",
                        lead.company, bool(lead.contact_email), e)
            return None

    def save_new_lead(self, lead, existing_id: int | None = None) -> Optional[int]:
        if existing_id:
            fields = lead.to_row()
            fields.pop("id", None)
            fields.pop("created_at", None)
            fields["first_seen_at"] = fields.get("first_seen_at") or utcnow()
            self.update_lead(existing_id, **fields)
            lead.id = existing_id
            return existing_id
        return self.insert_lead(lead)

    def get_lead(self, lead_id: int):
        return self.conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()

    def list_leads(self, status: str | None = None, limit: int = 100):
        if status == "drafted":
            return self.conn.execute(
                "SELECT * FROM leads WHERE status IN ('drafted','pending_approval') ORDER BY funding_tier DESC, score DESC, id DESC LIMIT ?",
                (limit,)).fetchall()
        if status:
            return self.conn.execute(
                "SELECT * FROM leads WHERE status = ? ORDER BY score DESC, id DESC LIMIT ?",
                (status, limit)).fetchall()
        return self.conn.execute(
            "SELECT * FROM leads ORDER BY id DESC LIMIT ?", (limit,)).fetchall()

    def update_lead(self, lead_id: int, **fields):
        if not fields:
            return
        clean = {k: v for k, v in fields.items() if k in self._lead_columns and k not in ("id", "created_at")}
        if "contact_email" in clean and "email_verification_status" not in clean and "verify_status" in clean:
            clean["email_verification_status"] = clean["verify_status"]
        if "verify_status" in clean:
            vs = str(clean["verify_status"] or "unknown")
            clean["verify_status"] = "catch_all" if vs in ("accept-all", "accept_all") else vs
            clean["email_verification_status"] = clean["verify_status"]
        elif "email_verification_status" in clean:
            ev = str(clean["email_verification_status"] or "")
            if ev in ("accept-all", "accept_all"):
                clean["email_verification_status"] = "catch_all"
        clean["updated_at"] = utcnow()
        if not clean:
            return
        sets = ", ".join(f"{k} = ?" for k in clean)
        self.conn.execute(f"UPDATE leads SET {sets} WHERE id = ?", [*clean.values(), lead_id])
        self.conn.commit()

    def mark_lead_replied(self, lead_id: int) -> int:
        self.cancel_followups_for_lead(lead_id)
        cur = self.conn.execute(
            "UPDATE leads SET status='replied', updated_at=? WHERE id=? AND status != 'bounced'",
            (utcnow(), lead_id))
        self.conn.commit()
        return cur.rowcount

    def mark_lead_bounced(self, lead_id: int) -> int:
        self.cancel_followups_for_lead(lead_id)
        cur = self.conn.execute(
            "UPDATE leads SET status='bounced', updated_at=? WHERE id=?",
            (utcnow(), lead_id))
        self.conn.commit()
        return cur.rowcount

    def mark_replied_by_email(self, email: str) -> int:
        rows = self.conn.execute(
            "SELECT id FROM leads WHERE lower(contact_email) = lower(?) AND status IN ('sent','gmail_draft')",
            (email,)).fetchall()
        n = 0
        for r in rows:
            n += self.mark_lead_replied(r["id"])
        return n

    def counts_by_status(self) -> dict[str, int]:
        rows = self.conn.execute("SELECT status, COUNT(*) c FROM leads GROUP BY status").fetchall()
        return {r["status"]: r["c"] for r in rows}

    def drafts_made_today(self) -> int:
        """Count unique cold-outreach drafts created today (IST day; LinkedIn-post lane excluded).

        The daily cap targets 20 unique cold emails/day (2 people per company = 10 companies), so
        LinkedIn-post drafts never consume a slot and the same recipient email is only counted once.
        Drafts without a recipient (portal alerts) count individually.
        """
        row = self.conn.execute(
            "SELECT COUNT(DISTINCT CASE WHEN contact_email != '' THEN lower(contact_email) "
            "ELSE 'row:' || id END) c FROM leads "
            "WHERE COALESCE(lane, '') != 'paste' AND COALESCE(source, '') != 'linkedin' "
            "AND date(COALESCE(NULLIF(drafted_at, ''), created_at), '+5 hours', '+30 minutes') "
            "  = date('now', '+5 hours', '+30 minutes') "
            "AND status IN ('drafted','pending_approval','approved','sent','gmail_draft','skipped') "
            "AND subject != ''",
        ).fetchone()
        return int(row["c"])

    def today_cold_drafted_rows(self):
        """Cold-outreach drafts created today (IST day; LinkedIn-post lane excluded), oldest first."""
        return self.conn.execute(
            "SELECT * FROM leads WHERE subject != '' "
            "AND COALESCE(lane, '') != 'paste' AND COALESCE(source, '') != 'linkedin' "
            "AND status IN ('drafted','pending_approval','approved','sent','gmail_draft') "
            "AND date(COALESCE(NULLIF(drafted_at, ''), created_at), '+5 hours', '+30 minutes') "
            "  = date('now', '+5 hours', '+30 minutes') "
            "ORDER BY id ASC",
        ).fetchall()

    def lead_exists_for_email(self, email: str) -> bool:
        """True when any lead row (any status) already targets this recipient email."""
        if not (email or "").strip():
            return False
        return self.conn.execute(
            "SELECT 1 FROM leads WHERE lower(contact_email) = lower(?) LIMIT 1",
            (email.strip(),),
        ).fetchone() is not None

    def sends_made_today(self) -> int:
        row = self.conn.execute(
            "SELECT ("
            "(SELECT COUNT(*) FROM leads WHERE date(sent_at) = date('now') AND status = 'sent') + "
            "(SELECT COUNT(*) FROM followups WHERE status = 'sent' AND date(sent_at) = date('now'))) AS c",
        ).fetchone()
        return int(row["c"])

    def last_send_at(self) -> str:
        row = self.conn.execute(
            "SELECT sent_at FROM leads WHERE status = 'sent' AND sent_at != '' ORDER BY sent_at DESC LIMIT 1"
        ).fetchone()
        return row["sent_at"] if row else ""

    # ---------- followups ----------
    def insert_followup(self, lead_id: int, stage: int, subject: str, body: str, status: str = "pending_approval") -> int:
        try:
            cur = self.conn.execute(
                "INSERT INTO followups(lead_id, stage, subject, body, status, sent_at) VALUES (?,?,?,?,?,?)",
                (lead_id, stage, subject, body, status, utcnow() if status == "sent" else ""))
            self.conn.commit()
            return int(cur.lastrowid)
        except sqlite3.IntegrityError:
            # UNIQUE(lead_id, stage): already handled — never duplicate a follow-up
            import logging
            logging.getLogger("jobauto.db").info(
                "followup stage %s for lead %s already exists — not re-inserting", stage, lead_id)
            return -1

    def followups_sent_today(self) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM followups WHERE status = 'sent' AND date(sent_at) = date('now')"
        ).fetchone()
        return int(row["n"] if row else 0)

    def pending_followups(self) -> list:
        return self.conn.execute(
            "SELECT f.*, l.company, l.contact_email, l.contact_name, l.domain, l.company_domain, l.resume_track "
            "FROM followups f JOIN leads l ON l.id = f.lead_id "
            "WHERE f.status = 'pending_approval' ORDER BY f.id").fetchall()

    def update_followup(self, followup_id: int, **fields):
        if not fields:
            return
        allowed = {"status", "sent_at", "subject", "body"}
        clean = {k: v for k, v in fields.items() if k in allowed}
        if not clean:
            return
        sets = ", ".join(f"{k} = ?" for k in clean)
        self.conn.execute(f"UPDATE followups SET {sets} WHERE id = ?",
                          [*clean.values(), followup_id])
        self.conn.commit()

    def cancel_followups_for_lead(self, lead_id: int):
        self.conn.execute(
            "UPDATE followups SET status = 'cancelled' WHERE lead_id = ? AND status = 'pending_approval'",
            (lead_id,),
        )
        self.conn.commit()

    def has_active_or_handled_followup(self, lead_id: int, stage: int) -> bool:
        """True if this stage is already queued, sent, saved as draft, or deliberately skipped by user."""
        row = self.conn.execute(
            "SELECT 1 FROM followups WHERE lead_id = ? AND stage = ? AND status IN ('pending_approval','sent','gmail_draft','skipped') LIMIT 1",
            (lead_id, stage),
        ).fetchone()
        return row is not None

    def followups_due(self, limit: int = 100) -> list:
        return self.conn.execute(
            "SELECT * FROM leads WHERE status = 'sent' AND followup_stage < 2 AND sent_at != '' ORDER BY sent_at LIMIT ?",
            (limit,)).fetchall()

    # ---------- manual-apply track (JSearch / Gmail digest / Himalayas links) ----------
    def insert_manual_job(self, *, dedupe_key: str, title: str = "", company: str = "", source: str = "",
                          source_url: str = "", application_link: str = "", raw_text: str = "",
                          pub_date: str = "") -> bool:
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO manual_jobs(dedupe_key, title, company, source, source_url, application_link, raw_text, pub_date) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (dedupe_key, title, company, source, source_url, application_link, raw_text, pub_date))
        self.conn.commit()
        return cur.rowcount > 0

    def list_manual_jobs(self, limit: int = 50):
        return self.conn.execute(
            "SELECT * FROM manual_jobs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()

    # ---------- discovered ATS slugs (auto-fed into the watchlist) ----------
    def upsert_discovered_ats(self, ats: str, slug: str, company: str = "", domain: str = "",
                              source: str = "") -> bool:
        """Insert a discovered ATS slug. Returns True when it was new."""
        ats = (ats or "").strip().lower()
        slug = (slug or "").strip()
        if not ats or not slug:
            return False
        now = utcnow()
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO ats_discovered(ats, slug, company, domain, source, discovered_at, last_checked_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (ats, slug, company or slug, domain or "", source or "", now, now))
        self.conn.commit()
        if cur.rowcount > 0:
            return True
        # refresh metadata if previously stored with placeholders
        self.conn.execute(
            "UPDATE ats_discovered SET company=CASE WHEN ?!='' THEN ? ELSE company END, "
            "domain=CASE WHEN ?!='' THEN ? ELSE domain END, last_checked_at=? WHERE ats=? AND slug=?",
            (company or "", company or "", domain or "", domain or "", now, ats, slug))
        self.conn.commit()
        return False

    def list_discovered_ats(self, limit: int = 500):
        return self.conn.execute(
            "SELECT * FROM ats_discovered ORDER BY discovered_at DESC LIMIT ?", (limit,)).fetchall()

    def known_ats_pairs(self) -> set[tuple[str, str]]:
        try:
            rows = self.conn.execute("SELECT ats, slug FROM ats_discovered").fetchall()
            return {(str(r["ats"]).lower(), str(r["slug"]).lower()) for r in rows}
        except Exception:  # noqa: BLE001
            return set()

    # ---------- kv ledger & watermarks ----------
    def kv_get(self, key: str, default: str = "0") -> str:
        row = self.conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    # ---------- provider_status (breaker ledger) ----------
    def provider_status_get(self, provider: str) -> dict:
        row = self.conn.execute(
            "SELECT provider, state, cooldown_until, consecutive_failures, last_status_code, "
            "last_error, last_checked_at, updated_at FROM provider_status WHERE provider = ?",
            (provider,)).fetchone()
        if not row:
            return {"provider": provider, "state": "ok", "cooldown_until": "",
                    "consecutive_failures": 0, "last_status_code": None,
                    "last_error": "", "last_checked_at": "", "updated_at": ""}
        return dict(row)

    def provider_status_set(self, provider: str, *, state: str | None = None,
                            cooldown_until: str | None = None,
                            consecutive_failures: int | None = None,
                            last_status_code: int | None = None,
                            last_error: str | None = None,
                            last_checked_at: str | None = None) -> None:
        import datetime as _dt
        now = _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")
        cur = self.provider_status_get(provider)
        self.conn.execute(
            "INSERT INTO provider_status(provider, state, cooldown_until, consecutive_failures, "
            "last_status_code, last_error, last_checked_at, updated_at) VALUES(?,?,?,?,?,?,?,?) "
            "ON CONFLICT(provider) DO UPDATE SET state=excluded.state, cooldown_until=excluded.cooldown_until, "
            "consecutive_failures=excluded.consecutive_failures, last_status_code=excluded.last_status_code, "
            "last_error=excluded.last_error, last_checked_at=excluded.last_checked_at, updated_at=excluded.updated_at",
            (provider,
             state if state is not None else cur["state"],
             cooldown_until if cooldown_until is not None else cur["cooldown_until"],
             int(consecutive_failures if consecutive_failures is not None else cur["consecutive_failures"]),
             last_status_code if last_status_code is not None else cur["last_status_code"],
             str((last_error if last_error is not None else cur["last_error"]) or "")[:300],
             last_checked_at if last_checked_at is not None else now,
             now))
        self.conn.commit()

    def kv_set(self, key: str, value: str):
        self.conn.execute(
            "INSERT INTO kv(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)))
        self.conn.commit()

    def kv_incr(self, key: str, delta: float = 1):
        cur = float(self.kv_get(key, "0")) + float(delta)
        sval = str(int(cur)) if cur.is_integer() else str(round(cur, 4))
        self.kv_set(key, sval)
        n = int(cur) if cur.is_integer() else round(cur, 4)
        return n

    def get_watermark(self, source_key: str) -> str:
        return self.kv_get(f"watermark:{source_key}", "") or ""

    def set_watermark(self, source_key: str, iso_ts: str | None = None):
        ts = iso_ts or utcnow()
        self.kv_set(f"watermark:{source_key}", ts)

    def hunter_credits_used_this_month(self, kind: str = "finder", key_slot: int = 1):
        # Slot 1 keeps the original canonical keys (hunter_YYYY-MM / hunter_verify_YYYY-MM) for backward compat.
        # Backup keys 2 & 3 use hunter_s2_* / hunter_s3_* so each Hunter account tracks its own monthly cap.
        slot = max(1, int(key_slot or 1))
        mk = month_key()
        if slot == 1:
            if kind in ("finder", "hunter"):
                cur = float(self.kv_get(f"hunter_{mk}", "0")) + float(self.kv_get(f"hunter_finder_{mk}", "0"))
            else:
                cur = float(self.kv_get(f"hunter_{kind}_{mk}", "0"))
        else:
            if kind in ("finder", "hunter"):
                cur = float(self.kv_get(f"hunter_s{slot}_{mk}", "0"))
            else:
                cur = float(self.kv_get(f"hunter_s{slot}_{kind}_{mk}", "0"))
        return int(cur) if cur.is_integer() else round(cur, 4)

    def hunter_credit_spend(self, kind: str, n: float = 1, key_slot: int = 1):
        slot = max(1, int(key_slot or 1))
        mk = month_key()
        if slot == 1:
            key = f"hunter_{mk}" if kind in ("finder", "hunter") else f"hunter_{kind}_{mk}"
        else:
            key = f"hunter_s{slot}_{mk}" if kind in ("finder", "hunter") else f"hunter_s{slot}_{kind}_{mk}"
        return self.kv_incr(key, n)

    def datagma_credits_used_this_month(self) -> int:
        try:
            return int(float(self.kv_get(f"datagma_{month_key()}", "0")))
        except ValueError:
            return 0

    def datagma_credit_spend(self, n: int = 1) -> int:
        return int(self.kv_incr(f"datagma_{month_key()}", int(n)))

    def zerobounce_credits_used_this_month(self) -> int:
        try:
            return int(float(self.kv_get(f"zerobounce_{month_key()}", "0")))
        except ValueError:
            return 0

    def zerobounce_credit_spend(self, n: int = 1) -> int:
        return int(self.kv_incr(f"zerobounce_{month_key()}", int(n)))

    # ---- Snov.io / Tomba.io fallback finder daily ledgers (IST date rollover) ----
    def snov_daily_used(self) -> int:
        try:
            return int(float(self.kv_get(f"snov_{ist_today()}", "0")))
        except ValueError:
            return 0

    def snov_daily_spend(self, n: int = 1) -> int:
        return int(self.kv_incr(f"snov_{ist_today()}", int(n)))

    def tomba_daily_used(self) -> int:
        try:
            return int(float(self.kv_get(f"tomba_{ist_today()}", "0")))
        except ValueError:
            return 0

    def tomba_daily_spend(self, n: int = 1) -> int:
        return int(self.kv_incr(f"tomba_{ist_today()}", int(n)))

    # Daily Tomba circuit breaker: after the first 429/cap hit, stay off until next IST day.
    def tomba_breaker_active(self) -> bool:
        return self.kv_get("tomba_breaker_day", "") == ist_today()

    def tomba_breaker_trip(self, reason: str = "") -> None:
        self.kv_set("tomba_breaker_day", ist_today())
        self.kv_set("tomba_breaker_reason", str(reason or "http_429")[:80])

    def tomba_breaker_reason(self) -> str:
        return self.kv_get("tomba_breaker_reason", "") or "http_429"

    # ---- SalesQL MCP / Reoon daily ledgers (IST date rollover; SalesQL enrich + verify are separate pools) ----
    def salesql_daily_used(self) -> int:
        try:
            return int(float(self.kv_get(f"salesql_{ist_today()}", "0")))
        except ValueError:
            return 0

    def salesql_daily_spend(self, n: int = 1) -> int:
        return int(self.kv_incr(f"salesql_{ist_today()}", int(n)))

    def salesql_verify_daily_used(self) -> int:
        try:
            return int(float(self.kv_get(f"salesql_verify_{ist_today()}", "0")))
        except ValueError:
            return 0

    def salesql_verify_daily_spend(self, n: int = 1) -> int:
        return int(self.kv_incr(f"salesql_verify_{ist_today()}", int(n)))

    def reoon_daily_used(self) -> int:
        try:
            return int(float(self.kv_get(f"reoon_{ist_today()}", "0")))
        except ValueError:
            return 0

    def reoon_daily_spend(self, n: int = 1) -> int:
        return int(self.kv_incr(f"reoon_{ist_today()}", int(n)))

    def cache_lookup_person(self, *, linkedin_url: str = "", name: str = "", domain: str = "",
                            max_age_days: int = 30) -> Optional[dict]:
        """Find a recently verified contact for a person in SQLite BEFORE spending finder credits.

        Matches by normalized LinkedIn URL (stored on decision_makers entries) OR by full name within the
        same company domain (lead primary contact or decision_makers entry). Returns a dict or None.
        """
        li = (linkedin_url or "").strip().lower().split("?")[0].rstrip("/")
        nm = " ".join((name or "").strip().lower().split())
        cdom = canonical_company_domain(domain or "") or (domain or "").strip().lower()
        if not li and not (nm and cdom):
            return None
        cutoff = (datetime.now(timezone.utc) - timedelta(days=max(1, max_age_days))).isoformat(timespec="seconds")
        rows = self.conn.execute(
            "SELECT domain, company_domain, contact_email, contact_name, contact_first, contact_last, contact_role, "
            "email_provider, email_verifier, verify_status, verified_at, decision_makers FROM leads "
            "WHERE verify_status = 'valid' AND verified_at != '' AND julianday(verified_at) >= julianday(?) "
            "AND contact_email != '' ORDER BY julianday(verified_at) DESC LIMIT 500",
            (cutoff,),
        ).fetchall()

        def _norm_name(s: str) -> str:
            return " ".join(str(s or "").strip().lower().split())

        for r in rows:
            r_dom = (r["company_domain"] or r["domain"] or "").strip().lower()
            r_cdom = canonical_company_domain(r["domain"] or "") or r_dom
            if cdom and not li and cdom not in (r_dom, r_cdom):
                continue
            # 1) extra decision-maker contacts stored as JSON on the lead
            try:
                dms = json.loads(r["decision_makers"] or "[]") if r["decision_makers"] else []
            except (ValueError, TypeError):
                dms = []
            for dm in dms if isinstance(dms, list) else []:
                if not isinstance(dm, dict):
                    continue
                em = str(dm.get("email") or "").strip().lower()
                if not em or "@" not in em:
                    continue
                if str(dm.get("verify_status") or "").lower() != "valid":
                    continue
                d_li = str(dm.get("linkedin_url") or "").strip().lower().split("?")[0].rstrip("/")
                d_name = _norm_name(dm.get("name") or f"{dm.get('first', '')} {dm.get('last', '')}")
                if (li and d_li and li == d_li) or (nm and d_name and nm == d_name):
                    if li and not d_li and cdom and cdom not in (r_dom, r_cdom):
                        continue
                    return {"email": em, "name": dm.get("name") or "", "role": dm.get("role") or "",
                            "verify_status": "valid", "email_provider": dm.get("email_provider") or r["email_provider"] or "",
                            "email_verifier": dm.get("email_verifier") or r["email_verifier"] or "",
                            "verified_at": r["verified_at"] or "", "linkedin_url": d_li}
            # 2) primary contact on the lead row (name+domain only — leads table has no linkedin_url column)
            if nm:
                em = (r["contact_email"] or "").strip().lower()
                p_name = _norm_name(r["contact_name"] or f"{r['contact_first'] or ''} {r['contact_last'] or ''}")
                if em and p_name and nm == p_name:
                    return {"email": em, "name": r["contact_name"] or "", "role": r["contact_role"] or "",
                            "verify_status": "valid", "email_provider": r["email_provider"] or "",
                            "email_verifier": r["email_verifier"] or "", "verified_at": r["verified_at"] or "",
                            "linkedin_url": ""}
        return None

    def count_verified_named_contacts(self, domain: str, exclude_lead_id: int | None = None) -> int:
        """Count already-saved verified named contacts for a company (excludes role mailboxes, catch-all, bounced)."""
        cdom = canonical_company_domain(domain or "")
        if not cdom:
            return 0
        try:
            from .verify import is_role_account
        except Exception:  # noqa: BLE001
            def is_role_account(email: str) -> bool:  # type: ignore[misc]
                local = (email or "").split("@")[0].lower()
                return local in {"info", "hello", "support", "sales", "contact", "admin", "team", "careers", "jobs", "hr"}
        rows = self.conn.execute(
            "SELECT id, contact_email FROM leads WHERE (company_domain = ? OR domain = ?) "
            "AND contact_email != '' AND verify_status = 'valid' AND status != 'bounced'",
            (cdom, cdom),
        ).fetchall()
        n = 0
        for r in rows:
            if exclude_lead_id is not None and r["id"] == exclude_lead_id:
                continue
            em = (r["contact_email"] or "").strip().lower()
            if em and "@" in em and not is_role_account(em):
                n += 1
        return n


# ---------- Referral finder helpers ----------
def ref_create_campaign(db, *, company_name: str, role_title: str, job_url: str, job_id: str = "",
                        company_domain: str = "", linkedin_company_slug: str = "",
                        jd_excerpt: str = "") -> int:
    cur = db.conn.execute(
        "INSERT INTO referral_campaigns(company_name, linkedin_company_slug, company_domain, role_title,"
        " job_id, job_url, jd_excerpt, status, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        (company_name, linkedin_company_slug, company_domain, role_title, job_id, job_url,
         jd_excerpt[:6000], "active", utcnow(), utcnow()))
    db.conn.commit()
    return int(cur.lastrowid)


def ref_get_campaign(db, campaign_id: int):
    return db.conn.execute("SELECT * FROM referral_campaigns WHERE id=?", (int(campaign_id),)).fetchone()


def ref_update_campaign(db, campaign_id: int, **fields) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    db.conn.execute(f"UPDATE referral_campaigns SET {cols}, updated_at=? WHERE id=?",
                    (*fields.values(), utcnow(), int(campaign_id)))
    db.conn.commit()


def ref_campaigns(db, status: str | None = "active", limit: int = 10):
    if status:
        return db.conn.execute(
            "SELECT * FROM referral_campaigns WHERE status=? ORDER BY id DESC LIMIT ?",
            (status, int(limit))).fetchall()
    return db.conn.execute("SELECT * FROM referral_campaigns ORDER BY id DESC LIMIT ?",
                           (int(limit),)).fetchall()


def ref_normalize_slug(url_or_slug: str) -> str:
    """Normalize any linkedin url/slug to a bare /in/<slug> (lowercase)."""
    import re as _re
    s = (url_or_slug or "").strip().lower()
    m = _re.search(r"/in/([a-z0-9\-%]+)", s)
    slug = (m.group(1) if m else s.strip("/").split("/")[-1]).rstrip("/").split("?")[0].split("#")[0]
    return f"/in/{slug}" if slug else ""


def ref_seen_slugs(db, campaign_id: int) -> set[str]:
    rows = db.conn.execute(
        "SELECT linkedin_url FROM referral_prospects WHERE campaign_id=?", (int(campaign_id),)).fetchall()
    return {ref_normalize_slug(r["linkedin_url"]) for r in rows if r["linkedin_url"]}


def ref_insert_prospect(db, campaign_id: int, **fields) -> int | None:
    """Insert a prospect; returns new id, or None when it already exists in this campaign."""
    url = ref_normalize_slug(fields.get("linkedin_url", ""))
    if not url:
        return None
    cols = {k: v for k, v in fields.items() if k not in ("linkedin_url",)}
    cols["linkedin_url"] = url
    keys = list(cols)
    placeholders = ",".join("?" for _ in keys)
    try:
        cur = db.conn.execute(
            f"INSERT INTO referral_prospects(campaign_id, {', '.join(keys)}, created_at, updated_at)"
            f" VALUES (?, {placeholders}, ?, ?)",
            (int(campaign_id), *cols.values(), utcnow(), utcnow()))
        db.conn.commit()
        return int(cur.lastrowid)
    except Exception:
        db.conn.commit()
        return None


def ref_update_prospect(db, prospect_id: int, **fields) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    db.conn.execute(f"UPDATE referral_prospects SET {cols}, updated_at=? WHERE id=?",
                    (*fields.values(), utcnow(), int(prospect_id)))
    db.conn.commit()


def ref_prospect(db, prospect_id: int):
    return db.conn.execute("SELECT * FROM referral_prospects WHERE id=?", (int(prospect_id),)).fetchone()


def ref_prospects(db, campaign_id: int, *, statuses: list[str] | None = None, limit: int | None = None,
                  order_sql: str = "ORDER BY tier ASC, priority_score DESC, id ASC"):
    sql = "SELECT * FROM referral_prospects WHERE campaign_id=?"
    args: list = [int(campaign_id)]
    if statuses:
        sql += " AND status IN (" + ",".join("?" for _ in statuses) + ")"
        args += list(statuses)
    sql += f" {order_sql}"
    if limit:
        sql += " LIMIT ?"
        args.append(int(limit))
    return db.conn.execute(sql, args).fetchall()


def ref_prospects_all_campaigns(db, *, statuses: list[str] | None = None):
    sql = "SELECT * FROM referral_prospects"
    args: list = []
    if statuses:
        sql += " WHERE status IN (" + ",".join("?" for _ in statuses) + ")"
        args += list(statuses)
    return db.conn.execute(sql, args).fetchall()


def ref_log_action(db, action: str, *, prospect_id: int | None = None, campaign_id: int | None = None) -> None:
    try:
        db.conn.execute(
            "INSERT INTO referral_action_log(prospect_id, campaign_id, action, created_at) VALUES (?,?,?,?)",
            (prospect_id, campaign_id, action[:40], utcnow()))
        db.conn.commit()
    except Exception:
        try:
            db.conn.commit()
        except Exception:
            pass


def ref_daily_connect_count(db, ist_date: str | None = None) -> int:
    """Mark-sent connection requests today (Asia/Kolkata) across ALL campaigns."""
    day = ist_date or ist_today()
    rows = db.conn.execute(
        "SELECT created_at FROM referral_action_log WHERE action='mark_sent'").fetchall()
    count = 0
    for r in rows:
        try:
            from datetime import timezone as _tz, timedelta as _td
            dt = _parse_dt(r["created_at"])
            if dt is None:
                continue
            local = dt.astimezone(IST)
            if local.strftime("%Y-%m-%d") == day:
                count += 1
        except Exception:
            continue
    return count


def ref_prior_touch(db, slug: str, days: int = 60):
    """Cross-campaign: the most recent DM/email/referral touch for a slug within `days`."""
    slug = ref_normalize_slug(slug)
    if not slug:
        return None
    rows = db.conn.execute(
        "SELECT p.id, p.campaign_id, p.status, p.dm_sent_at, p.accepted_at, p.updated_at,"
        "       MAX(COALESCE(p.dm_sent_at, p.accepted_at, p.updated_at)) AS touched"
        " FROM referral_prospects p WHERE p.linkedin_url=?"
        "   AND p.status IN ('dm_sent','replied','referred','followup_drafted')"
        " GROUP BY p.id ORDER BY touched DESC", (slug,)).fetchall()
    from datetime import datetime as _dt, timezone as _tz, timedelta as _td
    now = _dt.now(_tz.utc)
    for r in rows:
        touched = _parse_dt(r["touched"])
        if touched and (now - touched) <= _td(days=days):
            return r
    return None


def ref_funnel(db, campaign_id: int | None = None) -> dict:
    sql = ("SELECT status, COUNT(*) AS n FROM referral_prospects"
           + (" WHERE campaign_id=? GROUP BY status" if campaign_id else " GROUP BY status"))
    rows = db.conn.execute(sql, ((int(campaign_id),) if campaign_id else ())).fetchall()
    funnel = {r["status"]: int(r["n"]) for r in rows}
    funnel["total"] = sum(funnel.values())
    return funnel
