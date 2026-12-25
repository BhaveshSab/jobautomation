import pytest

from jobautomation.config import Settings
from jobautomation.db import Database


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
