"""Day-4 / Day-10 follow-ups with reply detection. Created as pending_approval — never auto-sent."""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from . import gmail
from .db import Database
from .gemini import GeminiClient
from .models import Lead
from .prompts import build_followup_prompt
from .profile import load_profile

log = logging.getLogger("jobauto.followups")


def due_leads(db: Database, now: datetime | None = None) -> list[tuple]:
    """Returns [(lead_row, next_stage)] for sent leads old enough for their next follow-up."""
    now = now or datetime.now(timezone.utc)
    out = []
    for row in db.followups_due():
        try:
            sent = datetime.fromisoformat(str(row["sent_at"]).replace("Z", "+00:00"))
            if sent.tzinfo is None:
                sent = sent.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        age_days = (now - sent).days
        stage = int(row["followup_stage"] or 0)
        if stage == 0 and age_days >= 4:
            out.append((row, 1))
        elif stage == 1 and age_days >= 10:
            out.append((row, 2))
    return out


def queue_followups(settings, db: Database, *, dry_run: bool = False, check_replies: bool = True) -> dict:
    gemini = GeminiClient(settings)
    profile = load_profile()
    created = skipped_replied = 0
    details = []

    # reply detection first (needs Gmail token; if unavailable we say so rather than risk double-mailing)
    replied_emails = 0
    if check_replies:
        try:
            rows = db.conn.execute("SELECT DISTINCT contact_email FROM leads WHERE status='sent'").fetchall()
            for r in rows:
                em = r["contact_email"]
                sent_rows = db.conn.execute(
                    "SELECT MIN(sent_at) m FROM leads WHERE contact_email = ? AND status='sent'", (em,)).fetchone()
                try:
                    sent_epoch = datetime.fromisoformat(str(sent_rows["m"]).replace("Z", "+00:00")).timestamp()
                except Exception:  # noqa: BLE001
                    sent_epoch = 0
                if gmail.has_reply_from(settings, em, int(sent_epoch)):
                    db.mark_replied_by_email(em)
                    replied_emails += 1
        except SystemExit as e:
            log.warning("reply check unavailable: %s", e)
        except Exception as e:  # noqa: BLE001
            log.warning("reply check failed: %s", e)

    for row, stage in due_leads(db):
        if row["status"] != "sent":
            continue
        if dry_run:
            details.append(f"would queue stage {stage} for {row['company']} <{row['contact_email']}>")
            created += 1
            continue
        lead = Lead(**{k: row[k] for k in row.keys() if k in Lead.__dataclass_fields__})
        lead.id = row["id"]
        lead.stack_hits = [s for s in str(row["stack_hits"]).split(",") if s]
        prompt = build_followup_prompt(lead, stage, profile)
        parsed = gemini.draft_followup(prompt) if gemini.available else None
        if not parsed or not parsed.get("body"):
            details.append(f"gemini failed for {row['company']} — skipped")
            continue
        db.insert_followup(row["id"], stage, parsed.get("subject", f"Following up — {row['company']}")[:120],
                           parsed["body"])
        created += 1
        details.append(f"queued day-{'4' if stage == 1 else '10'} follow-up for {row['company']}")
    return {"created": created, "replied_marked": replied_emails, "details": details, "dry_run": dry_run}
