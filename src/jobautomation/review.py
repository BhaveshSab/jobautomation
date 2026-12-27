"""Human approval gate. Terminal UI + Telegram bot UI. Nothing sends without your tap."""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone

from . import gmail
from .config import redact_secrets
from .db import Database, utcnow
from .gemini import GeminiClient
from .profile import load_profile
from .models import DRAFT_PENDING_STATUSES, Lead
from .pipeline import _draft_for_lead, DraftValidationError

log = logging.getLogger("jobauto.review")


def _get(row, key: str, default=""):
    try:
        v = row[key]
        return default if v is None else v
    except Exception:  # noqa: BLE001
        return getattr(row, key, default)


def format_attempts(raw, limit: int = 8) -> str:
    """Compact one-line audit summary for finder_attempts / verifier_attempts (JSON list)."""
    if not raw:
        return ""
    items = raw
    if isinstance(raw, str):
        try:
            items = json.loads(raw)
        except (ValueError, TypeError):
            return raw[:200]
    if not isinstance(items, list):
        return ""
    parts = []
    for it in items[:limit]:
        if not isinstance(it, dict):
            continue
        p = str(it.get("provider") or "?")
        o = str(it.get("outcome") or "?")
        r = str(it.get("error_code_or_reason") or "")
        parts.append(f"{p}:{o}" + (f"({r})" if r else ""))
    if len(items) > limit:
        parts.append(f"+{len(items) - limit} more")
    return " -> ".join(parts)


def _resume_exists(p: str) -> bool:
    import os
    return bool(p) and os.path.exists(os.path.expanduser(p))


def render_card(row) -> str:
    status_v = (_get(row, "verify_status") or "unknown")
    if status_v in ("accept-all", "accept_all"):
        status_v = "catch_all"
    ver_status = _get(row, "email_verification_status") or status_v
    if ver_status in ("accept-all", "accept_all"):
        ver_status = "catch_all"
    provider = _get(row, "email_provider") or "manual/unknown"
    verifier = _get(row, "email_verifier") or "none"
    role = _get(row, "contact_role") or "unknown"
    track = _get(row, "resume_track") or "ai"
    attachment = _get(row, "application_link") or ""
    source = _get(row, "source") or ""
    funding_tier = _get(row, "funding_tier", 0) or 0
    lines = [
        f"🆕 Lead #{_get(row, 'id')} · {_get(row, 'company') or '?'}  [{source}]",
        f"Score {_get(row, 'score')}/100 · Funding tier {funding_tier} · Status {_get(row, 'status')}",
        f"Provider: {provider} · Verifier: {verifier} · Verification: {ver_status}",
        f"To: {_get(row, 'contact_name') or '?'} <{_get(row, 'contact_email')}> — {role}",
        f"Work mode: {_get(row, 'work_mode') or '?'} · Pay: {_get(row, 'pay_status') or '?'}",
        f"Why now: {_get(row, 'funding_summary') or _get(row, 'role')}",
        f"Subject: {_get(row, 'subject')}",
        f"Track: {track} · Project: {_get(row, 'matched_project')}",
    ]
    finder_trail = format_attempts(_get(row, "finder_attempts"))
    verifier_trail = format_attempts(_get(row, "verifier_attempts"))
    if finder_trail:
        lines.append(f"Finder trail: {finder_trail}")
    if verifier_trail:
        lines.append(f"Verifier trail: {verifier_trail}")
    if _get(row, "apply_deadline"):
        lines.append(f"⏰ DEADLINE (priority review): {_get(row, 'apply_deadline')}")
    if _get(row, "personalization_evidence"):
        lines.append(f"Evidence: \"{_get(row, 'personalization_evidence')[:180]}\"")
    if attachment:
        label = "Application link (Himalayas, verbatim)" if source == "himalayas" else "Application link"
        lines.append(f"{label}: {attachment}")
    if _get(row, "review_blocked", 0):
        lines.append("⛔ REVIEW-BLOCKED — hard linter errors survived the rewrite; this draft is NOT ready to send")
    body = (_get(row, "body") or "").strip()
    out = "\n".join(lines) + f"\n\n{body}\n"
    audit_summary = (_get(row, "audit_summary") or "").strip()
    if audit_summary:
        out += f"\n--- Shared engine audit ---\n{audit_summary}\n"
    if _get(row, "linkedin_dm") or _get(row, "linkedin_comment"):
        out += (
            f"\n--- Companion LinkedIn copy (for you to paste) ---\n"
            f"Comment: {_get(row, 'linkedin_comment') or '(none)'}\n"
            f"DM: {_get(row, 'linkedin_dm') or '(none)'}\n"
            f"Connect note: {_get(row, 'linkedin_connect_note') or '(none)'}\n"
        )
    return out


def render_followup_card(row) -> str:
    return (
        f"🔁 Day-{'4' if row['stage'] == 1 else '10'} follow-up #{row['id']} → {row['company']} "
        f"<{row['contact_email']}>\nSubject: {row['subject']}\n\n{row['body']}\n"
    )


def _respect_send_spacing(settings, db: Database):
    """Sleep only BEFORE a new send if the previous send was too recent — never block Telegram callbacks afterwards."""
    if settings.send_delay_seconds <= 0:
        return
    last_iso = db.last_send_at()
    if last_iso:
        try:
            last_dt = datetime.fromisoformat(last_iso.replace("Z", "+00:00"))
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
            elapsed = (datetime.now(timezone.utc) - last_dt).total_seconds()
            wait = float(settings.send_delay_seconds) - elapsed
            if wait > 0:
                time.sleep(min(wait, float(settings.send_delay_seconds)))
        except ValueError:
            pass


def _claim_lead_for_approval(lead_id: int, db: Database) -> bool:
    """Atomic status transition so double taps / concurrent workers can never send the same email twice."""
    placeholders = ",".join("?" for _ in DRAFT_PENDING_STATUSES)
    cur = db.conn.execute(
        f"UPDATE leads SET status='approved', updated_at=? WHERE id=? AND status IN ({placeholders})",
        (utcnow(), lead_id, *DRAFT_PENDING_STATUSES),
    )
    db.conn.commit()
    return cur.rowcount == 1


RESUME_TRACKS = ("ai", "backend", "devops", "frontend")


def resume_path_for_track(settings, track: str) -> str:
    """Map resume_track to the matching tailored PDF path (hw_ai/legacy/unknown fall back to AI resume)."""
    t = str(track or "").strip().lower()
    if t == "backend":
        return settings.backend_resume_path
    if t == "devops":
        return getattr(settings, "devops_resume_path", "") or settings.backend_resume_path
    if t == "frontend":
        return getattr(settings, "frontend_resume_path", "") or settings.backend_resume_path
    return settings.ai_resume_path


def approve_lead(lead_id: int, settings, db: Database, *, manual_override: bool = False) -> tuple[bool, str]:
    row = db.get_lead(lead_id)
    if row is None:
        return False, f"lead {lead_id} not found"
    allow_override = bool(manual_override or row["manual_override"])
    if row["status"] not in DRAFT_PENDING_STATUSES:
        return False, f"lead {lead_id} is not awaiting approval (status={row['status']})"
    if _get(row, "review_blocked", 0) and not manual_override:
        return False, (f"⛔ lead {lead_id} is REVIEW-BLOCKED (hard linter errors survived the rewrite) — "
                       f"regenerate or fix the draft before approving; nothing was sent or saved")

    sending = settings.send_mode == "send"
    if sending and db.sends_made_today() >= settings.daily_send_cap:
        return False, f"daily send cap ({settings.daily_send_cap}) reached"
    if not (row["contact_email"] or "").strip():
        return False, "lead has no recipient email"

    status_ver = (row["verify_status"] or "unknown")
    if status_ver in ("accept-all", "accept_all"):
        status_ver = "catch_all"
    if sending:
        allowed = settings.sendable_verify_statuses
        if status_ver not in allowed and not allow_override:
            return False, (f"⛔ NOT sending: email verify_status={status_ver!s} "
                           f"(need one of {sorted(allowed)}). Use set-email to supply a verified address, or SEND_MODE=draft.")

    attach_pdf = _get(row, "attach_resume", 1)
    attachment = resume_path_for_track(settings, row["resume_track"]) if attach_pdf else None
    prev_status = row["status"]
    if not _claim_lead_for_approval(lead_id, db):
        return False, f"lead {lead_id} is already being approved/processed — duplicate tap ignored"

    _respect_send_spacing(settings, db)
    try:
        result = gmail.send_or_draft(
            settings, to_addr=row["contact_email"], subject=row["subject"],
            body=row["body"], attachment_path=attachment)
    except Exception as e:  # noqa: BLE001
        msg = redact_secrets(str(e))[:300]
        db.update_lead(lead_id, status=prev_status, last_error=msg)
        return False, f"Gmail error: {msg}"

    if result["mode"] == "sent":
        db.update_lead(lead_id, status="sent", sent_at=utcnow(), followup_stage=0,
                       gmail_message_id=result.get("message_id") or result.get("id") or "",
                       gmail_thread_id=result.get("threadId") or "", last_error="")
        verb = "SENT via Gmail"
    else:
        # Gmail draft saved — NOT sent yet. Leave sent_at empty until Gmail confirms the real send.
        db.update_lead(lead_id, status="gmail_draft", sent_at="",
                       gmail_draft_id=result.get("id") or "",
                       gmail_message_id=result.get("message_id") or "",
                       gmail_thread_id=result.get("threadId") or "", last_error="")
        verb = "saved as Gmail DRAFT (review in Gmail Drafts, then hit Send yourself)"

    extra = ("  (resume PDF offered on reply, not attached)" if not attachment else
             ("" if _resume_exists(attachment) else "  ⚠ resume PDF not found on disk — saved/sent WITHOUT attachment"))
    return True, f"✅ {verb} → {row['contact_email']}{extra}"


def save_draft_without_recipient(lead_id: int, settings, db: Database) -> tuple[bool, str]:
    """Create a Gmail DRAFT with NO To: address (portal-only job alerts without a public email).

    User fills To: in Gmail (or just clicks the application link) before sending. Never sends.
    """
    row = db.get_lead(lead_id)
    if row is None:
        return False, f"lead {lead_id} not found"
    if row["status"] not in DRAFT_PENDING_STATUSES:
        return False, f"lead {lead_id} is not awaiting approval (status={row['status']})"
    if _get(row, "review_blocked", 0):
        return False, (f"⛔ lead {lead_id} is REVIEW-BLOCKED (hard linter errors survived the rewrite) — "
                       f"regenerate or fix the draft before saving it as a Gmail draft")
    if not (row["subject"] or "").strip() or not (row["body"] or "").strip():
        return False, "lead has no subject/body"
    attach_pdf = _get(row, "attach_resume", 1)
    attachment = resume_path_for_track(settings, row["resume_track"]) if attach_pdf else None
    prev_status = row["status"]
    if not _claim_lead_for_approval(lead_id, db):
        return False, f"lead {lead_id} is already being processed"
    try:
        result = gmail.send_or_draft(settings, to_addr="", subject=row["subject"],
                                     body=row["body"], attachment_path=attachment)
    except Exception as e:  # noqa: BLE001
        msg = redact_secrets(str(e))[:300]
        db.update_lead(lead_id, status=prev_status, last_error=msg)
        return False, f"Gmail error: {msg}"
    if result.get("mode") != "draft":
        # Paranoia guard: we only ever auto-save drafts
        return False, "unexpected non-draft Gmail response — check Gmail Sent immediately"
    db.update_lead(lead_id, status="gmail_draft", sent_at="",
                   gmail_draft_id=result.get("id") or "",
                   gmail_message_id=result.get("message_id") or "",
                   gmail_thread_id=result.get("threadId") or "", last_error="")
    extra = ("  (resume PDF offered on reply, not attached)" if not attachment else
             ("" if _resume_exists(attachment) else "  ⚠ resume PDF not found on disk"))
    return True, f"✅ saved as Gmail DRAFT with no To: address (fill To: in Gmail Drafts){extra}"


def ensure_gmail_draft(lead_id: int, settings, db: Database) -> tuple[bool, str]:
    """Save a drafted lead into Gmail Drafts (never sends). Uses recipient if present, else leaves To: blank."""
    row = db.get_lead(lead_id)
    if row is None:
        return False, f"lead {lead_id} not found"
    if _get(row, "review_blocked", 0):
        return False, (f"⛔ lead {lead_id} is REVIEW-BLOCKED (hard linter errors survived the rewrite) — "
                       f"not saved to Gmail; regenerate or fix the draft first")
    if row["status"] == "gmail_draft" and row["gmail_draft_id"]:
        return True, f"already saved as Gmail DRAFT ({row['gmail_draft_id']})"
    if row["contact_email"]:
        return approve_lead(lead_id, settings, db)
    return save_draft_without_recipient(lead_id, settings, db)


def skip_lead(lead_id: int, db: Database) -> str:
    db.update_lead(lead_id, status="skipped")
    return f"⏭ Skipped lead {lead_id}"


def regen_lead(lead_id: int, settings, db: Database, note: str = "") -> tuple[bool, str]:
    row = db.get_lead(lead_id)
    if row is None:
        return False, f"lead {lead_id} not found"
    lead = Lead.from_row(row)
    lead.id = lead_id
    gemini = GeminiClient(settings)
    profile = load_profile()
    try:
        lead = _draft_for_lead(lead, settings, db, gemini, profile, note=note)
    except DraftValidationError as e:
        return False, f"regen failed: {e}"
    db.update_lead(lead_id, fit=lead.fit, subject=lead.subject, body=lead.body,
                   matched_project=lead.matched_project, one_line_hook=lead.one_line_hook,
                   resume_track=lead.resume_track, status="drafted", last_error="",
                   attach_resume=int(lead.attach_resume),
                   personalization_evidence=lead.personalization_evidence,
                   apply_deadline=lead.apply_deadline,
                   linkedin_comment=lead.linkedin_comment, linkedin_dm=lead.linkedin_dm,
                   linkedin_connect_note=lead.linkedin_connect_note,
                   audit_json=lead.audit_json, audit_summary=lead.audit_summary,
                   review_blocked=int(bool(lead.review_blocked)))
    return True, f"🔁 Regenerated: {lead.subject}"


def release_held_lead(lead_id: int, settings, db: Database, *, allow_send_catchall: bool = False) -> tuple[bool, str]:
    """Manual review action for held_accept_all leads: mark reviewed & draft it for approval.

    allow_send_catchall=True also sets manual_override so approve_lead may SEND a catch-all
    even when ALLOW_ACCEPT_ALL_SEND=0 (an explicit per-lead human override).
    """
    row = db.get_lead(lead_id)
    if row is None:
        return False, f"lead {lead_id} not found"
    if row["status"] != "held_accept_all":
        return False, f"lead {lead_id} status is {row['status']}, not held_accept_all"
    db.update_lead(lead_id, manual_override=1 if allow_send_catchall else row["manual_override"], status="enriched", last_error="")
    gemini = GeminiClient(settings)
    if not gemini.available:
        return True, f"Released lead {lead_id} to enriched pool (set GEMINI_API_KEY then run jobauto draft-pending)"
    profile = load_profile()
    lead = Lead.from_row(db.get_lead(lead_id))
    try:
        _draft_for_lead(lead, settings, db, gemini, profile)
    except DraftValidationError as e:
        db.update_lead(lead_id, status="enriched", last_error=f"draft: {e}")
        return False, f"released to pool, but draft failed: {e}"
    db.update_lead(lead_id, fit=lead.fit, subject=lead.subject, body=lead.body,
                   matched_project=lead.matched_project, one_line_hook=lead.one_line_hook,
                   resume_track=lead.resume_track, status="drafted", last_error="",
                   attach_resume=int(lead.attach_resume),
                   personalization_evidence=lead.personalization_evidence,
                   apply_deadline=lead.apply_deadline,
                   linkedin_comment=lead.linkedin_comment, linkedin_dm=lead.linkedin_dm,
                   linkedin_connect_note=lead.linkedin_connect_note,
                   audit_json=lead.audit_json, audit_summary=lead.audit_summary,
                   review_blocked=int(bool(lead.review_blocked)))
    return True, f"Released & drafted lead {lead_id} — run jobauto review to approve"


def approve_followup(followup_id: int, settings, db: Database) -> tuple[bool, str]:
    row = None
    for f in db.pending_followups():
        if f["id"] == followup_id:
            row = f
            break
    if row is None:
        return False, f"followup {followup_id} not found or not pending"

    lead_row = db.get_lead(row["lead_id"])
    if lead_row is None:
        return False, "parent lead not found"

    # LIVE thread check right before sending/queueing a follow-up (Section 8)
    try:
        insp = gmail.inspect_thread_for_lead(settings, lead_row)
    except Exception:  # noqa: BLE001
        insp = {"checked": False, "detail": "inspection error"}

    if lead_row["status"] in ("replied", "bounced"):
        db.update_followup(followup_id, status="cancelled")
        return False, f"⛔ Follow-up cancelled: lead already status={lead_row['status']}"
    if insp.get("bounce"):
        db.mark_lead_bounced(row["lead_id"])
        return False, "⛔ Follow-up cancelled: bounce detected in thread (status=bounced, all follow-ups cancelled)"
    if insp.get("reply"):
        db.mark_lead_replied(row["lead_id"])
        return False, "⛔ Follow-up cancelled: reply detected in thread (status=replied, all follow-ups cancelled)"
    sending = settings.send_mode == "send"
    if not insp.get("checked") and sending:
        return False, ("⛔ Cannot verify Gmail thread for replies/bounces — refusing blind follow-up. "
                       "Connect Gmail (jobauto gmail-auth) or use SEND_MODE=draft.")

    if sending and db.sends_made_today() >= settings.daily_send_cap:
        return False, f"daily send cap ({settings.daily_send_cap}) reached"
    if sending and lead_row["verify_status"] not in settings.sendable_verify_statuses and not lead_row["manual_override"]:
        return False, f"⛔ NOT sending: original email verify_status={lead_row['verify_status']}"

    # Atomic claim on follow-up row to block double taps
    cur = db.conn.execute("UPDATE followups SET status='approved' WHERE id=? AND status='pending_approval'", (followup_id,))
    db.conn.commit()
    if cur.rowcount != 1:
        return False, "follow-up already being processed — duplicate tap ignored"

    _respect_send_spacing(settings, db)
    try:
        result = gmail.send_or_draft(settings, to_addr=row["contact_email"],
                                     subject=row["subject"], body=row["body"],
                                     attachment_path=None,
                                     thread_id=lead_row["gmail_thread_id"] or "")
    except Exception as e:  # noqa: BLE001
        db.update_followup(followup_id, status="pending_approval")
        return False, f"Gmail error: {redact_secrets(str(e))[:200]}"

    fu_status = "sent" if result["mode"] == "sent" else "gmail_draft"
    db.update_followup(followup_id, status=fu_status, sent_at=utcnow())
    # CRITICAL: advance followup_stage but NEVER overwrite the original sent_at (keeps Day-4 / Day-10 clock intact)
    new_stage = max(int(lead_row["followup_stage"] or 0), int(row["stage"]))
    db.update_lead(row["lead_id"], followup_stage=new_stage,
                   gmail_thread_id=result.get("threadId") or lead_row["gmail_thread_id"] or "",
                   last_error="")
    verb = "sent" if result["mode"] == "sent" else "saved as Gmail draft"
    return True, f"✅ Follow-up {verb} → {row['contact_email']}"


def skip_followup(followup_id: int, db: Database) -> str:
    db.update_followup(followup_id, status="skipped")
    return f"⏭ Skipped follow-up {followup_id}"


# ----------------------- terminal UI -----------------------
def terminal_review(settings, db: Database):
    leads = list(db.list_leads(status="drafted", limit=30))
    followups = db.pending_followups()
    if not leads and not followups:
        print("Nothing pending approval. Run: jobauto run")
        return
    print(f"\n{len(leads)} lead(s) + {len(followups)} follow-up(s) pending.\n")
    for row in leads:
        print("=" * 78)
        print(render_card(row))
        cmd = input("[a]pprove & send / [s]kip / [r]egen / [q]uit: ").strip().lower()
        if cmd == "a":
            ok, msg = approve_lead(row["id"], settings, db)
            print(msg)
        elif cmd == "s":
            print(skip_lead(row["id"], db))
        elif cmd == "r":
            note = input("regen note (optional, enter to skip): ").strip()
            ok, msg = regen_lead(row["id"], settings, db, note=note)
            print(msg)
        elif cmd == "q":
            break
    for row in followups:
        if not _stdin_tty():
            break
        print("=" * 78)
        print(render_followup_card(row))
        cmd = input("[a]pprove / [s]kip / [q]uit: ").strip().lower()
        if cmd == "a":
            ok, msg = approve_followup(row["id"], settings, db)
            print(msg)
        elif cmd == "s":
            print(skip_followup(row["id"], db))
        elif cmd == "q":
            break


def _stdin_tty() -> bool:
    import sys
    return sys.stdin.isatty()


# ----------------------- telegram UI -----------------------
def telegram_review(settings, db: Database, bot, *, watch: bool = True):
    approve_label = "✅ Approve & SEND" if settings.send_mode == "send" else "✅ Approve → Gmail draft"
    sent_map: dict[str, int] = {}
    for row in db.list_leads(status="drafted", limit=30):
        mid = bot.send_card(render_card(row), f"lead:{row['id']}", approve_label)
        if mid:
            sent_map[f"lead:{row['id']}"] = mid
    for row in db.pending_followups():
        mid = bot.send_card(render_followup_card(row), f"fu:{row['id']}", approve_label)
        if mid:
            sent_map[f"fu:{row['id']}"] = mid
    pending = len(sent_map)
    bot.send_text(f"jobauto: {pending} item(s) awaiting your approval. Tap Approve/Skip/Regen on any card. /stop to exit.")
    if not watch or pending == 0:
        return
    offset = None
    print("Listening for Telegram callbacks… (Ctrl+C to stop)")
    while True:
        try:
            updates = bot.get_updates(offset, timeout=25)
        except KeyboardInterrupt:
            print("stopped")
            return
        for upd in updates:
            offset = upd["update_id"] + 1
            if "callback_query" in upd:
                cq = upd["callback_query"]
                data = cq.get("data", "")
                msg_id = (cq.get("message") or {}).get("message_id")
                try:
                    kind, ident, action = data.split(":")
                    ident_i = int(ident)
                except ValueError:
                    bot.answer(cq["id"], "bad payload")
                    continue
                if kind == "ja":
                    from .autofill.telegram_cards import mark_applied, enqueue_for_url
                    if action == "mark":
                        ok = mark_applied(db, ident_i)
                        bot.answer(cq["id"], "Marked Applied ✓" if ok else "Could not update")
                    elif action == "fill":
                        try:
                            row = db.conn.execute(
                                "SELECT application_link FROM manual_jobs WHERE id=?",
                                (ident_i,)).fetchone()
                        except Exception:
                            row = None
                        url = (row["application_link"] if row else "") or ""
                        if not url.startswith("http"):
                            bot.answer(cq["id"], "That job has no application URL")
                        else:
                            rid = enqueue_for_url(db, url)
                            bot.answer(cq["id"],
                                       "Queued ✓ — `jobauto autofill-worker` will open it and STOP before submit"
                                       if rid else "Could not queue — check logs")
                    else:
                        bot.answer(cq["id"], "unknown autofill action")
                    continue
                if kind == "lead":
                    if action == "approve":
                        ok, msg = approve_lead(ident_i, settings, db)
                    elif action == "skip":
                        ok, msg = True, skip_lead(ident_i, db)
                    else:
                        ok, msg = regen_lead(ident_i, settings, db, note="")
                else:
                    if action == "approve":
                        ok, msg = approve_followup(ident_i, settings, db)
                    elif action == "skip":
                        ok, msg = True, skip_followup(ident_i, db)
                    else:
                        bot.answer(cq["id"], "regen on follow-ups: run `jobauto followups` again")
                        continue
                bot.answer(cq["id"], msg[:180])
                if msg_id and kind == "lead":
                    row = db.get_lead(ident_i)
                    if row and action != "regen":
                        bot.edit(msg_id, f"{render_card(row)}\n\n—— {msg}")
                elif msg_id:
                    bot.edit(msg_id, f"follow-up #{ident_i}: {msg}")
            elif "message" in upd:
                text = (upd["message"].get("text") or "").strip()
                if text == "/stop":
                    bot.send_text("jobauto: approval watch stopped.")
                    return
                if text == "/list":
                    rows = db.list_leads(status="drafted", limit=20)
                    bot.send_text("Pending:\n" + ("\n".join(f"#{r['id']} {r['company']} — {r['subject']}" for r in rows) or "none"))
