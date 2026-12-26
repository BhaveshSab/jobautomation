"""Offline tests: OpenRouter + Groq backup LLM providers (used when Gemini fails/rate-limits)."""
from __future__ import annotations

import json

import pytest

from jobautomation import gemini as g
from jobautomation.config import Settings


class FakeResp:
    def __init__(self, status_code=200, body=None, text=""):
        self.status_code = status_code
        self._body = body if body is not None else {}
        self.text = text or json.dumps(self._body)
        self.headers = {}

    def json(self):
        return self._body


def _ok(content: str):
    return FakeResp(200, {"choices": [{"message": {"role": "assistant", "content": content}}]})


def _backup_settings(monkeypatch, **env):
    base = {
        "OPENROUTER_API_KEY": "or-key",
        "GROQ_API_KEY": "gsk-key",
        "OPENROUTER_MODEL": "openrouter/auto",
        "OPENROUTER_MODEL_FALLBACKS": "deepseek/deepseek-chat-v3-0324:free",
        "GROQ_MODEL": "openai/gpt-oss-120b",
        "GROQ_MODEL_FALLBACKS": "llama-3.3-70b-versatile",
    }
    base.update(env)
    for k, v in base.items():
        monkeypatch.setenv(k, v)
    return Settings()


def _gemini_ok(model="gemini-3.5-flash-lite", text='{"ok": true}'):
    return FakeResp(200, {"candidates": [{"content": {"parts": [{"text": text}]}}]})


def test_available_with_only_backup_keys(settings):
    settings.openrouter_api_key = "or-key"
    settings.groq_api_key = ""
    assert g.GeminiClient(settings).available is True


def test_openrouter_used_when_no_gemini_key(settings, monkeypatch):
    s = _backup_settings(monkeypatch)
    calls = []

    def fake_post(url, *, json=None, headers=None, timeout=None, **kw):
        calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        return _ok('{"pong": true}')

    monkeypatch.setattr(g.http, "post", fake_post)
    client = g.GeminiClient(s)
    assert client.available is True
    out = client.generate_json('Return {"pong": true}')
    assert out == {"pong": True}
    assert client.last_used_model == "openrouter:openrouter/auto"
    assert client.last_used_key_label == "openrouter"
    assert calls and calls[0]["url"] == g.OPENROUTER_URL
    assert calls[0]["headers"]["Authorization"] == "Bearer or-key"
    assert calls[0]["json"]["model"] == "openrouter/auto"
    assert calls[0]["json"]["response_format"] == {"type": "json_object"}


def test_falls_back_openrouter_to_groq_after_429(settings, monkeypatch):
    s = _backup_settings(monkeypatch)
    calls = []

    def fake_post(url, *, json=None, headers=None, timeout=None, **kw):
        calls.append((url, json.get("model")))
        if url == g.OPENROUTER_URL:
            return FakeResp(429, {"error": {"message": "rate limited"}})
        return _ok('{"ok": 1}')

    monkeypatch.setattr(g.http, "post", fake_post)
    client = g.GeminiClient(s)
    out = client.generate_json("hi", task="draft")
    assert out == {"ok": 1}
    assert client.last_used_model.startswith("groq:")
    urls = [u for u, _ in calls]
    assert urls[0] == g.OPENROUTER_URL and urls[-1] == g.GROQ_URL
    # the rate-limited OpenRouter model is cooled down, not retried immediately
    calls.clear()
    assert client.generate_json("again") == {"ok": 1}
    assert all(u == g.GROQ_URL for u, _ in calls)


def test_bad_openrouter_key_skips_provider_to_groq(settings, monkeypatch):
    s = _backup_settings(monkeypatch)
    calls = []

    def fake_post(url, *, json=None, headers=None, timeout=None, **kw):
        calls.append(url)
        if url == g.OPENROUTER_URL:
            return FakeResp(401, {"error": {"message": "no auth"}})
        return _ok('{"ok": true}')

    monkeypatch.setattr(g.http, "post", fake_post)
    client = g.GeminiClient(s)
    assert client.generate_json("hi") == {"ok": True}
    assert calls == [g.OPENROUTER_URL, g.GROQ_URL]
    assert client.last_used_model == "groq:openai/gpt-oss-120b"


def test_draft_uses_strongest_draft_model_when_configured(settings, monkeypatch):
    s = _backup_settings(monkeypatch, GROQ_DRAFT_MODEL="moonshotai/kimi-k2-instruct")
    seen = []

    def fake_post(url, *, json=None, headers=None, timeout=None, **kw):
        seen.append((url, json["model"]))
        return _ok('{"subject": "s", "body": "b"}')

    monkeypatch.setattr(g.http, "post", fake_post)
    client = g.GeminiClient(s)
    client.openrouter_api_key = ""  # force Groq
    out = client.draft_email("write an email")
    assert out["subject"] == "s"
    assert seen == [(g.GROQ_URL, "moonshotai/kimi-k2-instruct")]


def test_gemini_failure_falls_back_to_backup(settings, monkeypatch):
    s = _backup_settings(monkeypatch, GEMINI_API_KEY="gem-key", GEMINI_API_KEY2="", GEMINI_API_KEY3="")
    s.gemini_model = "gemini-3.5-flash-lite"
    s.gemini_model_fallbacks = ""
    s.gemini_draft_model = "gemini-3.8-flash"
    s.gemini_draft_model_fallbacks = ""
    calls = []

    def fake_post(url, *, json=None, headers=None, timeout=None, **kw):
        calls.append(url)
        if url.startswith(g.API_ROOT):
            return FakeResp(503, {"error": {"message": "overloaded"}})
        return _ok('{"ok": "backup"}')

    monkeypatch.setattr(g.http, "post", fake_post)
    client = g.GeminiClient(s)
    out = client.generate_json("hi")
    assert out == {"ok": "backup"}
    assert calls[0].startswith(g.API_ROOT)
    assert calls[-1] == g.OPENROUTER_URL
    assert client.last_used_model == "openrouter:openrouter/auto"


def test_response_format_rejected_retries_without_it(settings, monkeypatch):
    s = _backup_settings(monkeypatch)
    seen = []

    def fake_post(url, *, json=None, headers=None, timeout=None, **kw):
        seen.append("response_format" in json)
        if "response_format" in json:
            return FakeResp(400, {"error": {"message": "response_format is not supported"}})
        return _ok('{"ok": true}')

    monkeypatch.setattr(g.http, "post", fake_post)
    client = g.GeminiClient(s)
    assert client.generate_json("hi") == {"ok": True}
    assert seen[:2] == [True, False]


def test_no_keys_returns_none_without_network(settings, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("no network expected")

    monkeypatch.setattr(g.http, "post", boom)
    client = g.GeminiClient(settings)
    assert client.available is False
    assert client.generate_json("hi") is None


def test_groq_rotates_to_backup_keys_on_429(settings, monkeypatch):
    s = _backup_settings(monkeypatch, GROQ_API_KEY="gsk-1", GROQ_API_KEY2="gsk-2", GROQ_API_KEY3="gsk-3")
    s.openrouter_api_key = ""
    seen = []

    def fake_post(url, *, json=None, headers=None, timeout=None, **kw):
        auth = headers["Authorization"]
        seen.append(auth)
        if auth == "Bearer gsk-1":
            return FakeResp(429, {"error": {"message": "rate limit"}})
        return _ok('{"ok": "key2"}')

    monkeypatch.setattr(g.http, "post", fake_post)
    client = g.GeminiClient(s)
    assert client.available is True
    assert client.groq_api_keys == ["gsk-1", "gsk-2", "gsk-3"]
    assert client.generate_json("hi") == {"ok": "key2"}
    assert seen == ["Bearer gsk-1", "Bearer gsk-2"]
    assert client.last_used_model == "groq:openai/gpt-oss-120b"
    assert client.last_used_key_label == "groq#key2"
    # gsk-1 + model cooled down -> next call goes straight to gsk-2
    seen.clear()
    assert client.generate_json("again") == {"ok": "key2"}
    assert seen == ["Bearer gsk-2"]


def test_groq_bad_key_skips_to_next_key(settings, monkeypatch):
    s = _backup_settings(monkeypatch, GROQ_API_KEY="gsk-bad", GROQ_API_KEY2="gsk-good", GROQ_API_KEY3="")
    s.openrouter_api_key = ""
    seen = []

    def fake_post(url, *, json=None, headers=None, timeout=None, **kw):
        seen.append(headers["Authorization"])
        if headers["Authorization"] == "Bearer gsk-bad":
            return FakeResp(401, {"error": {"message": "invalid api key"}})
        return _ok('{"ok": true}')

    monkeypatch.setattr(g.http, "post", fake_post)
    client = g.GeminiClient(s)
    assert client.generate_json("hi") == {"ok": True}
    assert seen == ["Bearer gsk-bad", "Bearer gsk-good"]
    assert client.last_used_key_label == "groq#key2"
    # bad key stays disabled (no retry of gsk-bad on the next call)
    seen.clear()
    client.generate_json("again")
    assert seen == ["Bearer gsk-good"]


def test_nvidia_used_after_openrouter_and_groq_fail(settings, monkeypatch):
    s = _backup_settings(monkeypatch, GROQ_API_KEY="gsk-1", GROQ_API_KEY2="", GROQ_API_KEY3="",
                         NVIDIA_API_KEY="nvapi-test", NVIDIA_MODEL="deepseek-ai/deepseek-v3.1")
    calls = []

    def fake_post(url, *, json=None, headers=None, timeout=None, **kw):
        calls.append((url, json.get("model"), headers.get("Authorization")))
        if url == g.NVIDIA_URL:
            return _ok('{"ok": "nvidia"}')
        return FakeResp(503, {"error": {"message": "down"}})

    monkeypatch.setattr(g.http, "post", fake_post)
    client = g.GeminiClient(s)
    assert client.available is True
    assert client.generate_json("hi") == {"ok": "nvidia"}
    assert calls[-1] == (g.NVIDIA_URL, "deepseek-ai/deepseek-v3.1", "Bearer nvapi-test")
    assert client.last_used_model == "nvidia:deepseek-ai/deepseek-v3.1"
    assert client.last_used_key_label == "nvidia"
    assert [c[0] for c in calls].count(g.GROQ_URL) >= 1


def test_nvidia_custom_base_url_and_default_order(settings, monkeypatch):
    s = _backup_settings(monkeypatch, NVIDIA_API_KEY="nvapi-test",
                         NVIDIA_BASE_URL="https://nim.example.com/v1/chat/completions")
    s.openrouter_api_key = ""
    s.groq_api_key = s.groq_api_key2 = s.groq_api_key3 = ""
    seen = []

    def fake_post(url, *, json=None, headers=None, timeout=None, **kw):
        seen.append((url, json["model"]))
        return _ok('{"ok": 1}')

    monkeypatch.setattr(g.http, "post", fake_post)
    client = g.GeminiClient(s)
    assert client.backup_order == ["openrouter", "groq", "nvidia"]
    assert client.generate_json("hi") == {"ok": 1}
    assert seen[0][0] == "https://nim.example.com/v1/chat/completions"
    assert seen[0][1] == "deepseek-ai/deepseek-v3.1"
