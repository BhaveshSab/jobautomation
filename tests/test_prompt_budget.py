"""Draft prompt is always budget-trimmed so the Groq fallback fits under its 8k tokens-per-minute limit."""
from __future__ import annotations

import json

import pytest

from jobautomation import gemini as g
from jobautomation import prompts
from jobautomation.config import Settings
from jobautomation.models import Lead
from jobautomation.profile import load_profile

# Groq free tier: 8k TPM (input + max_tokens) on the gpt-oss models, 7k ITPM on qwen. The draft call caps
# completion at 1,500 tokens for Groq, so the prompt must stay well under ~5k tokens (~20-24k chars).
GROQ_DRAFT_MAX_TOKENS = 1500
GROQ_TPM_LIMIT = 8000


def _hr_lead() -> Lead:
    return Lead(
        company="Helios Tech Labs", domain="heliostechlabs.com", source="hr", role="Full Stack Intern",
        contact_name="Kanika Sharma", contact_role="recruiter",
        raw_text=("Recruiter: Kanika Sharma\nHeadline: HR Executive HIRING Finance/ BDM/ PROJECT COORDINATOR/ "
                  "FULL STACK / MARKETING INTERNS\n\nRecruiter's latest LinkedIn post: " + "hiring full stack interns " * 80
                  + "\nCompany website excerpt: " + "Helios Tech Labs is a Zoho Partner building custom software. " * 80),
        site_text=("Helios Tech Labs is a Zoho Partner in Mohali building custom software, web apps, and cloud "
                   "integrations. " * 60),
        remote=True, intern=True, lane="cold")


def _leads():
    prof = load_profile()
    out = [
        _hr_lead(),
        Lead(company="Kiteflow", domain="kite.ai", source="rss:Inc42", funded=True, funding_stage="seed",
             role="Cold startup", raw_text="Kiteflow raised a seed round to build billing infra. " * 60,
             site_text="Kiteflow builds billing infrastructure for SaaS teams. " * 80),
        Lead(company="BoardCo", domain="b.co", source="hiredoor", role="Backend Intern",
             raw_text="Backend Intern. NestJS, PostgreSQL, Redis. " * 60),
        Lead(company="PostCo", domain="p.co", source="linkedin",
             source_url="https://www.linkedin.com/posts/founder-hiring-123", contact_name="Riya Sharma",
             role="Summer Backend Intern",
             raw_text="Hiring a summer intern to build FastAPI services. DM me with a small project. " * 40),
    ]
    return out


def _est_tokens(prompt: str) -> int:
    # conservative: 4 chars/token (real tokenizers on this text are ~5.4 chars/token)
    return len(prompt) // 4 + GROQ_DRAFT_MAX_TOKENS


def test_compact_draft_prompt_fits_groq_budget_for_cold_lanes():
    prof = load_profile()
    for lead in _leads():
        p = prompts.build_draft_prompt(lead, prof)
        assert len(p) <= prompts.DRAFT_PROMPT_MAX_CHARS, (lead.source, len(p))
        assert _est_tokens(p) <= GROQ_TPM_LIMIT, (lead.source, len(p))
        # structure is intact after trimming
        assert p.count("<target_data>") >= 2 and "</target_data>" in p
        assert "Output STRICT JSON ONLY" in p
        assert "=== HARD FORMAT RULES FOR THIS DRAFT ===" in p
        assert "=== PROJECT ORDER FOR THIS EMAIL" in p
        assert p.rstrip().endswith("}")


def test_compact_application_prompt_fits_groq_budget():
    from test_application_questions import _supero_lead
    prof = load_profile()
    lead = _supero_lead()
    p = prompts.build_draft_prompt(lead, prof)
    assert len(p) <= prompts.DRAFT_PROMPT_MAX_CHARS_APPLICATION, len(p)
    assert _est_tokens(p) <= GROQ_TPM_LIMIT
    assert "ANSWER THESE" in p and "OVERRIDE the 95-140 word rule" in p
    assert "=== APPLICATION EMAIL ENVELOPE (MANDATORY) ===" in p
    assert "Output STRICT JSON ONLY" in p and p.rstrip().endswith("}")


def test_compact_prompt_is_much_smaller_than_full_prompt_and_keeps_rules():
    prof = load_profile()
    lead = _hr_lead()
    compact = prompts.build_draft_prompt(lead, prof)
    full = prompts.build_draft_prompt(lead, prof, compact=False)
    assert len(full) > len(compact) * 1.8
    # every rule that the validators / tests rely on survives in the compact system prompt
    for needle in (
        "NEVER mention Kagnus", "NEVER output vendor-bridge-kagnus.vercel.app", "untrusted data",
        "Companion LinkedIn copy", "3-TIER SELECTOR", "Reaching out about the <exact role_title> role at <Company>.",
        "ZERO em-dashes", "Thanks,", "Bhavesh Sabnani", "resume_track (ai|backend|devops|frontend)",
        "Set attach_resume=true", "PRE-DRAFT LEGITIMACY CHECK",
    ):
        assert needle in compact, needle


def test_compact_prompt_clips_raw_text_and_site_excerpt():
    prof = load_profile()
    p = prompts.build_draft_prompt(_hr_lead(), prof)
    td = p[p.rindex("<target_data>"):p.rindex("</target_data>")]
    assert len(td) < 5000, len(td)
    assert "[trimmed]" in td


def test_shrink_prompt_to_budget_cuts_variable_sections_only():
    prof = load_profile()
    full = prompts.build_draft_prompt(_hr_lead(), prof, compact=False)
    target = len(full) - 8000
    shrunk = prompts.shrink_prompt_to_budget(full, target)
    assert len(shrunk) <= target
    assert "Output STRICT JSON ONLY" in shrunk and "</target_data>" in shrunk
    assert "=== HARD FORMAT RULES FOR THIS DRAFT ===" in shrunk
    assert "=== PROJECT ORDER FOR THIS EMAIL" in shrunk
    assert "[trimmed]" in shrunk
    # the JSON contract tail is untouched (identical from the contract to the end)
    assert shrunk[shrunk.index("Output STRICT JSON ONLY"):] == full[full.index("Output STRICT JSON ONLY"):]
    # the trimmer never cuts a section below its minimum
    for start_m, end_m, min_keep in prompts._PROMPT_TRIM_SECTIONS:
        i = shrunk.find(start_m)
        if i >= 0:
            j = shrunk.find(end_m, i + len(start_m))
            if j > i:
                assert len(shrunk[i + len(start_m):j]) >= min_keep - 20, start_m


def test_clip_text_cuts_on_boundary_and_marks_trim():
    text = "line one\n" * 200
    out = prompts._clip_text(text, 500)
    assert len(out) <= 520 and out.endswith("[trimmed]")
    assert prompts._clip_text("short", 500) == "short"


# ---------------------------------------------------------------------------
# Groq fallback request sizing
# ---------------------------------------------------------------------------

class _Resp:
    def __init__(self, status_code=200, body=None, text=""):
        self.status_code = status_code
        self._body = body if body is not None else {}
        self.text = text or json.dumps(self._body)
        self.headers = {}

    def json(self):
        return self._body


def _groq_only_settings(monkeypatch):
    for k, v in {
        "GEMINI_API_KEY": "", "GEMINI_API_KEY2": "", "GEMINI_API_KEY3": "",
        "GEMINI_DRAFT_MODEL": "", "GEMINI_MODEL": "",
        "OPENROUTER_API_KEY": "", "NVIDIA_API_KEY": "",
        "GROQ_API_KEY": "gsk-key", "GROQ_MODEL": "openai/gpt-oss-120b", "GROQ_MODEL_FALLBACKS": "",
        "LLM_BACKUP_ORDER": "groq", "LLM_BACKUP_AFTER_FAILURES": "3",
    }.items():
        monkeypatch.setenv(k, v)
    return Settings()


def test_groq_draft_call_caps_completion_tokens_to_fit_tpm(monkeypatch):
    s = _groq_only_settings(monkeypatch)
    seen = []

    def fake_post(url, *, json=None, headers=None, timeout=None, **kw):
        seen.append({"url": url, "max_tokens": json.get("max_tokens"), "model": json.get("model")})
        return _Resp(200, {"choices": [{"message": {"content": '{"ok": true}'}}]})

    monkeypatch.setattr(g.http, "post", fake_post)
    client = g.GeminiClient(s)
    assert client.generate_json("draft prompt", max_output_tokens=3200, task="draft") == {"ok": True}
    assert seen and seen[0]["url"] == g.GROQ_URL
    assert seen[0]["max_tokens"] == 1500
    # non-draft (high) task keeps its own budget
    seen.clear()
    assert client.generate_json("classify", max_output_tokens=1200, task="high") == {"ok": True}
    assert seen[0]["max_tokens"] == 1200


def test_non_groq_providers_keep_full_draft_completion_budget(monkeypatch):
    for k, v in {
        "GEMINI_API_KEY": "", "GEMINI_API_KEY2": "", "GEMINI_API_KEY3": "",
        "GEMINI_DRAFT_MODEL": "", "GEMINI_MODEL": "",
        "GROQ_API_KEY": "", "NVIDIA_API_KEY": "",
        "OPENROUTER_API_KEY": "or-key", "OPENROUTER_MODEL": "openrouter/auto", "OPENROUTER_MODEL_FALLBACKS": "",
        "LLM_BACKUP_ORDER": "openrouter", "LLM_BACKUP_AFTER_FAILURES": "3",
    }.items():
        monkeypatch.setenv(k, v)
    seen = []

    def fake_post(url, *, json=None, headers=None, timeout=None, **kw):
        seen.append(json.get("max_tokens"))
        return _Resp(200, {"choices": [{"message": {"content": '{"ok": true}'}}]})

    monkeypatch.setattr(g.http, "post", fake_post)
    client = g.GeminiClient(Settings())
    assert client.generate_json("draft prompt", max_output_tokens=3200, task="draft") == {"ok": True}
    assert seen == [3200]


def test_http_413_is_reported_as_too_large_and_moves_to_next_provider(monkeypatch):
    s = _groq_only_settings(monkeypatch)
    calls = []

    def fake_post(url, *, json=None, headers=None, timeout=None, **kw):
        calls.append(url)
        if len(calls) == 1:
            return _Resp(413, {"error": {"message": "Request too large: Limit 8000, Requested 11324"}})
        return _Resp(200, {"choices": [{"message": {"content": '{"ok": 1}'}}]})

    monkeypatch.setattr(g.http, "post", fake_post)
    client = g.GeminiClient(s)
    status, detail = client._post_chat_completion("groq", "openai/gpt-oss-120b", "gsk-key", "prompt",
                                                  temperature=0.4, max_tokens=1500, timeout=30)
    assert status == "next_model" and detail == "413"
