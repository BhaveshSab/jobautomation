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
    r"(sign in to (your )?(account|continue)|log in to (your )?account|create an account (to|and)|"
    r"create account to continue|register to apply|candidate sign[- ]?in|sign[- ]?in required|"
    r"already have an account|new user\??|existing user\??)", re.I)


def _visible_text(page, cap: int = 4000) -> str:
    try:
        t = page.inner_text("body", timeout=1500) or ""
    except Exception:
        t = ""
    return re.sub(r"\s+", " ", t)[:cap]


def detect_blocker(page) -> str | None:
    """Return 'captcha' | '2fa' | 'login' | None (priority: captcha > 2fa > login)."""
    try:
        text = _visible_text(page)
    except Exception:
        text = ""
    tl = text.lower()

    # CAPTCHA: visible text or known challenge iframes
    if _CAPTCHA_RX.search(tl):
        return "captcha"
    try:
        for f in page.frames:
            fu = (f.url or "").lower()
            if any(s in fu for s in ("recaptcha", "hcaptcha", "challenges.cloudflare", "turnstile")):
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
