from jobautomation import gemini as gmod
from jobautomation import textutil as T
from jobautomation.models import Lead
from jobautomation.pipeline import policy_violations
from jobautomation.prompts import build_draft_prompt


def test_scam_local_patterns_hit():
    assert T.scam_or_paid_program_reason("You can write up to 10k per month working from your phone")
    assert T.scam_or_paid_program_reason("Pay a registration fee of ₹499 to apply for this internship")
    assert T.scam_or_paid_program_reason("Refundable security deposit required before onboarding")
    assert T.scam_or_paid_program_reason("Join our multi-level marketing plan and refer 5 people to earn")
    assert T.scam_or_paid_program_reason("Typing job earn $200 per day from home")


def test_scam_masks_avoid_false_positives():
    assert T.scam_or_paid_program_reason("Free to apply — we never charge a registration fee. Paid stipend ₹25,000/month.") is None
    # 'paid internship program' (employer pays intern) is NOT the same as a mandatory candidate-paid training program
    assert T.scam_or_paid_program_reason("We offer a paid internship program with a monthly stipend of $1500.") is None
    assert T.scam_or_paid_program_reason("Acme builds referral software APIs for SaaS companies; backend intern role.") is None


def test_gemini_classify_prompt_and_sanitize_scam(settings, monkeypatch):
    captured = {}

    def fake_gen(self, prompt, **kw):
        captured["prompt"] = prompt
        return {"is_genuine": True, "confidence": 80, "work_mode": "remote",
                "remote_india_eligible": True, "pay_status": "paid",
                "pay_evidence": "write up to ₹10,000 per month",
                "is_scam_or_paid_program": True, "scam_evidence": "write up to ₹10,000 per month",
                "funding_stage": "unknown", "funding_days_ago": None, "decision_makers": []}

    monkeypatch.setattr(gmod.GeminiClient, "generate_json", fake_gen)
    g = gmod.GeminiClient(settings)
    text = "Remote opportunity: write up to ₹10,000 per month with our paid program. Apply now!"
    out = g.classify_lead(text)
    assert "is_scam_or_paid_program" in captured["prompt"]
    assert "10k" in captured["prompt"]
    assert out["is_scam_or_paid_program"] is True
    assert out["pay_status"] == "unknown" and out["pay_evidence"] == ""
    assert out["is_genuine"] is False


def test_policy_violations_blocks_gemini_flagged_scam(settings):
    lead = Lead(company="Sketchy", domain="sketchy.ai",
                raw_text="Remote internship with amazing earning potential in a startup program.",
                classification_json='{"is_scam_or_paid_program": true}', work_mode="remote", remote=True)
    reasons = policy_violations(lead, settings)
    assert any("scam" in r for r in reasons)


def test_draft_prompt_contains_mandatory_scam_check():
    lead = Lead(company="Acme", domain="acme.ai", contact_email="ada@acme.ai")
    prompt = build_draft_prompt(lead, {"resume_facts": "facts", "templates": "t", "routing_rules": "r"})
    assert "PRE-DRAFT LEGITIMACY CHECK" in prompt
    assert "write up to 10k per month" in prompt
    assert 'fit: "skip"' in prompt
