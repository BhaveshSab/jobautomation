import time

import pytest
import requests

from jobautomation.config import Settings
from jobautomation.db import Database


@pytest.fixture(autouse=True)
def _offline_and_clean_env(monkeypatch):
    """Tests NEVER touch real network APIs or ambient user keys, and never sleep."""
    for key in (
        "GEMINI_API_KEY", "GEMINI_API_KEY2", "GEMINI_API_KEY3",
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
