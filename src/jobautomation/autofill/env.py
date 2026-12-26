"""Autofill configuration resolved from environment + sane defaults."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _truthy(v: str | None, default: bool = False) -> bool:
    if v is None:
        return default
    return v.strip().lower() in {"1", "true", "yes", "on"}


def _int(v: str | None, default: int, lo: int = 1, hi: int = 100) -> int:
    try:
        n = int((v or "").strip())
        return max(lo, min(hi, n))
    except Exception:
        return default


@dataclass
class AutofillConfig:
    enabled: bool = True
    profile_dir: str = "./data/browser_profile"
    chrome_channel: str = "chrome"          # '' -> bundled Playwright Chromium
    cdp_url: str = ""                        # e.g. http://127.0.0.1:9222 to attach
    resume_path: str = ""                    # resumes/ai-resume.pdf fallback
    max_landing_rounds: int = 6
    max_steps: int = 25
    browser_use_fallback: bool = False       # opt-in experimental fallback
    headless: bool = False                   # NEVER headless in normal use

    @classmethod
    def from_env(cls, repo_root: Path | None = None) -> "AutofillConfig":
        from ..config import REPO_ROOT, resolve_path
        root = repo_root or REPO_ROOT

        def _rp(value: str) -> str:
            if not value:
                return ""
            p = resolve_path(value)
            try:
                return str(p if p.is_absolute() else (root / p).resolve())
            except Exception:
                return value

        profile = os.environ.get("AUTOFILL_PROFILE_DIR", "./data/browser_profile") or "./data/browser_profile"
        return cls(
            enabled=_truthy(os.environ.get("AUTOFILL_ENABLED"), True),
            profile_dir=_rp(profile),
            chrome_channel=(os.environ.get("AUTOFILL_CHROME_CHANNEL", "chrome") or "").strip() or "chrome",
            cdp_url=(os.environ.get("AUTOFILL_CDP_URL", "") or "").strip(),
            resume_path=_rp(os.environ.get("AUTOFILL_RESUME_PATH", "") or ""),
            max_landing_rounds=_int(os.environ.get("AUTOFILL_MAX_LANDING_ROUNDS"), 6, 1, 20),
            max_steps=_int(os.environ.get("AUTOFILL_MAX_STEPS"), 25, 1, 100),
            browser_use_fallback=_truthy(os.environ.get("AUTOFILL_ENABLE_BROWSER_USE_FALLBACK"), False),
            headless=False,  # visible by design; never overridden to True here
        )
