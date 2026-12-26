"""`jobauto autofill-worker`: polls SQLite for queued autofill runs and executes them.

The Telegram bot daemon enqueues rows (status='queued') when you tap
🤖 Autofill Form. The worker opens a visible browser, fills the form, injects
the review overlay, releases the guard, and never submits. One run at a time.
"""
from __future__ import annotations

import logging
import time

from ..db import utcnow
from .env import AutofillConfig

log = logging.getLogger("jobauto.autofill.worker")


def _claim_next(db):
    try:
        row = db.conn.execute(
            "SELECT id, url FROM autofill_runs WHERE status='queued' ORDER BY id ASC LIMIT 1").fetchone()
        if not row:
            return None
        cur = db.conn.execute(
            "UPDATE autofill_runs SET status='filling', updated_at=? WHERE id=? AND status='queued'",
            (utcnow(), int(row["id"])))
        db.conn.commit()
        if cur.rowcount != 1:
            return None
        return int(row["id"]), row["url"]
    except Exception as e:  # noqa: BLE001
        log.warning("claim failed: %s", e)
        try:
            db.conn.commit()
        except Exception:
            pass
        return None


def run_worker(settings, db, *, poll_seconds: float = 5.0, max_runs: int | None = None,
               once: bool = False) -> int:
    from ..telegram import TelegramBot
    notify = None
    if settings.telegram_bot_token and settings.telegram_chat_id:
        bot = TelegramBot(settings.telegram_bot_token, settings.telegram_chat_id)
        notify = bot.send_text
    else:
        bot = None

    if not AutofillConfig.from_env().enabled:
        print("AUTOFILL_ENABLED=false — worker not started (set it to true in .env).")
        return 1

    print("jobauto autofill-worker: watching for queued runs (Ctrl+C to stop).")
    done = 0
    try:
        while True:
            claim = _claim_next(db)
            if claim:
                run_id, url = claim
                print(f"[worker] picking up run #{run_id}: {url}")
                from .runner import run_fill
                result = run_fill(url, db=db, notify=notify, wait_human=False, run_id=run_id)
                if bot is not None:
                    try:
                        from .telegram_cards import send_result_card
                        send_result_card(bot, result)
                    except Exception as e:  # noqa: BLE001
                        log.warning("result card failed: %s", e)
                done += 1
                if max_runs is not None and done >= max_runs:
                    return done
                continue
            if once:
                return done
            time.sleep(poll_seconds)
    except KeyboardInterrupt:
        print(f"\n[worker] stopped after {done} run(s).")
        return done
