"""Browser lifecycle: persistent visible context, CDP attach, submit-guard wiring.

NEVER headless. NEVER closes the window (keep_open). Password fields and
2FA/OTP are never typed by the automation — login is a human step.
"""
from __future__ import annotations

import logging
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from .env import AutofillConfig
from .guard import SUBMIT_GUARD_JS, apply_guard_mode

log = logging.getLogger("jobauto.autofill.browser")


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
        for p in self.context.pages:
            apply_guard_mode(p, mode)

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


def _import_playwright():
    try:
        from playwright.sync_api import sync_playwright
        return sync_playwright
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(
            "Playwright is not installed. Run:  pip install -e '.[autofill]'  &&  playwright install chromium\n"
            f"(import error: {e})"
        ) from e


def launch_session(cfg: AutofillConfig) -> BrowserSession:
    """Visible Chromium/Chrome with a dedicated persistent profile dir.

    Retries once with a fresh Playwright driver if the driver/transport dies on launch
    ("Connection closed while reading from the driver" — seen transiently when a long-running
    daemon such as the Telegram bot launches its first browser).
    """
    sync_playwright = _import_playwright()
    profile_dir = Path(cfg.profile_dir)
    profile_dir.mkdir(parents=True, exist_ok=True)

    channel = (cfg.chrome_channel or "").strip()
    custom_path = (os.environ.get("AUTOFILL_CHROMIUM_PATH") or "").strip()
    custom_args = [a for a in (os.environ.get("AUTOFILL_CHROMIUM_ARGS") or "").split() if a]
    # escape hatch for environments without a stock Chrome/Chromium install
    # (e.g. serverless-optimized chromium builds): an explicit binary path.
    attempts = ([channel] if channel else []) + (["<custom>"] if custom_path else []) + [""]
    last_err: Exception | None = None
    context = None
    pw = None
    for round_no in range(2):
        pw = sync_playwright().start()
        for ch in attempts:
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
                if "connection closed" in str(e).lower() or "driver" in str(e).lower():
                    break   # driver process died — restarting Playwright below is the only fix
                continue
        if context is not None:
            break
        try:
            pw.stop()
        except Exception:  # noqa: BLE001
            pass
        pw = None
        if round_no == 0:
            log.warning("browser launch failed (%s) — restarting the Playwright driver and retrying once", last_err)
            try:
                time.sleep(1.5)
            except Exception:  # noqa: BLE001
                pass
    if context is None or pw is None:
        raise RuntimeError(f"Could not launch any browser (tried {attempts}): {last_err}")

    context.add_init_script(SUBMIT_GUARD_JS)
    page = context.pages[0] if context.pages else context.new_page()
    sess = BrowserSession(mode="launch", playwright=pw, context=context, page=page,
                          profile_dir=str(profile_dir), channel=channel)
    sess.set_guard("landing")
    return sess


def attach_cdp(cfg: AutofillConfig) -> BrowserSession:
    """Attach to an already-running Chrome started with --remote-debugging-port=9222."""
    if not cfg.cdp_url:
        raise RuntimeError("AUTOFILL_CDP_URL is empty")
    sync_playwright = _import_playwright()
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


def open_session(cfg: AutofillConfig) -> BrowserSession:
    if cfg.cdp_url:
        return attach_cdp(cfg)
    return launch_session(cfg)


def close_session(sess: BrowserSession) -> None:
    try:
        sess.context.close()
    except Exception:
        pass
    try:
        sess.playwright.stop()
    except Exception:
        pass


def current_page(sess: BrowserSession):
    """Return the most recently opened active page (handles ATS popups)."""
    try:
        pages = [p for p in sess.context.pages if not p.is_closed()]
        if pages and pages[-1] is not sess.page:
            sess.page = pages[-1]
    except Exception:
        pass
    return sess.page


def keep_open_notice(sess: BrowserSession) -> None:
    ch = sess.channel or "bundled chromium"
    print(f"\nBrowser left OPEN for your review (channel={ch}, profile={sess.profile_dir}).", file=sys.stderr)
    print("Review the highlighted form, then click the final submit yourself. Close the window when done.", file=sys.stderr)
