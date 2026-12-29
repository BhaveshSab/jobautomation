"""Unit tests for the autofill package — no browser required."""
from __future__ import annotations

import json

import pytest

from jobautomation.autofill import env as afenv, guard, landing, qa_writer
from jobautomation.autofill.mapper import FieldAction, _pass1_structured, _pass2_run, map_perception
from jobautomation.autofill.perceiver import Field, Perception, _group_native_inputs
from jobautomation.autofill.verifier import _correction_attempts
from jobautomation.autofill import telegram_cards, worker
from jobautomation.autofill.browser_use_fallback import FallbackRefused, run_agent_fallback
from jobautomation.db import Database


# ---------------- hermetic profile ----------------

PROFILE = {
    "candidate": "Bhavesh Sabnani — B.Tech Electrical Engineering, PEC Chandigarh (3rd year). GitHub: https://github.com/BhaveshSab · Portfolio: https://bhaveshsabnani.tech",
    "resume_facts": "VendorBridge: Node.js/Express 5 + React 19 + PostgreSQL/Prisma ERP, row-locked append-only double-entry ledger, signed Stripe webhooks, 692 automated checks. "
                    "AssetFlow: NestJS + PostgreSQL, Terraform on AWS EC2, 451 tests, 14 s row-verified S3 restore. "
                    "AuditLens: FastAPI, MCP read-only tools, pgvector RAG with verbatim citations. "
                    "CueBolt: TypeScript computer-use agent, concurrent async agent loops, intent/UI fencing, 3 queued clicks fenced mid-stream, 0 stray clicks, 929 ms p95 time-to-first-command. "
                    "Oracle Agentic AI Foundations Associate (95%). Redis Associate Developer (JS). 250+ LeetCode (C++).",
    "autofill": {
        "identity": {"full_name": "Bhavesh Sabnani", "first_name": "Bhavesh", "last_name": "Sabnani",
                     "email": "intern@bhaveshsabnani.tech", "phone": "+91 98765 43210",
                     "city": "Chandigarh", "state": "Chandigarh", "country": "India", "pincode": "",
                     "linkedin_url": "", "github_url": "https://github.com/BhaveshSab",
                     "portfolio_url": "https://bhaveshsabnani.tech"},
        "education": {"university": "Punjab Engineering College (PEC), Chandigarh", "degree": "B.Tech",
                      "major": "Electrical Engineering", "graduation_year": 2028,
                      "current_year": "3rd year", "gpa": None},
        "links_and_assets": {"resume_pdf": "", "project_links": ["https://bhaveshsabnani.tech"]},
        "work_preferences": {"remote_preference": "Remote only", "availability": "Remote intern",
                             "timezone": "Asia/Kolkata / UTC+05:30",
                             "compensation_expectation": None,
                             "work_authorization": "India (citizen)",
                             "sponsorship_needed": None,
                             "relocation_willingness": "No (remote only)"},
        "sensitive_eeo": {"gender": None, "ethnicity": None, "disability": None, "veteran_status": None},
        "certifications": ["Oracle Agentic AI Foundations Associate (95%)", "Redis Associate Developer (JS)"],
        "project_proof_bank": {
            "AssetFlow": {"name": "AssetFlow", "url": "https://bhaveshsabnani.tech/assetflow",
                          "domains": ["backend", "devops"], "stack": ["NestJS", "PostgreSQL", "Terraform", "AWS EC2", "S3"],
                          "problem": "recoverability", "key_mechanism": "Terraform on AWS EC2 + row-verified S3 restore",
                          "tradeoff_or_challenge": "row-verified restores", "verified_metrics": ["451 tests", "14 s row-verified S3 restore"],
                          "allowed_claims": ["451 automated tests", "14 s row-verified S3 restore", "Terraform on AWS EC2"]},
            "VendorBridge": {"name": "VendorBridge", "url": "https://bhaveshsabnani.tech",
                             "domains": ["backend", "fintech"], "stack": ["Node.js", "Express 5", "React 19", "PostgreSQL", "Prisma", "Stripe"],
                             "problem": "ledger integrity", "key_mechanism": "row-locked append-only double-entry ledger, signed Stripe webhooks",
                             "tradeoff_or_challenge": "locks over optimistic balances", "verified_metrics": ["692 automated checks"],
                             "allowed_claims": ["row-locked append-only double-entry ledger", "692 automated checks", "signed Stripe webhooks"]},
            "AuditLens": {"name": "AuditLens", "url": "https://github.com/BhaveshSab/auditlens",
                          "domains": ["genai", "rag", "mcp"], "stack": ["FastAPI", "Python", "PostgreSQL", "pgvector", "MCP"],
                          "problem": "grounded audit answers", "key_mechanism": "MCP read-only tools + pgvector RAG with verbatim citations",
                          "tradeoff_or_challenge": "precision over recall", "verified_metrics": [],
                          "allowed_claims": ["MCP read-only tools", "pgvector RAG with verbatim citations"]},
            "CueBolt": {"name": "CueBolt", "url": "https://github.com/BhaveshSab/cuebolt",
                        "domains": ["genai", "agents"], "stack": ["TypeScript", "LLM tool use"],
                        "problem": "fence mid-stream actions", "key_mechanism": "concurrent async agent loops + intent/UI fencing",
                        "tradeoff_or_challenge": "fence stale actions on intent shift",
                        "verified_metrics": ["929 ms p95 time-to-first-command", "3 queued clicks fenced mid-stream", "0 stray clicks"],
                        "allowed_claims": ["intent/UI fencing", "929 ms p95 time-to-first-command", "3 queued clicks fenced"]},
        },
        "custom_qa_rules": {"truth_rules": ["GenAI-only"], "allow_traditional_ml": False, "mention_prior_employers": False,
                            "voice_rules": ["zero em-dashes"]},
    },
}

FACTS = qa_writer.load_facts(PROFILE)
JD = "We are a fintech team running PostgreSQL ledgers, Stripe webhooks, Next.js frontends and RAG pipelines for support."


def make_field(ja_id="ja-0001", label="", type="input", *, tag="input", role="", options=None,
               required=False, rows=None, maxlength=None, name="", placeholder=""):
    return Field(ja_id=ja_id, frame_url="https://boards.example.com/apply", in_shadow_dom=False,
                 tag=tag, type=type, role=role, label=label, placeholder=placeholder,
                 required=required, options=options or [], rows=rows, maxlength=maxlength, name=name)


class FakeGemini:
    available = True

    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.prompts = []

    def generate_json(self, prompt, **kwargs):
        self.prompts.append(prompt)
        if self.responses:
            return self.responses.pop(0)
        if "FIELDS TO MAP" in prompt:
            return []
        return {"answer": "", "needs_human": True, "reason": "canary default"}


# ---------------- submit-guard classifier (unit) ----------------

@pytest.mark.parametrize("text,expected", [
    ("Submit", "final_submit"), ("Submit Application", "final_submit"),
    ("Send Application", "final_submit"), ("Complete Application", "final_submit"),
    ("Confirm", "final_submit"), ("Finish", "final_submit"), ("Final Submit", "final_submit"),
    ("Save & Submit", "final_submit"), ("Save and Submit", "final_submit"),
    ("Post Application", "final_submit"), ("Apply Now", "final_submit"), ("Apply", "final_submit"),
    ("Apply Manually", "final_submit"),                       # in-form apply is always blocked
    ("Next", "safe_nav"), ("Continue", "safe_nav"), ("Save & Continue", "safe_nav"),
    ("Proceed", "safe_nav"), ("Step 2", "safe_nav"), ("Back", "safe_nav"),
    ("Close", "other"), ("Learn more", "other"), ("", "other"),
])
def test_classify_button_text(text, expected):
    assert guard.classify_button(text, in_form=True, mode="form") == expected


def test_classify_unlabeled_submit_is_final_submit():
    assert guard.classify_button("", button_type="submit", in_form=True) == "final_submit"
    assert guard.classify_button("", button_type="button", in_form=True) == "other"


def test_formaction_always_final():
    assert guard.classify_button("Continue", formaction="/post-apply", in_form=True) == "final_submit"


def test_landing_mode_still_blocks_untagged_apply_but_classifier_is_conservative():
    # classifier never whitelists; vetting happens via data-ja-landing-ok in the JS guard
    assert guard.classify_button("Apply Now", in_form=False, mode="landing") == "final_submit"


def test_set_guard_mode_script_validation():
    assert "landing" in guard.set_guard_mode_script("landing")
    with pytest.raises(ValueError):
        guard.set_guard_mode_script("yolo")


# ---------------- landing: job tokens ----------------

@pytest.mark.parametrize("url,expected", [
    ("https://wd1.myworkdayjobs.com/en-US/boeing/job/Some-Title_R-2639579?source=x", "2639579"),
    ("https://wd5.myworkdayjobs.com/External/job/Other_Title_R2639579", "2639579"),
    ("https://boards.greenhouse.io/acme/jobs/1234567890?gh_jid=1234567890", "1234567890"),
    ("https://jobs.lever.co/acme/abc12345-1234-1234-1234-1234567890ab", "abc12345-1234-1234-1234-1234567890ab"),
    ("https://jobs.smartrecruiters.com/acme/744000123456789", "744000123456789"),
    ("https://example.com/posting/88998877", "88998877"),
    ("https://internship.aicte-india.org/internships/1-INTERNSHIP_17969012876b1a89a71a92a", "17969012876"),
])
def test_extract_job_tokens(url, expected):
    toks = landing.extract_job_tokens(url)
    assert toks and toks[0] == expected, toks


def test_domain_of_strips_www():
    assert landing.domain_of("https://www.example.com/jobs/1") == "example.com"


# ---------------- qa_writer lint (spec a–g) ----------------

def test_lint_catches_cliches_and_emdash():
    problems = qa_writer.lint(
        "I am passionate about this role, and I leverage our seamless platform — delve into it.",
        facts=FACTS, jd_excerpt=JD, tier=("cover", 0, 200))
    joined = " | ".join(problems)
    assert "em-dash" in joined
    for bad in ("passionate", "leverage", "seamless", "delve"):
        assert bad in joined


def test_lint_catches_throat_clearing_opener():
    problems = qa_writer.lint(
        "I am writing to you because this role is a great match for my background in ledger systems.",
        facts=FACTS, jd_excerpt=JD, tier=("standard", 0, 130))
    assert any("opener" in p for p in problems)


def test_lint_catches_unverified_numbers_but_accepts_verified():
    bad = qa_writer.lint("I improved throughput by 87% across the board.",
                         facts=FACTS, jd_excerpt=JD, tier=("standard", 0, 130))
    assert any("87" in p for p in bad)
    good = qa_writer.lint("I shipped 692 automated checks around the ledger.",
                          facts=FACTS, jd_excerpt=JD, tier=("standard", 0, 130))
    assert not any("692" in p for p in good)


def test_lint_catches_traditional_ml_claims():
    problems = qa_writer.lint(
        "I trained XGBoost models on production data and fine-tuned a transformer.",
        facts=FACTS, jd_excerpt=JD, tier=("standard", 0, 130))
    assert any("traditional-ML" in p for p in problems)


def test_shorten_sentences_respects_hard_cap_and_keeps_sentence_boundaries():
    text = ("VendorBridge forced me to care about ledger invariants. "
            "Every balance read under concurrency corrupted totals until I switched to row locks. "
            "The fix was append-only postings plus signed webhook settlement with idempotent handlers. "
            "I then wrapped everything in 692 automated checks so regressions fail loudly. "
            "That loop of invariant, enforcement and proof is why I want this role.")
    out = qa_writer._shorten_sentences(text, 30)
    assert qa_writer.word_count(out) <= 30
    assert out.rstrip()[-1] in ".!?"          # never mid-sentence truncation
    assert "ledger invariants" in out          # keeps the hook sentence


def test_cross_field_repeat_project_flagged():
    ctx = qa_writer.FormContext(used_projects=["VendorBridge"])
    problems = qa_writer.lint(
        "VendorBridge uses row locks. I also like building durable systems for real money movement.",
        facts=FACTS, jd_excerpt=JD, tier=("standard", 0, 130), ctx=ctx)
    assert any("repeat lead project" in p for p in problems)


def test_truth_failure_after_rewrite_blanks_answer():
    gemini = FakeGemini(responses=[
        {"answer": "I improved ledger throughput by 87% and 173% checks.", "needs_human": False},
        {"answer": "I improved ledger throughput by 87% and 173% checks.", "needs_human": False},
    ])
    res = qa_writer.write_answer(gemini, "What is your greatest achievement?",
                                 facts=FACTS, jd_excerpt=JD, ctx=qa_writer.FormContext(),
                                 maxlength=800, rows=4)
    assert res["needs_human"] is True
    assert res["text"] == ""
    assert any("unverified" in w for w in res["warnings"])


def test_undocumented_anecdote_needs_human():
    gemini = FakeGemini(responses=[
        {"answer": "", "needs_human": True, "reason": "conflict with manager is not documented in the profile"},
    ])
    res = qa_writer.write_answer(gemini, "Describe a conflict with your manager.",
                                 facts=FACTS, jd_excerpt=JD, ctx=qa_writer.FormContext(),
                                 maxlength=800, rows=4)
    assert res["needs_human"] is True
    assert res["text"] == ""


def test_banned_word_lint_feeds_single_rewrite():
    gemini = FakeGemini(responses=[
        {"answer": "I am passionate about ledgers and leverage them.", "needs_human": False},
        {"answer": "VendorBridge pairs row-locked postings with 692 automated checks. That loop of invariant, enforcement and proof keeps money movement honest.",
         "needs_human": False},
    ])
    res = qa_writer.write_answer(gemini, "Why are you a good fit?",
                                 facts=FACTS, jd_excerpt=JD, ctx=qa_writer.FormContext(),
                                 maxlength=800, rows=4)
    assert len(gemini.prompts) == 2          # one draft + ONE targeted rewrite, never more
    assert res["needs_human"] is False
    assert "passionate" not in res["text"].lower()


# ---------------- mapper: pass 1 deterministic ----------------

def test_pass1_eeo_null_stays_blank_needs_human():
    af = PROFILE["autofill"]
    f = make_field("ja-eeo", "Gender", "select", options=[{"value": "Male", "label": "Male", "selected": False}])
    a = _pass1_structured(f, af, "")
    assert a.action == "skip" and a.needs_human


def test_pass1_eeo_set_selects_value():
    import copy
    af = copy.deepcopy(PROFILE["autofill"])
    af["sensitive_eeo"]["gender"] = "Male"
    f = make_field("ja-eeo2", "Gender", "select", options=[
        {"value": "", "label": "Prefer not to say", "selected": True},
        {"value": "Male", "label": "Male", "selected": False}])
    a = _pass1_structured(f, af, "")
    assert a.action == "select" and a.value == "Male" and not a.needs_human


def test_pass1_consent_and_attestation_never_auto_accepted():
    af = PROFILE["autofill"]
    for label in ("I agree to the Terms and Privacy Policy and NDA", "I certify the accuracy of my application"):
        f = make_field("ja-consent", label, "checkbox", tag="input", required=True)
        a = _pass1_structured(f, af, "")
        assert a.action == "skip" and a.needs_human


def test_pass1_identity_and_links():
    af = PROFILE["autofill"]
    assert _pass1_structured(make_field("f1", "Full Name *"), af, "").value == "Bhavesh Sabnani"
    assert _pass1_structured(make_field("f2", "First name"), af, "").value == "Bhavesh"
    assert _pass1_structured(make_field("f3", "Last name"), af, "").value == "Sabnani"
    assert _pass1_structured(make_field("f4", "Email Address *", "input", ), af, "").value == "intern@bhaveshsabnani.tech"
    assert _pass1_structured(make_field("f5", "GitHub URL"), af, "").value == "https://github.com/BhaveshSab"
    assert _pass1_structured(make_field("f6", "Portfolio / personal site"), af, "").value == "https://bhaveshsabnani.tech"


def test_pass1_gpa_missing_is_skipped_not_fabricated():
    af = PROFILE["autofill"]
    a = _pass1_structured(make_field("f7", "GPA / CGPA"), af, "")
    assert a.action == "skip" and "GPA" in a.reason


def test_pass1_sponsorship_missing_is_skipped():
    af = PROFILE["autofill"]
    a = _pass1_structured(make_field("f8", "Will you now or in the future require sponsorship?",
                                     "select", options=[{"value": "Yes", "label": "Yes", "selected": False},
                                                         {"value": "No", "label": "No", "selected": False}]),
                          af, "")
    assert a.action == "skip" and a.needs_human


def test_pass1_authorized_in_india_answers_yes():
    af = PROFILE["autofill"]
    a = _pass1_structured(make_field("f9", "Are you authorized to work in India?",
                                     "select", options=[{"value": "Yes", "label": "Yes", "selected": False},
                                                         {"value": "No", "label": "No", "selected": False}]),
                          af, "")
    assert a.value == "Yes" and a.action == "select"


def test_pass1_resume_upload_uses_resume_path():
    af = PROFILE["autofill"]
    a = _pass1_structured(make_field("f10", "Upload your resume (PDF)", "file"), af, "/tmp/resume.pdf")
    assert a.action == "upload" and a.value == "/tmp/resume.pdf"


def test_pass1_compensation_notice_source_kinds_skip():
    af = PROFILE["autofill"]
    for label in ("Expected stipend per month", "How soon can you start? (notice period)", "How did you hear about us?"):
        a = _pass1_structured(make_field("fx", label), af, "")
        assert a.action == "skip" and a.needs_human, label


def test_mapper_calls_gemini_only_for_unmapped_fields():
    perception = Perception(
        fields=[make_field("ja-mapped", "Full Name *"),
                make_field("ja-unmapped", "Which build system does your team use?", "select",
                           options=[{"value": "bazel", "label": "Bazel", "selected": False}])],
        final_candidates=[], add_section_triggers=[], form_present=True,
        aria_snapshot="", frames=["https://boards.example.com/apply"],
        password_present=False, unlabeled_ja_ids=[])
    gemini = FakeGemini(responses=[[]])
    actions, _, _ = map_perception(perception, PROFILE, client=gemini, jd_excerpt=JD, resume_path="")
    assert len(gemini.prompts) == 1                       # exactly one pass-2 call
    assert "ja-mapped" not in gemini.prompts[0]           # mapped fields never reach the LLM
    assert "ja-unmapped" in gemini.prompts[0]
    by_id = {a.ja_id: a for a in actions}
    assert by_id["ja-mapped"].action == "fill"
    assert by_id["ja-unmapped"].action == "skip"          # empty LLM array -> needs human


def test_mapper_never_emits_final_submit_actions():
    perception = Perception(
        fields=[make_field("ja-x", "Full Name *")],
        final_candidates=[{"ja_id": "ja-x", "text": "Submit Application", "tag": "button",
                           "type": "submit", "frame_url": "https://x", "in_shadow_dom": False}],
        add_section_triggers=[], form_present=True, aria_snapshot="",
        frames=["https://x"], password_present=False, unlabeled_ja_ids=[])
    gemini = FakeGemini(responses=[[]])
    actions, _, _ = map_perception(perception, PROFILE, client=gemini, jd_excerpt=JD, resume_path="")
    assert all(a.action == "skip" for a in actions)


def test_native_radio_grouping():
    fields = [
        make_field("r1", "Yes", "native-radio", tag="input", name="auth"),
        make_field("r2", "No", "native-radio", tag="input", name="auth"),
    ]
    fields[0].__dict__["option_label"] = "Yes"
    fields[1].__dict__["option_label"] = "No"
    fields[0].__dict__["question"] = "Are you authorized to work in India? *"
    fields[1].__dict__["question"] = "Are you authorized to work in India? *"
    fields[0].required = True
    out = _group_native_inputs(fields)
    groups = [f for f in out if f.type == "radiogroup"]
    assert len(groups) == 1
    assert {o["label"] for o in groups[0].options} == {"Yes", "No"}
    assert groups[0].label.startswith("Are you authorized to work in India?")
    assert groups[0].required is True


# ---------------- qa routing ----------------

def test_is_open_ended_routes_questions_to_writer():
    assert qa_writer.is_open_ended("Why are you interested in this role?", rows=4, maxlength=800)
    assert qa_writer.is_open_ended("Tell us about yourself", rows=5, maxlength=None)
    assert not qa_writer.is_open_ended("Full Name", rows=None, maxlength=None)


# ---------------- env config ----------------

def test_autofill_env_defaults_and_overrides(monkeypatch):
    monkeypatch.delenv("AUTOFILL_ENABLED", raising=False)
    cfg = afenv.AutofillConfig.from_env()
    assert cfg.enabled is True and cfg.max_steps == 25 and cfg.max_landing_rounds == 6
    assert cfg.browser_use_fallback is False
    monkeypatch.setenv("AUTOFILL_ENABLED", "false")
    monkeypatch.setenv("AUTOFILL_MAX_STEPS", "10")
    monkeypatch.setenv("AUTOFILL_ENABLE_BROWSER_USE_FALLBACK", "true")
    cfg = afenv.AutofillConfig.from_env()
    assert cfg.enabled is False and cfg.max_steps == 10 and cfg.browser_use_fallback is True


def test_autofill_channel_defaults_to_chrome_and_normalises_legacy_edge(monkeypatch):
    monkeypatch.delenv("AUTOFILL_CHROME_CHANNEL", raising=False)
    assert afenv.AutofillConfig.from_env().chrome_channel == "chrome"
    # stale Edge settings must never launch Edge
    for legacy in ("msedge", "edge", "Microsoft-Edge", " MSEDGE "):
        monkeypatch.setenv("AUTOFILL_CHROME_CHANNEL", legacy)
        assert afenv.AutofillConfig.from_env().chrome_channel == "chrome"
    # explicit empty -> Playwright's bundled Chromium
    monkeypatch.setenv("AUTOFILL_CHROME_CHANNEL", "")
    assert afenv.AutofillConfig.from_env().chrome_channel == ""
    monkeypatch.setenv("AUTOFILL_CHROME_CHANNEL", "chrome")
    assert afenv.AutofillConfig.from_env().chrome_channel == "chrome"


def test_browser_launch_normalises_legacy_edge_channel_to_chrome(monkeypatch, tmp_path):
    from jobautomation.autofill import browser as br

    seen = {}

    class _FakePage:
        url = "about:blank"

    class _Ctx:
        pages = []

        def add_init_script(self, *_a, **_k):
            pass

        def new_page(self):
            return _FakePage()

    class _Chromium:
        def launch_persistent_context(self, **kw):
            seen.update(kw)
            return _Ctx()

    class _PW:
        chromium = _Chromium()

    class _Starter:
        def start(self):
            return _PW()

    monkeypatch.setattr(br, "_import_playwright", lambda: (lambda: _Starter()))
    cfg = afenv.AutofillConfig(profile_dir=str(tmp_path / "profile"), chrome_channel="msedge")
    sess = br.launch_session(cfg)
    assert seen.get("channel") == "chrome"
    assert sess.channel == "chrome"
    br.release_session(sess)


# ---------------- db / worker / cards roundtrip ----------------

def test_autofill_runs_table_roundtrip(db):
    run_id = telegram_cards.queue_autofill_run(db, "https://boards.example.com/apply/1", "boards.example.com")
    assert run_id and run_id > 0
    assert telegram_cards.mark_applied(db, run_id) is True
    row = db.conn.execute("SELECT status FROM autofill_runs WHERE id=?", (run_id,)).fetchone()
    assert row["status"] == "submitted"


def test_worker_claim_lifecycle(db):
    run_id = telegram_cards.queue_autofill_run(db, "https://boards.example.com/apply/2", "boards.example.com")
    claim = worker._claim_next(db)
    assert claim and claim[0] == run_id
    assert db.conn.execute("SELECT status FROM autofill_runs WHERE id=?", (run_id,)).fetchone()["status"] == "filling"
    assert worker._claim_next(db) is None


def test_verifier_correction_attempts():
    out = _correction_attempts("+91 98765 43210", "phone")
    assert out and out[0].replace(" ", "").startswith("+9198765")
    assert _correction_attempts("a@b.c", "email") == ["a@b.c"]


# ---------------- browser-use fallback refusal ----------------

def test_browser_use_fallback_refuses_without_package():
    with pytest.raises(FallbackRefused):
        run_agent_fallback("https://boards.example.com/apply/9", gemini_api_key="x")


# ---------------- blocker detection: invisible reCAPTCHA vs real challenge ----------------

class _FakeFrameEl:
    def __init__(self, visible=True, box=None):
        self._visible = visible
        self._box = box

    def is_visible(self):
        return self._visible

    def bounding_box(self):
        return self._box


class _FakeFrame:
    def __init__(self, url, visible=True, box=None, raise_on_el=False):
        self.url = url
        self._visible = visible
        self._box = box
        self._raise = raise_on_el

    def frame_element(self):
        if self._raise:
            raise RuntimeError("detached")
        return _FakeFrameEl(self._visible, self._box)


class _FakePage:
    def __init__(self, text="", frames=()):
        self._text = text
        self.frames = list(frames)

    def inner_text(self, *a, **k):
        return self._text

    def locator(self, *a, **k):
        class _L:
            def count(self_inner):
                return 0
        return _L()


def test_detect_blocker_ignores_invisible_recaptcha_frame():
    """Ashby embeds an invisible reCAPTCHA (size=invisible, hidden iframe) — not a human challenge."""
    from jobautomation.autofill.detect import detect_blocker
    page = _FakePage(
        text="Intern - Agentic AI Application Resume Upload File or drag and drop here Submit Application",
        frames=[_FakeFrame("https://www.recaptcha.net/recaptcha/enterprise/anchor?ar=1&k=x&size=invisible",
                           visible=False, box={"width": 0, "height": 0})],
    )
    assert detect_blocker(page) is None


def test_detect_blocker_flags_visible_captcha_frame():
    from jobautomation.autofill.detect import detect_blocker
    page = _FakePage(
        text="Application form",
        frames=[_FakeFrame("https://www.recaptcha.net/recaptcha/enterprise/anchor?k=x",
                           visible=True, box={"width": 300, "height": 78})],
    )
    assert detect_blocker(page) == "captcha"


def test_detect_blocker_flags_captcha_text():
    from jobautomation.autofill.detect import detect_blocker
    assert detect_blocker(_FakePage(text="Please verify you are human to continue")) == "captcha"


# ---------------- browser launch: retry after a dead Playwright driver ----------------

def test_launch_session_restarts_driver_after_connection_closed(tmp_path, monkeypatch):
    from jobautomation.autofill import browser as br
    from jobautomation.autofill.env import AutofillConfig

    state = {"starts": 0, "launches": 0, "stops": 0}

    class _FakePage:
        url = "about:blank"

    class _FakeCtx:
        def __init__(self):
            self.pages = []
        def add_init_script(self, s):
            pass
        def new_page(self):
            return _FakePage()

    class _Chromium:
        def launch_persistent_context(self, **kw):
            state["launches"] += 1
            if state["launches"] == 1:
                raise RuntimeError("Connection closed while reading from the driver")
            return _FakeCtx()

    class _PW:
        chromium = _Chromium()
        def stop(self):
            state["stops"] += 1

    class _Starter:
        def start(self):
            state["starts"] += 1
            return _PW()

    monkeypatch.setattr(br, "_import_playwright", lambda: (lambda: _Starter()))
    cfg = AutofillConfig(profile_dir=str(tmp_path / "profile"), chrome_channel="chrome")
    sess = br.launch_session(cfg)
    assert sess.mode == "launch"
    assert state["starts"] == 2          # first driver died, a fresh one was started
    assert state["launches"] == 2
    assert state["stops"] == 1


def test_hold_session_waits_for_window_close_and_releases(monkeypatch):
    from jobautomation.autofill import browser as br

    state = {"closed": False, "ticks": 0, "closes": 0}

    class _P:
        def is_closed(self):
            return state["closed"]

        def wait_for_timeout(self, ms):
            state["ticks"] += 1
            if state["ticks"] >= 3:
                state["closed"] = True

    class _C:
        pages = [_P()]

    sess = br.BrowserSession(mode="launch", playwright=None, context=_C(), page=_C.pages[0],
                             profile_dir="x", channel="chrome")
    br.retain_session(sess)
    monkeypatch.setattr(br, "close_session", lambda s: state.__setitem__("closes", state["closes"] + 1))
    br.hold_session(sess, interactive=False, poll_ms=1)
    assert state["closed"] is True and state["ticks"] == 3
    assert sess not in br._RETAINED and state["closes"] == 1


def test_open_session_reuses_open_window_in_new_tab_and_keeps_other_tab_released(tmp_path, monkeypatch):
    from jobautomation.autofill import browser as br
    from jobautomation.autofill.env import AutofillConfig

    calls = {"launch": 0, "new_tabs": 0, "guard": []}

    class _P:
        def __init__(self):
            self._closed = False

        def is_closed(self):
            return self._closed

    class _C:
        def __init__(self):
            self.pages = [_P()]

        def new_page(self):
            calls["new_tabs"] += 1
            p = _P()
            self.pages.append(p)
            return p

    ctx = _C()
    old = br.BrowserSession(mode="launch", playwright=object(), context=ctx, page=ctx.pages[0],
                            profile_dir=str(tmp_path / "profile"), channel="chrome")
    br.retain_session(old)

    def _no_launch(cfg):
        calls["launch"] += 1
        raise AssertionError("must reuse the open window, not launch a second browser")

    monkeypatch.setattr(br, "launch_session", _no_launch)
    monkeypatch.setattr(br, "apply_guard_mode", lambda page, mode: calls["guard"].append((page, mode)))
    try:
        cfg = AutofillConfig(profile_dir=str(tmp_path / "profile"), chrome_channel="chrome")
        sess = br.open_session(cfg)
        assert calls["launch"] == 0 and calls["new_tabs"] == 1
        assert sess.context is ctx and sess.page is not old.page
        assert calls["guard"] == [(sess.page, "landing")]

        calls["guard"].clear()
        sess.set_guard("released")
        # guard applies to THIS session's page only — the older review tab is never re-armed
        assert calls["guard"] == [(sess.page, "released")]
    finally:
        br._RETAINED.clear()


def test_open_session_launches_fresh_when_old_window_closed(tmp_path, monkeypatch):
    from jobautomation.autofill import browser as br
    from jobautomation.autofill.env import AutofillConfig

    class _P:
        def is_closed(self):
            return True

    class _C:
        pages = [_P()]

    old = br.BrowserSession(mode="launch", playwright=object(), context=_C(), page=_C.pages[0],
                            profile_dir=str(tmp_path / "profile"), channel="chrome")
    br.retain_session(old)
    fresh = object()
    launched = {"n": 0}

    def _fake_launch(cfg):
        launched["n"] += 1
        return fresh

    monkeypatch.setattr(br, "launch_session", _fake_launch)
    monkeypatch.setattr(br, "close_session", lambda s: None)
    try:
        cfg = AutofillConfig(profile_dir=str(tmp_path / "profile"), chrome_channel="chrome")
        got = br.open_session(cfg)
        assert got is fresh and launched["n"] == 1
        assert old not in br._RETAINED and fresh in br._RETAINED
    finally:
        br._RETAINED.clear()


def test_launch_session_retries_when_driver_start_fails(tmp_path, monkeypatch):
    from jobautomation.autofill import browser as br
    from jobautomation.autofill.env import AutofillConfig

    state = {"starts": 0}

    class _FakePage:
        url = "about:blank"

    class _FakeCtx:
        def __init__(self):
            self.pages = []

        def add_init_script(self, s):
            pass

        def new_page(self):
            return _FakePage()

    class _Chromium:
        def launch_persistent_context(self, **kw):
            return _FakeCtx()

    class _PW:
        chromium = _Chromium()

        def stop(self):
            pass

    class _Starter:
        def start(self):
            state["starts"] += 1
            if state["starts"] < 3:
                raise RuntimeError("Connection closed while reading from the driver")
            return _PW()

    monkeypatch.setattr(br, "_import_playwright", lambda: (lambda: _Starter()))
    monkeypatch.setattr(br.time, "sleep", lambda s: None)
    cfg = AutofillConfig(profile_dir=str(tmp_path / "profile"), chrome_channel="chrome")
    sess = br.launch_session(cfg)
    assert sess.mode == "launch" and state["starts"] == 3


def test_bot_daemon_identity_check(monkeypatch):
    """The launcher may only replace a process that is really another `jobauto bot` daemon."""
    import os
    from jobautomation import cli
    assert cli._is_jobauto_bot_pid(0) is False
    assert cli._is_jobauto_bot_pid(os.getpid()) is False
    monkeypatch.setattr(cli, "_pid_command_line",
                        lambda pid: r'"C://x//.venv//Scripts//pythonw.exe" -m jobautomation.cli bot')
    assert cli._is_jobauto_bot_pid(4242) is True
    monkeypatch.setattr(cli, "_pid_command_line",
                        lambda pid: r'"C://x//.venv//Scripts//python.exe" -m jobautomation.cli fill https://example.com')
    assert cli._is_jobauto_bot_pid(4242) is False
    monkeypatch.setattr(cli, "_pid_command_line", lambda pid: "notepad.exe")
    assert cli._is_jobauto_bot_pid(4242) is False
    # nothing to replace -> no lock stealing
    monkeypatch.setattr(cli, "_list_bot_daemon_pids", lambda: [])
    assert cli._replace_stale_bot_daemon() is False


def test_bot_daemon_identity_check(monkeypatch):
    """The launcher may only replace a process that is really another `jobauto bot` daemon."""
    import os
    from jobautomation import cli
    assert cli._is_jobauto_bot_pid(0) is False
    assert cli._is_jobauto_bot_pid(os.getpid()) is False
    monkeypatch.setattr(cli, "_pid_command_line",
                        lambda pid: r'"C://x//.venv//Scripts//pythonw.exe" -m jobautomation.cli bot')
    assert cli._is_jobauto_bot_pid(4242) is True
    monkeypatch.setattr(cli, "_pid_command_line",
                        lambda pid: r'"C://x//.venv//Scripts//python.exe" -m jobautomation.cli fill https://example.com')
    assert cli._is_jobauto_bot_pid(4242) is False
    monkeypatch.setattr(cli, "_pid_command_line", lambda pid: "notepad.exe")
    assert cli._is_jobauto_bot_pid(4242) is False


def test_bot_daemon_pid_list_skips_own_children(monkeypatch):
    """The venv pythonw.exe redirector spawns the real interpreter as a child with the same command
    line; the fresh daemon must not kill that child while replacing the old daemon."""
    import os
    import subprocess as sp
    from types import SimpleNamespace
    from jobautomation import cli

    me = os.getpid()
    child = me + 1000
    parent = me + 2000
    cmd = r'"C:/x/.venv/Scripts/pythonw.exe" -m jobautomation.cli bot'
    rows = "\n".join([
        f"{me}\t{parent}\t{cmd}",
        f"{parent}\t1\t{cmd}",             # our own venv pythonw redirector PARENT -> never kill (would kill us)
        f"{child}\t{me}\t{cmd}",           # our own venv child -> never kill
        f"4242\t1\t{cmd}",                  # older daemon -> replace
        f"5555\t1\t\"python.exe\" -m jobautomation.cli fill https://x",  # a /fill run -> never kill
    ])
    monkeypatch.setattr(sp, "run", lambda *a, **k: SimpleNamespace(stdout=rows))
    assert cli._list_bot_daemon_pids() == [4242]


def test_bot_daemon_identity_check(monkeypatch):
    """The launcher may only replace a process that is really another `jobauto bot` daemon."""
    import os
    from jobautomation import cli
    assert cli._is_jobauto_bot_pid(0) is False
    assert cli._is_jobauto_bot_pid(os.getpid()) is False
    monkeypatch.setattr(cli, "_pid_command_line",
                        lambda pid: r'"C://x//.venv//Scripts//pythonw.exe" -m jobautomation.cli bot')
    assert cli._is_jobauto_bot_pid(4242) is True
    monkeypatch.setattr(cli, "_pid_command_line",
                        lambda pid: r'"C://x//.venv//Scripts//python.exe" -m jobautomation.cli fill https://example.com')
    assert cli._is_jobauto_bot_pid(4242) is False
    monkeypatch.setattr(cli, "_pid_command_line", lambda pid: "notepad.exe")
    assert cli._is_jobauto_bot_pid(4242) is False
    # nothing to replace -> no lock stealing
    monkeypatch.setattr(cli, "_list_bot_daemon_pids", lambda: [])
    assert cli._replace_stale_bot_daemon() is False


def test_launch_session_closes_profile_holders_and_retries_after_lock_error(tmp_path, monkeypatch):
    from jobautomation.autofill import browser as br
    from jobautomation.autofill.env import AutofillConfig

    state = {"launches": 0, "killed_for": []}

    class _FakePage:
        url = "about:blank"

    class _FakeCtx:
        def __init__(self):
            self.pages = []

        def add_init_script(self, s):
            pass

        def new_page(self):
            return _FakePage()

    class _Chromium:
        def launch_persistent_context(self, **kw):
            state["launches"] += 1
            if state["launches"] == 1:
                raise RuntimeError(
                    "BrowserType.launch_persistent_context: Opening in existing browser session. "
                    "This usually means that the profile is already in use by another instance of Chromium."
                )
            return _FakeCtx()

    class _PW:
        chromium = _Chromium()

        def stop(self):
            pass

    class _Starter:
        def start(self):
            return _PW()

    monkeypatch.setattr(br, "_import_playwright", lambda: (lambda: _Starter()))
    monkeypatch.setattr(br.time, "sleep", lambda s: None)

    def _fake_close(profile_dir):
        state["killed_for"].append(profile_dir)
        return 2

    monkeypatch.setattr(br, "_close_profile_holders", _fake_close)
    cfg = AutofillConfig(profile_dir=str(tmp_path / "profile"), chrome_channel="chrome")
    sess = br.launch_session(cfg)
    assert sess.mode == "launch"
    assert state["launches"] == 2
    assert state["killed_for"] == [str(tmp_path / "profile")]


def test_profile_lock_error_detection_and_no_kill_for_other_errors(tmp_path, monkeypatch):
    from jobautomation.autofill import browser as br
    from jobautomation.autofill.env import AutofillConfig

    assert br._is_profile_lock_error(RuntimeError("Opening in existing browser session."))
    assert not br._is_profile_lock_error(RuntimeError("net::ERR_CONNECTION_REFUSED"))

    state = {"launches": 0, "killed": 0}

    class _Chromium:
        def launch_persistent_context(self, **kw):
            state["launches"] += 1
            raise RuntimeError("Browser closed unexpectedly")

    class _PW:
        chromium = _Chromium()

        def stop(self):
            pass

    class _Starter:
        def start(self):
            return _PW()

    monkeypatch.setattr(br, "_import_playwright", lambda: (lambda: _Starter()))
    monkeypatch.setattr(br.time, "sleep", lambda s: None)
    monkeypatch.setattr(br, "_close_profile_holders", lambda d: state.__setitem__("killed", state["killed"] + 1) or 1)
    cfg = AutofillConfig(profile_dir=str(tmp_path / "profile"), chrome_channel="chrome")
    try:
        br.launch_session(cfg)
        raise AssertionError("expected launch to fail")
    except RuntimeError as e:
        assert "Could not launch any browser" in str(e)
    assert state["killed"] == 0



# ---------------- Tally-style multi-page form fields ----------------

def test_pass1_year_of_study_from_profile():
    af = PROFILE["autofill"]
    a = _pass1_structured(make_field("f-ys", "Year of Study"), af, "")
    assert a.action == "fill" and a.value == "3rd year" and not a.needs_human


def test_pass1_role_applied_for_combobox_uses_target_role():
    import copy
    af = copy.deepcopy(PROFILE["autofill"])
    af["work_preferences"]["target_role"] = "AI Full-Stack Engineer"
    f = make_field("f-role", "Role Applied For", "combobox", tag="input")
    a = _pass1_structured(f, af, "")
    assert a.action == "combobox_pick" and a.value == "AI Full-Stack Engineer" and not a.needs_human


def test_pass1_role_applied_for_missing_target_role_skips():
    af = PROFILE["autofill"]
    a = _pass1_structured(make_field("f-role2", "Role Applied For", "combobox", tag="input"), af, "")
    assert a.action == "skip" and a.needs_human


def test_skills_box_gets_compact_skills_not_open_ended_essay():
    import copy
    prof = copy.deepcopy(PROFILE)
    prof["autofill"]["skills_summary"] = "C++, Python, PostgreSQL"
    f = make_field("f-skills", "Relevant Skills", "textarea", tag="textarea",
                   placeholder="List your key technical or soft skills")
    perception = Perception(fields=[f], final_candidates=[], add_section_triggers=[], form_present=True,
                            aria_snapshot="", frames=["https://tally.so/r/x"], password_present=False,
                            unlabeled_ja_ids=[])
    actions, _, _ = map_perception(perception, prof, client=None, jd_excerpt="", resume_path="")
    assert actions[0].action == "fill" and actions[0].value == "C++, Python, PostgreSQL"


def test_phone_verification_accepts_reformatted_number():
    from jobautomation.autofill import actor

    class _FakeLoc:
        def evaluate(self, script):
            return "INPUT"

        def input_value(self, timeout=None):
            return "+91 96643 20613"      # Tally inserts a space while typing

    assert actor._verify_text(_FakeLoc(), "+91 9664320613")
    assert not actor._verify_text(_FakeLoc(), "+91 9000000000")


def test_guard_allows_only_safe_nav_submit_in_form_mode():
    js = guard.SUBMIT_GUARD_JS
    assert "isSafeNav" in js and "ev.submitter" in js
    assert guard.classify_button("Next", button_type="submit", in_form=True, mode="form") == "safe_nav"
    assert guard.classify_button("Submit Application", button_type="submit", in_form=True, mode="form") == "final_submit"


def test_why_company_question_is_detected_and_prompt_has_target_role():
    assert qa_writer.detect_archetype("Why FPA AI?") == "why_company"
    assert qa_writer.detect_archetype("Why do you want to join us?") == "why_company"
    assert qa_writer.detect_archetype("Why should we hire you?") != "why_company"
    facts = qa_writer.load_facts({"autofill": {"work_preferences": {"target_role": "AI Full-Stack Engineer"}}})
    assert facts.target_role == "AI Full-Stack Engineer"
    prompt = qa_writer._build_prompt("Why FPA AI?", "why_company", (60, 110), facts, "", "AssetFlow",
                                     qa_writer.FormContext())
    assert "AI Full-Stack Engineer" in prompt and "never invent facts about the company" in prompt


def test_weekly_availability_uses_profile_value():
    import copy
    af = copy.deepcopy(PROFILE["autofill"])
    af["work_preferences"]["weekly_availability"] = "40 hours/week"
    a = _pass1_structured(make_field("f-wk", "Weekly Availability"), af, "")
    assert a.action == "fill" and a.value == "40 hours/week"
    a2 = _pass1_structured(make_field("f-wk2", "Weekly Availability"), PROFILE["autofill"], "")
    assert a2.action == "skip" and a2.needs_human


def test_playwright_driver_env_strips_ide_node_hooks_and_restores_them(monkeypatch):
    """A parent IDE/agent shell can inject NODE_OPTIONS / CODEBUDDY_* shims that make the
    Playwright node driver exit at startup ("Connection closed while reading from the driver")."""
    import os
    from pathlib import Path
    from jobautomation.autofill import browser as afbrowser

    monkeypatch.setenv("NODE_OPTIONS", "--require=C:/some/shim.cjs")
    monkeypatch.setenv("CODEBUDDY_SESSION_ID", "sess-1")
    monkeypatch.setenv("CLAUDE_SESSION_ID", "sess-2")
    monkeypatch.setenv("UNRELATED_VAR", "keep-me")
    with afbrowser._clean_driver_env():
        assert "NODE_OPTIONS" not in os.environ
        assert "CODEBUDDY_SESSION_ID" not in os.environ
        assert "CLAUDE_SESSION_ID" not in os.environ
        assert os.environ.get("UNRELATED_VAR") == "keep-me"
    assert os.environ.get("NODE_OPTIONS") == "--require=C:/some/shim.cjs"
    assert os.environ.get("CODEBUDDY_SESSION_ID") == "sess-1"
    # the launcher also clears the hooks before starting the daemon
    cmd = Path("JobAutoTelegramBot.cmd").read_text(encoding="utf-8")
    assert 'set "NODE_OPTIONS="' in cmd and 'set "CODEBUDDY_SESSION_ID="' in cmd


# ---------------- Keka-style known questions: salary, availability, skills, phone, logistics ----------------

def _af_with(**prefs):
    import copy
    af = copy.deepcopy(PROFILE["autofill"])
    af["work_preferences"].update(prefs)
    return af


def test_salary_expected_monthly_is_converted_to_annual_usd():
    af = _af_with(expected_salary={"amount": 600, "currency": "USD", "period": "month"},
                  current_salary={"amount": 0, "currency": "USD", "period": "year"})
    a = _pass1_structured(make_field("f-cur", "Current Gross base Salary - Annual (USD) *", "number"), af, "")
    assert a.action == "fill" and a.value == "0"
    b = _pass1_structured(make_field("f-exp", "Expected Gross base Salary - Annual (USD) *", "number"), af, "")
    assert b.action == "fill" and b.value == "7200"
    c = _pass1_structured(make_field("f-inr", "Expected CTC (INR, annual) *", "number"), af, "")
    assert c.action == "skip" and c.needs_human and "INR" in c.reason
    d = _pass1_structured(make_field("f-unset", "Expected salary (USD, annual)", "number"), PROFILE["autofill"], "")
    assert d.action == "skip" and d.needs_human and "compensation" in d.reason


def test_weekly_availability_radio_picks_full_time_option():
    af = _af_with(weekly_availability="40 hours/week (flexible with college schedule, IST)")
    f = make_field("f0-0015", "Please let us know the number of hrs you can work daily? (5 day work week) *",
                   "radiogroup", tag="div", role="radiogroup",
                   options=[{"label": "Upto 4-5 hrs daily (Part-time)"}, {"label": "Upto 8 hrs daily (Full-time)"}])
    f.question = f.label
    a = _pass1_structured(f, af, "")
    assert a.action == "combobox_pick" and a.value == "Upto 8 hrs daily (Full-time)"


def test_join_days_uses_profile_number_and_skips_when_unset():
    af = _af_with(available_to_join_days=0)
    a = _pass1_structured(make_field("f0-0013", "Available to Join (Days) *", "number"), af, "")
    assert a.action == "fill" and a.value == "0"
    b = _pass1_structured(make_field("f0-0013", "Available to Join (Days) *", "number"), PROFILE["autofill"], "")
    assert b.action == "skip" and b.needs_human
    af2 = _af_with(available_to_join_days=15)
    c = _pass1_structured(make_field("f0-0013", "Available to Join (Days) *", "number"), af2, "")
    assert c.action == "fill" and c.value == "15"


def test_skill_checkboxes_tick_only_verified_stack():
    import copy
    af = copy.deepcopy(PROFILE["autofill"])
    af["skills_summary"] = "Python, FastAPI, PostgreSQL, REST APIs, Git/GitHub Actions, RAG, MCP, JSON"
    af["project_proof_bank"]["AuditLens"]["stack_exact"] = ["Python", "FastAPI", "PostgreSQL", "pgvector", "MCP", "JSON", "REST API", "Git"]
    q = "Which of the following have you worked hands-on with?"
    def cb(jid, lab):
        f = make_field(jid, lab, "checkbox", tag="input")
        f.question = q
        return f
    exp = {"Python": "check", "SQL": "uncheck", "JSON": "check", "Rest APIs": "check",
           "LangChain": "uncheck", "LlamaIndex": "uncheck", "CrewAI": "uncheck", "Git": "check", "MCP": "check"}
    for lab, want in exp.items():
        a = _pass1_structured(cb("f-s", lab), af, "")
        assert a is not None and a.action == want, (lab, a)
    consent = make_field("f0-0029", "candidateConsent", "checkbox", tag="input")
    consent.question = q
    ca = _pass1_structured(consent, af, "")
    assert ca.action == "skip" and ca.needs_human


def test_phone_widget_splits_country_code_and_national_number():
    import copy
    af = copy.deepcopy(PROFILE["autofill"])
    af["identity"]["phone"] = "+91 9664320613"
    cc = make_field("f0-0006", "Select", "combobox", tag="span", role="combobox")
    cc.options = [{"label": "+591 Bolivia"}, {"label": "+91 India"}]
    ph = make_field("f0-0008", "Mobile Phone *", "text", name="mobilePhone.number")
    perception = Perception(fields=[cc, ph], final_candidates=[], add_section_triggers=[], form_present=True,
                            aria_snapshot="", frames=["https://iion.keka.com/careers/applyjob/70280"],
                            password_present=False, unlabeled_ja_ids=[])
    actions, _, _ = map_perception(perception, {"autofill": af}, client=None, jd_excerpt="", resume_path="")
    by = {a.ja_id: a for a in actions}
    assert by["f0-0006"].action == "combobox_pick" and by["f0-0006"].value == "+91 India"
    assert by["f0-0008"].action == "fill" and by["f0-0008"].value == "9664320613"


def test_combobox_score_prefers_exact_and_never_maps_91_to_591():
    from jobautomation.autofill.actor import _combobox_score
    assert _combobox_score("91", "91") == 100
    assert _combobox_score("591", "91") == 0
    assert _combobox_score("91india", "91") == 60
    assert _combobox_score("919", "91") == 0


def test_relocation_open_ended_gets_deterministic_profile_answer():
    f = make_field("f0-0099", "Are you in Bangalore now? If not, do you have any willingness or plan to move to Bangalore?",
                   "textarea", tag="textarea", rows=4)
    perception = Perception(fields=[f], final_candidates=[], add_section_triggers=[], form_present=True,
                            aria_snapshot="", frames=["https://iion.keka.com/careers/applyjob/70280"],
                            password_present=False, unlabeled_ja_ids=[])
    actions, _, _ = map_perception(perception, PROFILE, client=None, jd_excerpt="", resume_path="")
    assert actions[0].action == "fill"
    assert "Chandigarh" in actions[0].value and "not planning to relocate" in actions[0].value


def test_url_host_typo_is_corrected_before_linting():
    text = "Built AuditLens end to end. Repo: https://github.scom/BhaveshSab/auditlens"
    fixed, applied = qa_writer._fix_url_typos(text, FACTS)
    assert "https://github.com/BhaveshSab/auditlens" in fixed and "scom" not in fixed
    assert applied and applied[0]["rule"] == "url_host_typo_fixed"
    assert FACTS.url_info("https://github.com/BhaveshSab/auditlens") is not None


def test_subquestion_answers_map_rebuilds_numbered_paragraphs():
    subqs = [{"id": "1a", "text": "Give details of an Agentic AI App"}, {"id": "1b", "text": "Problem and solution"},
             {"id": "1c", "text": "What results did it deliver?"}]
    raw = {"answer": "1a. Built AuditLens.\n\n1b. The problem was grounded audits.",
           "answers": {"1a": "Built AuditLens.", "1b": "The problem was grounded audits.", "1c": "88.2% single-agent accuracy."}}
    out = qa_writer._assemble_subq_answer(raw["answer"], raw, subqs)
    assert "1c. 88.2% single-agent accuracy." in out
    assert out.index("1a.") < out.index("1b.") < out.index("1c.")
    # a complete prose answer is left untouched
    full = "1a. Built AuditLens.\n\n1b. Problem.\n\n1c. Results."
    assert qa_writer._assemble_subq_answer(full, raw, subqs) == full


# ---------------- review fixes: LLM array JSON, strict offline templates, non-essay fields ----------------

def test_parse_json_loose_wraps_bare_action_array():
    from jobautomation.gemini import parse_json_loose
    out = parse_json_loose('[{"ja_id": "f0-0001", "action": "skip", "needs_human": true}]')
    assert out == {"actions": [{"ja_id": "f0-0001", "action": "skip", "needs_human": True}]}
    assert parse_json_loose('{"ok": true}') == {"ok": True}


def test_offline_qa_leaves_unrelated_question_blank():
    facts = qa_writer.load_facts(PROFILE)
    res = qa_writer.write_answer(None, "Describe a time you disagreed with a manager and how you handled it.",
                                 facts=facts, jd_excerpt="", rows=4)
    assert res["needs_human"] and not (res.get("text") or "").strip()


def test_offline_template_gate_requires_matching_question_text():
    assert qa_writer._offline_allowed("Tell us about yourself.", "tell_about_yourself")
    assert not qa_writer._offline_allowed("Describe a time you disagreed with a manager.", "tell_about_yourself")
    assert qa_writer._offline_allowed("Why are you a good fit for this role?", "why_fit")
    assert not qa_writer._offline_allowed("Are you willing to relocate?", "why_fit")


def test_long_question_label_on_combobox_is_not_essay_capable():
    from jobautomation.autofill.mapper import _is_essay_capable
    f = make_field("f0-1", "Why do you want to work here? " * 6, "combobox", tag="input", role="combobox")
    assert not _is_essay_capable(f)


def test_combo_search_queries_tries_name_and_dial_code_separately():
    from jobautomation.autofill.actor import _combo_search_queries
    assert _combo_search_queries("+91 India") == ["+91 India", "India", "+91", "91"]
    assert _combo_search_queries("India") == ["India"]
