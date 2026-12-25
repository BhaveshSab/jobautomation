"""Day-4 / Day-10 follow-ups with strict thread inspection (reply / bounce / OOO). Never auto-sent.

Invariants:
- Day-4 and Day-10 are measured from the ORIGINAL initial-email sent_at (never reset by follow-ups).
- Before queueing OR sending a follow-up, inspect the Gmail thread:
    human reply  -> lead.status='replied' + cancel all pending follow-ups
    bounce/DSN   -> lead.status='bounced' + cancel all pending follow-ups
    OOO/auto-reply -> defer bump for 3 days (never treat OOO as a human reply)
    check fails  -> FAIL CLOSED (do not queue/send blind bumps)
- Duplicate prevention: never queue a stage already pending/sent/gmail_draft/skipped.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from . import gmail
from .db import Database
from .gemini import GeminiClient
from .models import Lead
from .prompts import build_followup_prompt
from .profile import load_profile

log = logging.getLogger("jobauto.followups")


def _parse_iso(s: str) -> datetime | None:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def sync_gmail_drafts(settings, db: Database) -> int:
    """SEND_MODE=draft leads stay 'gmail_draft' until Gmail Sent folder confirms a real send.

    Once confirmed, status -> 'sent' and sent_at is set to the REAL send timestamp from Gmail
    (so Day-4/Day-10 follow-ups anchor to actual delivery, not draft creation).
    """
    synced = 0
    try:
        rows = db.conn.execute(
            "SELECT id, contact_email, subject, created_at, gmail_message_id FROM leads WHERE status='gmail_draft' AND contact_email != ''"
        ).fetchall()
    except Exception:  # noqa: BLE001
        return 0
    for r in rows:
        after = _parse_iso(r["created_at"])
        after_epoch = int(after.timestamp()) if after else 0
        try:
            found = gmail.find_sent_message(settings, r["contact_email"], r["subject"] or "", after_epoch)
        except Exception:  # noqa: BLE001
            continue
        if found and found.get("epoch"):
            sent_iso = datetime.fromtimestamp(found["epoch"], tz=timezone.utc).isoformat(timespec="seconds")
            db.update_lead(r["id"], status="sent", sent_at=sent_iso,
                           gmail_message_id=found.get("id") or found.get("message_id") or "",
                           gmail_thread_id=found.get("threadId") or "", followup_stage=0)
            synced += 1
    return synced


def due_leads(db: Database, now: datetime | None = None) -> list[tuple]:
    """Returns [(lead_row, next_stage)] for sent leads old enough for their next follow-up."""
    now = now or datetime.now(timezone.utc)
    out = []
    for row in db.followups_due():
        sent = _parse_iso(row["sent_at"])
        if not sent:
            continue
        age_days = (now - sent).total_seconds() / 86400.0
        stage = int(row["followup_stage"] or 0)
        cand = None
        if stage == 0 and age_days >= 4.0:
            cand = 1
        elif stage <= 1 and age_days >= 10.0:
            cand = 2
        if cand is None:
            continue
        # Never create duplicates for a stage already queued/sent/drafted/skipped
        if db.has_active_or_handled_followup(row["id"], cand):
            continue
        # Respect OOO deferral window
        defer_raw = db.kv_get(f"followup_defer:{row['id']}", "")
        defer_dt = _parse_iso(defer_raw) if defer_raw else None
        if defer_dt and defer_dt > now:
            continue
        out.append((row, cand))
    return out


def queue_followups(settings, db: Database, *, dry_run: bool = False, check_replies: bool = True,
                    gemini: GeminiClient | None = None) -> dict:
    gemini = gemini or GeminiClient(settings)
    profile = load_profile()
    now = datetime.now(timezone.utc)
    created = replied_marked = bounced_marked = auto_deferred = unchecked = 0
    details: list[str] = []

    if check_replies and not dry_run:
        try:
            synced = sync_gmail_drafts(settings, db)
            if synced:
                details.append(f"synced {synced} manually-sent Gmail draft(s) to status='sent'")
        except Exception as e:  # noqa: BLE001
            log.info("draft-to-sent sync skipped: %s", type(e).__name__)

    for row, stage in due_leads(db):
        if row["status"] != "sent":
            continue
        if db.has_active_or_handled_followup(row["id"], stage):
            continue

        if check_replies:
            try:
                insp = gmail.inspect_thread_for_lead(settings, row)
            except Exception as e:  # noqa: BLE001
                insp = {"checked": False, "detail": f"thread inspection exception: {type(e).__name__}"}

            if insp.get("bounce"):
                if not dry_run:
                    db.mark_lead_bounced(row["id"])
                bounced_marked += 1
                details.append(f"BOUNCE → status=bounced, follow-ups cancelled: {row['contact_email']} ({insp.get('detail', '')[:100]})")
                continue
            if insp.get("reply"):
                if not dry_run:
                    db.mark_lead_replied(row["id"])
                replied_marked += 1
                details.append(f"REPLY → status=replied, follow-ups cancelled: {row['contact_email']} ({insp.get('detail', '')[:100]})")
                continue
            if insp.get("auto_reply"):
                # Auto-responder / OOO: NOT a human reply — defer bump & flag for review
                if not dry_run:
                    until = (now + timedelta(days=3)).isoformat(timespec="seconds")
                    db.kv_set(f"followup_defer:{row['id']}", until)
                    db.update_lead(row["id"], last_error=f"deferred for review (auto-reply/OOO): {insp.get('detail', '')[:150]}")
                auto_deferred += 1
                details.append(f"AUTO-REPLY/OOO → follow-up deferred 3 days: {row['company']} ({insp.get('detail', '')[:100]})")
                continue
            if not insp.get("checked"):
                # FAIL CLOSED: never bump when we cannot confirm whether they replied/bounced
                unchecked += 1
                details.append(f"UNCHECKED thread → skipped follow-up for {row['company']} (run jobauto gmail-auth, or pass --no-check to override): {insp.get('detail', '')[:100]}")
                continue

        if dry_run:
            details.append(f"would queue day-{4 if stage == 1 else 10} follow-up for {row['company']} <{row['contact_email']}>")
            created += 1
            continue

        lead = Lead.from_row(row)
        lead.id = row["id"]
        prompt = build_followup_prompt(lead, stage, profile)
        parsed = gemini.draft_followup(prompt) if gemini.available else None
        if not parsed or not parsed.get("body"):
            details.append(f"gemini failed to draft follow-up for {row['company']} — skipped")
            continue
        if db.has_active_or_handled_followup(row["id"], stage):
            continue  # race guard
        db.insert_followup(row["id"], stage, str(parsed.get("subject") or f"Following up — {row['company']}")[:120],
                           str(parsed["body"]))
        created += 1
        details.append(f"queued day-{4 if stage == 1 else 10} follow-up for {row['company']}")

    return {"created": created, "replied_marked": replied_marked, "bounced_marked": bounced_marked,
            "auto_deferred": auto_deferred, "unchecked": unchecked, "details": details, "dry_run": dry_run}
