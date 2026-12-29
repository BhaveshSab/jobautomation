"""Gemini free-tier client (REST, no SDK needed). Paced, retrying, JSON-mode.

Default model is gemini-3.5-flash-lite. The retired Gemini 2.5 line is never used or
suggested as a fallback. On HTTP 404 we try configured gemini-3 fallbacks and then
dynamically discover a live gemini-3 flash model from /v1beta/models.
"""
from __future__ import annotations

import json
import os
import logging
import re
import time

from . import http
from .config import redact_secrets
from .textutil import (
    find_paid_evidence, hard_reject_reason, india_geo_local, looks_hybrid, looks_onsite,
    looks_paid, looks_remote, parse_funding_stage_local, scam_or_paid_program_reason, unpaid_reason,
)

log = logging.getLogger("jobauto.gemini")
API_ROOT = "https://generativelanguage.googleapis.com/v1beta/models"
DEFAULT_MODEL = "gemini-3.5-flash-lite"
# Backup OpenAI-compatible Chat Completions endpoints (used only when Gemini fails/exhausted).
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
NVIDIA_URL = "https://integrate.api.nvidia.com/v1/chat/completions"
KITANI_URL = "https://api.kitani.ai/v1/chat/completions"
TOKENHARBOR_URL = "https://tokenharbor.ai/v1/chat/completions"
INFERAFT_URL = "https://inferaft.com/v1/chat/completions"
DEEPSEEK_URL = "https://api.deepseek.com/chat/completions"


def _split_models(raw: str) -> list[str]:
    out: list[str] = []
    for part in str(raw or "").split(","):
        m = part.strip()
        if m and m not in out:
            out.append(m)
    return out

BANNED_PHRASES = [
    "i hope this email finds you well", "hope this email finds", "hope you're doing well",
    "i was deeply impressed", "thrilled", "excited to", "delve", "leverage", "synergy", "synergies",
    "game-changer", "rockstar", "ninja", "i'm passionate", "passionate about", "quick question",
    "opportunity", "urgent", "esteemed", "to whom it may concern", "the problem that excites me most",
    "without breaking under ambiguity", "to see how i tackle", "caught my eye", "as needed",
    "structured state handling", "on the same data-heavy problem space", "worth a quick reply",
    "skipping the usual linkedin fluff", "scalable architectures", "high-throughput backend services",
    "seamless workflows", "cutting-edge solutions", "scalable backend systems",
    "kagnus", "internship capstone", "vendor-bridge-kagnus.vercel.app",
    "dynamic team", "fast-paced environment", "hit the ground running",
    "congrats on the funding", "congrats on your funding", "i was amazed", "just bumping this",
    "10-minute chat", "10-minute call", "10 minute chat", "10 minute call",
    "let's hop on a call", "touch base", "circle back",
    "utc+05:30", "utc + 5:30", "utc+5:30",
    # Dec 29 review: fake-flattery opener, copy-pasted project stem, filler closer, recruiter mis-ask.
    "i've been following your work", "i have been following your work",
    "which taught me how to", "recently, i worked on",
    "grow and contribute", "doing meaningful work",
    "forward my resume",
]

_JSON_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.I | re.M)
_ALLOWED_WORK_MODES = {"remote", "hybrid", "onsite", "unclear"}
_ALLOWED_PAY = {"paid", "unpaid", "equity_only", "unknown"}
_ALLOWED_STAGE = {"pre_seed", "seed", "series_a", "series_b_plus", "none", "unknown"}


def _is_retired_model(model: str) -> bool:
    m = (model or "").strip().lower()
    return not m or m.startswith("gemini-2.") or m.startswith("models/gemini-2.")


def _as_json_dict(out):
    """Normalize parsed JSON: objects pass through; a top-level array becomes {"actions": [...]}
    (the field-mapper prompt sometimes returns a bare action array)."""
    if isinstance(out, dict):
        return out
    if isinstance(out, list):
        return {"actions": out}
    return None


def parse_json_loose(text: str) -> dict | None:
    if not text:
        return None
    cleaned = _JSON_FENCE.sub("", str(text)).strip()
    try:
        out = json.loads(cleaned)
        return _as_json_dict(out)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", cleaned, re.S)
        if m:
            try:
                out = json.loads(m.group(0))
                return _as_json_dict(out)
            except json.JSONDecodeError:
                pass
        m = re.search(r"\[.*\]", cleaned, re.S)
        if m:
            try:
                out = json.loads(m.group(0))
                return _as_json_dict(out)
            except json.JSONDecodeError:
                return None
    return None


def contains_banned_phrase(body: str) -> str | None:
    # VendorBridge's exact repo URL contains the old employer slug; it is the one allowed place for it.
    t = re.sub(r"https?://(?:www\.)?github\.com/bhaveshsab/vendorbridge-kagnus/?", " ", (body or "").lower())
    for p in BANNED_PHRASES:
        if p in t:
            return p
    return None


def has_placeholder(body: str) -> bool:
    b = body or ""
    return bool(re.search(r"\[(insert|your|company|name|link|product)", b, re.I)) or bool(re.search(r"\{[A-Za-z_ ]{2,}\}", b))


def _norm_ws(s: str) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip().lower()


def _in_text(needle: str, haystack: str) -> bool:
    n = _norm_ws(needle).strip("\"'“”‘’")
    return bool(n) and n in _norm_ws(haystack)


def _retry_delay_from_response(r) -> float | None:
    try:
        hdr = r.headers.get("Retry-After") if r.headers else None
        if hdr:
            return float(hdr)
    except (ValueError, TypeError):
        pass
    try:
        data = r.json()
        for det in ((data.get("error") or {}).get("details") or []):
            rd = det.get("retryDelay") if isinstance(det, dict) else None
            if isinstance(rd, str) and rd.endswith("s"):
                return float(rd[:-1])
    except Exception:  # noqa: BLE001
        pass
    return None


class GeminiClient:
    def __init__(self, settings):
        self.settings = settings
        self.api_key = getattr(settings, "gemini_api_key", "") or ""
        self.keys_high = self._key_list("high")
        self.keys_draft = self._key_list("draft")
        raw_model = (getattr(settings, "gemini_model", "") or DEFAULT_MODEL).strip()
        self.model = DEFAULT_MODEL if _is_retired_model(raw_model) else raw_model
        raw_draft = (getattr(settings, "gemini_draft_model", "") or "gemini-4-hydrogen").strip()
        self.draft_model = DEFAULT_MODEL if _is_retired_model(raw_draft) else raw_draft
        self.fallbacks = [
            m for m in getattr(settings, "gemini_fallback_list", []) if not _is_retired_model(m)
        ]
        self.draft_fallbacks = [
            m for m in getattr(settings, "gemini_draft_fallback_list", []) if not _is_retired_model(m)
        ]
        try:
            self.min_interval = float(getattr(settings, "gemini_min_interval_seconds", 4.0))
        except (TypeError, ValueError):
            self.min_interval = 4.0
        if self.min_interval < 0:
            self.min_interval = 0.0
        try:
            self.timeout_seconds = max(10, int(getattr(settings, "gemini_timeout_seconds", 35) or 35))
        except (TypeError, ValueError):
            self.timeout_seconds = 35
        try:
            self.draft_timeout_seconds = max(30, int(getattr(settings, "gemini_draft_timeout_seconds", 90) or 90))
        except (TypeError, ValueError):
            self.draft_timeout_seconds = 90
        self._last_call = 0.0  # monotonic clock (global, kept for compatibility)
        self._key_last_call: dict[str, float] = {}
        self._rr_index = 0
        self._bad_keys_until: dict[str, float] = {}
        self._discovery_done = False
        self.last_used_model = ""
        self.last_used_key_label = ""

        # ---- backup LLM providers (OpenRouter / Groq / NVIDIA NIM) ----
        openrouter_keys: list[str] = []
        for k in (getattr(settings, "openrouter_api_key", ""), getattr(settings, "openrouter_api_key2", "")):
            k = (k or "").strip()
            if k and k not in openrouter_keys:
                openrouter_keys.append(k)
        self.openrouter_api_keys = openrouter_keys
        self.openrouter_api_key = openrouter_keys[0] if openrouter_keys else ""
        self.openrouter_api_key2 = (getattr(settings, "openrouter_api_key2", "") or "").strip()
        groq_keys: list[str] = []
        for k in (getattr(settings, "groq_api_key", ""), getattr(settings, "groq_api_key2", ""),
                  getattr(settings, "groq_api_key3", "")):
            k = (k or "").strip()
            if k and k not in groq_keys:
                groq_keys.append(k)
        self.groq_api_keys = groq_keys
        self.nvidia_api_key = (getattr(settings, "nvidia_api_key", "") or "").strip()
        self.nvidia_url = (getattr(settings, "nvidia_base_url", "") or NVIDIA_URL).strip() or NVIDIA_URL
        self.backup_order = [p.strip().lower() for p in str(getattr(settings, "llm_backup_order", "openrouter,groq,nvidia") or "").split(",") if p.strip()]
        self.openrouter_model = (getattr(settings, "openrouter_model", "") or "openrouter/auto").strip()
        self.openrouter_fallbacks = _split_models(getattr(settings, "openrouter_model_fallbacks", ""))
        self.openrouter_draft_model = (getattr(settings, "openrouter_draft_model", "") or "").strip()
        self.openrouter_draft_fallbacks = _split_models(getattr(settings, "openrouter_draft_model_fallbacks", ""))
        self.groq_model = (getattr(settings, "groq_model", "") or "openai/gpt-oss-120b").strip()
        self.groq_fallbacks = _split_models(getattr(settings, "groq_model_fallbacks", ""))
        self.groq_draft_model = (getattr(settings, "groq_draft_model", "") or "").strip()
        self.groq_draft_fallbacks = _split_models(getattr(settings, "groq_draft_model_fallbacks", ""))
        self.nvidia_model = (getattr(settings, "nvidia_model", "") or "deepseek-ai/deepseek-v3.1").strip()
        self.nvidia_fallbacks = _split_models(getattr(settings, "nvidia_model_fallbacks", ""))
        self.nvidia_draft_model = (getattr(settings, "nvidia_draft_model", "") or "").strip()
        self.nvidia_draft_fallbacks = _split_models(getattr(settings, "nvidia_draft_model_fallbacks", ""))
        self.openrouter_timeout = max(15, int(getattr(settings, "openrouter_timeout_seconds", 60) or 60))
        self.groq_timeout = max(15, int(getattr(settings, "groq_timeout_seconds", 60) or 60))
        self.nvidia_timeout = max(15, int(getattr(settings, "nvidia_timeout_seconds", 60) or 60))
        self.kitani_api_key = (getattr(settings, "kitani_api_key", "") or "").strip()
        self.kitani_url = (getattr(settings, "kitani_base_url", "") or KITANI_URL).strip() or KITANI_URL
        self.kitani_model = (getattr(settings, "kitani_model", "") or "qwen/qwen4-35b-a3b").strip()
        self.kitani_fallbacks = _split_models(getattr(settings, "kitani_model_fallbacks", ""))
        self.kitani_draft_model = (getattr(settings, "kitani_draft_model", "") or "").strip()
        self.kitani_draft_fallbacks = _split_models(getattr(settings, "kitani_draft_model_fallbacks", ""))
        self.kitani_timeout = max(15, int(getattr(settings, "kitani_timeout_seconds", 60) or 60))
        self.tokenharbor_api_key = (getattr(settings, "tokenharbor_api_key", "") or "").strip()
        self.tokenharbor_url = (getattr(settings, "tokenharbor_base_url", "") or TOKENHARBOR_URL).strip() or TOKENHARBOR_URL
        self.tokenharbor_model = (getattr(settings, "tokenharbor_model", "") or "deepseek-v4.1-flash:free").strip()
        self.tokenharbor_fallbacks = _split_models(getattr(settings, "tokenharbor_model_fallbacks", ""))
        self.tokenharbor_draft_model = (getattr(settings, "tokenharbor_draft_model", "") or "").strip()
        self.tokenharbor_draft_fallbacks = _split_models(getattr(settings, "tokenharbor_draft_model_fallbacks", ""))
        self.tokenharbor_timeout = max(15, int(getattr(settings, "tokenharbor_timeout_seconds", 60) or 60))
        self.inferaft_api_key = (getattr(settings, "inferaft_api_key", "") or "").strip()
        self.inferaft_url = (getattr(settings, "inferaft_base_url", "") or INFERAFT_URL).strip() or INFERAFT_URL
        self.inferaft_model = (getattr(settings, "inferaft_model", "") or "deepseek-v4.1-flash").strip()
        self.inferaft_fallbacks = _split_models(getattr(settings, "inferaft_model_fallbacks", ""))
        self.inferaft_draft_model = (getattr(settings, "inferaft_draft_model", "") or "").strip()
        self.inferaft_draft_fallbacks = _split_models(getattr(settings, "inferaft_draft_model_fallbacks", ""))
        self.inferaft_timeout = max(15, int(getattr(settings, "inferaft_timeout_seconds", 60) or 60))
        self.deepseek_api_key = (getattr(settings, "deepseek_api_key", "") or "").strip()
        self.deepseek_url = (getattr(settings, "deepseek_base_url", "") or DEEPSEEK_URL).strip() or DEEPSEEK_URL
        self.deepseek_model = (getattr(settings, "deepseek_model", "") or "deepseek-flash").strip()
        self.deepseek_fallbacks = _split_models(getattr(settings, "deepseek_model_fallbacks", ""))
        self.deepseek_draft_model = (getattr(settings, "deepseek_draft_model", "") or "").strip()
        self.deepseek_draft_fallbacks = _split_models(getattr(settings, "deepseek_draft_model_fallbacks", ""))
        self.deepseek_timeout = max(15, int(getattr(settings, "deepseek_timeout_seconds", 90) or 90))
        self.openrouter_referer = getattr(settings, "openrouter_http_referer", "") or "https://github.com/BhaveshSab/jobautomation"
        self.openrouter_title = getattr(settings, "openrouter_app_title", "") or "jobautomation"
        self._backup_cooldown_until: dict[tuple[str, str], float] = {}          # (provider, key) bad key / no credits
        self._backup_model_cooldown: dict[tuple[str, str, str], float] = {}     # (provider, key, model) 429 cooldown

    def _key_list(self, task: str) -> list[str]:
        fn_name = "draft_key_pool" if task == "draft" else "high_volume_key_pool"
        fn = getattr(self.settings, fn_name, None)
        if callable(fn):
            return list(fn())
        k1 = getattr(self.settings, "gemini_api_key", "") or ""
        k2 = getattr(self.settings, "gemini_api_key2", "") or ""
        k3 = getattr(self.settings, "gemini_api_key3", "") or ""
        k4 = getattr(self.settings, "gemini_api_key4", "") or ""
        order = (k3, k4, k1, k2) if task == "draft" else (k1, k2, k3, k4)
        out: list[str] = []
        for k in order:
            if k and k not in out:
                out.append(k)
        return out

    def _ordered_keys(self, task: str) -> list[tuple[int, str]]:
        pool = self.keys_draft if task == "draft" else self.keys_high
        if not pool:
            return []
        now = time.monotonic()
        active = [(i, k) for i, k in enumerate(pool) if self._bad_keys_until.get(k, 0.0) <= now]
        if not active:
            self._bad_keys_until.clear()
            active = list(enumerate(pool))
        if task != "draft" and len(active) > 1:
            rot = self._rr_index % len(active)
            self._rr_index += 1
            active = active[rot:] + active[:rot]
        return [(pool.index(k) + 1, k) for _, k in active]

    @property
    def available(self) -> bool:
        return bool(self.keys_high or self.keys_draft or self.api_key or self.openrouter_api_key
                    or self.openrouter_api_key2 or self.groq_api_keys or self.nvidia_api_key
                    or self.kitani_api_key or self.tokenharbor_api_key or self.inferaft_api_key
                    or self.deepseek_api_key)

    def _pace(self, key: str = ""):
        now = time.monotonic()
        last = self._key_last_call.get(key, self._last_call) if key else self._last_call
        wait = self.min_interval - (now - last)
        if wait > 0:
            time.sleep(wait)
        ts = time.monotonic()
        self._last_call = ts
        if key:
            self._key_last_call[key] = ts

    def _candidate_models(self, task: str = "high") -> list[str]:
        primary = self.draft_model if task == "draft" else self.model
        fbs = self.draft_fallbacks if task == "draft" else self.fallbacks
        out = [primary]
        for m in fbs:
            if m and not _is_retired_model(m) and m not in out:
                out.append(m)
        if task == "draft" and "gemini-4-hydrogen" not in out:
            out.insert(1, "gemini-4-hydrogen")
        return out

    def _discover_model(self, tried: set[str], api_key: str = "") -> str | None:
        """Query /v1beta/models once for an available gemini-3 flash model that supports generateContent."""
        if self._discovery_done:
            return None
        self._discovery_done = True
        key = api_key or self.api_key or (self.keys_high[0] if self.keys_high else "")
        self._pace(key)
        try:
            r = http.get(API_ROOT, headers={"x-goog-api-key": key}, timeout=20)
            self._last_call = time.monotonic()
            if r.status_code != 200:
                log.warning("gemini model discovery HTTP %s", r.status_code)
                return None
            models = (r.json() or {}).get("models") or []
        except Exception as e:  # noqa: BLE001
            log.warning("gemini model discovery failed: %s", redact_secrets(e))
            return None
        names = []
        for m in models:
            name = str(m.get("name") or "").replace("models/", "").strip()
            methods = m.get("supportedGenerationMethods") or []
            if not name or _is_retired_model(name) or (methods and "generateContent" not in methods):
                continue
            if name in tried or not name.startswith("gemini-3"):
                continue
            names.append(name)
        for pref in ("gemini-3.5-flash-lite", "gemini-3.5-flash", "flash-lite", "flash"):
            for n in names:
                if pref in n and "image" not in n and "audio" not in n and "tts" not in n:
                    return n
        return names[0] if names else None

    def _post_once(self, model: str, key: str, payload: dict, timeout: int | None = None) -> tuple[str, str]:
        """Single attempt. Returns (status, text_or_detail): status in ok|retry_key|bad_key|next_model."""
        self._pace(key)
        url = f"{API_ROOT}/{model}:generateContent"
        to = timeout or self.timeout_seconds
        try:
            r = http.post(url, json=payload, headers={"x-goog-api-key": key}, timeout=to)
            self._last_call = time.monotonic()
            self._key_last_call[key] = self._last_call
        except Exception as e:  # noqa: BLE001
            log.warning("gemini %s network/timeout error: %s", model, redact_secrets(e))
            return "timeout", type(e).__name__
        if r.status_code == 200:
            try:
                data = r.json() or {}
                parts = (((data.get("candidates") or [{}])[0].get("content") or {}).get("parts")) or []
                texts = [str(p.get("text")) for p in parts if isinstance(p, dict) and p.get("text") and not p.get("thought")]
                if not texts:
                    texts = [str(p.get("text")) for p in parts if isinstance(p, dict) and p.get("text")]
                return "ok", "\n".join(texts)
            except Exception as e:  # noqa: BLE001
                log.warning("gemini response parse failed: %s", type(e).__name__)
                return "retry_key", "parse error"
        if r.status_code in (401, 403):
            self._bad_keys_until[key] = time.monotonic() + 600
            log.warning("gemini key rejected HTTP %s — disabling that key for 10 min and switching key", r.status_code)
            return "bad_key", str(r.status_code)
        if r.status_code == 404:
            log.warning("gemini model %s HTTP 404 (unavailable on this key) — trying fallback", model)
            return "retry_key", "404"
        if r.status_code == 429 or r.status_code >= 500:
            log.warning("gemini %s HTTP %s — switching to next API key/model", model, r.status_code)
            return "retry_key", str(r.status_code)
        log.warning("gemini HTTP %s: %s", r.status_code, redact_secrets(r.text[:200]))
        return "next_model", str(r.status_code)

    # ---------------- backup LLM providers (OpenRouter -> Groq -> NVIDIA NIM) ----------------
    def _backup_keys_for(self, provider: str) -> list[str]:
        if provider == "openrouter":
            out: list[str] = []
            for k in (self.openrouter_api_key, self.openrouter_api_key2):
                k = (k or "").strip()
                if k and k not in out:
                    out.append(k)
            return out
        if provider == "groq":
            return list(self.groq_api_keys)
        if provider == "nvidia":
            return [self.nvidia_api_key] if self.nvidia_api_key else []
        if provider == "kitani":
            return [self.kitani_api_key] if self.kitani_api_key else []
        if provider == "tokenharbor":
            return [self.tokenharbor_api_key] if self.tokenharbor_api_key else []
        if provider == "inferaft":
            return [self.inferaft_api_key] if self.inferaft_api_key else []
        if provider == "deepseek":
            return [self.deepseek_api_key] if self.deepseek_api_key else []
        return []

    def _backup_models_for(self, prov: str, task: str) -> list[str]:
        if prov == "openrouter":
            return ([self.openrouter_draft_model] + self.openrouter_draft_fallbacks
                    if task == "draft" and self.openrouter_draft_model
                    else [self.openrouter_model] + self.openrouter_fallbacks)
        if prov == "groq":
            return ([self.groq_draft_model] + self.groq_draft_fallbacks
                    if task == "draft" and self.groq_draft_model
                    else [self.groq_model] + self.groq_fallbacks)
        if prov == "nvidia":
            return ([self.nvidia_draft_model] + self.nvidia_draft_fallbacks
                    if task == "draft" and self.nvidia_draft_model
                    else [self.nvidia_model] + self.nvidia_fallbacks)
        if prov == "kitani":
            return ([self.kitani_draft_model] + self.kitani_draft_fallbacks
                    if task == "draft" and self.kitani_draft_model
                    else [self.kitani_model] + self.kitani_fallbacks)
        if prov == "tokenharbor":
            return ([self.tokenharbor_draft_model] + self.tokenharbor_draft_fallbacks
                    if task == "draft" and self.tokenharbor_draft_model
                    else [self.tokenharbor_model] + self.tokenharbor_fallbacks)
        if prov == "inferaft":
            return ([self.inferaft_draft_model] + self.inferaft_draft_fallbacks
                    if task == "draft" and self.inferaft_draft_model
                    else [self.inferaft_model] + self.inferaft_fallbacks)
        if prov == "deepseek":
            return ([self.deepseek_draft_model] + self.deepseek_draft_fallbacks
                    if task == "draft" and self.deepseek_draft_model
                    else [self.deepseek_model] + self.deepseek_fallbacks)
        return []

    def _backup_candidates(self, task: str) -> list[tuple[str, str]]:
        """Ordered (provider, model) list for backup calls. For drafts, the strongest model is used.
        DeepSeek is always appended last, after every other configured provider."""
        out: list[tuple[str, str]] = []
        providers = [p for p in self.backup_order if p != "deepseek"]
        if self._backup_keys_for("deepseek"):
            providers.append("deepseek")
        for prov in providers:
            if not self._backup_keys_for(prov):
                continue
            for m in self._backup_models_for(prov, task):
                if m and (prov, m) not in out:
                    out.append((prov, m))
        return out

    # Kept for compatibility with old inline model selection.
    def _unused_candidates(self, task: str) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        for prov in []:
            if not self._backup_keys_for(prov):
                continue
            if prov == "openrouter":
                models = ([self.openrouter_draft_model] + self.openrouter_draft_fallbacks
                          if task == "draft" and self.openrouter_draft_model
                          else [self.openrouter_model] + self.openrouter_fallbacks)
            elif prov == "groq":
                models = ([self.groq_draft_model] + self.groq_draft_fallbacks
                          if task == "draft" and self.groq_draft_model
                          else [self.groq_model] + self.groq_fallbacks)
            elif prov == "nvidia":
                models = ([self.nvidia_draft_model] + self.nvidia_draft_fallbacks
                          if task == "draft" and self.nvidia_draft_model
                          else [self.nvidia_model] + self.nvidia_fallbacks)
            elif prov == "kitani":
                models = ([self.kitani_draft_model] + self.kitani_draft_fallbacks
                          if task == "draft" and self.kitani_draft_model
                          else [self.kitani_model] + self.kitani_fallbacks)
            elif prov == "tokenharbor":
                models = ([self.tokenharbor_draft_model] + self.tokenharbor_draft_fallbacks
                          if task == "draft" and self.tokenharbor_draft_model
                          else [self.tokenharbor_model] + self.tokenharbor_fallbacks)
            elif prov == "inferaft":
                models = ([self.inferaft_draft_model] + self.inferaft_draft_fallbacks
                          if task == "draft" and self.inferaft_draft_model
                          else [self.inferaft_model] + self.inferaft_fallbacks)
            else:
                continue
            for m in models:
                if m and (prov, m) not in out:
                    out.append((prov, m))
        return out

    def _post_chat_completion(self, provider: str, model: str, key: str, prompt: str, *,
                              temperature: float, max_tokens: int, timeout: int) -> tuple[str, str]:
        """One OpenAI-compatible chat-completions attempt.
        Returns (status, text_or_detail): ok|bad_key|rate_limited|next_model|timeout."""
        if provider == "openrouter":
            url = OPENROUTER_URL
            headers = {
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "HTTP-Referer": self.openrouter_referer,
                "X-Title": self.openrouter_title,
            }
        elif provider == "nvidia":
            url = self.nvidia_url
            headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
        elif provider == "kitani":
            url = self.kitani_url
            headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
        elif provider == "tokenharbor":
            url = self.tokenharbor_url
            headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
        elif provider == "inferaft":
            url = self.inferaft_url
            headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
        elif provider == "deepseek":
            url = self.deepseek_url
            headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
        else:
            url = GROQ_URL
            headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": "You reply with one strict JSON object only — no prose, no markdown fences."},
                {"role": "user", "content": prompt},
            ],
            "temperature": temperature,
            "max_tokens": max_tokens,
            "response_format": {"type": "json_object"},
        }
        # DeepSeek: disable "thinking" for short structured JSON outputs (cold drafts / classifications).
        # Mirrors DeepSeek docs (thinking: {type: disabled}); env knob DEEPSEEK_DISABLE_THINKING=0 restores it.
        _dt = os.environ.get("DEEPSEEK_DISABLE_THINKING", "1").strip().lower()
        if provider == "deepseek" and _dt not in ("0", "false", "no", "off"):
            payload["thinking"] = {"type": "disabled"}
        try:
            r = http.post(url, json=payload, headers=headers, timeout=timeout)
            if r.status_code == 400:
                # Some routed models reject json_object mode / thinking (or fail JSON validation when reasoning
                # eats the token budget) — one retry, dropping whichever optional fields may be the cause.
                retry_note = False
                if payload.get("response_format") is not None:
                    payload.pop("response_format", None)
                    retry_note = True
                if provider == "deepseek" and payload.get("thinking") is not None:
                    payload.pop("thinking", None)
                    retry_note = True
                if retry_note:
                    r = http.post(url, json=payload, headers=headers, timeout=timeout)
        except Exception as e:  # noqa: BLE001
            log.warning("%s %s network/timeout error: %s", provider, model, redact_secrets(e))
            return "timeout", type(e).__name__
        if r.status_code == 200:
            try:
                data = r.json() or {}
                msg = (((data.get("choices") or [{}])[0]).get("message")) or {}
                content = msg.get("content")
                if isinstance(content, list):
                    content = "\n".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
                content = str(content or "").strip()
                if not content:
                    content = str(msg.get("reasoning") or msg.get("reasoning_content") or "").strip()
                if content:
                    return "ok", content
                return "next_model", "empty content"
            except Exception as e:  # noqa: BLE001
                log.warning("%s response parse failed: %s", provider, type(e).__name__)
                return "next_model", "parse error"
        if r.status_code == 402:
            # 402 means "this model/plan is paid" (paid_model / subscription_required / balance_zero) —
            # the key itself is valid and may still serve free models, so move on without cooling the key.
            body = (r.text or "").lower()
            if any(tok in body for tok in ("paid_model", "subscription_required", "balance_zero", "paid model", "no active plan")):
                log.warning("%s %s HTTP 402 (paid model on a free account) — trying next model", provider, model)
                return "next_model", "402"
        if r.status_code in (401, 403, 402):
            self._backup_cooldown_until[(provider, key)] = time.monotonic() + 600
            log.warning("%s key/credits rejected HTTP %s — disabling that key for 10 min and switching key",
                        provider, r.status_code)
            return "bad_key", str(r.status_code)
        if r.status_code == 413:
            log.warning("%s %s HTTP 413 (request too large for the TPM limit) — trying next model/provider",
                        provider, model)
            return "next_model", "413"
        if r.status_code == 429:
            log.warning("%s %s HTTP 429 (rate limit) — cooling down that key+model for 30s", provider, model)
            return "rate_limited", "429"
        if r.status_code == 404:
            log.warning("%s model %s HTTP 404 (unavailable) — trying next model", provider, model)
            return "next_model", "404"
        if r.status_code >= 500:
            log.warning("%s %s HTTP %s — trying next model/provider", provider, model, r.status_code)
            return "next_model", str(r.status_code)
        log.warning("%s %s HTTP %s: %s", provider, model, r.status_code, redact_secrets(r.text[:200]))
        return "next_model", str(r.status_code)

    def _generate_json_backup(self, prompt: str, *, temperature: float, max_output_tokens: int,
                              task: str, regenish: bool = False) -> dict | None:
        """Try OpenRouter / Groq / NVIDIA NIM when Gemini has no usable key or every Gemini model failed.
        Groq supports up to 3 keys (GROQ_API_KEY, GROQ_API_KEY2, GROQ_API_KEY3): a 429/bad key on one
        key immediately moves to the next key for the same model before switching models/providers."""
        cands = self._backup_candidates(task)
        if not cands:
            return None
        offpeak_regens_only = bool(os.environ.get("DEEPSEEK_OFFPEAK_ONLY_REGEN", "").strip().lower()
                                   in ("1", "true", "yes", "on")) and self._offpeak_gate_configured()
        for provider, model in cands:
            if provider == "deepseek" and offpeak_regens_only and regenish and not self._deepseek_offpeak_active():
                # Opt-in (env): regenerate drafts only during the declared off-peak UTC window to ride the
                # discounted rate. Outside the window the previous (valid) draft is kept / flagged for review.
                log.info("deepseek regen deferred: outside DEEPSEEK_OFFPEAK_UTC window (off-peak regeneration is opt-in)")
                continue
            keys = self._backup_keys_for(provider)
            if not keys:
                continue
            now = time.monotonic()
            active = [k for k in keys if self._backup_cooldown_until.get((provider, k), 0.0) <= now]
            if not active:
                continue
            if provider == "openrouter":
                base_timeout = self.openrouter_timeout
            elif provider == "nvidia":
                base_timeout = self.nvidia_timeout
            elif provider == "kitani":
                base_timeout = self.kitani_timeout
            elif provider == "tokenharbor":
                base_timeout = self.tokenharbor_timeout
            elif provider == "inferaft":
                base_timeout = self.inferaft_timeout
            elif provider == "deepseek":
                base_timeout = self.deepseek_timeout
            else:
                base_timeout = self.groq_timeout
            timeout = max(base_timeout, self.draft_timeout_seconds) if task == "draft" else base_timeout
            max_tokens = max_output_tokens
            if provider == "groq" and task == "draft":
                # Groq's free tier counts prompt + completion against the per-minute token limit (8k TPM on the
                # gpt-oss models, 7k ITPM on qwen): a 3.2k completion budget would starve the ~5k-token prompt and
                # the request is rejected with HTTP 413. A draft JSON needs ~350-900 tokens, so cap it.
                max_tokens = min(int(max_output_tokens or 0) or 1500, 1500)
            for key in active:
                if self._backup_model_cooldown.get((provider, key, model), 0.0) > time.monotonic():
                    continue
                status, detail = self._post_chat_completion(
                    provider, model, key, prompt, temperature=temperature,
                    max_tokens=max_tokens, timeout=timeout)
                if status == "ok":
                    parsed = parse_json_loose(detail)
                    if parsed is not None:
                        self.last_used_model = f"{provider}:{model}"
                        self.last_used_key_label = (f"{provider}#key{keys.index(key) + 1}"
                                                    if len(keys) > 1 else provider)
                        log.info("backup LLM used: %s:%s (%s)", provider, model, self.last_used_key_label)
                        return parsed
                    log.warning("%s:%s returned non-JSON — trying next model/provider", provider, model)
                    break
                if status == "bad_key":
                    continue                      # key cooled down inside _post_chat_completion -> next key
                if status == "rate_limited":
                    self._backup_model_cooldown[(provider, key, model)] = time.monotonic() + 30
                    continue                      # same model on the next key (Groq multi-key pool)
                if status == "timeout":
                    break                         # hanging model -> next model/provider
                # next_model -> next model/provider
                break
        return None

    def generate_json(self, prompt: str, *, temperature: float = 0.35, max_output_tokens: int = 1200,
                      task: str = "high") -> dict | None:
        regenish = any(tok in str(task).lower() for tok in ("rewrite", "regen"))
        task = "draft" if (task == "draft" or regenish) else "high"
        if not (self.keys_draft if task == "draft" else self.keys_high):
            log.warning("No GEMINI_API_KEY / GEMINI_API_KEY2 / GEMINI_API_KEY3 / GEMINI_API_KEY4 set — trying backup LLM providers")
            return self._generate_json_backup(prompt, temperature=temperature,
                                              max_output_tokens=max_output_tokens, task=task, regenish=regenish)
        candidates = self._candidate_models(task)
        models_tried: set[str] = set()
        gemini_failures = 0
        backup_after = max(1, int(getattr(self.settings, "llm_backup_after_failures", 3) or 3))
        for model in candidates + [None]:
            if model is None:
                disc = self._discover_model(models_tried)
                if not disc:
                    break
                model = disc
            if model in models_tried:
                continue
            models_tried.add(model)
            payload = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {
                    "temperature": temperature,
                    "maxOutputTokens": max_output_tokens,
                    "responseMimeType": "application/json",
                },
            }
            to = self.draft_timeout_seconds if task == "draft" else self.timeout_seconds
            for _key_num, key in self._ordered_keys(task):
                status, detail = self._post_once(model, key, payload, timeout=to)
                if status == "timeout":
                    # A hanging model rarely gets better by trying the same model on another key.
                    # Move straight to the next fallback model (keys already handle 429/5xx/401 rotation).
                    log.warning("gemini %s timed out — moving to next fallback model", model)
                    gemini_failures += 1
                    break
                if status == "next_model":
                    gemini_failures += 1
                    break
                if status == "retry_key":
                    gemini_failures += 1
                    continue
                if status == "bad_key":
                    gemini_failures += 1
                    continue
                if status == "ok":
                    parsed = parse_json_loose(detail)
                    if parsed is not None:
                        self.last_used_model = model
                        self.last_used_key_label = f"key#{_key_num}"
                        return parsed
                    log.warning("gemini %s returned non-JSON — trying next key", model)
                    gemini_failures += 1
                    continue
            # Gemini looks unhealthy (repeated 429/5xx/timeouts/bad keys): switch to the best backup model NOW
            # instead of grinding through every remaining Gemini key+model combination first.
            if gemini_failures >= backup_after:
                log.warning("gemini failed %d time(s) — switching to backup LLM provider (%s)",
                            gemini_failures, getattr(self.settings, "llm_backup_order", "groq,nvidia,openrouter"))
                backup = self._generate_json_backup(prompt, temperature=temperature,
                                                    max_output_tokens=max_output_tokens, task=task, regenish=regenish)
                if backup is not None:
                    return backup
                gemini_failures = 0  # backups also failed -> keep trying remaining Gemini candidates
        # Every Gemini key/model failed or timed out -> try the backup providers (Groq / NVIDIA / OpenRouter).
        backup = self._generate_json_backup(prompt, temperature=temperature,
                                            max_output_tokens=max_output_tokens, task=task, regenish=regenish)
        if backup is not None:
            return backup
        return None

    # ---------------- structured hybrid classification ----------------
    def classify_lead(self, text: str, *, lane: str = "cold", source: str = "",
                      company_hint: str = "") -> dict | None:
        """One structured JSON prompt for ambiguous pay/remote/funding/work-mode classification."""
        prompt = f"""Classify this startup/job/funding text for a remote paid software-internship cold-outreach filter.
Source lane: {lane} | Source name: {source} | Company hint: {company_hint}

Return STRICT JSON with EXACTLY these keys:
{{
  "is_genuine": true or false,
  "confidence": integer 0-100,
  "work_mode": "remote" | "hybrid" | "onsite" | "unclear",
  "remote_india_eligible": true | false | null,
  "pay_status": "paid" | "unpaid" | "equity_only" | "unknown",
  "pay_evidence": "exact verbatim quote copied from the text proving pay_status, or empty string",
  "is_scam_or_paid_program": true | false,
  "scam_evidence": "exact verbatim quote copied from text showing scam/paid-program red flags, or empty string",
  "funding_stage": "pre_seed" | "seed" | "series_a" | "series_b_plus" | "none" | "unknown",
  "funding_days_ago": integer days since funding was announced, or null if no dated funding announcement is mentioned,
  "decision_makers": [{{"name": "Full Name", "role": "role as stated or 'unknown'", "evidence": "short verbatim quote"}}],
  "role": "specific job/role title mentioned or empty string",
  "company": "company/startup name or empty string",
  "reason": "one short line explaining classification"
}}

RULES — read carefully:
1. work_mode (AI decides FIRST from context — never guess onsite from a city/office name alone): "remote" includes "work from home", "work-from-home", "WFH", "fully remote", "distributed", "async-first", "anywhere", "remote-friendly" — if "work from home" or "WFH" is offered for this role (even if an office/city is also listed as optional or for team meetups), classify work_mode as "remote". Use "onsite" ONLY when the role explicitly requires working from the office in-person without remote/WFH, and "hybrid" ONLY for a fixed mandatory split (e.g. "3 days in office, 2 days WFH" with no full-remote option). Use "unclear" ONLY when nothing is stated.
2. remote_india_eligible: NEVER mark false merely because of a timezone overlap window or working-hours preference (e.g. "EST ± 2 hrs", "PST overlap required", "CET ± 1", "4 hours overlap with US Eastern") — timezone overlap mandates alone MUST return true (or null if unstated). Set false ONLY for explicit geographic/citizenship/legal exclusions like "Remote (US only)", "EU only", "EMEA only", "US citizens only", "US work authorization required", "must reside in the US". Set true for "work from home" roles without explicit country exclusion, "Remote (Worldwide)", "anywhere", "India", "IST", "UTC+05:30".
3. pay_status: "paid" for competitive stipend, market comp, paid role/internship, salary ranges, Rs/INR/₹ per month, $/mo amounts. "unpaid" or "equity_only" for unpaid, equity-only, commission-only, exposure-only, certificate-only, volunteer roles. "unknown" when pay is simply not mentioned (do NOT guess unpaid for funding news or product launches that don't mention pay!). "not unpaid" is NOT unpaid.
4. pay_evidence MUST be copied word-for-word from the text (never invent a quote). Empty string when pay_status is "unknown".
5. funding_days_ago: only when the text itself gives a funding date/recency (e.g. "raised $2M last week" -> 7, "announced yesterday" -> 1). NEVER infer funding recency from a YC batch label (like W22/S25) or a product launch date. If no dated funding event is stated, use null. Also recognize batch-like or relative phrasing only when explicit.
6. decision_makers: ONLY real people explicitly named in the text (founders, co-founders, CEO, CTO, Head of Eng). Copy their exact role wording if stated; if role is not stated for a named person, set role to "unknown" — NEVER guess "founder" without evidence. Never invent names. Empty list if none named.
7. is_genuine: false for engagement bait, repost spam, crypto/web3 token giveaways, MLM/pyramid schemes, fake job offers asking candidates for money, or content with zero startup/product/job substance.
8. is_scam_or_paid_program: BEFORE any outreach email could be written, judge whether this "startup/role" is actually a scam, MLM/pyramid/referral-chain scheme, pay-to-apply scheme, candidate-paid training/course/certificate program disguised as an internship, or gig-bait with unrealistic "earn/write up to 10k per month" / typing-from-phone / daily-task income promises. A legitimate paid internship pays the intern a stipend — it never asks the candidate to pay a registration, training, security deposit, or program fee, and does NOT advertise "earn up to ₹X/month" content-mill gigs. Set is_scam_or_paid_program=true for these and put a verbatim snippet in scam_evidence. Also set pay_status to "unknown" for such bait (an "earn up to" claim is NOT a verified salary/stipend). Normal genuine startups with clear software products and ordinary salaries/stipends must be false.

TEXT:
{text[:6500]}
"""
        out = self.generate_json(prompt, temperature=0.1, max_output_tokens=900)
        if not isinstance(out, dict):
            return self.heuristic_classify(text)
        return self._sanitize_classification(out, text)

    def _sanitize_classification(self, out: dict, text: str) -> dict:
        wm = str(out.get("work_mode", "unclear")).strip().lower()
        wm = wm if wm in _ALLOWED_WORK_MODES else "unclear"
        ps = str(out.get("pay_status", "unknown")).strip().lower()
        ps = ps if ps in _ALLOWED_PAY else "unknown"
        stage = str(out.get("funding_stage", "unknown")).strip().lower()
        stage = stage if stage in _ALLOWED_STAGE else "unknown"
        rie = out.get("remote_india_eligible")
        if isinstance(rie, str):
            rie = True if rie.lower() == "true" else (False if rie.lower() == "false" else None)
        elif rie is not None:
            rie = bool(rie)

        # Ground pay_evidence verbatim in source text — never trust a fabricated quote
        ev = str(out.get("pay_evidence") or "").strip()
        if ps == "paid":
            if not ev or not _in_text(ev, text):
                ev_local = find_paid_evidence(text)
                if ev_local:
                    ev = ev_local
                else:
                    ps, ev = "unknown", ""
        elif ps in ("unpaid", "equity_only"):
            # Unpaid claims must also be real; negations like "not unpaid" cancel them
            local_u = unpaid_reason(text)
            if not local_u and not re.search(r"\b(equity[- ]only|commission[- ]only|exposure[- ]only)\b", text, re.I):
                # Model might have read 'certificate only'; only allow if local text has it
                if "certificate" not in text.lower() and "volunteer" not in text.lower():
                    ps = "unknown"
            if not ev or not _in_text(ev, text):
                ev = ""

        # AI verdict on work_mode and geo is authoritative; local regex only fills missing values (never overrides AI).
        # Local regexes previously forced wm='onsite' or rie=False even after AI categorized the role as WFH/remote.
        if rie is None:
            geo_local = india_geo_local(text)
            if geo_local is not None:
                rie = geo_local

        fda = out.get("funding_days_ago")
        try:
            fda = int(fda) if fda is not None and str(fda).strip() != "" else None
            if fda is not None and (fda < 0 or fda > 3650):
                fda = None
        except (TypeError, ValueError):
            fda = None

        # Ground decision_makers: name must literally appear in text; role never defaults to founder
        dm_clean = []
        raw_dm = out.get("decision_makers") if isinstance(out.get("decision_makers"), list) else []
        for p in raw_dm:
            if not isinstance(p, dict):
                continue
            name = str(p.get("name") or "").strip()
            if not name or len(name) < 3 or not _in_text(name, text):
                continue
            role = str(p.get("role") or "").strip().lower()
            if not role or (role in ("founder", "co-founder", "ceo", "cto") and not _in_text(role, text)):
                role = "unknown"
            if not _in_text(role, text) and role != "unknown":
                role = "unknown"
            parts = [x for x in re.split(r"\s+", name) if x]
            first = parts[0] if parts else ""
            last = parts[-1] if len(parts) > 1 else ""
            dm_clean.append({
                "name": name, "first": first, "last": last,
                "role": role[:60], "evidence": str(p.get("evidence") or "")[:200],
            })

        hard = hard_reject_reason(text)
        if hard:
            ps = "equity_only" if "equity" in hard else "unpaid"

        # Anti-scam / anti-paid-program guard: local deterministic red flags OR Gemini verdict
        local_scam = scam_or_paid_program_reason(text)
        llm_scam = bool(out.get("is_scam_or_paid_program", False))
        scam_flag = bool(local_scam or llm_scam)
        scam_ev = str(out.get("scam_evidence") or "").strip()
        if scam_ev and not _in_text(scam_ev, text):
            scam_ev = ""
        if scam_flag:
            ps, ev = "unknown", ""  # scam 'earn up to 10k' claims are never genuine paid stipend evidence
            scam_ev = scam_ev or (local_scam or "model flagged scam / paid-program red flags")[:160]

        return {
            "is_genuine": False if scam_flag else bool(out.get("is_genuine", True)),
            "confidence": int(out.get("confidence") or 50) if str(out.get("confidence") or 50).lstrip("-").isdigit() else 50,
            "work_mode": wm,
            "remote_india_eligible": rie,
            "pay_status": ps,
            "pay_evidence": ev[:160],
            "is_scam_or_paid_program": scam_flag,
            "scam_evidence": scam_ev[:160],
            "funding_stage": stage,
            "funding_days_ago": fda,
            "decision_makers": dm_clean[:5],
            "role": str(out.get("role") or "").strip()[:120],
            "company": str(out.get("company") or "").strip()[:120],
            "reason": str(out.get("reason") or "")[:240],
            "_heuristic": False,
        }

    def heuristic_classify(self, text: str) -> dict:
        """Deterministic fallback when Gemini key is missing or the API call fails."""
        s = text or ""
        if looks_onsite(s):
            wm = "onsite"
        elif looks_remote(s):
            wm = "remote"
        elif looks_hybrid(s):
            wm = "hybrid"
        else:
            wm = "unclear"
        rie = india_geo_local(s)
        u = unpaid_reason(s)
        eq_only = bool(re.search(r"\bequity[- ]only\b", s, re.I))
        if eq_only:
            ps, ev = "equity_only", "equity only"
        elif u:
            ps, ev = "unpaid", u
        elif looks_paid(s):
            ps, ev = "paid", find_paid_evidence(s)
        else:
            ps, ev = "unknown", ""
        hiring_words = re.search(r"\b(hir(e|ing)|intern|apply|join|opening|position|recruit|funded|raises|seed|series)\b", s, re.I)
        too_spammy = len(s.strip()) < 80 or len(re.findall(r"https?://", s)) > 10
        stage = parse_funding_stage_local(s)
        scam_reason = scam_or_paid_program_reason(s)
        if scam_reason:
            ps, ev = "unknown", ""
        return {
            "is_genuine": (not too_spammy and bool(hiring_words)) and not scam_reason,
            "confidence": 50,
            "work_mode": wm,
            "remote_india_eligible": rie,
            "pay_status": ps,
            "pay_evidence": ev,
            "is_scam_or_paid_program": bool(scam_reason),
            "scam_evidence": scam_reason or "",
            "funding_stage": stage if stage != "unknown" else "unknown",
            "funding_days_ago": None,
            "decision_makers": [],
            "role": "",
            "company": "",
            "reason": "heuristic fallback (Gemini unavailable/unparseable)",
            "_heuristic": True,
        }

    def extract_people(self, page_text: str) -> list[dict]:
        prompt = (
            "Extract named founders, co-founders, C-level executives, Head of Engineering, AND any named "
            "HR / recruiter / talent / people-ops contact from the text below.\n"
            "Return strict JSON: {\"people\": [{\"first\": \"...\", \"last\": \"...\", \"role\": \"exact role from text or 'unknown'\"}]}.\n"
            "Only real people explicitly named in the text. If none, return {\"people\": []}. Never invent names or titles.\n"
            "Include an HR / recruiter / talent person when one is named (their role must say so). Max 4 people.\n\n"
            f"TEXT:\n{page_text[:3500]}"
        )
        out = self.generate_json(prompt, temperature=0.1, max_output_tokens=400)
        people = (out or {}).get("people", []) if isinstance(out, dict) else []
        good = []
        for p in people if isinstance(people, list) else []:
            first = str(p.get("first", "")).strip()
            last = str(p.get("last", "")).strip()
            role = str(p.get("role") or "unknown").strip().lower()[:40] or "unknown"
            if not last:
                continue
            # Both first and last name must literally appear in the source text (anti-hallucination)
            if not (re.search(rf"\b{re.escape(first)}\b", page_text, re.I) and re.search(rf"\b{re.escape(last)}\b", page_text, re.I)):
                continue
            if re.match(r"^[A-Za-z][A-Za-z'\-]{1,30}$", first) and re.match(r"^[A-Za-z][A-Za-z'\-]{1,30}$", last):
                good.append({"first": first, "last": last, "role": role})
        return good[:4]

    def classify_post(self, text: str) -> dict | None:
        """Compatibility wrapper around the unified classification schema."""
        out = self.classify_lead(text, lane="paste", source="paste")
        if out is None:
            return None
        return {
            "is_genuine_job_post": bool(out["is_genuine"]),
            "remote": out["work_mode"] == "remote",
            "mentions_paid_or_stipend": out["pay_status"] == "paid",
            "unpaid_or_volunteer": out["pay_status"] in ("unpaid", "equity_only"),
            "role": out.get("role", ""),
            "company": out.get("company", ""),
            "confidence": out.get("confidence", 50),
            "reason": out.get("reason", ""),
        }

    @staticmethod
    def _offpeak_gate_configured() -> bool:
        """True only when the user declared an off-peak window via DEEPSEEK_OFFPEAK_UTC (e.g. "0-7" = 00:00-07:00
        UTC; wrap ranges like "22-6" allowed). Gating is entirely opt-in."""
        return bool((os.environ.get("DEEPSEEK_OFFPEAK_UTC", "") or "").strip())

    @staticmethod
    def _deepseek_offpeak_active() -> bool:
        """True when now (UTC) falls inside the declared DEEPSEEK_OFFPEAK_UTC window."""
        rng = (os.environ.get("DEEPSEEK_OFFPEAK_UTC", "") or "").strip()
        m = re.match(r"^([01]?\d|2[0-3])\s*-\s*([01]?\d|2[0-3])$", rng)
        if not m:
            log.warning("DEEPSEEK_OFFPEAK_UTC %r is not a valid 'H-H' range; off-peak treated as always-on", rng)
            return True
        start, end = int(m.group(1)), int(m.group(2))
        hour = int(time.strftime("%H", time.gmtime()))
        if start <= end:
            return start <= hour < end
        return hour >= start or hour < end

    def draft_email(self, prompt: str, task: str = "draft") -> dict | None:
        out = self.generate_json(prompt, temperature=0.4, max_output_tokens=3200, task=task)
        if not isinstance(out, dict):
            return None
        out["fit"] = str(out.get("fit", "skip")).lower().strip()
        out["subject"] = re.sub(r"\s+", " ", str(out.get("subject", "")).replace("\n", " ")).strip()[:70]
        out["body"] = str(out.get("body", "")).strip()
        out["matched_project"] = str(out.get("matched_project", "")).strip()
        out["resume_track"] = str(out.get("resume_track", "ai")).lower().strip()
        out["one_line_hook"] = str(out.get("one_line_hook", "")).strip()
        out["attach_resume"] = bool(out.get("attach_resume", False))
        out["personalization_evidence"] = str(out.get("personalization_evidence", "")).strip()[:400]
        out["apply_deadline"] = str(out.get("apply_deadline", out.get("deadline", "")) or "").strip()[:120]
        for k in ("linkedin_comment", "linkedin_dm", "linkedin_connect_note"):
            out[k] = str(out.get(k, "") or "").strip()
        return out

    def draft_followup(self, prompt: str) -> dict | None:
        out = self.generate_json(prompt, temperature=0.4, max_output_tokens=1200, task="draft")
        if not isinstance(out, dict):
            return None
        out["subject"] = str(out.get("subject", "")).strip()[:70]
        out["body"] = str(out.get("body", "")).strip()
        return out
