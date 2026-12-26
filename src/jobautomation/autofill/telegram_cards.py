"""Telegram helpers for autofill: result cards, queued apply-manual cards.

callback_data budget is 64 bytes — we always use `ja:<verb>:<run_id>`.
"""
from __future__ import annotations

import json
import logging
from ..db import utcnow

log = logging.getLogger("jobauto.autofill.cards")


def _compact_warn(w: str, cap: int = 110) -> str:
    w = " ".join(str(w or "").split())
    return w if len(w) <= cap else w[: cap - 1].rstrip() + "…"


def lint_summary(result) -> str:
    """Compact QA-lint line: 'X filled, Y flagged for review [Q: code message; ...]'."""
    filled = int(getattr(result, "filled", 0) or 0)
    flagged = int(getattr(result, "needs_review", 0) or 0)
    warns = [str(w) for w in (getattr(result, "qa_lint_warnings", None) or []) if str(w).strip()]
    # surface unresolved/flagged issues first; "[REWRITE] fixed ..." notes are informational
    warns.sort(key=lambda w: 1 if "[REWRITE]" in w else 0)
    line = f"{filled} filled, {flagged} flagged for review"
    if warns:
        shown = "; ".join(_compact_warn(w) for w in warns[:2])
        more = f" (+{len(warns) - 2} more)" if len(warns) > 2 else ""
        line += f" [{shown}{more}]"
    return line


def send_result_card(bot, result) -> int | None:
    """Summary card after a /fill run (or worker run) with a Mark Applied button."""
    labels = ", ".join((result.needs_human_labels or [])[:6])
    lines = [
        "✅ Ready for Review — NOT Submitted" if result.status == "ready_for_review" else f"Autofill: {result.status}",
        lint_summary(result),
    ]
    if labels:
        lines.append("Needs you: " + labels)
    if result.note:
        lines.append(result.note[:300])
    lines.append(f"Run #{result.run_id} · window stays open until you close it — submit the form yourself in the browser window.")
    return bot.send_autofill_card("\n".join(lines), result.run_id or 0,
                                  "✅ Mark Applied", f"ja:mark:{result.run_id or 0}")


def queue_autofill_run(db, url: str, domain: str, job_id: str = "") -> int | None:
    try:
        cur = db.conn.execute(
            "INSERT INTO autofill_runs(url, domain, job_id, status, created_at, updated_at) VALUES (?,?,?,?,?,?)",
            (url, domain, job_id, "queued", utcnow(), utcnow()))
        db.conn.commit()
        return cur.lastrowid
    except Exception as e:  # noqa: BLE001
        log.warning("queue insert failed: %s", e)
        return None


def mark_applied(db, run_id: int) -> bool:
    try:
        cur = db.conn.execute(
            "UPDATE autofill_runs SET status='submitted', updated_at=? WHERE id=?", (utcnow(), run_id))
        db.conn.commit()
        return cur.rowcount > 0
    except Exception as e:  # noqa: BLE001
        log.warning("mark_applied failed: %s", e)
        return False


def enqueue_for_url(db, url: str) -> int | None:
    """Queue an autofill run for url (the user's tap is the gesture).

    Idempotent: an already queued/in-flight run for the same url is returned
    instead of double-opening a browser."""
    import urllib.parse
    try:
        domain = urllib.parse.urlsplit(url).netloc.lower().removeprefix("www.")
    except Exception:
        domain = ""
    try:
        row = db.conn.execute(
            "SELECT id FROM autofill_runs WHERE url=? AND status IN ('queued','landing','filling') ORDER BY id DESC LIMIT 1",
            (url,)).fetchone()
        if row:
            return int(row["id"])
    except Exception:
        pass
    return queue_autofill_run(db, url, domain)


def _card_sent_ids(db) -> set[int]:
    try:
        raw = db.kv_get("autofill:card_sent_ids", "[]")
        return set(int(x) for x in json.loads(raw or "[]"))
    except Exception:
        return set()


def maybe_send_apply_cards(settings, db, bot, *, limit: int = 3) -> int:
    """Send '🤖 Autofill Form' buttons for fresh apply-manually jobs with URLs.

    Conservative: only when AUTOFILL_ENABLED, capped `limit` per day, each manual_job
    sent at most once. Callback handled by the bot daemon (`ja:fill:<run_id>`).
    """
    import os
    if os.environ.get("AUTOFILL_ENABLED", "true").strip().lower() not in ("1", "true", "yes", "on"):
        return 0
    if not (settings.telegram_bot_token and settings.telegram_chat_id):
        return 0
    from datetime import date
    today = date.today().isoformat()
    sent_today = int(db.kv_get(f"autofill:cards:{today}", "0") or "0")
    if sent_today >= limit:
        return 0
    sent_ids = _card_sent_ids(db)
    try:
        rows = db.conn.execute(
            "SELECT id, title, company, application_link FROM manual_jobs "
            "WHERE application_link LIKE 'http%' ORDER BY id DESC LIMIT 40").fetchall()
    except Exception as e:  # noqa: BLE001
        log.warning("manual_jobs query failed: %s", e)
        return 0
    sent = 0
    new_ids = []
    for r in rows:
        if sent + sent_today >= limit:
            break
        rid = int(r["id"])
        if rid in sent_ids:
            continue
        url = (r["application_link"] or "").strip()
        if not url.startswith("http"):
            continue
        import urllib.parse
        domain = urllib.parse.urlsplit(url).netloc.lower().removeprefix("www.")
        # Do NOT enqueue here — the tap is the human gesture. ja:fill:<manual_jobs.id>
        # is enqueued by the callback handler (review.py) when you actually tap the button.
        text = (f"🤖 Apply-manually job: {r['title']}" + (f" — {r['company']}" if r["company"] else "") +
                f"\n{domain}\nTap Autofill Form and I'll open it, fill the known fields, and STOP before submit.")
        mid = bot.send_autofill_card(text, rid, "🤖 Autofill Form", f"ja:fill:{rid}")
        if mid:
            sent += 1
            new_ids.append(rid)
    if sent:
        try:
            db.kv_set(f"autofill:cards:{today}", str(sent_today + sent))
            db.kv_set("autofill:card_sent_ids", json.dumps(sorted(sent_ids | set(new_ids))[-500:]))
        except Exception:  # noqa: BLE001
            pass
    return sent
