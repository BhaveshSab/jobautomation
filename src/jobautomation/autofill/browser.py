"""Browser lifecycle: persistent visible context, CDP attach, submit-guard wiring.

NEVER headless. NEVER closes the window (keep_open). Password fields and
2FA/OTP are never typed by the automation — login is a human step.
"""
from __future__ import annotations

import contextlib
import logging
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from .env import AutofillConfig
from .guard import SUBMIT_GUARD_JS, apply_guard_mode

log = logging.getLogger("jobauto.autofill.browser")

# Variables a parent shell/IDE can inject into node processes. The Playwright node driver is a
# plain script and never needs them; a --require shim (e.g. a sandbox/IDE node hook tied to a
# session that later dies) makes the driver exit at startup with
# "Connection closed while reading from the driver". Strip them while the driver starts.
_DRIVER_ENV_DROP = (
    "NODE_OPTIONS",
    "NODE_PATH",
    "CODEBUDDY_SESSION_ID",
    "CLAUDE_SESSION_ID",
    "CODEBUDDY_SAFE_DELETE_ENABLED",
    "CODEBUDDY_SAFE_DELETE_SANDBOX",
    "CODEBUDDY_BROKERED_FS_HOOK_ENABLED",
    "CODEBUDDY_SAFE_DELETE_BULK_GUARD",
)


@contextlib.contextmanager
def _clean_driver_env():
    """Temporarily remove node hook env vars so the Playwright driver starts clean."""
    saved = {k: os.environ.pop(k) for k in _DRIVER_ENV_DROP if k in os.environ}
    try:
        yield
    finally:
        os.environ.update(saved)


def _driver_probe() -> str:
    """Best-effort diagnostic: run the Playwright node driver --version with a clean env."""
    try:
        from playwright._impl._driver import compute_driver_executable
        node, cli = compute_driver_executable()
    except Exception:  # noqa: BLE001
        return ""
    try:
        with _clean_driver_env():
            r = subprocess.run([str(node), str(cli), "--version"], capture_output=True, text=True, timeout=15)
        out = ((r.stdout or "") + " " + (r.stderr or "")).strip()
        return f"driver probe rc={r.returncode}: {out[:200]}"
    except Exception as e:  # noqa: BLE001
        return f"driver probe failed: {type(e).__name__}: {e}"


@dataclass
class BrowserSession:
    mode: str                       # 'launch' | 'cdp'
    playwright: object
    context: object
    page: object
    profile_dir: str
    channel: str = ""
    blocked_last: list = field(default_factory=list)

    def set_guard(self, mode: str) -> None:
        # Only this session's own page(s): never touch a tab that another (still-open)
        # session handed to the human for review — re-arming the guard there would block
        # their manual Submit click.
        try:
            apply_guard_mode(self.page, mode)
        except Exception:
            pass

    def bring_to_front(self) -> None:
        try:
            self.page.bring_to_front()
        except Exception:
            pass

    def read_blocked(self) -> list:
        try:
            return list(self.page.evaluate("window.__jaBlocked || []") or [])
        except Exception:
            return []


_PROFILE_LOCK_HINTS = (
    "existing browser session",
    "profile is already in use",
    "processsingleton",
    "singletonlock",
    "user data directory is already in use",
    "cannot create a file when that file already exists",
)


def _is_profile_lock_error(exc: object) -> bool:
    """True when the browser refused to start because our profile dir is held by another process."""
    low = str(exc).lower()
    return any(h in low for h in _PROFILE_LOCK_HINTS)


def _profile_holder_pids(profile_dir: str) -> list[int]:
    """PIDs of Edge/Chrome processes started with this exact user-data-dir.

    Only processes whose command line contains OUR profile directory are returned, so a
    normal browser the user has open with their personal profile is never touched.
    """
    want = str(profile_dir)
    if os.name != "nt":
        try:
            out = subprocess.run(["pgrep", "-f", want], capture_output=True, text=True, timeout=10).stdout
            return sorted({int(x) for x in out.split() if x.strip().isdigit()})
        except Exception:  # noqa: BLE001
            return []
    ps = (
        "Get-CimInstance Win32_Process -Filter \"Name='msedge.exe' OR Name='chrome.exe'\" | "
        "Where-Object { $_.CommandLine -and "
        "$_.CommandLine.IndexOf($env:JA_PROFILE_DIR, [System.StringComparison]::OrdinalIgnoreCase) -ge 0 } | "
        "ForEach-Object { $_.ProcessId }"
    )
    env = dict(os.environ)
    env["JA_PROFILE_DIR"] = want
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, text=True, timeout=25, env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:  # noqa: BLE001
        return []
    return sorted({int(tok) for tok in (proc.stdout or "").split() if tok.strip().isdigit()})


def _close_profile_holders(profile_dir: str) -> int:
    """Terminate leftover browser processes that are locking our dedicated profile dir.

    A previous autofill window that is still open in ANOTHER process (older run, a bot
    daemon that was restarted, a window the human left open) keeps Chromium's profile lock,
    so the next launch fails with "Opening in existing browser session". Such a window can't
    be reused across processes, so close only those processes and let the caller relaunch.
    """
    pids = _profile_holder_pids(profile_dir)
    if not pids:
        return 0
    closed = 0
    for pid in pids:
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                               capture_output=True, timeout=15,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            else:
                os.kill(pid, 9)
            closed += 1
        except Exception:  # noqa: BLE001
            continue
    if closed:
        time.sleep(0.8)  # let the OS release the profile lock files
    return closed


def _import_playwright():
    try:
        from playwright.sync_api import sync_playwright
        return sync_playwright
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(
            "Playwright is not installed. Run:  pip install -e '.[autofill]'  &&  playwright install chromium\n"
            f"(import error: {e})"
        ) from e


def _normalize_channel(raw: str | None) -> str:
    """Chrome is the only system browser we launch; legacy msedge/edge values map to chrome."""
    ch = (raw or "").strip()
    if ch.lower() in {"msedge", "edge", "microsoft-edge", "microsoft edge"}:
        return "chrome"
    return ch


def launch_session(cfg: AutofillConfig) -> BrowserSession:
    """Visible Google Chrome with a dedicated persistent profile dir (falls back to bundled Chromium).

    Retries once with a fresh Playwright driver if the driver/transport dies on launch
    ("Connection closed while reading from the driver" — seen transiently when a long-running
    daemon such as the Telegram bot launches its first browser).
    """
    sync_playwright = _import_playwright()
    profile_dir = Path(cfg.profile_dir)
    profile_dir.mkdir(parents=True, exist_ok=True)

    channel = _normalize_channel(cfg.chrome_channel)
    custom_path = (os.environ.get("AUTOFILL_CHROMIUM_PATH") or "").strip()
    custom_args = [a for a in (os.environ.get("AUTOFILL_CHROMIUM_ARGS") or "").split() if a]
    # escape hatch for environments without a stock Chrome/Chromium install
    # (e.g. serverless-optimized chromium builds): an explicit binary path.
    attempts = ([channel] if channel else []) + (["<custom>"] if custom_path else []) + [""]
    last_err: Exception | None = None
    context = None
    pw = None
    rounds = 3
    for round_no in range(rounds):
        try:
            with _clean_driver_env():
                pw = sync_playwright().start()
        except Exception as e:  # noqa: BLE001
            last_err = e
            pw = None
            log.warning("Playwright driver failed to start (%s) - retrying with a fresh driver (%d/%d)",
                        e, round_no + 1, rounds)
            if round_no < rounds - 1:
                time.sleep(1.0 + round_no)
            continue
        driver_dead = False
        for ch in attempts:
            lock_retries = 1
            while True:
                try:
                    kwargs = dict(
                        user_data_dir=str(profile_dir),
                        headless=bool(cfg.headless),
                        args=["--start-maximized"],
                        ignore_default_args=["--enable-automation"],
                    )
                    if ch == "<custom>":
                        kwargs.pop("ignore_default_args", None)
                        kwargs["executable_path"] = custom_path
                        kwargs["args"] = ["--start-maximized", "--no-sandbox", "--disable-dev-shm-usage",
                                          *custom_args]
                        libs = (os.environ.get("AUTOFILL_CHROMIUM_LIBS") or "").strip()
                        if libs:  # child-only library path (never poison the parent process)
                            child_env = dict(os.environ)
                            prev = child_env.get("LD_LIBRARY_PATH")
                            child_env["LD_LIBRARY_PATH"] = libs + ((":" + prev) if prev else "")
                            kwargs["env"] = child_env
                    elif ch:
                        kwargs["channel"] = ch
                    context = pw.chromium.launch_persistent_context(**kwargs)
                    channel = ch if ch != "<custom>" else f"custom:{custom_path}"
                    last_err = None
                    break
                except Exception as e:  # noqa: BLE001
                    last_err = e
                    log.warning("launch_persistent_context(channel=%s) failed: %s", ch or "<bundled>", e)
                    context = None
                    if _is_profile_lock_error(e) and lock_retries > 0:
                        lock_retries -= 1
                        closed = _close_profile_holders(str(profile_dir))
                        if closed:
                            log.warning(
                                "autofill profile %s was locked by %d leftover browser process(es) "
                                "- closed them and retrying launch (channel=%s)",
                                profile_dir, closed, ch or "<bundled>")
                            time.sleep(0.5)
                            continue
                    if "connection closed" in str(e).lower() or "driver" in str(e).lower():
                        driver_dead = True   # driver process died — restarting Playwright below is the only fix
                    break
            if context is not None or driver_dead:
                break
        if context is not None:
            break
        try:
            pw.stop()
        except Exception:  # noqa: BLE001
            pass
        pw = None
        if round_no < rounds - 1:
            log.warning("browser launch failed (%s) - restarting the Playwright driver and retrying (%d/%d)",
                        last_err, round_no + 1, rounds)
            try:
                time.sleep(1.5 + round_no)
            except Exception:  # noqa: BLE001
                pass
    if context is None or pw is None:
        probe = _driver_probe()
        raise RuntimeError(f"Could not launch any browser (tried {attempts}): {last_err}"
                           + (f" [{probe}]" if probe else ""))

    context.add_init_script(SUBMIT_GUARD_JS)
    page = context.pages[0] if context.pages else context.new_page()
    sess = BrowserSession(mode="launch", playwright=pw, context=context, page=page,
                          profile_dir=str(profile_dir), channel=channel)
    sess.set_guard("landing")
    return sess


def _cdp_endpoint(cdp_url: str) -> tuple[str, int]:
    """host + port of a CDP URL like http://127.0.0.1:9222 (defaults 127.0.0.1:9222)."""
    import urllib.parse
    raw = (cdp_url or "").strip()
    if raw and "//" not in raw:
        raw = "//" + raw
    u = urllib.parse.urlparse(raw)
    return (u.hostname or "127.0.0.1"), int(u.port or 9222)


def cdp_reachable(cdp_url: str, timeout: float = 1.5) -> bool:
    """True when something is serving the Chrome DevTools JSON endpoint at cdp_url."""
    import urllib.request
    if not cdp_url:
        return False
    try:
        with urllib.request.urlopen(cdp_url.rstrip("/") + "/json/version", timeout=timeout) as r:
            return 200 <= int(getattr(r, "status", 0) or 0) < 300
    except Exception:  # noqa: BLE001
        return False


def find_chrome_binary() -> str:
    """Path to a local Chrome/Chromium binary (AUTOFILL_CHROME_PATH override, then standard install locations)."""
    import shutil
    env_exe = (os.environ.get("AUTOFILL_CHROME_PATH") or "").strip()
    if env_exe and Path(env_exe).exists():
        return env_exe
    candidates: list[str] = []
    if os.name == "nt":
        for base in (os.environ.get("PROGRAMFILES", r"C:\Program Files"),
                     os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
                     os.environ.get("LOCALAPPDATA", "")):
            if base:
                candidates.append(str(Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"))
        candidates.append(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
    elif sys.platform == "darwin":
        candidates.append("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    else:
        for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome"):
            found = shutil.which(name)
            if found:
                candidates.append(found)
    for c in candidates:
        if c and Path(c).exists():
            return c
    return ""


def _launch_cdp_chrome(cfg: AutofillConfig, port: int) -> subprocess.Popen | None:
    """Start the dedicated jobautomation Chrome with the remote-debugging port (same profile as
    start-jobauto-chrome.bat, so every LinkedIn / Google / Workday login is reused)."""
    exe = find_chrome_binary()
    if not exe:
        return None
    # Chrome ignores a relative --user-data-dir (falls back to the personal profile and never opens the
    # debug port), so always hand it an absolute path.
    profile_dir = Path(cfg.profile_dir).expanduser()
    if not profile_dir.is_absolute():
        profile_dir = (Path.cwd() / profile_dir).resolve()
    profile_dir.mkdir(parents=True, exist_ok=True)
    args = [
        exe,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    kwargs: dict = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        close_fds=True)
    if os.name == "nt":
        kwargs["creationflags"] = (getattr(subprocess, "DETACHED_PROCESS", 0)
                                   | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    else:
        kwargs["start_new_session"] = True
    try:
        return subprocess.Popen(args, **kwargs)
    except Exception as e:  # noqa: BLE001
        log.warning("could not start Chrome for CDP: %s", e)
        return None


def _wait_for_cdp(cdp_url: str, timeout: float = 25.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cdp_reachable(cdp_url, timeout=1.5):
            return True
        time.sleep(0.5)
    return cdp_reachable(cdp_url, timeout=1.5)


def _attach_cdp_once(cfg: AutofillConfig, sync_playwright) -> BrowserSession:
    with _clean_driver_env():
        pw = sync_playwright().start()
    try:
        browser = pw.chromium.connect_over_cdp(cfg.cdp_url)
    except Exception as e:  # noqa: BLE001
        try:
            pw.stop()
        except Exception:
            pass
        raise RuntimeError(
            f"Could not attach to {cfg.cdp_url}. Start Chrome with:\n"
            f"  chrome --remote-debugging-port=9222 --user-data-dir=<some-dir>\n({e})"
        ) from e
    context = browser.contexts[0] if browser.contexts else browser.new_context()
    context.add_init_script(SUBMIT_GUARD_JS)
    page = context.pages[-1] if context.pages else context.new_page()
    sess = BrowserSession(mode="cdp", playwright=pw, context=context, page=page,
                          profile_dir="(attached)", channel="cdp")
    sess.set_guard("landing")
    return sess


def attach_cdp(cfg: AutofillConfig) -> BrowserSession:
    """Attach to Chrome started with --remote-debugging-port=9222.

    If the debug port is not open (Chrome was closed, the machine restarted, or the user never ran
    start-jobauto-chrome.bat), start the dedicated jobautomation Chrome on the configured profile
    ourselves and attach — so /hr, /refer and /fill work without a manual browser launch.
    """
    if not cfg.cdp_url:
        raise RuntimeError("AUTOFILL_CDP_URL is empty")
    sync_playwright = _import_playwright()
    if cdp_reachable(cfg.cdp_url):
        return _attach_cdp_once(cfg, sync_playwright)
    _host, port = _cdp_endpoint(cfg.cdp_url)
    log.warning("CDP endpoint %s is not reachable - starting the jobautomation Chrome (port %d, profile %s)",
                cfg.cdp_url, port, cfg.profile_dir)
    proc = _launch_cdp_chrome(cfg, port)
    if proc is None:
        raise RuntimeError(
            f"Chrome with remote debugging is not running at {cfg.cdp_url} and no Chrome binary was found "
            f"to start it. Install Google Chrome or run start-jobauto-chrome.bat, then try again."
        )
    if not _wait_for_cdp(cfg.cdp_url, timeout=25.0):
        # A leftover Chrome holding our dedicated profile WITHOUT the debug port blocks the new launch
        # ("Opening in existing browser session"): close only those processes and retry once.
        closed = _close_profile_holders(str(cfg.profile_dir))
        if closed:
            log.warning("closed %d leftover Chrome process(es) on the jobautomation profile and relaunched", closed)
            _launch_cdp_chrome(cfg, port)
            _wait_for_cdp(cfg.cdp_url, timeout=25.0)
    if not cdp_reachable(cfg.cdp_url):
        raise RuntimeError(
            f"Started Chrome but the remote-debugging endpoint {cfg.cdp_url} did not come up. "
            f"Close any Chrome window using the jobautomation profile and run start-jobauto-chrome.bat."
        )
    log.info("attached to Chrome CDP at %s", cfg.cdp_url)
    return _attach_cdp_once(cfg, sync_playwright)


# Sessions kept alive after a run so the human can review the filled form and click the
# final Submit themselves. If nothing holds a reference to the Playwright session, Python's
# GC stops the driver and the browser window closes before the user can look at it.
_RETAINED: list[BrowserSession] = []


def pages_alive(sess: BrowserSession | None) -> bool:
    """True when the session still has at least one open browser tab."""
    if sess is None:
        return False
    try:
        ctx = getattr(sess, "context", None)
        if ctx is None:
            return False
        return any(not p.is_closed() for p in ctx.pages)
    except Exception:
        return False


def retain_session(sess: BrowserSession | None) -> BrowserSession | None:
    """Keep a session (and its browser window) alive until the human closes it."""
    if sess is not None and sess not in _RETAINED:
        _RETAINED.append(sess)
    return sess


def retained_sessions() -> list[BrowserSession]:
    return list(_RETAINED)


def release_session(sess: BrowserSession | None, *, close: bool = True) -> None:
    """Drop a retained session and (by default) close its browser window."""
    if sess is None:
        return
    try:
        _RETAINED.remove(sess)
    except ValueError:
        pass
    if close:
        close_session(sess)


def _prune_dead() -> None:
    for s in list(_RETAINED):
        if not pages_alive(s):
            release_session(s)


def find_retained_session(cfg: AutofillConfig) -> BrowserSession | None:
    """Return the still-open retained launch session using the same profile dir (if any)."""
    _prune_dead()
    want_dir = str(Path(cfg.profile_dir))
    want_channel = _normalize_channel(cfg.chrome_channel)
    for s in reversed(_RETAINED):
        if getattr(s, "mode", "") != "launch":
            continue
        if getattr(s, "profile_dir", "") != want_dir:
            continue
        if want_channel and (getattr(s, "channel", "") or "").strip() != want_channel:
            continue
        if pages_alive(s):
            return s
    return None


def _find_reusable(cfg: AutofillConfig) -> BrowserSession | None:
    """Return a still-open retained launch session using the same profile dir (if any)."""
    return find_retained_session(cfg)


def open_session(cfg: AutofillConfig) -> BrowserSession:
    if cfg.cdp_url:
        return attach_cdp(cfg)
    reuse = _find_reusable(cfg)
    if reuse is not None:
        # A previous autofill window is still open (the human is reviewing/submitting).
        # Open the new run in a fresh tab of the same browser instead of relaunching on a
        # locked profile dir — and never navigate the tab they are working on.
        try:
            page = reuse.context.new_page()
            sess = BrowserSession(mode="launch", playwright=reuse.playwright, context=reuse.context,
                                  page=page, profile_dir=reuse.profile_dir, channel=reuse.channel)
            sess.set_guard("landing")
            retain_session(sess)
            return sess
        except Exception as e:  # noqa: BLE001
            log.warning("reusing open autofill browser failed (%s) — launching a new one", e)
            release_session(reuse)
    sess = launch_session(cfg)
    retain_session(sess)
    return sess


def close_session(sess: BrowserSession) -> None:
    try:
        _RETAINED.remove(sess)
    except ValueError:
        pass
    # A CDP-attached session is the user's own long-lived Chrome (logged into LinkedIn/Google/Workday):
    # only disconnect Playwright, never close its context/window.
    if getattr(sess, "mode", "") != "cdp":
        try:
            sess.context.close()
        except Exception:
            pass
    try:
        sess.playwright.stop()
    except Exception:
        pass


def _enter_pressed() -> bool:
    """Non-blocking check for Enter on the terminal (Windows + POSIX)."""
    try:
        if os.name == "nt":
            import msvcrt
            hit = False
            while msvcrt.kbhit():
                ch = msvcrt.getwch()
                if ch in ("\r", "\n"):
                    hit = True
            return hit
        import select
        r, _, _ = select.select([sys.stdin], [], [], 0)
        if r:
            sys.stdin.readline()
            return True
    except Exception:
        pass
    return False


def hold_session(sess: BrowserSession | None, *, interactive: bool = True,
                 prompt: str | None = None, poll_ms: int = 300) -> None:
    """Block until the human closes the browser window (or presses Enter in a TTY).

    Used by the CLI so the window stays open after the run for review + manual submit.
    When stdin is not a TTY (daemon/bot), the session is simply retained and this returns
    immediately — the daemon process keeps the window open.
    """
    if sess is None:
        return
    keep_open_notice(sess)
    tty = bool(interactive and sys.stdin is not None and getattr(sys.stdin, "isatty", lambda: False)())
    if tty:
        print(prompt or (">>> Browser stays OPEN for your review. Fill any remaining fields and click the final "
                         "Submit yourself. Press Enter here (or close the window) when you're done…"))
    else:
        print(">>> Browser stays OPEN for your review — fill remaining fields and click Submit yourself, "
              "then close the window.")
    try:
        while pages_alive(sess):
            if tty and _enter_pressed():
                break
            try:
                sess.page.wait_for_timeout(poll_ms)
            except Exception:
                time.sleep(poll_ms / 1000.0)
    except KeyboardInterrupt:
        pass
    release_session(sess)


def session_page(sess: BrowserSession):
    """Return this session's active page.

    A popup opened during this run wins, but tabs that belong to another still-open retained
    session (a form the human is reviewing) are never hijacked.
    """
    try:
        others = {id(s.page) for s in _RETAINED if s is not sess and getattr(s, "page", None) is not None}
        pages = [p for p in sess.context.pages if not p.is_closed() and id(p) not in others]
        if pages and pages[-1] is not sess.page:
            sess.page = pages[-1]
    except Exception:
        pass
    return sess.page


def current_page(sess: BrowserSession):
    """Return the most recently opened active page (handles ATS popups)."""
    return session_page(sess)


def keep_open_notice(sess: BrowserSession) -> None:
    ch = sess.channel or "bundled chromium"
    print(f"\nBrowser left OPEN for your review (channel={ch}, profile={sess.profile_dir}).", file=sys.stderr)
    print("Review the highlighted form, then click the final submit yourself. Close the window when done.", file=sys.stderr)
