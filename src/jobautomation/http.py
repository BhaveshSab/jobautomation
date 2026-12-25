"""Shared HTTP session: polite UA, timeouts, sanitized errors (never leak keys in URLs/tracebacks)."""
from __future__ import annotations

import requests

USER_AGENT = "jobautomation/1.1 (+https://github.com/BhaveshSab/jobautomation; personal outreach research)"

_session: requests.Session | None = None


def session() -> requests.Session:
    global _session
    if _session is None:
        s = requests.Session()
        s.headers.update({"User-Agent": USER_AGENT, "Accept": "*/*"})
        _session = s
    return _session


def _clean_url(url: str) -> str:
    """Remove query string secrets from a URL for safe exception messages."""
    try:
        from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
        parts = urlsplit(url)
        qs = [(k, "***" if k.lower() in {"api_key", "apikey", "apiid", "key", "token", "access_token"} else v)
              for k, v in parse_qsl(parts.query, keep_blank_values=True)]
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(qs), ""))
    except Exception:  # noqa: BLE001
        return url.split("?")[0]


def _request(method: str, url: str, **kwargs) -> requests.Response:
    params = kwargs.get("params")
    if params:
        try:
            return session().request(method, url, **kwargs)
        except requests.RequestException as e:
            raise RuntimeError(f"{method} {url.split('?')[0]} failed: {type(e).__name__}") from None
    try:
        return session().request(method, url, **kwargs)
    except requests.RequestException as e:
        raise RuntimeError(f"{method} {_clean_url(url)} failed: {type(e).__name__}") from None


def get(url: str, *, timeout: int = 25, headers: dict | None = None, params: dict | None = None) -> requests.Response:
    return _request("GET", url, timeout=timeout, headers=headers, params=params, allow_redirects=True)


def post(url: str, *, timeout: int = 30, headers: dict | None = None, json: dict | None = None,
         data: dict | None = None) -> requests.Response:
    return _request("POST", url, timeout=timeout, headers=headers, json=json, data=data, allow_redirects=True)
