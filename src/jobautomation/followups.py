"""Day-4 / Day-10 follow-ups with strict thread inspection (reply / bounce / OOO).

Follow-ups are SENT AUTOMATICALLY (not saved as drafts, no approval tap needed) via auto_send_followups
when FOLLOWUP_AUTO_SEND=1 — user instruction overrides the earlier draft-only rule for follow-ups ONLY.
Initial cold emails still stay in Gmail Drafts (SEND_MODE=draft).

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
import re
from datetime import datetime, timedelta, timezone

from . import gmail
from .config import redact_secrets
from .db import Database, utcnow
from .gemini import GeminiClient, contains_banned_phrase, has_placeholder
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


def _followup_days(settings) -> tuple[float, float]:
    """(day_1, day_2) after the original send when follow-ups become due (FOLLOWUP_DAY_1/2)."""
    d1 = max(1.0, float(getattr(settings, "followup_day_1", 4) or 4))
    d2 = max(d1 + 1.0, float(getattr(settings, "followup_day_2", 10) or 10))
    return d1, d2


def due_leads(db: Database, now: datetime | None = None, *, day1: float = 4.0,
              day2: float = 10.0) -> list[tuple]:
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
        if stage == 0 and age_days >= day1:
            cand = 1
        elif stage <= 1 and age_days >= day2:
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
    day1, day2 = _followup_days(settings)
    created = replied_marked = bounced_marked = auto_deferred = unchecked = 0
    details: list[str] = []

    if check_replies and not dry_run:
        try:
            synced = sync_gmail_drafts(settings, db)
            if synced:
                details.append(f"synced {synced} manually-sent Gmail draft(s) to status='sent'")
        except Exception as e:  # noqa: BLE001
            log.info("draft-to-sent sync skipped: %s", type(e).__name__)

    for row, stage in due_leads(db, day1=day1, day2=day2):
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

        day_label = int(day1) if stage == 1 else int(day2)
        if dry_run:
            details.append(f"would queue day-{day_label} follow-up for {row['company']} <{row['contact_email']}>")
            created += 1
            continue

        lead = Lead.from_row(row)
        lead.id = row["id"]
        prompt = build_followup_prompt(lead, stage, profile, day=day_label)
        parsed = gemini.draft_followup(prompt) if gemini.available else None
        if not parsed or not parsed.get("body"):
            details.append(f"gemini failed to draft follow-up for {row['company']} — skipped")
            continue
        if db.has_active_or_handled_followup(row["id"], stage):
            continue  # race guard
        base_subj = str(parsed.get("subject") or f"Following up: {row['company']}").replace("—", ",")[:120]
        db.insert_followup(row["id"], stage, base_subj, str(parsed["body"]).replace("—", ","))
        created += 1
        details.append(f"queued day-{day_label} follow-up for {row['company']}")

    return {"created": created, "replied_marked": replied_marked, "bounced_marked": bounced_marked,
            "auto_deferred": auto_deferred, "unchecked": unchecked, "details": details, "dry_run": dry_run}


# ---------------- automatic follow-up sending (NO drafts, NO approval tap) ----------------
def _clean_fu_body(text: str) -> str:
    t = str(text or "").strip().replace("—", ", ").replace(",,", ",").replace(" ,", ",")
    t = re.sub(r"[ \t]{2,}", " ", t)
    lines = [ln for ln in t.splitlines() if ln.strip()]
    if lines and lines[-1].strip() in ("Bhavesh.", "Bhavesh Sabnani."):
        lines[-1] = lines[-1].strip()[:-1]
    t = "\n".join(lines).strip()
    if t and not t.rstrip().endswith(("Bhavesh", "Bhavesh Sabnani")):
        t = t.rstrip() + "\nBhavesh"
    return t


def _validate_fu_body(body: str) -> str | None:
    words = len(body.split())
    if words < 20 or words > 65:
        return f"follow-up body {words} words (target 30-50 words)"
    if "—" in body:
        return "em-dash present"
    b = contains_banned_phrase(body)
    if b:
        return f"banned phrase {b!r}"
    if has_placeholder(body) or "{{" in body:
        return "placeholder present"
    return None


def _send_telegram_note(settings, text: str) -> None:
    if not (settings.telegram_bot_token and settings.telegram_chat_id):
        return
    try:
        from .telegram import TelegramBot
        TelegramBot(settings.telegram_bot_token, settings.telegram_chat_id).send_text(text[:3900])
    except Exception as e:  # noqa: BLE001
        log.info("follow-up Telegram notification failed: %s", type(e).__name__)


def auto_send_followups(settings, db: Database, *, dry_run: bool = False, check_replies: bool = True,
                        gemini: GeminiClient | None = None, notify: bool = True) -> dict:
    """Draft and immediately SEND due Day-4 / Day-10 follow-ups in the original Gmail thread.

    Never creates a Gmail draft for follow-ups. Fails closed on unchecked Gmail threads,
    cancels on reply/bounce, defers 3 days on OOO, and respects daily caps.
    """
    gemini = gemini or GeminiClient(settings)
    profile = load_profile()
    now = datetime.now(timezone.utc)
    day1, day2 = _followup_days(settings)
    sent = replied_marked = bounced_marked = auto_deferred = unchecked = skipped = 0
    details: list[str] = []

    if check_replies and not dry_run:
        try:
            synced = sync_gmail_drafts(settings, db)
            if synced:
                details.append(f"synced {synced} manually-sent Gmail draft(s) to status='sent'")
        except Exception as e:  # noqa: BLE001
            log.info("draft-to-sent sync skipped: %s", type(e).__name__)

    fu_cap = max(0, int(getattr(settings, "followup_daily_cap", 10) or 0))
    send_cap = max(0, int(getattr(settings, "daily_send_cap", 10) or 0))
    effective_cap = min(fu_cap, send_cap) if send_cap else fu_cap

    for row, stage in due_leads(db, day1=day1, day2=day2):
        if sent >= effective_cap:
            details.append(f"follow-up daily cap ({effective_cap}) reached — remaining due next run")
            break
        if row["status"] != "sent" or not (row["contact_email"] or "").strip():
            continue
        if db.has_active_or_handled_followup(row["id"], stage):
            continue
        vstatus = (row["verify_status"] or "unknown").lower()
        if vstatus in ("invalid", "bounced"):
            skipped += 1
            continue
        if check_replies and vstatus not in settings.sendable_verify_statuses and not row["manual_override"]:
            skipped += 1
            details.append(f"Skipped follow-up for {row['company']}: verify_status={vstatus} not in sendable set")
            continue

        thread_id = row["gmail_thread_id"] or ""
        rfc_id = ""
        if check_replies:
            try:
                insp = gmail.inspect_thread_for_lead(settings, row)
            except Exception as e:  # noqa: BLE001
                insp = {"checked": False, "detail": f"thread inspection exception: {type(e).__name__}"}

            if insp.get("bounce"):
                if not dry_run:
                    db.mark_lead_bounced(row["id"])
                bounced_marked += 1
                details.append(f"BOUNCE -> status=bounced, follow-ups cancelled: {row['contact_email']}")
                continue
            if insp.get("reply"):
                if not dry_run:
                    db.mark_lead_replied(row["id"])
                replied_marked += 1
                details.append(f"REPLY -> status=replied, follow-ups cancelled: {row['contact_email']}")
                continue
            if insp.get("auto_reply"):
                if not dry_run:
                    until = (now + timedelta(days=3)).isoformat(timespec="seconds")
                    db.kv_set(f"followup_defer:{row['id']}", until)
                    db.update_lead(row["id"], last_error=f"deferred for review (auto-reply/OOO): {insp.get('detail', '')[:150]}")
                auto_deferred += 1
                details.append(f"AUTO-REPLY/OOO -> deferred 3 days: {row['company']}")
                continue
            if not insp.get("checked"):
                # FAIL CLOSED: never auto-send when we cannot confirm reply/bounce state
                unchecked += 1
                details.append(f"UNCHECKED thread -> skipped auto follow-up for {row['company']}: {insp.get('detail', '')[:100]}")
                continue
            thread_id = insp.get("thread_id") or thread_id
            rfc_id = insp.get("rfc_message_id") or ""

        day_label = int(day1) if stage == 1 else int(day2)
        if dry_run:
            sent += 1
            details.append(f"would AUTO-SEND day-{day_label} follow-up to {row['contact_email']} ({row['company']})")
            continue
        if not gemini.available:
            skipped += 1
            details.append(f"Gemini unavailable -> could not draft follow-up for {row['company']}")
            continue

        lead = Lead.from_row(row)
        lead.id = row["id"]
        body_clean = ""
        note = ""
        for _attempt in range(2):
            prompt = build_followup_prompt(lead, stage, profile, day=day_label)
            if note:
                prompt += f"\nFIX REQUIRED: {note}\n"
            parsed = gemini.draft_followup(prompt) if gemini.available else None
            if not parsed or not parsed.get("body"):
                note = "previous call failed to return JSON body"
                continue
            body_clean = _clean_fu_body(parsed["body"])
            err = _validate_fu_body(body_clean)
            if not err:
                break
            note = err
            body_clean = ""
        if not body_clean:
            skipped += 1
            details.append(f"follow-up drafting failed validation for {row['company']} — will retry next window")
            continue

        base_subj = re.sub(r"(?i)^(re:\s*)+", "", (row["subject"] or f"Remote internship at {row['company']}")).replace("—", ",").strip()
        subject = f"Re: {base_subj}"[:120]
        # Claim stage BEFORE sending so a concurrent worker/restart can never send twice
        fid = db.insert_followup(row["id"], stage, subject, body_clean, status="pending_approval")
        try:
            result = gmail.send_or_draft(
                settings, to_addr=row["contact_email"], subject=subject, body=body_clean,
                attachment_path=None, thread_id=thread_id, in_reply_to=rfc_id,
                references=rfc_id, force_send=True,
            )
        except Exception as e:  # noqa: BLE001
            db.update_followup(fid, status="failed")
            skipped += 1
            details.append(f"Gmail send failed for follow-up to {row['contact_email']}: {redact_secrets(str(e))[:150]}")
            continue
        if result.get("mode") != "sent":
            db.update_followup(fid, status="failed")
            skipped += 1
            details.append(f"Unexpected non-sent response for follow-up to {row['contact_email']}")
            continue

        db.update_followup(fid, status="sent", sent_at=utcnow())
        new_stage = max(int(row["followup_stage"] or 0), stage)
        db.update_lead(row["id"], followup_stage=new_stage,
                       gmail_thread_id=result.get("threadId") or thread_id, last_error="")
        sent += 1
        details.append(f"AUTO-SENT Day-{day_label} follow-up -> {row['contact_email']} ({row['company']})")
        if notify:
            # Telegram gets a one-line receipt only (never the full email body)
            from .autodraft import compact_sent_line
            _send_telegram_note(
                settings,
                compact_sent_line(row, prefix=f"Follow-up Day-{day_label} sent to the - "),
            )

    return {"sent": sent, "created": sent, "replied_marked": replied_marked,
            "bounced_marked": bounced_marked, "auto_deferred": auto_deferred,
            "unchecked": unchecked, "skipped": skipped, "details": details, "dry_run": dry_run}


def maybe_auto_send_followups(settings, db: Database, *, force: bool = False) -> dict | None:
    """Bot-loop hook: auto-send due follow-ups at most once per FOLLOWUP_INTERVAL_MINUTES."""
    if not getattr(settings, "followup_auto_send", True):
        return None
    now = datetime.now(timezone.utc)
    last_raw = db.kv_get("followup:last_auto_run", "")
    interval_min = max(15, int(getattr(settings, "followup_interval_minutes", 45) or 45))
    if not force and last_raw:
        last_dt = _parse_iso(last_raw)
        if last_dt and (now - last_dt).total_seconds() < interval_min * 60:
            return None
    db.kv_set("followup:last_auto_run", now.isoformat(timespec="seconds"))
    return auto_send_followups(settings, db, dry_run=False, check_replies=True)
