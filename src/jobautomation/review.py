"""Human approval gate. Terminal UI + Telegram bot UI. Nothing sends without your tap."""
from __future__ import annotations

import logging
import random
import time
from datetime import datetime, timezone

from . import gmail
from .db import Database, utcnow
from .gemini import GeminiClient
from .prompts import build_draft_prompt
from .profile import load_profile
from .models import Lead
from .pipeline import _draft_for_lead, DraftValidationError

log = logging.getLogger("jobauto.review")


def render_card(row) -> str:
    keys = row.keys() if hasattr(row, "keys") else row.__dict__
    def g(k, default=""):
        try:
            return row[k]
        except Exception:  # noqa: BLE001
            return getattr(row, k, default)
    body = (g("body") or "").strip()
    return (
        f"🆕 Lead #{g('id')} · {g('company') or '?'}  [{g('source')}]\n"
        f"Score {g('score')}/100 · Verify {g('verify_status')} ({g('verify_detail')})\n"
        f"To: {g('contact_name') or '?'} <{g('contact_email')}> — {g('contact_role')}\n"
        f"Why now: {g('funding_summary') or g('role')}\n"
        f"Subject: {g('subject')}\n"
        f"Track: {g('resume_track')} · Project: {g('matched_project')}\n"
        f"\n{body}\n"
    )


def render_followup_card(row) -> str:
    return (
        f"🔁 Day-{'4' if row['stage'] == 1 else '10'} follow-up #{row['id']} → {row['company']} "
        f"<{row['contact_email']}>\nSubject: {row['subject']}\n\n{row['body']}\n"
    )


# ----------------------- actions -----------------------
def approve_lead(lead_id: int, settings, db: Database) -> tuple[bool, str]:
    row = db.get_lead(lead_id)
    if row is None:
        return False, f"lead {lead_id} not found"
    if row["status"] != "pending_approval":
        return False, f"lead {lead_id} is not pending (status={row['status']})"
    if db.sends_made_today() >= settings.daily_send_cap:
        return False, f"daily send cap ({settings.daily_send_cap}) reached"

    sending = settings.send_mode == "send"
    if sending:
        allowed = settings.sendable_verify_statuses
        if row["verify_status"] not in allowed:
            return False, (f"⛔ NOT sending: email verify_status={row['verify_status']!s} "
                           f"(need one of {sorted(allowed)}). Verify it, or use SEND_MODE=draft to save a Gmail draft.")
    attachment = settings.ai_resume_path if row["resume_track"] != "backend" else settings.backend_resume_path
    try:
        result = gmail.send_or_draft(
            settings, to_addr=row["contact_email"], subject=row["subject"],
            body=row["body"], attachment_path=attachment)
    except Exception as e:  # noqa: BLE001
        db.update_lead(lead_id, last_error=str(e)[:300])
        return False, f"Gmail error: {e}"

    if sending and settings.send_delay_seconds > 0:
        time.sleep(settings.send_delay_seconds + random.uniform(0, 20))

    db.update_lead(lead_id,
                   status="sent" if result["mode"] == "sent" else "gmail_draft",
                   sent_at=utcnow(), followup_stage=0)
    verb = "SENT via Gmail" if result["mode"] == "sent" else "saved as Gmail DRAFT (review in Gmail Drafts, then hit Send yourself)"
    extra = "" if _resume_exists(attachment) else "  ⚠ resume PDF not found on disk — sent WITHOUT attachment"
    return True, f"✅ {verb} → {row['contact_email']}{extra}"


def _resume_exists(p: str) -> bool:
    import os
    return bool(p) and os.path.exists(os.path.expanduser(p))


def skip_lead(lead_id: int, db: Database) -> str:
    db.update_lead(lead_id, status="skipped")
    return f"⏭ Skipped lead {lead_id}"


def regen_lead(lead_id: int, settings, db: Database, note: str = "") -> tuple[bool, str]:
    row = db.get_lead(lead_id)
    if row is None:
        return False, f"lead {lead_id} not found"
    lead = Lead(**{k: row[k] for k in row.keys() if k in Lead.__dataclass_fields__})
    lead.stack_hits = [s for s in str(row["stack_hits"]).split(",") if s]
    lead.id = lead_id
    gemini = GeminiClient(settings)
    profile = load_profile()
    try:
        lead = _draft_for_lead(lead, settings, db, gemini, profile, note=note)
    except DraftValidationError as e:
        return False, f"regen failed: {e}"
    db.update_lead(lead_id, fit=lead.fit, subject=lead.subject, body=lead.body,
                   matched_project=lead.matched_project, one_line_hook=lead.one_line_hook,
                   resume_track=lead.resume_track, status="pending_approval", last_error="")
    return True, f"🔁 Regenerated: {lead.subject}"


def approve_followup(followup_id: int, settings, db: Database) -> tuple[bool, str]:
    row = None
    for f in db.pending_followups():
        if f["id"] == followup_id:
            row = f
            break
    if row is None:
        return False, f"followup {followup_id} not found or not pending"
    if db.sends_made_today() >= settings.daily_send_cap:
        return False, f"daily send cap ({settings.daily_send_cap}) reached"
    if settings.send_mode == "send":
        lead_row = db.get_lead(row["lead_id"])
        allowed = settings.sendable_verify_statuses
        if lead_row and lead_row["verify_status"] not in allowed:
            return False, f"⛔ NOT sending: original email verify_status={lead_row['verify_status']}"
    try:
        result = gmail.send_or_draft(settings, to_addr=row["contact_email"],
                                     subject=row["subject"], body=row["body"],
                                     attachment_path=None)
    except Exception as e:  # noqa: BLE001
        return False, f"Gmail error: {e}"
    db.update_followup(followup_id, status="sent" if result["mode"] == "sent" else "gmail_draft",
                       sent_at=utcnow())
    db.update_lead(row["lead_id"], followup_stage=row["stage"], sent_at=utcnow())
    return True, f"✅ Follow-up {'sent' if result['mode'] == 'sent' else 'saved as Gmail draft'} → {row['contact_email']}"


def skip_followup(followup_id: int, db: Database) -> str:
    db.update_followup(followup_id, status="skipped")
    return f"⏭ Skipped follow-up {followup_id}"


# ----------------------- terminal UI -----------------------
def terminal_review(settings, db: Database):
    leads = list(db.list_leads(status="pending_approval", limit=30))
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
    for row in db.list_leads(status="pending_approval", limit=30):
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
                    rows = db.list_leads(status="pending_approval", limit=20)
                    bot.send_text("Pending:\n" + ("\n".join(f"#{r['id']} {r['company']} — {r['subject']}" for r in rows) or "none"))
