"""Shared HTTP session: polite UA, timeouts, sanitized errors (never leak keys in URLs/tracebacks)."""
from __future__ import annotations

import re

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


# Path segment that looks like an API token (>=16 chars, no dots) — covers MyEmailVerifier
# (/verifier/validate_single/{email}/{KEY}, /verifier/getcredits/{KEY}) and Jooble (/api/{KEY})
# path-auth styles, where the query-param scrubber can't help.
_TOKEN_SEG_RE = re.compile(r"(?<![A-Za-z0-9_\-.])([A-Za-z0-9_\-]{6,8})[A-Za-z0-9_\-]{8,}(?![A-Za-z0-9_\-])")
# Known auth-path prefixes for providers keyed in the URL path; mask what follows them.
_AUTH_PATH_RE = re.compile(
    r"(/(?:verifier/validate_single|verifier/getcredits|validate_single|getcredits|"
    r"api|lead|leads/reveal|leads/search)/)([^/?#]+)", re.I)


def mask_url(url: str) -> str:
    """Mask API keys in any URL (query params AND path auth, e.g. MyEmailVerifier / Jooble).

    Safe to log the result. Never raises.
    """
    raw = str(url or "")
    try:
        from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
        parts = urlsplit(raw)
        path = _TOKEN_SEG_RE.sub(lambda m: m.group(1)[:4] + "***", parts.path or "")
        path = _AUTH_PATH_RE.sub(lambda m: m.group(1) + "***", path)
        keys = {"api_key", "apikey", "apiid", "key", "token", "access_token", "x-apikey"}
        qs = [(k, "***" if k.lower() in keys else v)
              for k, v in parse_qsl(parts.query or "", keep_blank_values=True)]
        return urlunsplit((parts.scheme, parts.netloc, path, urlencode(qs), ""))
    except Exception:  # noqa: BLE001
        return re.sub(r"([A-Za-z0-9_\-]{4})[A-Za-z0-9_\-]{8,}", r"\1***", raw.split("?")[0])


def _clean_url(url: str) -> str:
    """Remove query string secrets from a URL for safe exception messages."""
    return mask_url(url)


def _request(method: str, url: str, **kwargs) -> requests.Response:
    params = kwargs.get("params")
    if params:
        try:
            return session().request(method, url, **kwargs)
        except requests.RequestException as e:
            raise RuntimeError(f"{method} {mask_url(url)} failed: {type(e).__name__}") from None
    try:
        return session().request(method, url, **kwargs)
    except requests.RequestException as e:
        raise RuntimeError(f"{method} {_clean_url(url)} failed: {type(e).__name__}") from None


def get(url: str, *, timeout: int = 25, headers: dict | None = None, params: dict | None = None) -> requests.Response:
    return _request("GET", url, timeout=timeout, headers=headers, params=params, allow_redirects=True)


def post(url: str, *, timeout: int = 30, headers: dict | None = None, json: dict | None = None,
         data: dict | None = None) -> requests.Response:
    return _request("POST", url, timeout=timeout, headers=headers, json=json, data=data, allow_redirects=True)
