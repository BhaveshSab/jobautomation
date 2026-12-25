"""jobauto — personal, human-approved outreach automation CLI."""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime
from pathlib import Path

from . import __version__
from .config import load_settings
from .db import Database


def _db(settings) -> Database:
    return Database(settings.db_path)


def _notify(settings):
    if settings.telegram_bot_token and settings.telegram_chat_id:
        from .telegram import TelegramBot
        bot = TelegramBot(settings.telegram_bot_token, settings.telegram_chat_id)
        return bot.send_text
    return None


def cmd_run(args):
    settings = load_settings()
    db = _db(settings)
    from .pipeline import run_daily
    notify = _notify(settings)
    summary = run_daily(settings, db, limit=args.limit, dry_run=args.dry_run, notify_fn=notify)
    print("\n=== run summary ===")
    for k, v in sorted(summary.items()):
        if k == "warnings":
            continue
        print(f"{k:>18}: {v}")
    for w in summary.get("warnings", []) if isinstance(summary.get("warnings"), list) else []:
        print("⚠", w)
    pending = db.list_leads(status="pending_approval", limit=50)
    print(f"\nPending your approval: {len(pending)}  →  run: jobauto review")
    return 0


def cmd_draft_pending(args):
    settings = load_settings()
    db = _db(settings)
    from .pipeline import draft_pending
    out = draft_pending(settings, db, limit=args.limit)
    print(f"drafted {out['drafted']} pending lead(s). Review with: jobauto review")
    return 0


def cmd_add_url(args):
    settings = load_settings()
    db = _db(settings)
    from .sources import collect_paste_url
    from .pipeline import process_lead
    from .gemini import GeminiClient
    from .enrich import Enricher
    from .profile import load_profile
    lead, note = collect_paste_url(args.url, posted_date=args.posted_date or "")
    print(f"fetch note: {note}")
    if lead is None:
        print("Couldn't fetch the post publicly. Re-run with the post text instead:\n"
              "  pbpaste | jobauto add-text   (or jobauto add-text --file post.txt)")
        return 2
    print(f"extracted: company={lead.company!r} domain={lead.domain!r} email={lead.contact_email!r} "
          f"remote={lead.remote} paid={lead.stipend_signal}")
    gemini, enricher, profile = GeminiClient(settings), Enricher(settings, db), load_profile()
    status = process_lead(lead, settings, db, gemini, enricher, profile,
                          force=args.force, skip_cap=args.force, notify_fn=_notify(settings))
    print(f"→ status: {status}")
    row = db.conn.execute("SELECT * FROM leads ORDER BY id DESC LIMIT 1").fetchone()
    if row and row["status"] == "pending_approval":
        from .review import render_card
        print("\n" + render_card(row))
    return 0


def cmd_add_text(args):
    settings = load_settings()
    db = _db(settings)
    if args.file:
        text = Path(args.file).read_text(encoding="utf-8")
    elif not sys.stdin.isatty():
        text = sys.stdin.read()
    else:
        print("Paste the post text, then Ctrl-D (mac/linux) or Ctrl-Z Enter (windows):")
        text = sys.stdin.read()
    if len((text or "").strip()) < 30:
        print("text too short — paste the full post (at least ~30 chars)")
        return 2
    from .sources import collect_paste_text
    from .pipeline import process_lead
    from .gemini import GeminiClient
    from .enrich import Enricher
    from .profile import load_profile
    lead, note = collect_paste_text(text, posted_date=args.posted_date or "")
    if args.source_url:
        lead.source_url = args.source_url
    print(f"extracted: company={lead.company!r} domain={lead.domain!r} email={lead.contact_email!r} "
          f"remote={lead.remote} paid={lead.stipend_signal}")
    gemini, enricher, profile = GeminiClient(settings), Enricher(settings, db), load_profile()
    status = process_lead(lead, settings, db, gemini, enricher, profile,
                          force=args.force, skip_cap=args.force, notify_fn=_notify(settings))
    print(f"→ status: {status}")
    row = db.conn.execute("SELECT * FROM leads ORDER BY id DESC LIMIT 1").fetchone()
    if row and row["status"] == "pending_approval":
        from .review import render_card
        print("\n" + render_card(row))
    return 0


def cmd_list(args):
    settings = load_settings()
    db = _db(settings)
    rows = db.list_leads(status=args.status, limit=args.limit)
    if not rows:
        print("no leads" + (f" with status={args.status}" if args.status else ""))
        return 0
    for r in rows:
        print(f"#{r['id']:>4} [{r['status']:<16}] score={r['score']:>3} {r['company'][:32]:<32} "
              f"{r['contact_email'][:42]:<42} {r['source']}")
    return 0


def cmd_show(args):
    settings = load_settings()
    db = _db(settings)
    row = db.get_lead(args.id)
    if row is None:
        print(f"lead {args.id} not found")
        return 1
    from .review import render_card
    print(render_card(row))
    print(f"status: {row['status']} | verify: {row['verify_status']} ({row['verify_detail']}) | "
          f"fit: {row['fit']} | resume: {row['resume_track']} | last_error: {row['last_error']}")
    return 0


def cmd_review(args):
    settings = load_settings()
    db = _db(settings)
    use_telegram = (not args.terminal) and settings.telegram_bot_token and settings.telegram_chat_id
    if use_telegram:
        from .telegram import TelegramBot
        from .review import telegram_review
        bot = TelegramBot(settings.telegram_bot_token, settings.telegram_chat_id)
        telegram_review(settings, db, bot, watch=not args.no_watch)
    else:
        from .review import terminal_review
        terminal_review(settings, db)
    return 0


def cmd_set_email(args):
    settings = load_settings()
    db = _db(settings)
    from .verify import verify_email, is_role_account
    from .enrich import HunterClient, prospeo_verify_factory
    from .score import score_lead
    from jobautomation.models import Lead
    row = db.get_lead(args.id)
    if row is None:
        print(f"lead {args.id} not found")
        return 1
    email = args.email.strip().lower()
    hunter = HunterClient(settings, db)
    status, detail = verify_email(email, settings,
                                  hunter_verifier=hunter.verify if hunter.available else None,
                                  prospeo_verifier=prospeo_verify_factory(settings))
    lead = Lead(**{k: row[k] for k in row.keys() if k in Lead.__dataclass_fields__})
    lead.stack_hits = [s for s in str(row["stack_hits"]).split(",") if s]
    lead.contact_email = email
    if is_role_account(email):
        print("⚠ this is a role mailbox (info@/hr@/jobs@…) — it still works, but a founder > role account")
    new_score = score_lead(lead, settings)
    new_status = "verified" if row["status"] in ("failed", "enriched", "discovered") else row["status"]
    db.update_lead(args.id, contact_email=email, verify_status=status, verify_detail=detail,
                   score=new_score, status=new_status, last_error="")
    print(f"verify: {status} ({detail}) | new score: {new_score} | status: {new_status}")
    if new_status == "verified":
        print("next: jobauto draft-pending   (drafts verified, undrafted leads up to your daily cap)")
    return 0


def cmd_regen(args):
    settings = load_settings()
    db = _db(settings)
    from .review import regen_lead
    ok, msg = regen_lead(args.id, settings, db, note=args.note or "")
    print(msg)
    return 0 if ok else 1


def cmd_gmail_auth(args):
    settings = load_settings()
    from .gmail import gmail_auth_flow
    gmail_auth_flow(settings)
    return 0


def cmd_followups(args):
    settings = load_settings()
    db = _db(settings)
    from .followups import queue_followups
    out = queue_followups(settings, db, dry_run=args.dry_run, check_replies=not args.no_check)
    print(f"follow-ups created: {out['created']}  | replies auto-cancelled: {out.get('replied_marked', 0)}")
    for d in out.get("details", []):
        print(" -", d)
    if not args.dry_run and out["created"]:
        print("\nThey are pending approval: jobauto review")
    return 0


def cmd_check_replies(args):
    settings = load_settings()
    db = _db(settings)
    from . import gmail
    rows = db.conn.execute("SELECT DISTINCT contact_email FROM leads WHERE status='sent' AND contact_email != ''").fetchall()
    marked = 0
    for r in rows:
        em = r["contact_email"]
        sent = db.conn.execute("SELECT MIN(sent_at) m FROM leads WHERE contact_email=? AND status='sent'", (em,)).fetchone()
        try:
            epoch = datetime.fromisoformat(str(sent["m"]).replace("Z", "+00:00")).timestamp()
        except Exception:  # noqa: BLE001
            epoch = 0
        if gmail.has_reply_from(settings, em, int(epoch)):
            marked += db.mark_replied_by_email(em)
            print(f"↩ reply detected → {em} (follow-ups auto-stopped)")
    print(f"marked {marked} repl(y/ies)")
    return 0


def cmd_stats(args):
    settings = load_settings()
    db = _db(settings)
    print("== jobauto stats ==")
    for status, n in sorted(db.counts_by_status().items()):
        print(f"  {status:<18} {n}")
    print(f"  {'drafts today':<18} {db.drafts_made_today()}/{settings.daily_draft_cap}")
    print(f"  {'sends today':<18} {db.sends_made_today()}/{settings.daily_send_cap}")
    print(f"  hunter finder credits this month: {db.hunter_credits_used_this_month('finder')}/{settings.hunter_monthly_cap}")
    print(f"  hunter verify credits this month: {db.hunter_credits_used_this_month('verify')}/{settings.hunter_verify_monthly_cap}")
    print(f"  send mode: {settings.send_mode}  | db: {settings.db_path}")
    return 0


def cmd_doctor(args):
    import os, shutil
    settings = load_settings()
    ok = True

    def check(label, good, hint=""):
        nonlocal ok
        ok = ok and bool(good)
        print(f"  [{'✓' if good else '✗'}] {label}" + ("" if good else f" — {hint}"))

    print("jobauto doctor\n")
    check("Python ≥ 3.10", sys.version_info >= (3, 10))
    try:
        db = _db(settings)
        db.kv_get("doctor_probe", "0")
        check(f"DB writable ({settings.db_path})", True)
    except Exception as e:  # noqa: BLE001
        db = None
        check(f"DB writable ({settings.db_path})", False, str(e))

    try:
        from .profile import load_profile
        p = load_profile()
        check("config/profile.yaml loads", bool(p.get("resume_facts")))
    except Exception as e:  # noqa: BLE001
        check("config/profile.yaml loads", False, str(e))
    for cfg in ("feeds.yaml", "watchlist.yaml"):
        check(f"config/{cfg} present", (Path.cwd() / "config" / cfg).exists() or
              (Path(__file__).resolve().parent.parent.parent / "config" / cfg).exists())

    check("GEMINI_API_KEY set (free: aistudio.google.com/apikey)", bool(settings.gemini_api_key),
          "get a free key, put it in .env")
    if settings.gemini_api_key and args.ping:
        try:
            from .gemini import GeminiClient
            g = GeminiClient(settings)
            out = g.generate_json('Return {"pong": true}', max_output_tokens=20)
            check(f"Gemini model reachable ({settings.gemini_model})", bool(out and out.get("pong")))
        except Exception as e:  # noqa: BLE001
            check("Gemini model reachable", False, str(e))

    check("HUNTER_API_KEY set (free 50/mo: hunter.io)", bool(settings.hunter_api_key),
          "without it only free MX/syntax checks apply — sends will be blocked in strict mode")
    if args.ping and settings.telegram_bot_token:
        from .telegram import TelegramBot
        bot = TelegramBot(settings.telegram_bot_token, settings.telegram_chat_id or "0")
        me = bot.api("getMe")
        check("Telegram bot token valid", bool(me and me.get("id")), "create a bot via @BotFather")
    else:
        check("TELEGRAM_BOT_TOKEN set (optional, for phone approvals)", bool(settings.telegram_bot_token),
              "create with @BotFather; get chat id via getUpdates")

    gtok = Path(os.path.expanduser(settings.gmail_token))
    check("Gmail token present (jobauto gmail-auth)", gtok.exists(), "run: jobauto gmail-auth")
    gsec = Path(os.path.expanduser(settings.gmail_client_secret))
    check("Gmail client_secret.json present", gsec.exists(), "download from Google Cloud Console (Desktop OAuth client)")

    for label, p in (("AI resume", settings.ai_resume_path), ("backend resume", settings.backend_resume_path)):
        check(f"{label} exists ({p})", Path(os.path.expanduser(p)).exists(), "drop the PDF into ./resumes/")

    check(f"daily caps sane (draft {settings.daily_draft_cap}/day, send {settings.daily_send_cap}/day)",
          settings.daily_draft_cap <= 20 and settings.daily_send_cap <= 20,
          "keep ≤ 20/day to protect deliverability")
    print("\nsend mode:", settings.send_mode, "(set SEND_MODE=send in .env to actually send on approve; default drafts to Gmail)")
    return 0 if ok else 1


def main(argv=None):
    parser = argparse.ArgumentParser(prog="jobauto", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--version", action="version", version=f"jobauto {__version__}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("run", help="daily pipeline: discover → filter → enrich → verify → score → draft → queue")
    p.add_argument("--limit", type=int, default=None, help="max candidate leads to process this run")
    p.add_argument("--dry-run", action="store_true", help="only show what sources would collect; write nothing")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("draft-pending", help="draft any verified leads parked without a draft (e.g. missing key earlier)")
    p.add_argument("--limit", type=int, default=None)
    p.set_defaults(func=cmd_draft_pending)

    p = sub.add_parser("add-url", help="inject a LinkedIn/Wellfound post URL into the pipeline (your manual lane)")
    p.add_argument("url")
    p.add_argument("--posted-date", default="", help="YYYY-MM-DD the post was published (for recency filter)")
    p.add_argument("--force", action="store_true", help="bypass dedupe & daily cap (verification rules still apply)")
    p.set_defaults(func=cmd_add_url)

    p = sub.add_parser("add-text", help="inject a pasted post/job text from stdin or --file")
    p.add_argument("--file", default=None)
    p.add_argument("--posted-date", default="")
    p.add_argument("--source-url", default="", help="original post URL (for your records)")
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_add_text)

    p = sub.add_parser("list", help="list leads")
    p.add_argument("--status", default=None)
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("show", help="show one lead in full")
    p.add_argument("id", type=int)
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("review", help="approve / skip / regen pending drafts (Telegram if configured, else terminal)")
    p.add_argument("--terminal", action="store_true", help="force terminal review UI")
    p.add_argument("--no-watch", action="store_true", help="send cards to Telegram but don't poll for taps")
    p.set_defaults(func=cmd_review)

    p = sub.add_parser("set-email", help="manually set a lead's email (re-verifies it; use for ATS leads / posts without an address)")
    p.add_argument("id", type=int)
    p.add_argument("email")
    p.set_defaults(func=cmd_set_email)

    p = sub.add_parser("regen", help="regenerate a pending draft, optionally with a note for the model")
    p.add_argument("id", type=int)
    p.add_argument("--note", default="", help='e.g. "mention Kagnus" or "shorter"')
    p.set_defaults(func=cmd_regen)

    p = sub.add_parser("gmail-auth", help="one-time Gmail OAuth (opens browser)")
    p.set_defaults(func=cmd_gmail_auth)

    p = sub.add_parser("followups", help="queue Day-4/Day-10 follow-ups (pending your approval, auto-stops on reply)")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--no-check", action="store_true", help="skip Gmail reply detection")
    p.set_defaults(func=cmd_followups)

    p = sub.add_parser("check-replies", help="scan Gmail for replies; stops follow-ups automatically")
    p.set_defaults(func=cmd_check_replies)

    p = sub.add_parser("stats", help="counts, daily caps, Hunter credit usage")
    p.set_defaults(func=cmd_stats)

    p = sub.add_parser("doctor", help="verify your setup step by step")
    p.add_argument("--ping", action="store_true", help="also make real API calls to Gemini/Telegram")
    p.set_defaults(func=cmd_doctor)

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
