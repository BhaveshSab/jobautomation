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
from .referrals import cli_impl as _ref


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
        if k in ("warnings", "selection"):
            continue
        print(f"{k:>18}: {v}")
    for w in summary.get("warnings", []) if isinstance(summary.get("warnings"), list) else []:
        print("⚠", w)
    pending = db.list_leads(status="drafted", limit=50)
    held = db.list_leads(status="held_accept_all", limit=50)
    print(f"\nPending your approval: {len(pending)}  →  run: jobauto review")
    if held:
        print(f"Held catch-all (manual review, NOT auto-sendable): {len(held)}  →  jobauto list --status held_accept_all")
    print("Autofill a job form (never auto-submits):  jobauto fill <url> [--dry-run]")
    print("Apply-track board jobs (never cold-emailed):  jobauto manual-apply")
    return 0


def _ensure_console_streams() -> None:
    """pythonw has no console (sys.stdout/sys.stderr are None). Redirect them to
    bot.console.log BEFORE logging is configured, so log handlers and Playwright's
    driver subprocess get valid file handles instead of None."""
    import sys as _sys
    if _sys.stdout is not None and _sys.stderr is not None:
        return
    try:
        from .config import REPO_ROOT
        con = open(REPO_ROOT / "bot.console.log", "a", encoding="utf-8", buffering=1)
    except Exception:  # noqa: BLE001
        return
    if _sys.stdout is None:
        _sys.stdout = con
    if _sys.stderr is None:
        _sys.stderr = con


_BOT_LOCK_HANDLE = None


def _acquire_bot_lock():
    """Single-instance guard: only ONE bot daemon may poll Telegram and drive the browser.

    Two daemons fight over the same Telegram updates and the same autofill browser profile:
    the daemon that does not own the open window tries to launch a second browser on the
    locked profile and fails with "Opening in existing browser session" / opens stray tabs.
    The lock is an OS file lock released automatically when the process exits.
    """
    global _BOT_LOCK_HANDLE
    import os
    from .config import REPO_ROOT
    lock_path = Path(REPO_ROOT) / "data" / "bot.lock"
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(lock_path, "a+b")
    except Exception:  # noqa: BLE001
        return None
    try:
        fh.seek(0)
        if not fh.read(1):
            fh.write(b"x")
            fh.flush()
        fh.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:  # noqa: BLE001
        try:
            fh.close()
        except Exception:  # noqa: BLE001
            pass
        return None
    try:
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()).encode("ascii"))
        fh.flush()
    except Exception:  # noqa: BLE001
        pass
    _BOT_LOCK_HANDLE = fh
    return fh


def _pid_command_line(pid: int) -> str:
    """Command line of another process (best effort). Never raises."""
    import os
    import subprocess
    try:
        if os.name == "nt":
            ps = f"(Get-CimInstance Win32_Process -Filter \"ProcessId={int(pid)}\").CommandLine"
            out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                                 capture_output=True, text=True, timeout=20,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return (out.stdout or "").strip()
        out = subprocess.run(["ps", "-p", str(int(pid)), "-o", "command="],
                             capture_output=True, text=True, timeout=10)
        return (out.stdout or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def _is_jobauto_bot_pid(pid: int) -> bool:
    """True only for another `jobauto bot` daemon (never our own pid, never a /fill run)."""
    import os
    if pid <= 0 or pid == os.getpid():
        return False
    low = _pid_command_line(pid).lower().replace("\\", "/")
    if not low:
        return False
    has_bot = ("jobautomation.cli bot" in low) or ("jobautomation" in low and " bot" in low and "cli" in low)
    return has_bot and " fill" not in low and " doctor" not in low


def _stop_pid(pid: int) -> None:
    import os
    import signal
    import subprocess
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(int(pid))], capture_output=True, timeout=15,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            os.kill(int(pid), signal.SIGTERM)
    except Exception:  # noqa: BLE001
        pass


def _list_bot_daemon_pids() -> list[int]:
    """PIDs of other `jobauto bot` daemon processes (command-line match, excludes this process).

    Enumerated from the process table because data/bot.lock is byte-range locked by its holder
    on Windows, so its PID cannot be read while the old daemon is alive.
    """
    import os
    import subprocess
    me = os.getpid()
    out = ""
    ppid_of: dict[int, int] = {}
    try:
        if os.name == "nt":
            # pid, parent pid, command line — parent pid lets us skip our own children (the venv
            # pythonw.exe redirector spawns the real interpreter as a child with the same command line,
            # so without this the fresh daemon would kill itself while replacing the old one).
            ps = ("Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'pythonw.exe' -or $_.Name -eq 'python.exe' } | "
                  "ForEach-Object { \"$($_.ProcessId)`t$($_.ParentProcessId)`t$($_.CommandLine)\" }")
            r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                               capture_output=True, text=True, timeout=25,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            out = r.stdout or ""
        else:
            r = subprocess.run(["ps", "-eo", "pid=,ppid=,args="], capture_output=True, text=True, timeout=10)
            out = r.stdout or ""
    except Exception:  # noqa: BLE001
        return []
    rows: list[tuple[int, int, str]] = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        if os.name == "nt":
            parts = line.split("\t", 2)
            if len(parts) != 3:
                continue
            try:
                pid, ppid = int(parts[0].strip()), int(parts[1].strip())
            except ValueError:
                continue
            rows.append((pid, ppid, parts[2]))
        else:
            parts = line.split(None, 2)
            if len(parts) != 3:
                continue
            try:
                pid, ppid = int(parts[0]), int(parts[1])
            except ValueError:
                continue
            rows.append((pid, ppid, parts[2]))
    ppid_of = {pid: ppid for pid, ppid, _ in rows}

    def _is_descendant(pid: int) -> bool:
        cur, hops = pid, 0
        while cur and cur != me and hops < 12:
            cur = ppid_of.get(cur, 0)
            hops += 1
        return cur == me

    # Our own ancestors: the venv pythonw.exe redirector is our PARENT and carries the same
    # `-m jobautomation.cli bot` command line. Killing it with `taskkill /T` would take this
    # fresh daemon down with it, so it must never be treated as an old daemon to replace.
    ancestors: set[int] = set()
    cur, hops = me, 0
    while cur and hops < 12:
        cur = ppid_of.get(cur, 0)
        if not cur:
            break
        ancestors.add(cur)
        hops += 1

    pids: list[int] = []
    for pid, _ppid, cmd in rows:
        if pid == me or pid in ancestors or _is_descendant(pid):
            continue
        low = cmd.lower().replace("\\", "/")
        has_bot = ("jobautomation.cli bot" in low) or ("jobautomation" in low and " bot" in low and "cli" in low)
        if has_bot and " fill" not in low and " doctor" not in low:
            pids.append(pid)
    return sorted(set(pids))


def _replace_stale_bot_daemon(take_lock: bool = True) -> bool:
    """Stop older `jobauto bot` daemon(s) that still hold data/bot.lock, then take the lock.

    The launcher runs pythonw (no console), so a duplicate start used to exit silently and the
    OLD daemon — possibly running pre-update code — kept serving Telegram. Double-clicking the
    launcher now replaces it with the latest code. Returns True when the lock was acquired.
    take_lock=False only stops the old processes (used by the supervisor before spawning its child).
    """
    import time as _time
    from .config import REPO_ROOT
    pids = _list_bot_daemon_pids()
    if not pids:
        return False
    try:
        with (Path(REPO_ROOT) / "bot.log").open("a", encoding="utf-8") as f:
            f.write(f"INFO jobauto.bot: replacing older bot daemon pid(s)={pids} (launcher restart)\n")
    except Exception:  # noqa: BLE001
        pass
    for pid in pids:
        _stop_pid(pid)
    if not take_lock:
        return True
    deadline = _time.monotonic() + 8.0
    while _time.monotonic() < deadline:
        if _acquire_bot_lock() is not None:
            return True
        _time.sleep(0.3)
    return False


def _lock_file_nonblocking(path: Path):
    """Open + OS-lock `path` non-blocking. Returns the open handle when the lock was acquired, else None."""
    import os
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(path, "a+b")
    except Exception:  # noqa: BLE001
        return None
    try:
        fh.seek(0)
        if not fh.read(1):
            fh.write(b"x")
            fh.flush()
        fh.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:  # noqa: BLE001
        try:
            fh.close()
        except Exception:  # noqa: BLE001
            pass
        return None
    return fh


def _bot_lock_is_held() -> bool:
    """True when some process currently holds data/bot.lock (the bot daemon is alive)."""
    import os
    from .config import REPO_ROOT
    lock_path = Path(REPO_ROOT) / "data" / "bot.lock"
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(lock_path, "a+b")
    except Exception:  # noqa: BLE001
        return True
    try:
        fh.seek(0)
        if not fh.read(1):
            fh.write(b"x")
            fh.flush()
        fh.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        return False
    except Exception:  # noqa: BLE001
        return True
    finally:
        try:
            fh.close()
        except Exception:  # noqa: BLE001
            pass


_SUPERVISOR_LOCK_HANDLE = None


def _supervisor_exit_reason(rc, stop_flag: bool) -> str:
    """What the supervisor does after the child exited.

    'stop'    — the owner pressed ⏹ Stop bot / sent /stop on Telegram (stop flag or STOP_EXIT_CODE): exit, never
                restart (the pythonw redirector can mask the child's real exit code with 0, hence the flag).
    'reload'  — source/config changed (RELOAD_EXIT_CODE): start a fresh interpreter with the new code right away.
    'restart' — crash or normal exit: restart after a short pause.
    """
    from .bot import RELOAD_EXIT_CODE, STOP_EXIT_CODE
    if stop_flag or rc == STOP_EXIT_CODE:
        return "stop"
    if rc == RELOAD_EXIT_CODE:
        return "reload"
    return "restart"


def _cmd_bot_supervisor(args) -> int:
    """Supervisor: keeps ONE `jobauto bot --child` process alive and restarts it with the newest code.

    * child exits with RELOAD_EXIT_CODE (42) because src/config changed -> restart immediately (fresh interpreter
      imports the new code; os.execv is NOT usable on Windows because argv paths contain spaces);
    * child exits after the owner pressed ⏹ Stop bot / sent /stop (STOP_EXIT_CODE or data/bot_stop.flag) -> the
      supervisor exits too and does NOT restart the daemon until the launcher is run again;
    * child crashes -> log the exit code and restart after 5s (the daemon can no longer die silently).
    The supervisor itself holds data/bot_supervisor.lock so double-clicks never stack supervisors.
    """
    global _SUPERVISOR_LOCK_HANDLE
    import os
    import subprocess
    import sys
    import time as _time
    from .config import REPO_ROOT
    from .bot import clear_stop_flag, stop_flag_set
    _ensure_console_streams()
    lock_path = Path(REPO_ROOT) / "data" / "bot_supervisor.lock"
    _SUPERVISOR_LOCK_HANDLE = _lock_file_nonblocking(lock_path)
    if _SUPERVISOR_LOCK_HANDLE is None:
        # An older supervisor/daemon is still running (maybe with old code): replace it like the launcher does.
        _replace_stale_bot_daemon(take_lock=False)
        for _ in range(20):
            _SUPERVISOR_LOCK_HANDLE = _lock_file_nonblocking(lock_path)
            if _SUPERVISOR_LOCK_HANDLE is not None:
                break
            _time.sleep(0.5)
    if _SUPERVISOR_LOCK_HANDLE is None:
        print("jobauto bot supervisor already running — exiting (it keeps the daemon alive).")
        return 0
    clear_stop_flag()   # a stale flag from an earlier Telegram stop must never block this fresh start
    log_path = Path(REPO_ROOT) / "bot.log"

    def _note(level: str, msg: str) -> None:
        import datetime as _dt
        try:
            with log_path.open("a", encoding="utf-8") as f:
                f.write(f"{_dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S,%f')[:-3]} {level} jobauto.bot: {msg}\n")
        except Exception:  # noqa: BLE001
            pass

    env = dict(os.environ)
    # Strip IDE/agent runtime injections: node hooks break the Playwright driver, and a host-provided
    # PYTHONPATH (e.g. a sandbox sitecustomize.py) makes a detached pythonw child exit with code 5 before it
    # can even import the bot. The venv already carries every dependency the daemon needs.
    for k in ("NODE_OPTIONS", "NODE_PATH", "CODEBUDDY_SESSION_ID", "CLAUDE_SESSION_ID",
              "CODEBUDDY_SAFE_DELETE_ENABLED", "CODEBUDDY_SAFE_DELETE_SANDBOX", "CODEBUDDY_BROKERED_FS_HOOK_ENABLED",
              "PYTHONPATH", "PYTHONSTARTUP", "PYTHONHOME", "PYTHONEXECUTABLE", "PYTHONINSPECT"):
        env.pop(k, None)
    cmd = [sys.executable, "-m", "jobautomation.cli", "bot", "--child"]
    if getattr(args, "once", False):
        cmd.append("--once")
    # The supervisor itself is usually launched by `start pythonw.exe` (no console, invalid OS std handles).
    # Passing explicit valid std handles to the child keeps the venv pythonw redirector happy; console output
    # lands in bot.console.log exactly like before.
    child_stdout = None
    try:
        child_stdout = open(Path(REPO_ROOT) / "bot.console.log", "a", encoding="utf-8")
    except Exception:  # noqa: BLE001
        child_stdout = None
    while True:
        try:
            proc = subprocess.Popen(cmd, cwd=str(REPO_ROOT), env=env, close_fds=True,
                                    stdin=subprocess.DEVNULL if child_stdout is not None else None,
                                    stdout=child_stdout, stderr=child_stdout,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0)
        except Exception as e:  # noqa: BLE001
            _note("ERROR", f"supervisor could not start child ({type(e).__name__}) — retrying in 5s")
            _time.sleep(5)
            continue
        # Wait for the real child (venv pythonw redirector exits early, so track the bot.lock instead of proc.wait).
        started = False
        rc: int | None = None
        while True:
            held = _bot_lock_is_held()
            if held:
                started = True
            prc = proc.poll()
            if prc is not None and not held:
                rc = prc
                break
            if started and not held:
                _time.sleep(0.5)
                if not _bot_lock_is_held():
                    rc = prc if prc is not None else 0
                    break
            _time.sleep(1.0)
        if getattr(args, "once", False):
            return int(rc or 0)
        action = _supervisor_exit_reason(rc, stop_flag_set())
        if action == "stop":
            clear_stop_flag()
            _note("INFO", "bot stopped from Telegram — supervisor exiting (launch the bot again to restart)")
            return 0
        if action == "reload":
            _note("INFO", "source code changed — supervisor starting the daemon with the new code")
            _time.sleep(0.5)
        else:
            _note("WARNING", f"bot daemon exited (code={rc}) — supervisor restarting it in 5s")
            _time.sleep(5)


def cmd_bot(args):
    """Run the Telegram link-listener + daily auto-draft daemon (supervisor by default; --child = worker)."""
    if not getattr(args, "child", False):
        return _cmd_bot_supervisor(args)
    import logging
    from .config import REPO_ROOT
    _ensure_console_streams()
    lock = _acquire_bot_lock()
    if lock is None:
        # A freshly restarted daemon may still be shutting down and releasing the lock — wait briefly
        # before treating this as a duplicate start and replacing the old daemon.
        import time as _time
        for _ in range(20):
            _time.sleep(0.5)
            lock = _acquire_bot_lock()
            if lock is not None:
                break
    if lock is None and not _replace_stale_bot_daemon():
        print("Another jobauto bot daemon is already running and could not be replaced — this instance exits "
              "(only one may drive Telegram/browser).\nClose the OLD bot window / stop its process, then start this launcher again.")
        try:
            (Path(REPO_ROOT) / "bot.log").open("a", encoding="utf-8").write(
                "WARNING jobauto.bot: duplicate bot daemon start blocked by single-instance lock\n")
        except Exception:  # noqa: BLE001
            pass
        return 1
    settings = load_settings()
    db = _db(settings)
    fh = logging.FileHandler(REPO_ROOT / "bot.log", encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.getLogger().addHandler(fh)
    print(f"jobauto bot starting (daily auto-draft at {settings.auto_draft_time} local time; log: {REPO_ROOT / 'bot.log'}). Ctrl+C to stop.")
    # pythonw swallows stderr: record hard crashes (faulthandler) in bot.crash.log.
    try:
        import faulthandler
        _crash_fh = open(Path(REPO_ROOT) / "bot.crash.log", "a", encoding="utf-8")
        faulthandler.enable(file=_crash_fh, all_threads=True)
    except Exception:  # noqa: BLE001
        _crash_fh = None
    from .bot import RELOAD_EXIT_CODE, STOP_EXIT_CODE, run_bot
    try:
        out = run_bot(settings, db, max_cycles=1 if args.once else None)
    except KeyboardInterrupt:
        return 0
    except Exception:  # noqa: BLE001
        logging.getLogger("jobauto.bot").exception("bot daemon crashed")
        return 1
    if out == RELOAD_EXIT_CODE:
        return RELOAD_EXIT_CODE
    if out == STOP_EXIT_CODE:
        return STOP_EXIT_CODE
    return 0


def cmd_clean_drafts(args):
    """Recover/delete Gmail drafts that have no recipient: check all sources/APIs, recreate or discard."""
    settings = load_settings()
    db = _db(settings)
    from .review import recover_recipientless_drafts
    res = recover_recipientless_drafts(settings, db, limit=getattr(args, "limit", 50))
    print(f"checked {res['checked']} draft(s) without a recipient: "
          f"recreated {res['recreated']}, discarded {res['discarded']}")
    for line in res.get("details") or []:
        print(" ", line)
    return 0


def cmd_auto_drafts(args):
    """Run the auto-draft batch now (saves to Gmail Drafts, never sends)."""
    settings = load_settings()
    db = _db(settings)
    from .autodraft import run_auto_draft_batch
    res = run_auto_draft_batch(settings, db, run_cold=not args.skip_cold, send_notifications=not args.no_telegram,
                               cold_limit=getattr(args, "limit", None))
    print("\n=== auto-drafts summary ===")
    print(f"new Gmail drafts created: {res.get('gmail_drafts_created', 0)}")
    print(f"gmail_alert: {res.get('gmail_alert', {})}")
    if res.get("recipientless_cleanup"):
        rc = res["recipientless_cleanup"]
        print(f"recipientless drafts cleaned: checked {rc.get('checked', 0)}, recreated {rc.get('recreated', 0)}, "
              f"discarded {rc.get('discarded', 0)}")
    if res.get("error"):
        print(res["error"])
        return 1
    return 0


def cmd_dm_review(args):
    """Local DM review dashboard: http://127.0.0.1:8765/dm-review (open pre-filled chat tabs in batches)."""
    settings = load_settings()
    db = _db(settings)
    from .dm_review import serve
    host = str(getattr(args, "host", "127.0.0.1") or "127.0.0.1")
    port = int(getattr(args, "port", 8765) or 8765)
    if getattr(args, "open", False):
        import webbrowser
        webbrowser.open(f"http://{host}:{port}/dm-review")
    serve(db.path, host=host, port=port)
    return 0


def cmd_linkedin_referral(args):
    """LinkedIn referral outreach for a job link (dry-run unless --apply)."""
    settings = load_settings()
    db = _db(settings)
    from .linkedin_outreach import format_summary, run_outreach, sync_accepted_dms
    url = str(getattr(args, "url", "") or "").strip()
    apply = bool(getattr(args, "apply", False))
    if getattr(args, "sync", False):
        res = sync_accepted_dms(url, dm=int(getattr(args, "dm", 5)), apply=apply, db=db, notify=print)
    else:
        if not url:
            print("job URL required (e.g. jobauto linkedin-referral https://atoz.amazon/jobs/job/10627794)")
            return 2
        res = run_outreach(url, connect=int(getattr(args, "connect", 25)), dm=int(getattr(args, "dm", 5)),
                           apply=apply, db=db, company_hint=str(getattr(args, "company", "") or ""),
                           role_hint=str(getattr(args, "role", "") or ""), notify=print,
                           delay_scale=float(getattr(args, "delay", 1.0) or 1.0),
                           activity_check=not bool(getattr(args, "no_activity_check", False)))
    print(format_summary(res))
    return 0 if res.get("status") in ("ok", "login_required") else 1


def cmd_regenerate_drafts(args):
    """Regenerate existing unsent drafts in place (zero discovery / email lookup / sends)."""
    settings = load_settings()
    db = _db(settings)
    from .regenerate import regenerate_drafts
    ids = None
    raw_ids = str(getattr(args, "ids", "") or "").strip()
    if raw_ids:
        try:
            ids = [int(x.strip()) for x in raw_ids.split(",") if x.strip()]
        except ValueError:
            print("--ids must be a comma-separated list of integers, e.g. --ids 276,277")
            return 2
    dry_run = bool(getattr(args, "dry_run", False))
    apply = bool(getattr(args, "apply", False))
    if dry_run and apply:
        print("choose either --dry-run or --apply, not both")
        return 2
    if not dry_run and not apply:
        dry_run = True
    regenerate_drafts(settings, db, dry_run=dry_run, apply=apply, ids=ids, limit=getattr(args, "limit", None))
    return 0


def cmd_draft_pending(args):
    settings = load_settings()
    db = _db(settings)
    from .pipeline import draft_pending
    out = draft_pending(settings, db, limit=args.limit)
    print(f"drafted {out['drafted']} pending lead(s). Review with: jobauto review")
    return 0


def cmd_rescore(args):
    """Re-score un-drafted/pending leads with the balanced two-lane model (dry-run first is safe)."""
    settings = load_settings()
    db = _db(settings)
    from .pipeline import rescore_pending
    res = rescore_pending(settings, db, dry_run=bool(args.dry_run), limit=args.limit)
    print(f"rescore{' (dry run — nothing written)' if res['dry_run'] else ''}: scanned {res['scanned']} pending lead(s), changed {res['changed']}")
    print(f"  before above threshold: {res['before_above_threshold']}")
    print(f"  after  above threshold: {res['after_above_threshold']}")
    for s in res["samples"]:
        print(f"  #{s['id']} {s['company'] or '-'} [{s['source']}] {s['old_score']} -> {s['new_score']} "
              f"({s['old_lane']} -> {s['new_lane']}) status={s['status']}")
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
    gemini = GeminiClient(settings)
    enricher, profile = Enricher(settings, db, gemini=gemini), load_profile()
    status = process_lead(lead, settings, db, gemini, enricher, profile,
                          force=args.force, skip_cap=args.force, notify_fn=_notify(settings))
    print(f"→ status: {status}" + (f" | last_error: {lead.last_error}" if lead.last_error and status != "drafted" else ""))
    if lead.id is not None:
        row = db.get_lead(lead.id)
        if row and row["status"] in ("drafted", "pending_approval", "held_accept_all"):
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
    gemini = GeminiClient(settings)
    enricher, profile = Enricher(settings, db, gemini=gemini), load_profile()
    status = process_lead(lead, settings, db, gemini, enricher, profile,
                          force=args.force, skip_cap=args.force, notify_fn=_notify(settings))
    print(f"→ status: {status}" + (f" | last_error: {lead.last_error}" if lead.last_error and status != "drafted" else ""))
    if lead.id is not None:
        row = db.get_lead(lead.id)
        if row and row["status"] in ("drafted", "pending_approval", "held_accept_all"):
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
    from .verify import verify_email_detailed, is_role_account
    from .enrich import HunterClient, ZeroBounceClient, prospeo_verify_factory
    from .score import score_lead
    from jobautomation.models import Lead
    row = db.get_lead(args.id)
    if row is None:
        print(f"lead {args.id} not found")
        return 1
    email = args.email.strip().lower()
    from .textutil import clean_email_address
    from .db import utcnow
    if not clean_email_address(email):
        print(f"invalid or placeholder email address rejected: {email!r}")
        return 2
    hunter = HunterClient(settings, db)
    zb = ZeroBounceClient(settings, db)
    status, detail, verifier_label = verify_email_detailed(
        email, settings,
        hunter_verifier=hunter.verify if hunter.available else None,
        prospeo_verifier=prospeo_verify_factory(settings),
        zerobounce_verifier=zb.validate if zb.available else None)
    lead = Lead.from_row(row)
    lead.contact_email = email
    if is_role_account(email) or "role_based" in detail:
        lead.contact_role = "generic"
        print("⚠ this is a role mailbox (info@/hr@/jobs@… or ZeroBounce role_based) — never gets founder decision-maker score bonus")
    lead.verify_status = status
    new_score = score_lead(lead, settings)
    new_status = "enriched" if row["status"] in ("failed", "enriched", "discovered", "rejected_hard", "held_accept_all") else row["status"]
    if status == "catch_all" and not settings.allow_accept_all_send:
        new_status = "held_accept_all"
    db.update_lead(args.id, contact_email=email, verify_status=status, verify_detail=detail,
                   email_provider="manual", email_verifier=verifier_label,
                   email_verification_status=status, verified_at=utcnow(),
                   contact_role=lead.contact_role, score=new_score, status=new_status, last_error="")
    print(f"verify: {status} ({detail}) | new score: {new_score} | status: {new_status}")
    if new_status == "enriched":
        print("next: jobauto draft-pending   (drafts enriched, undrafted leads up to your daily cap)")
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
    from .followups import auto_send_followups, queue_followups
    use_auto = bool(getattr(settings, "followup_auto_send", True)) and not getattr(args, "queue", False)
    if getattr(args, "auto_send", False):
        use_auto = True
    if use_auto:
        out = auto_send_followups(settings, db, dry_run=args.dry_run, check_replies=not args.no_check)
        label = "would AUTO-SEND (dry run)" if args.dry_run else "follow-ups AUTO-SENT (no drafts)"
        print(f"{label}: {out.get('sent', 0)}  | replies stopped: {out.get('replied_marked', 0)}  | "
              f"bounces stopped: {out.get('bounced_marked', 0)}  | OOO deferred: {out.get('auto_deferred', 0)}  | "
              f"unchecked skipped: {out.get('unchecked', 0)}")
    else:
        out = queue_followups(settings, db, dry_run=args.dry_run, check_replies=not args.no_check)
        print(f"follow-ups queued for approval: {out['created']}  | replies stopped: {out.get('replied_marked', 0)}  | "
              f"bounces stopped: {out.get('bounced_marked', 0)}  | OOO deferred: {out.get('auto_deferred', 0)}")
        if not args.dry_run and out["created"]:
            print("\nThey are pending approval: jobauto review")
    for d in out.get("details", []):
        print(" -", d)
    return 0


def cmd_check_replies(args):
    settings = load_settings()
    db = _db(settings)
    from . import gmail
    from .followups import sync_gmail_drafts
    try:
        synced = sync_gmail_drafts(settings, db)
        if synced:
            print(f"synced {synced} manually-sent Gmail draft(s) → status='sent'")
    except Exception:  # noqa: BLE001
        pass
    rows = db.conn.execute(
        "SELECT * FROM leads WHERE status='sent' AND contact_email != '' ORDER BY id DESC"
    ).fetchall()
    marked_r = marked_b = auto_n = unchecked = 0
    for r in rows:
        try:
            insp = gmail.inspect_thread_for_lead(settings, r)
        except Exception:  # noqa: BLE001
            unchecked += 1
            continue
        if not insp.get("checked"):
            unchecked += 1
            continue
        if insp.get("bounce"):
            marked_b += db.mark_lead_bounced(r["id"])
            print(f"✉ bounce detected → {r['contact_email']} marked status=bounced (follow-ups cancelled)")
        elif insp.get("reply"):
            marked_r += db.mark_lead_replied(r["id"])
            print(f"↩ reply detected → {r['contact_email']} marked status=replied (follow-ups cancelled)")
        elif insp.get("auto_reply"):
            auto_n += 1
            print(f"~ auto-responder/OOO only (not marked replied) → {r['contact_email']}: {insp.get('detail','')[:90]}")
    print(f"replied marked: {marked_r} | bounced marked: {marked_b} | OOO noted: {auto_n} | unchecked (auth missing?): {unchecked}")
    if unchecked and not rows == []:
        print("Tip: run `jobauto gmail-auth` if Gmail OAuth token is missing (follow-ups fail closed without it).")
    return 0


def cmd_release_held(args):
    settings = load_settings()
    db = _db(settings)
    from .review import release_held_lead
    ok, msg = release_held_lead(args.id, settings, db, allow_send_catchall=args.allow_catchall)
    print(msg)
    return 0 if ok else 1


def cmd_manual_apply(args):
    """Show manual-only track items: Gmail Outreach/Alerts digests, JSearch, PrepNPlaced, GitHub/Algora bounties.

    NEVER cold-emailed, 0 Hunter/Datagma/ZeroBounce credits. Bounties are shortlist-only for manual human action.
    """
    settings = load_settings()
    db = _db(settings)
    if getattr(args, "refresh", False):
        from .sources.manual_track import run_manual_track
        counts = run_manual_track(settings, db)
        print(f"Refreshed manual_jobs (0 finder/verifier/Gemini credits, never cold-emailed): {counts}\n")

    fetch_lim = 500 if getattr(args, "source", "") else args.limit
    rows_all = db.list_manual_jobs(limit=fetch_lim)
    src_filter = (getattr(args, "source", "") or "").lower().strip()
    if src_filter:
        rows_all = [r for r in rows_all if src_filter in (r["source"] or "").lower()]
    rows_all = rows_all[: args.limit]
    h_rows = db.conn.execute(
        "SELECT id, company, role, source, source_url, application_link, pub_date FROM leads "
        "WHERE application_link != '' AND lane = 'cold' ORDER BY id DESC LIMIT ?", (args.limit,)).fetchall()

    print("=== Manual-only track (apply_manual / shortlist) — 0 finder/verifier credits, NEVER cold-emailed ===")
    print("Tip: `jobauto manual-apply --refresh` pulls new Gmail alerts + bounties on demand; `--source bounty` filters.")
    if not rows_all and not h_rows:
        print("No manual-apply items yet. Run `jobauto manual-apply --refresh` (works without any API keys for bounties & "
              "PrepNPlaced reminder), set JSEARCH_API_KEY, or run `jobauto gmail-auth` + label 'Outreach/Alerts'.")
        return 0

    bounties = [r for r in rows_all if (r["source"] or "").startswith("bounty:")]
    digests = [r for r in rows_all if (r["source"] or "").startswith("gmail-")]
    others = [r for r in rows_all if r not in bounties and r not in digests]

    def _print_rows(title, items, footer_note=""):
        if not items:
            return
        print(f"\n--- {title} ({len(items)}) ---")
        if footer_note:
            print(f"    {footer_note}")
        for r in items:
            print(f"[{r['source']}] {r['title']}" + (f" — {r['company']}" if r["company"] else ""))
            if r["application_link"]:
                print(f"   link: {r['application_link']}")
            if r["source_url"] and r["source_url"] != r["application_link"]:
                print(f"   context/email: {r['source_url']}")

    _print_rows(
        "Gmail digest lane (Outreach/Alerts label: YC Work at a Startup, Wellfound, MyInternships.in, Instahyre, "
        "Indeed India Remote, PrepNPlaced, LinkedIn alerts)", digests,
        "Parsed from Gmail read-only. Apply yourself on the company/board page; never scraped, never cold-emailed.")
    _print_rows("JSearch & weekly manual reminders (PrepNPlaced etc.)", others)
    _print_rows(
        "SHORTLIST-ONLY BOUNTY SCOUT (GitHub / Algora signals)", bounties,
        "SHORTLIST ONLY: 0 automated /attempt comments, PRs or cold emails. Manually confirm issue open & unclaimed, "
        "check open PRs/competition, then comment /attempt and open your PR yourself.")

    if h_rows and not src_filter:
        labels = {
            "himalayas": "Himalayas (attribute Himalayas listing)",
            "hiredoor": "HireDoor (applicationLink verbatim)",
            "jobicy": "Jobicy listing (credit/link back to Jobicy)",
            "weworkremotely": "WeWorkRemotely listing (WWR attribution link)",
            "remoteok": "RemoteOK listing (RemoteOK attribution link)",
            "remotive": "Remotive listing (Remotive attribution link)",
            "arbeitnow": "Arbeitnow listing (url verbatim)",
        }
        print("\n=== Cold leads with external application links (also open to manual application) ===")
        for r in h_rows:
            label = labels.get(r["source"], f"via {r['source']}")
            print(f"#{r['id']} {r['company']} — {r['role']} ({label})")
            print(f"   apply (verbatim): {r['application_link']}")
    return 0


def cmd_stats(args):
    settings = load_settings()
    db = _db(settings)
    from .db import month_key
    print("== jobauto stats ==")
    for status, n in sorted(db.counts_by_status().items()):
        print(f"  {status:<18} {n}")
    print(f"  {'drafts today':<18} {db.drafts_made_today()}/{settings.daily_draft_cap}")
    print(f"  {'sends today':<18} {db.sends_made_today()}/{settings.daily_send_cap}")
    hk = settings.hunter_key_pool() if hasattr(settings, "hunter_key_pool") else ([settings.hunter_api_key] if settings.hunter_api_key else [])
    if len(hk) > 1:
        parts = [f"key#{i + 1} {db.hunter_credits_used_this_month('finder', key_slot=i + 1)}/{settings.hunter_monthly_cap}" for i in range(len(hk))]
        vparts = [f"key#{i + 1} {db.hunter_credits_used_this_month('verify', key_slot=i + 1)}/{settings.hunter_verify_monthly_cap}" for i in range(len(hk))]
        print(f"  hunter_{month_key()} (Email Finder) credits: " + ", ".join(parts))
        print(f"  hunter_verify_{month_key()} credits: " + ", ".join(vparts) + " (0.5/verify fallback; ZB primary & Finder hits skip it)")
    else:
        print(f"  hunter_{month_key()} (Email Finder) credits: {db.hunter_credits_used_this_month('finder')}/{settings.hunter_monthly_cap}")
        print(f"  hunter_verify_{month_key()} credits: {db.hunter_credits_used_this_month('verify')}/{settings.hunter_verify_monthly_cap} (0.5/verify fallback; ZB primary & Finder hits skip it)")
    print(f"  datagma_{month_key()} credits: {db.datagma_credits_used_this_month()}/{settings.datagma_monthly_cap} "
          f"(fallback on miss: {int(settings.datagma_fallback_on_miss)}; Most Probable/catch-all = 0)")
    print(f"  zerobounce_{month_key()} credits: {db.zerobounce_credits_used_this_month()}/{settings.zerobounce_monthly_cap} "
          f"(unknown = 0, non-unknown = 1)")
    from .db import ist_today
    print(f"  snov_{ist_today()} lookups: {db.snov_daily_used()}/{settings.snov_daily_cap} "
          f"(IST daily rollover; fallback after Hunter + Datagma; {'enabled' if (settings.snov_client_id and settings.snov_client_secret) else 'keys not set — disabled'})")
    print(f"  tomba_{ist_today()} lookups: {db.tomba_daily_used()}/{settings.tomba_daily_cap} "
          f"(IST daily rollover; fallback after Snov.io; {'enabled' if (settings.tomba_api_key and settings.tomba_secret_key) else 'keys not set — disabled'})")
    print(f"  salesql_{ist_today()} enrichment credits: {db.salesql_daily_used()}/{settings.salesql_daily_cap} "
          f"(IST daily rollover; final fallback finder; {'enabled' if settings.salesql_mcp_key else 'key not set — disabled'})")
    print(f"  salesql_verify_{ist_today()} credits: {db.salesql_verify_daily_used()}/{settings.salesql_verify_daily_cap} "
          f"(separate pool; fallback verifier #2; {'enabled' if settings.salesql_mcp_key else 'key not set — disabled'})")
    print(f"  reoon_{ist_today()} verifications: {db.reoon_daily_used()}/{settings.reoon_daily_cap} "
          f"(IST daily rollover; Power Mode only; fallback verifier #3; {'enabled' if settings.reoon_api_key else 'key not set — disabled'})")
    print(f"  manual_jobs (apply_manual pool): {db.conn.execute('SELECT COUNT(*) c FROM manual_jobs').fetchone()['c']}")
    for r in db.conn.execute("SELECT source, COUNT(*) c FROM manual_jobs GROUP BY source ORDER BY c DESC LIMIT 10").fetchall():
        print(f"     manual_jobs[{r['source'] or '?'}]: {r['c']}")
    try:
        from datetime import datetime as _dt, timezone as _tz
        day_key = f"remotive_calls_{_dt.now(_tz.utc).date().isoformat()}"
        print(f"  board rate guards: remotive_calls_today={db.kv_get(day_key, '0')}/4 | "
              f"jobicy_last_poll={db.kv_get('board:last_poll:jobicy', '') or 'never'} | "
              f"bounty_last_poll={db.kv_get('bounty:last_poll', '') or 'never'}")
    except Exception:  # noqa: BLE001
        pass
    print(f"  accept-all policy: ALLOW_ACCEPT_ALL_SEND={int(settings.allow_accept_all_send)} (held_accept_all pool: {len(db.list_leads(status='held_accept_all', limit=1000))})")
    print(f"  send mode: {settings.send_mode}  | db: {settings.db_path}")
    return 0


def cmd_refer(args):
    return _ref.cmd_refer(args)


def cmd_ref_more(args):
    return _ref.cmd_ref_more(args)


def cmd_ref_queue(args):
    return _ref.cmd_ref_queue(args)


def cmd_ref_email(args):
    return _ref.cmd_ref_email(args)


def cmd_ref_sync(args):
    return _ref.cmd_ref_sync(args)


def cmd_ref_review(args):
    return _ref.cmd_ref_review(args)


def cmd_ref_mark(args):
    return _ref.cmd_ref_mark(args)


def cmd_ref_status(args):
    return _ref.cmd_ref_status(args)


def cmd_ref_resume(args):
    return _ref.cmd_ref_resume(args)


def cmd_ref_import(args):
    return _ref.cmd_ref_import(args)


def cmd_doctor(args):
    import os
    from .config import REPO_ROOT
    settings = load_settings()
    ok = True

    def check(label, good, hint="", *, required=True):
        nonlocal ok
        if required:
            ok = ok and bool(good)
            print(f"  [{'✓' if good else '✗'}] {label}" + ("" if good else f" — {hint}"))
        else:
            print(f"  [{'✓' if good else '!'}] {label}" + ("" if good else f" (manual step — {hint})"))

    print("jobauto doctor\n")
    check("Python ≥ 3.10", sys.version_info >= (3, 10))
    db_abs = settings.db_path == ":memory:" or Path(settings.db_path).is_absolute()
    check(f"JOB_AUTO_DB resolves to repo-root-anchored path ({settings.db_path})", db_abs,
          "relative DB path must resolve against repo root, not CWD")
    try:
        db = _db(settings)
        db.kv_get("doctor_probe", "0")
        check(f"DB writable & migrated ({settings.db_path})", True)
    except Exception as e:  # noqa: BLE001
        db = None
        check(f"DB writable ({settings.db_path})", False, str(e))

    p = {}
    try:
        from .profile import load_profile
        p = load_profile()
        check("config/profile.yaml loads", bool(p.get("resume_facts")))
    except Exception as e:  # noqa: BLE001
        check("config/profile.yaml loads", False, str(e))
    try:
        from .role_matcher import profile_evidence_gaps
        gaps = profile_evidence_gaps(p)
        if gaps:
            print(f"  [!] Profile evidence needs confirmation ({len(gaps)} item(s) — drafts stay honest, but confirm these):")
            for g in gaps:
                print(f"       - {g}")
        else:
            print("  [✓] Profile evidence complete (github_url, verified metrics, lessons_learned, candidate_context)")
    except Exception as e:  # noqa: BLE001
        print(f"  [!] Profile evidence check skipped: {e}")
    for cfg in ("feeds.yaml", "watchlist.yaml"):
        check(f"config/{cfg} present", (REPO_ROOT / "config" / cfg).exists(), required=True)

    # Model check: retired Gemini 2.5 line must never be configured
    not_retired = not (settings.gemini_model or "").lower().startswith("gemini-2.")
    check(f"Gemini model active ({settings.gemini_model}, default gemini-3.5-flash-lite)", not_retired,
          "gemini-2.5 line was retired Dec 1, 2026 — set GEMINI_MODEL=gemini-3.5-flash-lite")

    # Policy sanity (strict defaults)
    check(f"Strict verification policy (ALLOW_ACCEPT_ALL_SEND={int(settings.allow_accept_all_send)}, "
          f"ALLOW_MX_ONLY_SEND={int(settings.allow_mx_only_send)})",
          isinstance(settings.allow_accept_all_send, bool) and isinstance(settings.allow_mx_only_send, bool))
    check("Gemini pacing configured (GEMINI_MIN_INTERVAL_SECONDS)",
          settings.gemini_min_interval_seconds >= 0,
          hint=f"currently {settings.gemini_min_interval_seconds}s")

    # Credentials & manual steps (reported clearly, non-fatal for code doctor)
    check("GEMINI_API_KEY set (free: aistudio.google.com/apikey)", bool(settings.gemini_api_key),
          "get a free key at https://aistudio.google.com/apikey and put it in .env", required=False)
    check("Backup LLM: OPENROUTER_API_KEY set (optional)", bool(settings.openrouter_api_key),
          f"openrouter.ai/keys -> OPENROUTER_API_KEY in .env (model={settings.openrouter_model})", required=False)
    groq_keys_n = len([k for k in (settings.groq_api_key, settings.groq_api_key2, settings.groq_api_key3) if k])
    check(f"Backup LLM: GROQ_API_KEY set (optional) — {groq_keys_n}/3 key(s) configured", groq_keys_n > 0,
          f"console.groq.com/keys -> GROQ_API_KEY, GROQ_API_KEY2, GROQ_API_KEY3 in .env (model={settings.groq_model})", required=False)
    check("Backup LLM: NVIDIA_API_KEY set (optional)", bool(settings.nvidia_api_key),
          f"build.nvidia.com -> NVIDIA_API_KEY in .env (model={settings.nvidia_model})", required=False)
    if args.ping and (settings.openrouter_api_key or groq_keys_n or settings.nvidia_api_key):
        try:
            from .gemini import GeminiClient
            g = GeminiClient(settings)
            saved = (g.keys_high, g.keys_draft, g.api_key)
            g.keys_high, g.keys_draft, g.api_key = [], [], ""   # force the backup path only
            out = g._generate_json_backup('Return {"pong": true}', temperature=0.0, max_output_tokens=60, task="high")
            g.keys_high, g.keys_draft, g.api_key = saved
            check(f"Backup LLM reachable ({g.last_used_model or 'openrouter/groq'})", bool(out), required=False)
        except Exception as e:  # noqa: BLE001
            check("Backup LLM reachable", False, str(e), required=False)
    if settings.gemini_api_key and args.ping:
        try:
            from .gemini import GeminiClient
            g = GeminiClient(settings)
            out = g.generate_json('Return {"pong": true}', max_output_tokens=200)
            check(f"Gemini model reachable ({g.model})", bool(out and out.get("pong")), required=False)
        except Exception as e:  # noqa: BLE001
            check("Gemini model reachable", False, str(e), required=False)

    hk_all = settings.hunter_key_pool() if hasattr(settings, "hunter_key_pool") else ([settings.hunter_api_key] if settings.hunter_api_key else [])
    check("HUNTER_API_KEY set (free 50/mo: hunter.io) — optional primary Email Finder", bool(settings.hunter_api_key),
          "Email Finder uses 1.0 credit incl. verification; Hunter Verifier is only the 0.5-credit fallback behind ZeroBounce", required=False)
    if settings.hunter_api_key2 or settings.hunter_api_key3:
        print(f"       Hunter backup keys configured: {len(hk_all)} total (key1 + {len(hk_all) - 1} backup) — auto-fallback when credits finish")
    from .db import month_key
    if db is not None:
        try:
            if len(hk_all) > 1:
                f_parts = [f"key#{i + 1} {db.hunter_credits_used_this_month('finder', key_slot=i + 1)}/{settings.hunter_monthly_cap}" for i in range(len(hk_all))]
                v_parts = [f"key#{i + 1} {db.hunter_credits_used_this_month('verify', key_slot=i + 1)}/{settings.hunter_verify_monthly_cap}" for i in range(len(hk_all))]
                print("       Hunter Finder used locally: " + ", ".join(f_parts) + f" (hunter_{month_key()}); Hunter Verifier: " + ", ".join(v_parts))
            else:
                print(f"       Hunter Finder used locally: {db.hunter_credits_used_this_month('finder')}/{settings.hunter_monthly_cap} "
                      f"(hunter_{month_key()}); Hunter Verifier fallback used: {db.hunter_credits_used_this_month('verify')}/{settings.hunter_verify_monthly_cap}")
        except Exception:  # noqa: BLE001
            pass

    # Datagma (secondary email finder behind Hunter)
    from .enrich import DatagmaClient, ZeroBounceClient
    dm = DatagmaClient(settings, db) if db is not None else DatagmaClient(settings, None)
    dm_local = db.datagma_credits_used_this_month() if db is not None else 0
    if settings.datagma_api_key:
        bal = dm.get_credit()
        dm_state = f"configured & enabled (fallback_on_miss={int(settings.datagma_fallback_on_miss)})" if dm.available else "configured but DISABLED (auth/cap)"
        print(f"  [{'✓' if dm.available else '!'}] Datagma finder: DATAGMA_API_KEY set — {dm_state}")
        if bal is not None:
            print(f"       Datagma remote balance (/v1/mine): {bal} credits")
        else:
            print("       Datagma remote balance (/v1/mine): unavailable" + (" (invalid/unauthorized key — disabled)" if dm.disabled else " (network/API error — non-fatal)"))
    else:
        print("  [-] Datagma finder: DATAGMA_API_KEY not set (disabled — optional; Hunter Finder + inline emails still work)")
    print(f"       Local ledger datagma_{month_key()}: {dm_local}/{settings.datagma_monthly_cap} used (cap cushion under Free 100/mo)")

    # ZeroBounce (primary standalone email verifier)
    zb = ZeroBounceClient(settings, db) if db is not None else ZeroBounceClient(settings, None)
    zb_local = db.zerobounce_credits_used_this_month() if db is not None else 0
    if settings.zerobounce_api_key:
        zbal = zb.get_credits()
        if zbal == -1 or zb.disabled:
            print(f"  [!] ZeroBounce verifier: INVALID API KEY (getcredits returned {zbal}) — ZeroBounce DISABLED immediately (no retry). "
                  f"Local ledger zerobounce_{month_key()}: {zb_local}/{settings.zerobounce_monthly_cap}. Hunter Verifier fallback will be used.")
        else:
            print(f"  [{'✓' if zb.available else '!'}] ZeroBounce verifier: configured & enabled — remote balance {zbal if zbal is not None else 'unavailable'} credits "
                  f"(base {settings.zerobounce_base_url})")
            print(f"       Local ledger zerobounce_{month_key()}: {zb_local}/{settings.zerobounce_monthly_cap} used (cap cushion under Free 100/mo; unknown results cost 0)")
    else:
        print(f"  [-] ZeroBounce verifier: ZEROBOUNCE_API_KEY not set (disabled — optional; Hunter Verifier fallback / MX will be used) "
              f"— local zerobounce_{month_key()}: {zb_local}/{settings.zerobounce_monthly_cap}")

    # Snov.io & Tomba.io optional fallback finders (after Hunter + Datagma). No network calls here.
    from .db import ist_today
    snov_on = bool(settings.snov_client_id and settings.snov_client_secret)
    snov_used = db.snov_daily_used() if db is not None else 0
    if snov_on:
        print(f"  [{'!' if snov_used >= settings.snov_daily_cap else '✓'}] Snov.io finder: SNOV_CLIENT_ID + SNOV_CLIENT_SECRET set — enabled "
              f"(OAuth token cached ~3500s, 60 req/min) | daily ledger snov_{ist_today()}: {snov_used}/{settings.snov_daily_cap}")
    else:
        print(f"  [-] Snov.io finder: SNOV_CLIENT_ID / SNOV_CLIENT_SECRET not set (disabled — optional fallback after Hunter + Datagma) | "
              f"daily ledger snov_{ist_today()}: {snov_used}/{settings.snov_daily_cap}")
    tomba_on = bool(settings.tomba_api_key and settings.tomba_secret_key)
    tomba_used = db.tomba_daily_used() if db is not None else 0
    if tomba_on:
        print(f"  [{'!' if tomba_used >= settings.tomba_daily_cap else '✓'}] Tomba.io finder: TOMBA_API_KEY + TOMBA_SECRET_KEY set — enabled "
              f"(timeout {settings.tomba_timeout_seconds}s; rotate at https://app.tomba.io/api) | daily ledger tomba_{ist_today()}: {tomba_used}/{settings.tomba_daily_cap}")
    else:
        print(f"  [-] Tomba.io finder: TOMBA_API_KEY / TOMBA_SECRET_KEY not set (disabled — optional fallback after Snov.io) | "
              f"daily ledger tomba_{ist_today()}: {tomba_used}/{settings.tomba_daily_cap}")
    print(f"       MAX_CONTACTS_PER_COMPANY={settings.max_contacts_per_company} (1 on linkedin_post; waterfall stops once reached; downstream finders skipped)")

    # SalesQL MCP (final fallback finder #5 + fallback verifier #2) and Reoon (fallback verifier #3).
    sq_on = bool(settings.salesql_mcp_key)
    sq_used = db.salesql_daily_used() if db is not None else 0
    sq_vused = db.salesql_verify_daily_used() if db is not None else 0
    if sq_on:
        sq_state = "enabled" if (sq_used < settings.salesql_daily_cap or sq_vused < settings.salesql_verify_daily_cap) else "daily caps reached"
        print(f"  [{'!' if sq_state != 'enabled' else '✓'}] SalesQL MCP: SALESQL_MCP_KEY set — {sq_state} "
              f"(Streamable HTTP {settings.salesql_mcp_url}; Bearer auth; initialize/tools/list/get_account_status once per run)")
        print(f"       Local ledgers: salesql_{ist_today()} enrich {sq_used}/{settings.salesql_daily_cap} (1 credit only when email returned) | "
              f"salesql_verify_{ist_today()} verify {sq_vused}/{settings.salesql_verify_daily_cap} (separate pool)")
    else:
        print(f"  [-] SalesQL MCP: SALESQL_MCP_KEY not set (disabled — optional final fallback finder/verifier) | "
              f"ledgers salesql_{ist_today()}: {sq_used}/{settings.salesql_daily_cap}, salesql_verify_{ist_today()}: {sq_vused}/{settings.salesql_verify_daily_cap}")
    reoon_on = bool(settings.reoon_api_key)
    reoon_used = db.reoon_daily_used() if db is not None else 0
    if reoon_on:
        from .enrich import ReoonClient
        rc = ReoonClient(settings, db) if db is not None else None
        bal = rc.check_balance() if rc is not None else None
        if rc is not None and rc.disabled:
            print(f"  [!] Reoon verifier: DISABLED ({rc.disabled_reason}) — check REOON_API_KEY / balance. "
                  f"Local ledger reoon_{ist_today()}: {reoon_used}/{settings.reoon_daily_cap}")
        else:
            bal_txt = (f"daily={bal.get('remaining_daily_credits')} instant={bal.get('remaining_instant_credits')}"
                       if isinstance(bal, dict) and (bal.get("remaining_daily_credits") is not None or bal.get("remaining_instant_credits") is not None)
                       else "unavailable")
            print(f"  [{'!' if reoon_used >= settings.reoon_daily_cap else '✓'}] Reoon verifier: REOON_API_KEY set — enabled "
                  f"(Power Mode ONLY, timeout {settings.reoon_timeout_seconds}s, concurrency<=5, max 5 threads) | balance {bal_txt}")
            print(f"       Local ledger reoon_{ist_today()}: {reoon_used}/{settings.reoon_daily_cap} (credit only when status != unknown; IST rollover)")
    else:
        print(f"  [-] Reoon verifier: REOON_API_KEY not set (disabled — optional final fallback verifier after ZeroBounce + SalesQL) | "
              f"daily ledger reoon_{ist_today()}: {reoon_used}/{settings.reoon_daily_cap}")
    print(f"       Waterfall order: finders={','.join(settings.finder_order)} | verifiers={','.join(settings.verifier_order)}")

    print(f"  [-] Himalayas source: works KEYLESS (HIMALAYAS_API_KEY {'set (optional)' if settings.himalayas_api_key else 'not set — fine, keyless used'})")
    print(f"  [-] Bluesky source: {'authenticated bsky.social cursor search (BLUESKY_HANDLE + BLUESKY_APP_PASSWORD set)' if (settings.bluesky_handle and settings.bluesky_app_password) else 'unauth api.bsky.app page-1/until keyset mode (cursor avoided to prevent 403; optional BLUESKY_HANDLE + BLUESKY_APP_PASSWORD in .env for auth mode)'}")
    print(f"  [-] Direct RSS/board lane: PH feeds (category slug verified vs base feed), Inc42, YourStory, Jobicy (1h guard), Remotive (<=4/day ledger), RemoteOK, Arbeitnow, WeWorkRemotely (/categories/*.rss), HireDoor (/jobs/remote HTML) — all KEYLESS")
    print(f"  [-] Bounty shortlist (GitHub + Algora signals -> manual_jobs ONLY, never /attempt auto-comments or PRs): GITHUB_TOKEN {'set' if settings.github_token else 'not set (keyless GitHub search ~10 req/min; <=4 queries/run + interval guard)'}")
    print(f"  [-] JSearch (apply_manual manual-apply track only, never cold-emailed): JSEARCH_API_KEY {'set' if settings.jsearch_api_key else 'not set (optional)'}")

    gtok = Path(os.path.expanduser(settings.gmail_token))
    if gtok.exists():
        try:
            from . import gmail as _gm
            from .sources.manual_track import _resolve_gmail_label_id
            tok = _gm._access_token(settings)
            lid = _resolve_gmail_label_id({"Authorization": f"Bearer {tok}"})
            print(f"  [{'✓' if lid else '!'}] Gmail label 'Outreach/Alerts' {'exists — digests read via labelIds filter (read-only)' if lid else 'NOT FOUND — sender-domain fallback used; create Gmail label + filters (docs/MANUAL_STEPS.md)'}")
        except Exception:  # noqa: BLE001
            pass

    check("TELEGRAM_BOT_TOKEN & CHAT_ID set (optional, for phone approvals)",
          bool(settings.telegram_bot_token and settings.telegram_chat_id),
          "create with @BotFather; without it use terminal `jobauto review`", required=False)
    if args.ping and settings.telegram_bot_token:
        from .telegram import TelegramBot
        bot = TelegramBot(settings.telegram_bot_token, settings.telegram_chat_id or "0")
        me = bot.api("getMe")
        check("Telegram bot token valid", bool(me and me.get("id")), "create a bot via @BotFather", required=False)

    gtok = Path(os.path.expanduser(settings.gmail_token))
    check("Gmail token present (jobauto gmail-auth)", gtok.exists(),
          "run `jobauto gmail-auth` (required for sending, drafts, and automatic reply/bounce checks)", required=False)
    gsec = Path(os.path.expanduser(settings.gmail_client_secret))
    check("Gmail client_secret.json present", gsec.exists(),
          "download OAuth Desktop client JSON from Google Cloud Console (see MANUAL_STEPS.md)", required=False)

    for label, p in (("AI resume", settings.ai_resume_path), ("backend resume", settings.backend_resume_path),
                     ("DevOps resume", settings.devops_resume_path), ("Frontend resume", settings.frontend_resume_path)):
        check(f"{label} exists ({p})", Path(os.path.expanduser(p)).exists(), "drop your resume PDF into ./resumes/", required=False)

    check(f"daily caps sane (draft {settings.daily_draft_cap}/day, send {settings.daily_send_cap}/day)",
          settings.daily_draft_cap <= 20 and settings.daily_send_cap <= 20,
          "keep ≤ 20/day to protect deliverability")
    # Autofill — informational only, never flips doctor's exit code
    try:
        import shutil
        from .autofill.env import AutofillConfig
        afcfg = AutofillConfig.from_env()
        check("AUTOFILL_ENABLED understood", True, required=False)
        try:
            import playwright  # noqa: F401
            check("Playwright installed (pip install -e '.[autofill]')", True, required=False)
        except Exception:
            check("Playwright installed (pip install -e '.[autofill]')", False,
                  "pip install -e '.[autofill]' && python -m playwright install chromium", required=False)
        _ch = (afcfg.chrome_channel or "").strip().lower()
        _bin_ok = False
        if not _ch:
            _bin_ok = True   # bundled Playwright Chromium
        else:
            # Chrome is the supported browser (legacy msedge values are normalised to chrome in env.py).
            _cands = [Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
                      / "Google/Chrome/Application/chrome.exe",
                      Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
                      / "Google/Chrome/Application/chrome.exe",
                      Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe"]
            _bin_ok = any(p.exists() for p in _cands) or bool(shutil.which("google-chrome") or shutil.which("chrome"))
        check(f"Google Chrome binary found (AUTOFILL_CHROME_CHANNEL={afcfg.chrome_channel or 'bundled'})",
              _bin_ok,
              "install Google Chrome or set AUTOFILL_CHROME_CHANNEL='' for Playwright's bundled Chromium",
              required=False)
        pd = Path(afcfg.profile_dir)
        check(f"AUTOFILL_PROFILE_DIR usable ({afcfg.profile_dir})", pd.exists() or pd.parent.exists(),
              "point AUTOFILL_PROFILE_DIR at a writable directory", required=False)
        resume_env = os.environ.get("AUTOFILL_RESUME_PATH", "").strip()
        if resume_env:
            check(f"AUTOFILL_RESUME_PATH exists ({resume_env})", Path(resume_env).exists(),
                  "drop the resume PDF there or fix AUTOFILL_RESUME_PATH", required=False)
        try:
            p2 = load_profile()
            bank = ((p2.get("autofill") or {}).get("project_proof_bank") or {})
            need = ("AssetFlow", "VendorBridge", "AuditLens", "CueBolt")
            complete = all(bank.get(k) and bank[k].get("key_mechanism") and bank[k].get("allowed_claims")
                           and bank[k].get("stack") for k in need)
            check("project_proof_bank complete (AssetFlow/VendorBridge/AuditLens/CueBolt)", complete,
                  "complete the autofill.project_proof_bank section in config/profile.yaml", required=False)
            eeo_set = any(((p2.get("autofill") or {}).get("sensitive_eeo") or {}).values())
            print(f"       sensitive_eeo: {'values set' if eeo_set else 'all blank → EEO fields are left BLANK on forms (by design)'}")
        except Exception as e:  # noqa: BLE001
            check("profile.yaml autofill section loads", False, str(e), required=False)
        if afcfg.browser_use_fallback:
            try:
                from importlib.metadata import version as _pkgver
                print(f"       browser-use fallback requested: installed={_pkgver('browser-use')}")
            except Exception:
                print("       browser-use fallback requested but NOT installed — --agent will refuse to run")
        else:
            print("       browser-use fallback: disabled (default; enable with AUTOFILL_ENABLE_BROWSER_USE_FALLBACK=true only if you know you need it)")
    except Exception as e:  # noqa: BLE001
        print(f"  [!] autofill doctor checks could not run: {e}")

    # Referral finder — informational only, never flips doctor's exit code
    try:
        from .referrals.env import ReferralConfig
        rcfg = ReferralConfig.from_env()
        print("\n  Referral finder (hard no-auto-send — connect / DM / email are assist-only):")
        print(f"       REFERRAL_ENABLED={int(rcfg.enabled)} | queue_size={rcfg.queue_size} | daily_connect_cap={rcfg.daily_connect_cap} (IST) | max_search_pages={rcfg.max_search_pages}/call | note_mode={rcfg.note_mode} | review_port={rcfg.review_port}")
        print(f"       browser profile: {rcfg.profile_dir} (visible Chrome, never headless; login is always manual)")
        try:
            p3 = load_profile()
            ref = p3.get("referrals") or {}
            schools = ref.get("primary_alumni_schools") or []
            check("profile.yaml referrals.primary_alumni_schools set", bool(schools),
                  "add referrals.primary_alumni_schools (PEC / PEC Chandigarh / PEC University of Technology)",
                  required=False)
        except Exception as e:  # noqa: BLE001
            print(f"  [!] referrals profile check skipped: {e}")
        print("       commands: refer | ref-more | ref-queue | ref-email | ref-sync | ref-review | ref-mark | ref-status | ref-import | ref-resume")
        print(f"       dashboard: `jobauto ref-review` -> http://127.0.0.1:{rcfg.review_port}/dm-review (loopback only)")
    except Exception as e:  # noqa: BLE001
        print(f"  [!] referrals doctor checks could not run: {e}")

    print(f"\nsend mode: {settings.send_mode} (approve → Gmail draft by default; SEND_MODE=send sends directly on your tap).")
    print(f"Repository root: {REPO_ROOT}")
    print("doctor result:", "OK (code & config healthy; [!] items above are your manual credential/resume steps)" if ok else "ISSUES FOUND above")
    return 0 if ok else 1


def cmd_fill(args):
    """Open a job form URL with a visible browser, fill what's known, STOP before submit — always."""
    import json as _json
    import os
    settings = load_settings()
    db = _db(settings)
    if not args.url and not getattr(args, "profile_check", False):
        print("✗ missing URL — usage: jobauto fill <application-url> [--dry-run] [--resume FILE] | jobauto fill --profile-check")
        return 2
    from .profile import load_profile
    try:
        profile = load_profile()
    except Exception as e:  # noqa: BLE001
        print(f"✗ could not load config/profile.yaml: {e}")
        return 2

    from .autofill.env import AutofillConfig
    cfg = AutofillConfig.from_env()

    if args.profile_check:
        af = (profile or {}).get("autofill") or {}
        bank = af.get("project_proof_bank") or {}
        ok = True
        print("autofill profile check\n")
        for key in ("AssetFlow", "VendorBridge", "AuditLens", "CueBolt"):
            b = bank.get(key) or {}
            complete = bool(b.get("key_mechanism") and b.get("allowed_claims") and b.get("stack"))
            print(f"  [{'✓' if complete else '✗'}] project_proof_bank.{key}: mechanism, stack, allowed_claims present")
            ok = ok and complete
        eeo = af.get("sensitive_eeo") or {}
        eeo_vals = {k: v for k, v in eeo.items() if v}
        print(f"  [{'i' if not eeo_vals else '✓'}] sensitive_eeo: {'all blank — will be left blank on forms (by design)' if not eeo_vals else 'some values set — will be used on forms'}")
        resume = cfg.resume_path or str((af.get("links_and_assets") or {}).get("resume_pdf", "") or "")
        from .config import resolve_path
        rp = resolve_path(resume) if resume else None
        r_ok = bool(rp and os.path.exists(rp))
        print(f"  [{'✓' if r_ok else '!'}] resume PDF: {resume or '(not configured)'}{'' if r_ok else ' — missing'}")
        print(f"  [✓] AUTOFILL_ENABLED={int(cfg.enabled)}  AUTOFILL_CHROME_CHANNEL={cfg.chrome_channel!r}  max_landing_rounds={cfg.max_landing_rounds}  max_steps={cfg.max_steps}")
        print("\nprofile check:", "OK" if ok else "ISSUES (see [✗] above)")
        return 0 if ok else 1

    resume_override = ""
    if args.resume:
        rp = Path(args.resume).expanduser()
        if not rp.exists():
            print(f"✗ --resume file not found: {rp}")
            return 2
        resume_override = str(rp.resolve())

    if args.agent:
        if not cfg.browser_use_fallback:
            print("✗ --agent requires AUTOFILL_ENABLE_BROWSER_USE_FALLBACK=true in .env plus:\n"
                  "  pip install browser-use==1.0.12\n"
                  "The agent path is experimental, opt-in only, and still never submits. Refusing to run.")
            return 2
        from .autofill import browser_use_fallback
        key = settings.gemini_api_key or getattr(settings, "gemini_api_key2", "") or getattr(settings, "gemini_api_key3", "")
        try:
            out = browser_use_fallback.run_agent_fallback(args.url, gemini_api_key=key)
        except browser_use_fallback.FallbackRefused as e:
            print(f"✗ agent fallback refused to run:\n{e}")
            return 2
        print(out.get("note", "done"))
        print(out.get("result", "")[:1500])
        return 0

    if not args.url.startswith(("http://", "https://")):
        print(f"✗ missing/invalid URL: {args.url!r} — usage: jobauto fill <application-url> [--dry-run]")
        return 2
    notify = _notify(settings)
    from .autofill.runner import run_fill
    print(f"Opening {args.url} in a visible browser (never headless). I will fill what I can, then STOP — you finish and submit yourself.\n")
    res = run_fill(args.url, cfg=cfg, profile=profile, db=db, notify=notify,
                   dry_run=args.dry_run, resume_path=resume_override, wait_human=True,
                   screenshot=bool(getattr(args, "screenshot", False)))

    if res.status == "dry_run":
        print("=== DRY RUN — map computed, NOTHING typed ===")
        if not res.dry_run_actions:
            print("(no form fields detected — is this the application page, or still a landing page?)")
        for a in res.dry_run_actions:
            flag = "  ← needs you" if a.get("needs_human") else ""
            print(f"  [{a.get('confidence', 0):>3}%] {a.get('ja_id', '?'):>10} {a.get('action', ''):<16}{flag}"
                  + (f"  {a.get('reason', '')}" if a.get("reason") else ""))
        print("\nRun without --dry-run to actually fill. Nothing is ever submitted by automation.")
        return 0

    print(f"\n=== fill result ({res.status}) ===")
    print(f"  filled: {res.filled}   needs attention: {res.needs_review}   landing rounds: {res.landing_rounds}   domain: {res.domain}   job_id: {res.job_id or '—'}")
    for a in res.attention:
        print(f"  ⚑ {a.get('label') or a.get('ja_id')}: {a.get('reason', '')}")
    for w in res.page_errors[:5]:
        print(f"  ! form says: {w}")
    if res.qa_lint_warnings:
        from .autofill.telegram_cards import lint_summary
        print(f"  ! qa-lint: {lint_summary(res)}")
        for w in res.qa_lint_warnings[:6]:
            print(f"      - {w}")
    if res.note:
        print(f"  {res.note}")
    print(f"  run id: {res.run_id} (autofill_runs table; status tracked there)")
    if getattr(res, "browser_session", None) is not None and not getattr(args, "no_hold", False):
        # Keep the browser window open: the human reviews, fills the flagged fields, and
        # clicks the final Submit themselves. The window only closes when THEY close it
        # (or press Enter here).
        from .autofill.browser import hold_session
        hold_session(res.browser_session, interactive=True)
        print("Browser closed. Nothing was submitted by automation.")
    if res.status in ("ready_for_review", "paused_human", "dry_run"):
        return 0
    return 1


def cmd_autofill_worker(args):
    settings = load_settings()
    db = _db(settings)
    from .autofill.worker import run_worker
    return 0 if run_worker(settings, db, poll_seconds=args.poll_seconds,
                           once=args.once, max_runs=args.max_runs) is not None else 1


def cmd_discover_slugs(args):
    """Run ATS slug discovery now (Google CSE / Brave / Bing) and store new slugs for the watchlist."""
    settings = load_settings()
    db = _db(settings)
    from . import ats_discovery
    from .sources import _load_yaml
    cfg = dict((_load_yaml("feeds.yaml").get("ats_discovery") or {}))
    if args.max:
        cfg["max_new_per_run"] = int(args.max)
    if args.query:
        cfg["queries"] = [args.query]
    stats = ats_discovery.discover_and_store(settings, db, cfg)
    print(f"ATS slug discovery: {stats['queries']} queries -> {stats['found']} validated, {stats['new']} new")
    for s in stats.get("slugs") or []:
        print(f"  + {s}")
    rows = db.list_discovered_ats(30)
    if rows:
        print("\nDiscovered slugs in DB (newest first):")
        for r in rows[:20]:
            print(f"  {r['ats']}:{r['slug']}  ({r['company'] or '-'})  source={r['source'] or '-'}")
    return 0


def cmd_gullyhire(args):
    """Preview GullyHire MCP leads (keyless, read-only)."""
    settings = load_settings()
    from .sources import gullyhire
    cfg = {"enabled": True, "city": args.city, "limit": args.limit, "max_jobs": args.max_jobs,
           "levels": ["Intern", "Fresher"], "category": args.category, "company_type": "startup",
           "queries": [args.query] if args.query else [""]}
    leads = gullyhire.fetch_gullyhire(settings, cfg)
    print(f"GullyHire -> {len(leads)} lead(s) (city={args.city})")
    for l in leads[:25]:
        print(f"  - {l.company} | {l.role} | {l.application_link}")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="jobauto", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--version", action="version", version=f"jobauto {__version__}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("run", help="daily pipeline: discover → filter → enrich → verify → score → draft → queue")
    p.add_argument("--limit", type=int, default=None, help="max candidate leads to process this run")
    p.add_argument("--dry-run", action="store_true", help="only show what sources would collect; write nothing")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("bot", help="run Telegram bot daemon: LinkedIn link -> Gmail draft + daily auto-drafts at AUTO_DRAFT_TIME")
    p.add_argument("--once", action="store_true", help="run a single poll cycle and exit (for testing)")
    p.add_argument("--child", action="store_true", help=argparse.SUPPRESS)  # internal: worker spawned by the supervisor
    p.set_defaults(func=cmd_bot)

    p = sub.add_parser("auto-drafts", help="run daily auto-draft batch now -> saves Gmail drafts (never sends) + Telegram cards")
    p.add_argument("--skip-cold", action="store_true", help="skip cold web sources and only draft from Gmail remote-intern job alerts")
    p.add_argument("--no-telegram", action="store_true", help="do not send Telegram notifications for this batch")
    p.add_argument("--limit", type=int, default=None, help="max cold candidates to process this run (default MAX_CANDIDATES_PER_RUN)")
    p.set_defaults(func=cmd_auto_drafts)

    p = sub.add_parser("dm-review", help="local DM review dashboard (http://127.0.0.1:8765/dm-review): review all drafted DMs and open pre-filled LinkedIn chat tabs in small batches (nothing is sent)")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--open", action="store_true", help="open the dashboard in your default browser")
    p.set_defaults(func=cmd_dm_review)

    p = sub.add_parser("linkedin-referral", help="LinkedIn referral outreach for a job link: connect to people CURRENTLY at that company (senior first), draft DMs to existing 1st-degree connections (dry-run unless --apply)")
    p.add_argument("url", nargs="?", default="", help="job posting URL (e.g. https://atoz.amazon/jobs/job/10627794)")
    p.add_argument("--connect", type=int, default=25, help="max connection requests to send one by one (default 25)")
    p.add_argument("--dm", type=int, default=5, help="max DMs to draft for existing 1st-degree connections (default 5)")
    p.add_argument("--apply", action="store_true", help="actually send connection requests / type DMs (default: dry-run listing only)")
    p.add_argument("--company", default="", help="override company name if the job page cannot be resolved")
    p.add_argument("--role", default="", help="override role title used in the DM text")
    p.add_argument("--sync", action="store_true", help="skip connects; only draft DMs to existing 1st-degree connections for the last job (or the given URL)")
    p.add_argument("--delay", type=float, default=1.0, help="scale the pause between connection requests (1.0 = 4-9 s, 0.15 = ~0.6-1.4 s for a fast run)")
    p.add_argument("--no-activity-check", action="store_true", help="skip the recent-activity check (default: require a public post/comment/repost within 60 days; warm PEC/mutual candidates exempt)")
    p.set_defaults(func=cmd_linkedin_referral)

    p = sub.add_parser("regenerate-drafts",
                       help="rewrite existing unsent drafts in SQLite/Gmail in place with the new rules "
                            "(zero discovery / email lookup / sends)")
    p.add_argument("--dry-run", action="store_true", help="print compact before/after diffs only (default)")
    p.add_argument("--apply", action="store_true", help="write SQLite + update Gmail drafts in place")
    p.add_argument("--ids", default="", help="comma-separated lead ids (e.g. 276,277)")
    p.add_argument("--limit", type=int, default=None, help="max unsent drafts to regenerate")
    p.set_defaults(func=cmd_regenerate_drafts)

    p = sub.add_parser("draft-pending", help="draft any verified leads parked without a draft (e.g. missing key earlier)")
    p.add_argument("--limit", type=int, default=None)
    p.set_defaults(func=cmd_draft_pending)

    p = sub.add_parser("clean-drafts",
                       help="fix Gmail drafts saved without a recipient: find the email via all sources/APIs, recreate or discard")
    p.add_argument("--limit", type=int, default=50)
    p.set_defaults(func=cmd_clean_drafts)

    p = sub.add_parser("rescore", help="re-score un-drafted/pending leads with the balanced two-lane model (never touches drafted/sent/rejected)")
    p.add_argument("--dry-run", action="store_true", help="show before/after lane counts without writing")
    p.add_argument("--limit", type=int, default=None)
    p.set_defaults(func=cmd_rescore)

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
    p.add_argument("--note", default="", help='e.g. "shorter" or "focus on FastAPI stack"')
    p.set_defaults(func=cmd_regen)

    p = sub.add_parser("gmail-auth", help="one-time Gmail OAuth (opens browser)")
    p.set_defaults(func=cmd_gmail_auth)

    p = sub.add_parser("followups", help="AUTO-SEND Day-4/Day-10 follow-ups directly in thread (no drafts; checks replies/bounces/OOO first)")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--queue", action="store_true", help="queue as pending-approval rows instead of auto-sending")
    p.add_argument("--auto-send", action="store_true", help="force auto-send even if FOLLOWUP_AUTO_SEND=0")
    p.add_argument("--no-check", action="store_true", help="explicitly skip Gmail thread inspection (otherwise fails closed)")
    p.set_defaults(func=cmd_followups)

    p = sub.add_parser("check-replies", help="scan Gmail threads for replies, bounces & OOO; updates lead status and cancels follow-ups")
    p.set_defaults(func=cmd_check_replies)

    p = sub.add_parser("release-held", help="manually review a held_accept_all lead, generate its draft and queue for approval")
    p.add_argument("id", type=int)
    p.add_argument("--allow-catchall", action="store_true", help="explicitly allow sending to this catch-all on approval (per-lead override)")
    p.set_defaults(func=cmd_release_held)

    p = sub.add_parser("fill", help="open an application form URL in a VISIBLE browser, fill known fields, STOP before submit (never auto-submits)")
    p.add_argument("url", nargs="?", default="", help="application form URL (http/https) — omit with --profile-check")
    p.add_argument("--dry-run", action="store_true", help="compute the field map + actions without typing anything")
    p.add_argument("--resume", default="", help="resume PDF for this run (default: AUTOFILL_RESUME_PATH / profile links_and_assets.resume_pdf)")
    p.add_argument("--agent", action="store_true", help="experimental browser-use agent (requires AUTOFILL_ENABLE_BROWSER_USE_FALLBACK=true and 'pip install browser-use==1.0.12')")
    p.add_argument("--profile-check", action="store_true", help="sanity-check the autofill section of config/profile.yaml and exit")
    p.add_argument("--screenshot", action="store_true", help="save a final screenshot to ./data/autofill_runs/")
    p.add_argument("--no-hold", action="store_true", help="return immediately after the run instead of keeping the browser window open for review/submit")
    p.set_defaults(func=cmd_fill)

    p = sub.add_parser("autofill-worker", help="poll SQLite for queued autofill runs (from the Telegram 🤖 Autofill Form button) and execute them")
    p.add_argument("--poll-seconds", type=float, default=5.0)
    p.add_argument("--once", action="store_true", help="process at most one queued run then exit")
    p.add_argument("--max-runs", type=int, default=None, help="stop after N runs")
    p.set_defaults(func=cmd_autofill_worker)

    p = sub.add_parser("manual-apply", help="list manual-only jobs (Gmail Outreach/Alerts digests, JSearch, PrepNPlaced, GitHub/Algora bounties) — never cold-emailed")
    p.add_argument("--limit", type=int, default=40)
    p.add_argument("--refresh", action="store_true", help="fetch new manual-track items now (Gmail alerts + bounties + reminders; 0 finder/verifier/Gemini credits)")
    p.add_argument("--source", default="", help="filter manual_jobs by source substring, e.g. bounty, gmail-indeed, jsearch")
    p.set_defaults(func=cmd_manual_apply)

    p = sub.add_parser("discover-slugs", help="run ATS slug discovery now (Google CSE/Brave/Bing site: operators) and store new Ashby/Greenhouse slugs")
    p.add_argument("--max", type=int, default=20, help="max new slugs per run")
    p.add_argument("--query", default="", help="override search query (single)")
    p.set_defaults(func=cmd_discover_slugs)

    p = sub.add_parser("gullyhire", help="preview GullyHire public MCP roles (India startups, keyless)")
    p.add_argument("--city", default="remote")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--max-jobs", type=int, default=40)
    p.add_argument("--category", default="Engineering")
    p.add_argument("--query", default="")
    p.set_defaults(func=cmd_gullyhire)

    p = sub.add_parser("stats", help="counts, daily caps, Hunter credit usage")
    p.set_defaults(func=cmd_stats)

    p = sub.add_parser("refer", help="LinkedIn referral finder: parse a job URL, fast-track 1st-degree connections, queue PEC-first prospects (assist-only)")
    p.add_argument("url", help="job posting URL (Workday/Greenhouse/Lever/Ashby/SmartRecruiters/Google Careers/…)")
    p.add_argument("--company", default="", help="override company name (used when the URL can't be parsed)")
    p.add_argument("--role", default="", help="override role title")
    p.add_argument("--job-id", dest="job_id", default="", help="override job id")
    p.add_argument("--jd", default="", help="paste the JD excerpt inline")
    p.add_argument("--jd-file", dest="jd_file", default="", help="path to a JD text file (better DM proof-line matching)")
    p.set_defaults(func=cmd_refer)

    p = sub.add_parser("ref-more", help="Get Next 25: resume the ranked search and queue the next batch (PEC first)")
    p.add_argument("--campaign", type=int, default=None, help="campaign id (default: latest active)")
    p.set_defaults(func=cmd_ref_more)

    p = sub.add_parser("ref-queue", help="show the current referral queue (PEC-first) + fast-tracked 1st-degree drafts")
    p.add_argument("--campaign", type=int, default=None)
    p.add_argument("--all", action="store_true", help="show ALL queued rows, not just the latest batch")
    p.set_defaults(func=cmd_ref_queue)

    p = sub.add_parser("ref-email", help="on-demand referral email for one prospect: ONE finder lookup + ONE Gmail draft (never sends)")
    p.add_argument("prospect_id", type=int, help="referral_prospects.id (see ref-queue)")
    p.set_defaults(func=cmd_ref_email)

    p = sub.add_parser("ref-sync", help="detect newly accepted referral connections and draft their DMs (never sends)")
    p.add_argument("--deep", action="store_true", help="also re-check requested rows older than 7 days (profile-by-profile, budget 10)")
    p.set_defaults(func=cmd_ref_sync)

    p = sub.add_parser("ref-review", help="open the referral DM review dashboard on 127.0.0.1 (editable drafts, lint badge, Mark Sent)")
    p.add_argument("--campaign", type=int, default=None)
    p.add_argument("--demo", action="store_true", help="seed 3 synthetic [DEMO] drafts (zero DB writes)")
    p.add_argument("--port", type=int, default=None, help="override REFERRAL_REVIEW_PORT (default 8765)")
    p.set_defaults(func=cmd_ref_review)

    p = sub.add_parser("ref-mark", help="record a referral action manually: sent | accepted | dm-sent | skip | referred")
    p.add_argument("prospect_id", type=int)
    p.add_argument("action", choices=["sent", "accepted", "dm-sent", "skip", "referred"])
    p.set_defaults(func=cmd_ref_mark)

    p = sub.add_parser("ref-status", help="referral funnel + today's Connect count/cap (IST)")
    p.add_argument("--campaign", type=int, default=None)
    p.set_defaults(func=cmd_ref_status)

    p = sub.add_parser("ref-resume", help="resume a paused referral campaign (after a circuit breaker)")
    p.add_argument("campaign_id", type=int)
    p.set_defaults(func=cmd_ref_resume)

    p = sub.add_parser("ref-import", help="manual fallback: import prospects from CSV (name, linkedin_url, headline?, school?) or a single LinkedIn URL — bypasses scraping")
    p.add_argument("source", help="path to .csv, or one linkedin.com/in/<slug> URL")
    p.add_argument("--campaign", type=int, default=None)
    p.add_argument("--name", default="", help="(URL mode) prospect's full name")
    p.add_argument("--headline", default="", help="(URL mode) headline/title")
    p.add_argument("--school", default="", help="(URL mode) school")
    p.set_defaults(func=cmd_ref_import)

    p = sub.add_parser("doctor", help="verify your setup step by step")
    p.add_argument("--ping", action="store_true", help="also make real Gemini/Telegram ping calls (Datagma/ZeroBounce balances are checked whenever keys are set)")
    p.set_defaults(func=cmd_doctor)

    args = parser.parse_args(argv)
    _ensure_console_streams()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
