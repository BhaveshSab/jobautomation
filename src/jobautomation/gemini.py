"""Gemini free-tier client (REST, no SDK needed). Paced, retrying, JSON-mode."""
from __future__ import annotations

import json
import logging
import re
import time

from . import http

log = logging.getLogger("jobauto.gemini")
API_ROOT = "https://generativelanguage.googleapis.com/v1beta/models"

BANNED_PHRASES = [
    "hope this email finds", "hope you're doing well", "i'm passionate", "passionate about",
    "dynamic team", "fast-paced environment", "hit the ground running", "synergy",
    "congrats on the funding", "congrats on your funding", "i was amazed", "leverage my",
]

_JSON_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.I | re.M)


def parse_json_loose(text: str) -> dict | None:
    if not text:
        return None
    cleaned = _JSON_FENCE.sub("", str(text)).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", cleaned, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                return None
    return None


def contains_banned_phrase(body: str) -> str | None:
    t = (body or "").lower()
    for p in BANNED_PHRASES:
        if p in t:
            return p
    return None


def has_placeholder(body: str) -> bool:
    b = body or ""
    return bool(re.search(r"\[(insert|your|company|name|link|product)", b, re.I)) or bool(re.search(r"\{[A-Za-z_ ]{2,}\}", b))


class GeminiClient:
    def __init__(self, settings):
        self.api_key = settings.gemini_api_key
        self.model = settings.gemini_model or "gemini-2.5-flash"
        self.min_interval = 4.0  # stay under free-tier RPM; configurable via GEMINI_MIN_INTERVAL_SECONDS
        try:
            import os
            self.min_interval = float(os.environ.get("GEMINI_MIN_INTERVAL_SECONDS", "4"))
        except ValueError:
            pass
        self._last_call = 0.0

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def _pace(self):
        wait = self.min_interval - (time.time() - self._last_call)
        if wait > 0:
            time.sleep(wait)

    def generate_json(self, prompt: str, *, temperature: float = 0.35, max_output_tokens: int = 1200) -> dict | None:
        if not self.available:
            log.warning("GEMINI_API_KEY not set — skipping LLM call")
            return None
        url = f"{API_ROOT}/{self.model}:generateContent"
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": temperature,
                "maxOutputTokens": max_output_tokens,
                "responseMimeType": "application/json",
            },
        }
        for attempt in range(3):
            self._pace()
            try:
                r = http.post(url, json=payload, headers={"x-goog-api-key": self.api_key}, timeout=60)
                self._last_call = time.time()
                if r.status_code == 429 or r.status_code >= 500:
                    log.warning("gemini HTTP %s (attempt %d) — backing off", r.status_code, attempt + 1)
                    time.sleep(2 ** (attempt + 1))
                    continue
                if r.status_code != 200:
                    log.warning("gemini HTTP %s: %s", r.status_code, r.text[:300])
                    return None
                data = r.json()
                text = (((data.get("candidates") or [{}])[0].get("content") or {}).get("parts") or [{}])[0].get("text", "")
                return parse_json_loose(text)
            except Exception as e:  # noqa: BLE001
                log.warning("gemini call failed (attempt %d): %s", attempt + 1, e)
                time.sleep(2 ** attempt)
        return None

    def extract_people(self, page_text: str) -> list[dict]:
        prompt = (
            "Extract the founder(s) / C-level / Head of Engineering of the company described in the text below.\n"
            "Return strict JSON: {\"people\": [{\"first\": \"...\", \"last\": \"...\", \"role\": \"founder|ceo|cto|head of engineering|engineering|other\"}]}.\n"
            "Only real people explicitly named. If none, return {\"people\": []}. Never invent names.\n\n"
            f"TEXT:\n{page_text[:3500]}"
        )
        out = self.generate_json(prompt, temperature=0.1, max_output_tokens=400)
        people = (out or {}).get("people", []) if isinstance(out, dict) else []
        good = []
        for p in people if isinstance(people, list) else []:
            first = str(p.get("first", "")).strip()
            last = str(p.get("last", "")).strip()
            if first and last and re.match(r"^[A-Za-z][A-Za-z'\-]{1,30}$", first) and re.match(r"^[A-Za-z][A-Za-z'\-]{1,30}$", last):
                good.append({"first": first, "last": last, "role": str(p.get("role", "founder")).lower()[:40]})
        return good[:3]

    def classify_post(self, text: str) -> dict | None:
        prompt = (
            "You classify social posts for cold outreach quality control. Text below is from LinkedIn/Wellfound.\n"
            "Return strict JSON with keys:\n"
            '{"is_genuine_job_post": true|false, "remote": true|false, "mentions_paid_or_stipend": true|false, '
            '"unpaid_or_volunteer": true|false, "role": "...", "company": "...", "confidence": 0-100, "reason": "one line"}\n'
            "is_genuine_job_post=false for: engagement bait, repost spam, crypto scams, MLM, vague 'we are hiring' with no detail, exaggerated inflated offers, AI-generated template spam.\n"
            "unpaid_or_volunteer=true if pay is unstated AND the post implies free work; mentions_paid_or_stipend=true only if pay/stipend/salary is explicitly stated.\n\n"
            f"TEXT:\n{text[:3500]}"
        )
        return self.generate_json(prompt, temperature=0.1, max_output_tokens=400)

    def draft_email(self, prompt: str) -> dict | None:
        out = self.generate_json(prompt, temperature=0.4, max_output_tokens=1100)
        if not isinstance(out, dict):
            return None
        out["fit"] = str(out.get("fit", "skip")).lower().strip()
        out["subject"] = re.sub(r"\s+", " ", str(out.get("subject", "")).replace("\n", " ")).strip()[:70]
        out["body"] = str(out.get("body", "")).strip()
        out["matched_project"] = str(out.get("matched_project", "")).strip()
        out["resume_track"] = str(out.get("resume_track", "ai")).lower().strip()
        out["one_line_hook"] = str(out.get("one_line_hook", "")).strip()
        return out

    def draft_followup(self, prompt: str) -> dict | None:
        out = self.generate_json(prompt, temperature=0.4, max_output_tokens=400)
        if not isinstance(out, dict):
            return None
        out["subject"] = str(out.get("subject", "")).strip()[:70]
        out["body"] = str(out.get("body", "")).strip()
        return out
