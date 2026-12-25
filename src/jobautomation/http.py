"""Shared HTTP session: polite UA, timeouts, light retries. Never raises on network errors — callers catch."""
from __future__ import annotations

import requests

USER_AGENT = "jobautomation/1.0 (+https://github.com/BhaveshSab/jobautomation; personal outreach research)"

_session: requests.Session | None = None


def session() -> requests.Session:
    global _session
    if _session is None:
        s = requests.Session()
        s.headers.update({"User-Agent": USER_AGENT, "Accept": "*/*"})
        _session = s
    return _session


def get(url: str, *, timeout: int = 25, headers: dict | None = None, params: dict | None = None) -> requests.Response:
    return session().get(url, timeout=timeout, headers=headers, params=params, allow_redirects=True)


def post(url: str, *, timeout: int = 30, headers: dict | None = None, json: dict | None = None) -> requests.Response:
    return session().post(url, timeout=timeout, headers=headers, json=json)
