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
        "LLM_BACKUP_ORDER": "openrouter,groq,nvidia",
        "LLM_BACKUP_AFTER_FAILURES": "3",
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


def test_groq_json_validate_400_retries_without_response_format(settings, monkeypatch):
    """Groq gpt-oss models return HTTP 400 json_validate_failed when json_object mode is too strict:
    retry the same model once without response_format before moving to the next model."""
    s = _backup_settings(monkeypatch, LLM_BACKUP_ORDER="groq", GROQ_MODEL="openai/gpt-oss-120b")
    seen = []

    def fake_post(url, *, json=None, headers=None, timeout=None, **kw):
        seen.append((json["model"], "response_format" in json))
        if "response_format" in json:
            return FakeResp(400, {"error": {"message": "Failed to validate JSON.", "code": "json_validate_failed"}})
        return _ok('{"subject": "s", "body": "b"}')

    monkeypatch.setattr(g.http, "post", fake_post)
    client = g.GeminiClient(s)
    assert client.generate_json("hi", task="draft") == {"subject": "s", "body": "b"}
    assert seen == [("openai/gpt-oss-120b", True), ("openai/gpt-oss-120b", False)]
    assert client.last_used_model == "groq:openai/gpt-oss-120b"


def test_no_keys_returns_none_without_network(settings, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("no network expected")

    monkeypatch.setattr(g.http, "post", boom)
    # A populated local .env must not leak real keys into this "no keys configured" test.
    for attr in ("gemini_api_key", "gemini_api_key2", "gemini_api_key3", "gemini_api_key4",
                 "openrouter_api_key", "openrouter_api_key2",
                 "groq_api_key", "groq_api_key2", "groq_api_key3", "nvidia_api_key",
                 "kitani_api_key", "tokenharbor_api_key", "inferaft_api_key", "deepseek_api_key"):
        setattr(settings, attr, "")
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
    assert seen[0][1] == "qwen/qwen4-35b-a3b"


def test_default_backup_order_prefers_strongest_live_model(monkeypatch):
    """No LLM_BACKUP_ORDER override -> Groq openai/gpt-oss-120b (best verified live model) is tried first."""
    monkeypatch.setenv("GROQ_API_KEY", "gsk-key")
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")
    s = Settings()
    assert s.llm_backup_order == "groq,nvidia,openrouter,deepseek"
    assert s.llm_backup_after_failures == 3
    client = g.GeminiClient(s)
    cands = client._backup_candidates("draft")
    assert cands[0] == ("groq", "openai/gpt-oss-120b")
    assert ("groq", "qwen/qwen3.8-27b") in cands and ("groq", "openai/gpt-oss-20b") in cands
    assert ("nvidia", "qwen/qwen4-35b-a3b") in cands
    assert ("openrouter", "openrouter/free") in cands
    assert all(m for _, m in cands)


def test_default_backup_models_are_live_not_retired(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk-key")
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")
    s = Settings()
    assert s.groq_model == "openai/gpt-oss-120b"
    assert s.nvidia_model == "qwen/qwen4-35b-a3b"
    assert s.openrouter_model == "openrouter/free"
    # the retired 410/404 models from earlier defaults must be gone
    assert "deepseek-v3.1" not in s.nvidia_model
    assert "meta/llama-3.3-70b-instruct" not in s.nvidia_model_fallbacks
    assert "gemma-4-26b" not in s.openrouter_model


def test_gemini_switches_to_backup_after_three_failures_without_grinding(settings, monkeypatch):
    """Gemini 429/503/timeout streak -> switch to the best backup model after 3 failed attempts, not after
    every Gemini key+model combination has been exhausted."""
    s = _backup_settings(monkeypatch, GEMINI_API_KEY="gem-key", LLM_BACKUP_ORDER="groq,openrouter",
                         GROQ_MODEL="openai/gpt-oss-120b")
    s.gemini_model = "gemini-3.5-flash"
    s.gemini_model_fallbacks = "gemini-3.5-flash-lite,gemini-3.8-flash,gemini-4-hydrogen"
    s.gemini_draft_model = "gemini-3.8-flash"
    s.gemini_draft_model_fallbacks = "gemini-3.5-flash,gemini-3.5-flash-lite"
    calls = []

    def fake_post(url, *, json=None, headers=None, timeout=None, **kw):
        calls.append((url, json.get("model")))
        if url.startswith(g.API_ROOT):
            return FakeResp(429, {"error": {"message": "quota"}})
        return _ok('{"ok": "backup-early"}')

    monkeypatch.setattr(g.http, "post", fake_post)
    client = g.GeminiClient(s)
    out = client.generate_json("hi", task="draft")
    assert out == {"ok": "backup-early"}
    gemini_calls = [c for c in calls if c[0].startswith(g.API_ROOT)]
    assert len(gemini_calls) == 3                     # stopped after 3 failures (not all 4+ models)
    assert calls[-1] == (g.GROQ_URL, "openai/gpt-oss-120b")
    assert client.last_used_model == "groq:openai/gpt-oss-120b"


def test_backup_uses_nvidia_when_groq_fails(settings, monkeypatch):
    s = _backup_settings(monkeypatch, NVIDIA_API_KEY="nvapi-key", LLM_BACKUP_ORDER="groq,nvidia,openrouter",
                         NVIDIA_MODEL="qwen/qwen4-35b-a3b")
    s.openrouter_api_key = ""
    calls = []

    def fake_post(url, *, json=None, headers=None, timeout=None, **kw):
        calls.append((url, json.get("model")))
        if url == g.GROQ_URL:
            return FakeResp(429, {"error": {"message": "rate limit"}})
        return _ok('{"ok": "nvidia"}')

    monkeypatch.setattr(g.http, "post", fake_post)
    client = g.GeminiClient(s)
    assert client.generate_json("hi") == {"ok": "nvidia"}
    assert calls[0] == (g.GROQ_URL, "openai/gpt-oss-120b")
    assert calls[-1] == (g.NVIDIA_URL, "qwen/qwen4-35b-a3b")
    assert client.last_used_model == "nvidia:qwen/qwen4-35b-a3b"


def test_kitani_provider_is_used_with_free_model(settings, monkeypatch):
    s = _backup_settings(monkeypatch, KITANI_API_KEY="sk_kitani-test",
                         LLM_BACKUP_ORDER="kitani",
                         KITANI_MODEL="qwen/qwen4-35b-a3b",
                         KITANI_MODEL_FALLBACKS="qwen/qwen3.8-27b-uncensored")
    s.openrouter_api_key = ""
    s.groq_api_key = s.groq_api_key2 = s.groq_api_key3 = ""
    calls = []

    def fake_post(url, *, json=None, headers=None, timeout=None, **kw):
        calls.append((url, json.get("model"), headers.get("Authorization")))
        return _ok('{"ok": "kitani"}')

    monkeypatch.setattr(g.http, "post", fake_post)
    client = g.GeminiClient(s)
    assert client.generate_json("hi") == {"ok": "kitani"}
    assert calls[0] == (g.KITANI_URL, "qwen/qwen4-35b-a3b", "Bearer sk_kitani-test")
    assert client.last_used_model == "kitani:qwen/qwen4-35b-a3b"


def test_tokenharbor_free_model_used_and_paid_402_moves_to_next_model(settings, monkeypatch):
    s = _backup_settings(monkeypatch, TOKENHARBOR_API_KEY="thk_live_test",
                         LLM_BACKUP_ORDER="tokenharbor",
                         TOKENHARBOR_MODEL="deepseek-v4.1-flash:free",
                         TOKENHARBOR_MODEL_FALLBACKS="deepseek-v4-flash:free")
    s.openrouter_api_key = ""
    s.groq_api_key = s.groq_api_key2 = s.groq_api_key3 = ""
    calls = []

    def fake_post(url, *, json=None, headers=None, timeout=None, **kw):
        calls.append((url, json.get("model")))
        if json.get("model") == "deepseek-v4.1-flash:free":
            return FakeResp(402, {"error": {"type": "balance_zero", "code": "balance_zero"}})
        return _ok('{"ok": "tokenharbor"}')

    monkeypatch.setattr(g.http, "post", fake_post)
    client = g.GeminiClient(s)
    assert client.generate_json("hi") == {"ok": "tokenharbor"}
    assert calls[0][0] == g.TOKENHARBOR_URL
    assert calls[1] == (g.TOKENHARBOR_URL, "deepseek-v4-flash:free")
    assert client.last_used_model == "tokenharbor:deepseek-v4-flash:free"


def test_inferaft_provider_used_with_free_deepseek(settings, monkeypatch):
    s = _backup_settings(monkeypatch, INFERAFT_API_KEY="rl_test", LLM_BACKUP_ORDER="inferaft",
                         INFERAFT_MODEL="deepseek-v4.1-flash")
    s.openrouter_api_key = ""
    s.groq_api_key = s.groq_api_key2 = s.groq_api_key3 = ""
    calls = []

    def fake_post(url, *, json=None, headers=None, timeout=None, **kw):
        calls.append((url, json.get("model"), headers.get("Authorization")))
        return _ok('{"ok": "inferaft"}')

    monkeypatch.setattr(g.http, "post", fake_post)
    client = g.GeminiClient(s)
    assert client.generate_json("hi") == {"ok": "inferaft"}
    assert calls[0] == (g.INFERAFT_URL, "deepseek-v4.1-flash", "Bearer rl_test")


def test_available_with_only_new_provider_keys(settings):
    settings.openrouter_api_key = ""
    settings.groq_api_key = ""
    settings.nvidia_api_key = ""
    settings.kitani_api_key = "sk_kitani-test"
    assert g.GeminiClient(settings).available is True
