"""Visible-Chrome referral session: circuit breaker + connect/message assist.

NEVER logs in. NEVER automates credentials, 2FA, CAPTCHA or checkpoints —
only a human ever does. Any such screen trips ReferralCircuitBreaker and the
campaign is paused by the caller (cursors already persisted per page).

Reuses the autofill browser lifecycle (persistent visible profile, CDP attach,
driver retry). All Send-ish clicks are blocked by referrals/guard.py.
"""
from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import dataclass
from urllib.parse import quote

from .env import ReferralConfig, resolved_profile_dir
from .guard import apply_referral_guard, read_blocked

log = logging.getLogger("jobauto.referrals.browser")

_LOGIN_URL_HINTS = ("/login", "/uas/login", "/authwall", "/checkpoint", "/challenge", "/uas/authenticate")
_LOGIN_TEXT = re.compile(r"sign in to linkedin|sign in with|log in to linkedin|join linkedin|authwall", re.I)
_CHECKPOINT_TEXT = re.compile(
    r"quick security check|security verification|unusual activity|confirm it'?s you|"
    r"captcha|complete the verification|unusual number of|automated requests|checkpoint", re.I)
_LIMIT_TEXT = re.compile(
    r"weekly invitation limit|commercial use limit|you'?ve reached the (weekly )?(invitation|invite) limit|"
    r"invitation limit|you have reached the", re.I)


class ReferralCircuitBreaker(RuntimeError):
    def __init__(self, kind: str, detail: str = ""):
        self.kind = kind
        self.detail = detail[:400]
        super().__init__(f"linkedin circuit breaker [{kind}] {self.detail}")


@dataclass
class _LaunchCfg:
    profile_dir: str
    headless: bool
    chrome_channel: str
    cdp_url: str = ""


def _launch_cfg(cfg: ReferralConfig) -> _LaunchCfg:
    return _LaunchCfg(profile_dir=resolved_profile_dir(cfg), headless=bool(cfg.headless),
                      chrome_channel=cfg.chrome_channel,
                      cdp_url=(os.environ.get("REFERRAL_CDP_URL") or os.environ.get("AUTOFILL_CDP_URL") or "").strip())


def launch_referral_session(cfg: ReferralConfig):
    """Visible Chrome, same persistent profile dir as autofill. CDP attach wins when set."""
    from ..autofill import browser as _browser
    shim = _launch_cfg(cfg)
    if shim.cdp_url:
        sess = _browser.attach_cdp(shim)
    else:
        sess = _browser.launch_session(shim)
    apply_referral_guard(sess.page)
    return sess


def _detect_blocker(url: str, body_text: str) -> tuple[str, str] | None:
    url_l = (url or "").lower()
    for hint in _LOGIN_URL_HINTS:
        if hint in url_l:
            return ("checkpoint" if ("checkpoint" in url_l or "challenge" in url_l) else "login",
                    f"url {url[:120]}")
    text = (body_text or "")[:5000]
    if _LIMIT_TEXT.search(text):
        return ("weekly_limit", text.strip()[:200])
    if _CHECKPOINT_TEXT.search(text):
        return ("captcha", text.strip()[:200])
    if _LOGIN_TEXT.search(text):
        return ("login", text.strip()[:200])
    return None


class ReferralBrowser:
    def __init__(self, cfg: ReferralConfig):
        self.cfg = cfg
        self.sess = None
        self._last_action_at = 0.0

    def _throttle(self) -> None:
        """Hard velocity floor between AUTOMATED browser actions.

        LinkedIn watches automation cadence — every navigation/action the tool
        performs waits out the remainder of REFERRAL_MIN_ACTION_DELAY_SECONDS
        since the previous automated action. Human taps are not automation and
        are never throttled. The first action after process start never waits.
        """
        delay = float(getattr(self.cfg, "min_action_delay_seconds", 45.0) or 0.0)
        if delay <= 0:
            return
        now = time.monotonic()
        if self._last_action_at > 0:
            wait = delay - (now - self._last_action_at)
            if wait > 0:
                log.info("referral throttle: waiting %.1fs before next automated action (min_action_delay_seconds=%.0f)",
                         wait, delay)
                time.sleep(wait)
        self._last_action_at = time.monotonic()

    # ---------- lifecycle ----------
    def open(self) -> None:
        if self.sess is None:
            self.sess = launch_referral_session(self.cfg)

    def close(self) -> None:
        sess, self.sess = self.sess, None
        if sess is None:
            return
        try:  # keep the window open for the human — never close it
            sess.bring_to_front()
        except Exception:
            pass

    @property
    def page(self):
        return self.sess.page if self.sess else None

    # ---------- navigation ----------
    def goto(self, url: str) -> None:
        self.open()
        self._throttle()
        self.sess.page.goto(url, wait_until="domcontentloaded", timeout=45000)
        apply_referral_guard(self.sess.page)
        self.check_breaker()

    def check_breaker(self) -> None:
        page = self.page
        try:
            url = page.url
        except Exception:
            url = ""
        try:
            body = page.evaluate("() => (document.body ? document.body.innerText : '').slice(0, 6000)")
        except Exception:
            body = ""
        hit = _detect_blocker(url, body or "")
        if hit:
            raise ReferralCircuitBreaker(hit[0], hit[1])

    # ---------- search ----------
    def fetch_search_page(self, url: str) -> list[dict]:
        from .search import CARDS_JS
        self.goto(url)
        self._settle(1200)
        try:
            cards = self.page.evaluate(CARDS_JS) or []
        except Exception as e:  # noqa: BLE001
            log.warning("search cards extraction failed: %s", e)
            cards = []
        return list(cards)

    def _settle(self, ms: int) -> None:
        try:
            self.page.wait_for_timeout(ms)
        except Exception:
            time.sleep(ms / 1000.0)

    # ---------- profile helpers ----------
    def open_profile(self, url_or_slug: str) -> str:
        url = url_or_slug if "://" in url_or_slug else f"{self.cfg.linkedin_base_url}/in/{url_or_slug.strip('/')}"
        self.goto(url)
        self._settle(1500)
        return url

    def _visible(self, locator) -> bool:
        try:
            return locator.count() > 0 and locator.first.is_visible()
        except Exception:
            return False

    def _first_visible(self, candidates: list) -> object | None:
        for loc in candidates:
            if self._visible(loc):
                return loc.first
        return None

    def _connect_button(self):
        page = self.page
        return self._first_visible([
            page.get_by_role("button", name=re.compile(r"^\s*connect\s*$", re.I)),
            page.locator('button:has-text("Connect")'),
            page.locator('div[role="button"]:has-text("Connect")'),
        ])

    def _message_button(self):
        page = self.page
        return self._first_visible([
            page.get_by_role("button", name=re.compile(r"^\s*message\s*$", re.I)),
            page.locator('a:has-text("Message")'),
            page.locator('button:has-text("Message")'),
        ])

    def connect_assist(self, *, note: str = "", note_mode: str = "blank") -> dict:
        self._throttle()
        """Open the Connect flow and (draft mode) pre-fill the note. NEVER clicks Send."""
        page = self.page
        btn = self._connect_button()
        if btn is None:
            # Connect may hide under "More"
            more = self._first_visible([
                page.get_by_role("button", name=re.compile(r"more( actions)?", re.I)),
                page.locator('button[aria-label*="More" i]'),
            ])
            if more is not None:
                try:
                    more.click(timeout=4000)
                    self._settle(600)
                except Exception as e:  # noqa: BLE001
                    return {"status": "error", "detail": f"could not open More menu: {e}"}
                btn = self._first_visible([
                    page.locator('div[role="button"]:has-text("Connect")'),
                    page.locator('[aria-label*="Connect" i]'),
                ])
        if btn is None:
            if self._message_button() is not None:
                return {"status": "already_connected", "detail": "no Connect button; Message button visible (already 1st-degree?)"}
            return {"status": "no_connect_button", "detail": "Connect control not found (or not visible) on this profile"}
        try:
            btn.click(timeout=4000)
        except Exception as e:  # noqa: BLE001
            return {"status": "error", "detail": f"Connect click failed: {e}"}
        self._settle(900)
        self.check_breaker()

        if note_mode != "draft" or not (note or "").strip():
            return {"status": "opened", "mode": note_mode,
                    "detail": "Connect modal open — review and click Send yourself (never automated)"}

        # draft mode: click "Add a note", fill the textarea, stop.
        add_note = self._first_visible([
            page.get_by_role("button", name=re.compile(r"add a note", re.I)),
            page.locator('button:has-text("Add a note")'),
        ])
        if add_note is not None:
            try:
                add_note.click(timeout=3000)
                self._settle(700)
            except Exception as e:  # noqa: BLE001
                return {"status": "opened", "mode": "draft", "detail": f"could not click 'Add a note': {e}"}
        box = self._first_visible([
            page.locator('textarea[name="message"]'),
            page.locator('textarea[placeholder*="note" i]'),
            page.locator('textarea'),
        ])
        if box is None:
            return {"status": "opened", "mode": "draft",
                    "detail": "Add-a-note textarea not found — modal left open for you"}
        try:
            box.fill(note[:300], timeout=3000)
        except Exception as e:  # noqa: BLE001
            return {"status": "opened", "mode": "draft", "detail": f"could not fill note: {e}"}
        return {"status": "prefilled", "mode": "draft",
                "detail": "Note pre-filled — review it, then click Send yourself (never automated)"}

    def message_assist(self, *, dm_text: str = "") -> dict:
        self._throttle()
        """Open the DM composer and pre-fill the draft. NEVER clicks Send.

        Existing thread detected → returns status='existing_thread' and fills nothing.
        """
        page = self.page
        btn = self._message_button()
        if btn is None:
            return {"status": "not_connected", "detail": "no Message button — send the Connect request first"}
        try:
            btn.click(timeout=4000)
        except Exception as e:  # noqa: BLE001
            return {"status": "error", "detail": f"Message click failed: {e}"}
        self._settle(1500)
        self.check_breaker()

        # existing-thread detection: any prior message bubbles in the open panel?
        try:
            prior = page.evaluate(
                "() => document.querySelectorAll('.msg-s-event-list-event, .msg-s-message-list-content li, div.msg-s-event-list-event').length")
            if int(prior or 0) > 0:
                return {"status": "existing_thread",
                        "detail": "prior messages detected — pre-fill paused; review the thread and send manually"}
        except Exception:
            pass

        if not (dm_text or "").strip():
            return {"status": "opened", "detail": "composer open; no draft supplied"}
        box = self._first_visible([
            page.locator('div[role="textbox"][contenteditable="true"]'),
            page.locator('div.msg-form__contenteditable[contenteditable="true"]'),
            page.locator('div[aria-label*="message" i][contenteditable="true"]'),
            page.locator('textarea[name="message"]'),
        ])
        if box is None:
            return {"status": "opened", "detail": "composer open but the input box was not found — paste the draft yourself"}
        try:
            box.click(timeout=3000)
            box.fill(dm_text, timeout=4000)
        except Exception:
            try:
                page.keyboard.type(dm_text, delay=2)
            except Exception as e:  # noqa: BLE001
                return {"status": "opened", "detail": f"composer open; auto-fill failed ({e}) — paste the draft yourself"}
        return {"status": "prefilled", "detail": "Draft pre-filled — review, then click Send yourself (never automated)"}

    def blocked_sends(self) -> list:
        try:
            return read_blocked(self.page)
        except Exception:
            return []


def compose_profile_url(cfg: ReferralConfig, slug_or_url: str) -> str:
    s = (slug_or_url or "").strip()
    m = re.search(r"/in/([A-Za-z0-9\-_%]+)", s)
    slug = m.group(1) if m else s.strip("/")
    return f"{cfg.linkedin_base_url}/in/{quote(slug)}/"
