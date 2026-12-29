import time

import pytest
import requests

from jobautomation.config import Settings
from jobautomation.db import Database


@pytest.fixture(autouse=True)
def _offline_and_clean_env(monkeypatch):
    """Tests NEVER touch real network APIs or ambient user keys, and never sleep."""
    for key in (
        "GEMINI_API_KEY", "GEMINI_API_KEY2", "GEMINI_API_KEY3", "GEMINI_API_KEY4",
        "OPENROUTER_API_KEY", "OPENROUTER_API_KEY2", "DEEPSEEK_API_KEY", "DEEPSEEK_MODEL",
        "DEEPSEEK_MODEL_FALLBACKS", "DEEPSEEK_DRAFT_MODEL", "DEEPSEEK_DRAFT_MODEL_FALLBACKS",
        "DEEPSEEK_BASE_URL", "DEEPSEEK_TIMEOUT_SECONDS",
        "SALESQL_BACKUP_MCP_KEY", "TOMBA_MIN_INTERVAL_SECONDS", "PATTERN_GUESS_VERIFY",
        "OPENROUTER_MODEL", "OPENROUTER_MODEL_FALLBACKS",
        "OPENROUTER_DRAFT_MODEL", "OPENROUTER_DRAFT_MODEL_FALLBACKS",
        "GROQ_API_KEY", "GROQ_API_KEY2", "GROQ_API_KEY3", "GROQ_MODEL", "GROQ_MODEL_FALLBACKS",
        "GROQ_DRAFT_MODEL", "GROQ_DRAFT_MODEL_FALLBACKS", "LLM_BACKUP_ORDER", "LLM_BACKUP_AFTER_FAILURES",
        "NVIDIA_API_KEY", "NVIDIA_MODEL", "NVIDIA_MODEL_FALLBACKS", "NVIDIA_DRAFT_MODEL",
        "NVIDIA_DRAFT_MODEL_FALLBACKS", "NVIDIA_BASE_URL",
        "HUNTER_API_KEY2", "HUNTER_API_KEY3", "HUNTER_DOMAIN_SEARCH", "HUNTER_VERIFY",
        "HUNTER_MONTHLY_CAP", "HUNTER_VERIFY_MONTHLY_CAP",
        "DATAGMA_MONTHLY_CAP", "DATAGMA_FALLBACK_ON_MISS",
        "ZEROBOUNCE_MONTHLY_CAP", "ZEROBOUNCE_BASE_URL",
        "SNOV_DAILY_CAP", "TOMBA_DAILY_CAP", "TOMBA_TIMEOUT_SECONDS",
        "SALESQL_DAILY_CAP", "SALESQL_VERIFY_DAILY_CAP",
        "REOON_DAILY_CAP", "REOON_TIMEOUT_SECONDS", "PROSPEO_VERIFY_URL",
        "HIRING_DAILY_RESERVED_SLOTS", "FUNDED_DAILY_RESERVED_SLOTS",
        "INDIA_DAILY_RESERVED_SLOTS", "INDIA_AI_DAILY_RESERVED_SLOTS",
        "LANE_ROTATION", "YC_PRE_SCORE_FLOOR", "YC_SCORE_THRESHOLD",
        "MAX_DOMAIN_RESOLUTIONS_PER_RUN", "MAX_CONTACTS_PER_COMPANY",
        "FOLLOWUP_AUTO_SEND", "FOLLOWUP_DAY_1", "FOLLOWUP_DAY_2",
        "HUNTER_API_KEY", "DATAGMA_API_KEY", "ZEROBOUNCE_API_KEY",
        "SNOV_CLIENT_ID", "SNOV_CLIENT_SECRET", "TOMBA_API_KEY", "TOMBA_SECRET_KEY",
        "SALESQL_MCP_KEY", "SALESQL_MCP_URL", "SALESQL_DAILY_CAP", "SALESQL_VERIFY_DAILY_CAP",
        "REOON_API_KEY", "REOON_DAILY_CAP", "REOON_TIMEOUT_SECONDS",
        "FINDER_WATERFALL_ORDER", "VERIFIER_WATERFALL_ORDER",
        "APOLLO_API_KEY", "PROSPEO_API_KEY", "JINA_API_KEY", "JSEARCH_API_KEY",
        "RAPIDAPI_KEY", "HIMALAYAS_API_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
        "BLUESKY_HANDLE", "BLUESKY_APP_PASSWORD", "GITHUB_TOKEN",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GEMINI_MIN_INTERVAL_SECONDS", "0")
    monkeypatch.setenv("ALLOW_ACCEPT_ALL_SEND", "0")
    monkeypatch.setenv("ALLOW_MX_ONLY_SEND", "0")
    monkeypatch.setenv("HUNTER_VERIFY", "1")

    def _no_net(self, *args, **kwargs):
        raise RuntimeError("Unmocked real network request attempted in test suite")

    monkeypatch.setattr(requests.sessions.Session, "request", _no_net)
    monkeypatch.setattr(time, "sleep", lambda *a, **k: None)


@pytest.fixture()
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("JOB_AUTO_DB", str(tmp_path / "test.db"))
    monkeypatch.setenv("SEND_MODE", "draft")
    monkeypatch.setenv("SEND_DELAY_SECONDS", "0")
    return Settings()


@pytest.fixture()
def db():
    d = Database(":memory:")
    yield d
    d.close()
