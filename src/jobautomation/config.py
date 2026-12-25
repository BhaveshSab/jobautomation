"""Environment-driven settings. Everything is overridable via .env or real env vars."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

try:
    from dotenv import load_dotenv
    for candidate in (Path.cwd() / ".env", Path.home() / ".config" / "jobautomation" / ".env"):
        if candidate.exists():
            load_dotenv(candidate)
            break
except Exception:  # dotenv optional at import time
    pass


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


@dataclass
class Settings:
    gemini_api_key: str = field(default_factory=lambda: os.environ.get("GEMINI_API_KEY", "").strip())
    gemini_model: str = field(default_factory=lambda: os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip())
    hunter_api_key: str = field(default_factory=lambda: os.environ.get("HUNTER_API_KEY", "").strip())
    hunter_monthly_cap: int = field(default_factory=lambda: _int("HUNTER_MONTHLY_CAP", 50))
    hunter_domain_search: bool = field(default_factory=lambda: _bool("HUNTER_DOMAIN_SEARCH", False))
    hunter_verify: bool = field(default_factory=lambda: _bool("HUNTER_VERIFY", True))
    hunter_verify_monthly_cap: int = field(default_factory=lambda: _int("HUNTER_VERIFY_MONTHLY_CAP", 40))
    prospeo_api_key: str = field(default_factory=lambda: os.environ.get("PROSPEO_API_KEY", "").strip())
    prospeo_verify_url: str = field(default_factory=lambda: os.environ.get("PROSPEO_VERIFY_URL", "https://api.prospeo.io/email-verifier").strip())
    jina_api_key: str = field(default_factory=lambda: os.environ.get("JINA_API_KEY", "").strip())

    reject_unpaid: bool = field(default_factory=lambda: _bool("REJECT_UNPAID", True))
    require_remote: bool = field(default_factory=lambda: _bool("REQUIRE_REMOTE", True))
    paste_require_stipend: bool = field(default_factory=lambda: _bool("PASTE_REQUIRE_STIPEND", True))
    paste_require_email: bool = field(default_factory=lambda: _bool("PASTE_REQUIRE_EMAIL", True))
    max_post_age_days: int = field(default_factory=lambda: _int("MAX_POST_AGE_DAYS", 45))
    lookback_days: int = field(default_factory=lambda: _int("LOOKBACK_DAYS", 3))

    score_threshold: int = field(default_factory=lambda: _int("SCORE_THRESHOLD", 70))
    daily_draft_cap: int = field(default_factory=lambda: _int("DAILY_DRAFT_CAP", 10))
    daily_send_cap: int = field(default_factory=lambda: _int("DAILY_SEND_CAP", 10))

    send_mode: str = field(default_factory=lambda: os.environ.get("SEND_MODE", "draft").strip().lower())
    send_delay_seconds: int = field(default_factory=lambda: _int("SEND_DELAY_SECONDS", 45))
    allow_mx_only_send: bool = field(default_factory=lambda: _bool("ALLOW_MX_ONLY_SEND", False))
    smtp_probe: bool = field(default_factory=lambda: _bool("SMTP_PROBE", False))

    gmail_client_secret: str = field(default_factory=lambda: os.environ.get("GMAIL_CLIENT_SECRET", "~/.config/jobautomation/client_secret.json"))
    gmail_token: str = field(default_factory=lambda: os.environ.get("GMAIL_TOKEN", "~/.config/jobautomation/token.json"))
    ai_resume_path: str = field(default_factory=lambda: os.environ.get("AI_RESUME_PATH", "./resumes/ai-resume.pdf"))
    backend_resume_path: str = field(default_factory=lambda: os.environ.get("BACKEND_RESUME_PATH", "./resumes/backend-resume.pdf"))

    telegram_bot_token: str = field(default_factory=lambda: os.environ.get("TELEGRAM_BOT_TOKEN", "").strip())
    telegram_chat_id: str = field(default_factory=lambda: os.environ.get("TELEGRAM_CHAT_ID", "").strip())

    db_path: str = field(default_factory=lambda: os.environ.get("JOB_AUTO_DB", "./jobautomation.db"))

    @property
    def sendable_verify_statuses(self) -> set[str]:
        base = {"valid", "accept_all"}
        if self.allow_mx_only_send:
            base.add("mx_ok")
        return base


def load_settings() -> Settings:
    return Settings()
