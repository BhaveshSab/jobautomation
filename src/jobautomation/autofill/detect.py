"""Human-checkpoint detection: login gates, 2FA/OTP, CAPTCHAs.

When any of these is visible the automation PAUSES (status=paused_human) —
it never types credentials, never solves or bypasses challenges.
"""
from __future__ import annotations

import re

_CAPTCHA_RX = re.compile(
    r"(recaptcha|hcaptcha|cf-turnstile|challenges\.cloudflare|verify you are human|"
    r"i'm not a robot|i am not a robot|complete the security check|security challenge)", re.I)
_2FA_RX = re.compile(
    r"(verification code|2[- ]?factor|two[- ]?factor|one[- ]?time (passcode|password|code)|"
    r"\botp\b|authenticator app|enter the (code|verification)|6[- ]?digit code|sms code)", re.I)
_LOGIN_GATE_RX = re.compile(
    r"(sign in to (your )?(account|continue)|log in to (your )?account|log in or create (?:an )?account|"
    r"sign in or create (?:an )?account|create an account (to|and)|create account to continue|"
    r"enter your email to create one|register to apply|candidate sign[- ]?in|sign[- ]?in required|"
    r"already have an account|new user\??|existing user\??)", re.I)


def _visible_text(page, cap: int = 4000) -> str:
    try:
        t = page.inner_text("body", timeout=1500) or ""
    except Exception:
        t = ""
    return re.sub(r"\s+", " ", t)[:cap]


def _frame_is_visible_challenge(f) -> bool:
    """True only for a CAPTCHA/challenge iframe a human can actually see and must solve."""
    fu = (f.url or "").lower()
    if not any(s in fu for s in ("recaptcha", "hcaptcha", "challenges.cloudflare", "turnstile")):
        return False
    if "size=invisible" in fu:
        return False
    try:
        el = f.frame_element()
        if not el.is_visible():
            return False
        box = el.bounding_box()
        if box and (box.get("width", 0) < 20 or box.get("height", 0) < 20):
            return False
    except Exception:
        # detached / not inspectable — stay conservative and treat as a blocker
        return True
    return True


def detect_blocker(page) -> str | None:
    """Return 'captcha' | '2fa' | 'login' | None (priority: captcha > 2fa > login)."""
    try:
        text = _visible_text(page)
    except Exception:
        text = ""
    tl = text.lower()

    # CAPTCHA: visible text or visible challenge iframes.
    # NOTE: many ATS pages (Ashby, Greenhouse, ...) embed an *invisible* reCAPTCHA
    # (iframe URL has size=invisible, 0x0 / hidden element). That is not a human
    # challenge — the form is fully usable — so only count frames that are actually
    # shown on the page.
    if _CAPTCHA_RX.search(tl):
        return "captcha"
    try:
        for f in page.frames:
            if _frame_is_visible_challenge(f):
                return "captcha"
    except Exception:
        pass

    # 2FA / OTP
    if _2FA_RX.search(tl):
        return "2fa"

    # Login gate: visible password field is the strongest signal
    try:
        pwd = page.locator("input[type=password]")
        n = pwd.count()
        for i in range(min(n, 3)):
            if pwd.nth(i).is_visible():
                return "login"
    except Exception:
        pass
    if _LOGIN_GATE_RX.search(tl):
        return "login"
    return None
