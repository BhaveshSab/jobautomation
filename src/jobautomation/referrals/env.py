"""Referral-finder configuration (REFERRAL_* env vars). Defaults are conservative.

Headless is NEVER the default: every browser this feature opens is the user's
visible persistent Chrome profile (data/browser_profile/), exactly like autofill.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except ValueError:
        return default


@dataclass
class ReferralConfig:
    enabled: bool = True
    queue_size: int = 25                 # prospects per batch / Get Next 25
    daily_connect_cap: int = 12          # cross-campaign daily cap (IST)
    min_action_delay_seconds: float = 45.0
    max_search_pages: int = 4
    max_dm_tabs: int = 5
    note_mode: str = "blank"             # blank | ask | draft
    review_port: int = 8765
    linkedin_base_url: str = "https://www.linkedin.com"
    profile_dir: str = "./data/browser_profile"
    chrome_channel: str = "chrome"
    headless: bool = False               # NEVER headless in normal use

    @classmethod
    def from_env(cls) -> "ReferralConfig":
        return cls(
            enabled=_bool("REFERRAL_ENABLED", True),
            queue_size=max(1, _int("REFERRAL_QUEUE_SIZE", 25)),
            daily_connect_cap=max(1, _int("REFERRAL_DAILY_CONNECT_CAP", 12)),
            min_action_delay_seconds=max(0.0, _float("REFERRAL_MIN_ACTION_DELAY_SECONDS", 45.0)),
            max_search_pages=max(1, _int("REFERRAL_MAX_SEARCH_PAGES", 4)),
            max_dm_tabs=max(1, _int("REFERRAL_MAX_DM_TABS", 5)),
            note_mode=(os.environ.get("REFERRAL_NOTE_MODE", "blank").strip().lower() or "blank")
                      if os.environ.get("REFERRAL_NOTE_MODE", "blank").strip().lower() in {"blank", "ask", "draft"} else "blank",
            review_port=max(1, _int("REFERRAL_REVIEW_PORT", 8765)),
            linkedin_base_url=(os.environ.get("REFERRAL_LINKEDIN_BASE_URL", "https://www.linkedin.com").strip()
                               or "https://www.linkedin.com").rstrip("/"),
            profile_dir=os.environ.get("REFERRAL_PROFILE_DIR", "./data/browser_profile").strip() or "./data/browser_profile",
            chrome_channel=os.environ.get("REFERRAL_CHROME_CHANNEL", "chrome").strip(),
            headless=_bool("REFERRAL_HEADLESS", False),
        )


def resolved_profile_dir(cfg: ReferralConfig) -> str:
    p = Path(cfg.profile_dir)
    if not p.is_absolute():
        from ..config import REPO_ROOT
        p = REPO_ROOT / p
    p.mkdir(parents=True, exist_ok=True)
    return str(p)
