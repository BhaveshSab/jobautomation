"""Regression tests for the open-ended Q&A pipeline (Stage A normalizer + Stage B linter + rewrite loop).

Fixtures mirror the real-world bad drafts observed on live application forms:
  1. AssetFlow draft with expanded acronyms, spelled-out metrics, wrong unit ("automated tests"),
     hallucinated Terraform (forbidden in this fixture), cliché, and a login-walled live URL.
  2. AuditLens draft with a manifesto opener, "utilizing", expanded "Model Context Protocol",
     a trailing stack-recap sentence and no repo link.
  3. CueBolt / FPA AI draft following AuditLens on the same FormDraftContext (both "Building..."),
     canned closer, role title missing "Intern", robotic link wrapper.
  4. Good rewrites for all 3 projects that must pass with 0 lint errors sequentially.
  5. End-to-end mocked 3-box form pass (draft -> targeted rewrite -> clean; persistent
     FACT_UNVERIFIED -> blank + needs_human + qa_lint_warnings populated).
"""
from __future__ import annotations

import copy
import sys
from types import SimpleNamespace

import pytest

from jobautomation.autofill import landing, qa_writer, telegram_cards
from jobautomation.autofill.mapper import map_perception
from jobautomation.autofill.perceiver import Field, Perception
from test_autofill_unit import FakeGemini


# ---------------- hermetic fixture profile (new structured proof bank) ----------------

REGRESSION_PROFILE = {
    "candidate": "Bhavesh Sabnani — B.Tech Electrical Engineering, PEC Chandigarh (3rd year).",
    "resume_facts": (
        "VendorBridge: Node.js/Express 5 + React 19 + PostgreSQL/Prisma ERP, row-locked append-only "
        "double-entry ledger, signed Stripe webhooks, 692 automated checks. "
        "AssetFlow: NestJS + PostgreSQL, Terraform on AWS EC2, 451 automated checks, 14 s row-verified S3 restore. "
        "AuditLens: FastAPI, MCP read-only tools, pgvector RAG with verbatim citations. "
        "CueBolt: TypeScript computer-use agent, intent/UI fencing, 3 queued clicks fenced mid-stream, "
        "0 stray clicks, 929 ms p95 time-to-first-command."
    ),
    "autofill": {
        "identity": {"full_name": "Bhavesh Sabnani", "email": "intern@bhaveshsabnani.tech",
                     "github_url": "https://github.com/BhaveshSab",
                     "portfolio_url": "https://bhaveshsabnani.tech"},
        "links_and_assets": {"project_links": ["https://bhaveshsabnani.tech"]},
        "work_preferences": {"target_role": "AI Full-Stack Engineer"},
        "custom_qa_rules": {"allow_traditional_ml": False, "mention_prior_employers": False},
        "project_proof_bank": {
            "AssetFlow": {
                "name": "AssetFlow",
                "github_url": "https://github.com/BhaveshSab/assetflow",
                "live_url": "https://bhaveshsabnani.tech/assetflow",
                "live_url_requires_login": True,
                "public_overview_url": "https://bhaveshsab.github.io/assetflow/demo/",
                "domains": ["backend", "devops"],
                # NOTE: Terraform is deliberately absent from stack_exact in this test fixture
                # (the real repo DOES use Terraform; see config/profile.yaml).
                "stack_exact": ["NestJS", "TypeScript", "React", "PostgreSQL", "Prisma", "Redis", "BullMQ",
                                "Docker", "Docker Compose", "Nginx", "AWS EC2", "S3", "IAM", "Prometheus",
                                "Grafana", "GitHub Actions", "k6", "JWT", "REST API", "Git", "Jest",
                                "Vitest", "Supertest", "PGlite"],
                "forbidden_claims": ["Terraform", "Kubernetes", "k8s", "AWS Lambda", "GraphQL", "Kafka",
                                     "MongoDB", "Django", "PyTorch", "TensorFlow"],
                "canonical_metrics": [
                    {"value": "451", "unit": "automated checks", "context": "CI/regression checks"},
                    {"value": "14", "unit": "s", "context": "row-verified S3 restore"},
                    {"value": "8", "unit": "s", "context": "local restore RTO"},
                    {"value": "100", "unit": "HTTP handlers", "context": "across 18 controllers"},
                    {"value": "18", "unit": "controllers", "context": "HTTP handlers"},
                    {"value": "4", "unit": "roles", "context": "authorization"},
                    {"value": "18", "unit": "Prometheus alert rules", "context": "monitoring"},
                    {"value": "12", "unit": "CI jobs", "context": "GitHub Actions"},
                    {"value": "35.4", "unit": "ms p95", "context": "k6 load test"},
                    {"value": "0.00", "unit": "% errors", "context": "k6 load test"},
                    {"value": "4,392", "unit": "requests", "context": "k6 load test"},
                    {"value": "25", "unit": "VUs", "context": "k6 load test"},
                    {"value": "48", "unit": "s", "context": "automatic rollback on failed deploy"},
                    {"value": "39.4", "unit": "min", "context": "full host rebuild"},
                ],
                "must_include_when_relevant": ["451 automated checks", "14 s row-verified S3 restore",
                                               "AWS EC2 + S3 + IAM", "100 HTTP handlers"],
                "problem_one_liner": "Asset tracking with conflict-free allocations and restores you can verify row by row.",
                "key_mechanism": "Row locks, GiST exclusion constraint, transactional outbox",
            },
            "VendorBridge": {
                "name": "VendorBridge",
                "github_url": "https://github.com/BhaveshSab",
                "live_url": "https://bhaveshsabnani.tech",
                "live_url_requires_login": False,
                "public_overview_url": "https://bhaveshsabnani.tech",
                "domains": ["backend", "fintech"],
                "stack_exact": ["Node.js", "Express 5", "React 19", "PostgreSQL", "Prisma", "Redis", "Stripe",
                                "Zod", "Vercel", "Neon", "Upstash", "BullMQ", "Docker", "GitHub Actions", "Git"],
                "forbidden_claims": ["Kubernetes", "Terraform", "AWS", "Kafka", "MongoDB", "GraphQL",
                                     "Django", "PyTorch", "TensorFlow"],
                "canonical_metrics": [
                    {"value": "692", "unit": "automated checks", "context": "across 8 suites"},
                    {"value": "8", "unit": "suites", "context": "automated checks"},
                    {"value": "25", "unit": "models", "context": "Prisma/PostgreSQL schema"},
                    {"value": "66", "unit": "REST endpoints", "context": "API surface"},
                    {"value": "17", "unit": "triggers", "context": "ledger guards"},
                    {"value": "37", "unit": "CHECK constraints", "context": "money totals"},
                    {"value": "23", "unit": "routes", "context": "React 19 SPA"},
                    {"value": "15", "unit": "migrations", "context": "Prisma"},
                ],
                "must_include_when_relevant": ["row-locked append-only double-entry ledger", "692 automated checks"],
                "problem_one_liner": "Accounts-payable ERP with an append-only double-entry ledger that survives concurrent payments.",
                "key_mechanism": "Row-locked postings, signed Stripe webhooks, fixed-point DECIMAL(14,2) money",
            },
            "AuditLens": {
                "name": "AuditLens",
                "github_url": "https://github.com/BhaveshSab/auditlens",
                "live_url": "https://bhaveshsab.github.io/auditlens/demo/",
                "live_url_requires_login": False,
                "public_overview_url": "https://bhaveshsab.github.io/auditlens/demo/",
                "domains": ["genai", "rag", "mcp"],
                "stack_exact": ["Python", "FastAPI", "React", "PostgreSQL", "pgvector", "MCP", "Redis",
                                "Docker", "GitHub Actions"],
                "forbidden_claims": ["Terraform", "AWS", "Kubernetes", "MongoDB", "Django", "Flask",
                                     "PyTorch", "TensorFlow", "scikit-learn"],
                "canonical_metrics": [
                    {"value": "6", "unit": "read-only MCP tools", "context": "official MCP stdio server"},
                    {"value": "118", "unit": "passing tests", "context": "pytest"},
                    {"value": "3", "unit": "CI jobs", "context": "GitHub Actions"},
                    {"value": "62", "unit": "cases", "context": "synthetic harness"},
                    {"value": "3", "unit": "live repeats", "context": "harness"},
                    {"value": "558", "unit": "rows", "context": "live repeats"},
                    {"value": "88.2", "unit": "%", "context": "single-agent accuracy"},
                    {"value": "86.0", "unit": "%", "context": "multi-agent accuracy"},
                    {"value": "0.796", "unit": "recall@5", "context": "retrieval"},
                    {"value": "0.00169", "unit": "cost per non-error finding", "context": "single-agent"},
                    {"value": "17", "unit": "prompt-injection cases", "context": "safety harness"},
                    {"value": "153", "unit": "rows", "context": "prompt-injection cases"},
                    {"value": "0", "unit": "wrong non-refusal verdicts", "context": "prompt-injection cases"},
                ],
                "must_include_when_relevant": ["6 read-only MCP tools", "claim-level verbatim citations",
                                               "118 passing tests"],
                "problem_one_liner": "Policy review answers grounded in verbatim evidence, or an explicit refusal.",
                "key_mechanism": "Hybrid retrieval (full-text + pgvector RRF), refusal gate, claim-level citations",
            },
            "CueBolt": {
                "name": "CueBolt",
                "github_url": "https://github.com/BhaveshSab/cuebolt",
                "live_url": "https://bhaveshsab.github.io/Cuebolt/demo/",
                "live_url_requires_login": False,
                "public_overview_url": "https://bhaveshsab.github.io/Cuebolt/demo/",
                "domains": ["genai", "agents"],
                "stack_exact": ["TypeScript", "Node.js", "React 19", "WebRTC", "DeepSeek", "Deepgram",
                                ".NET 8", "LLM tool use", "WebSockets", "Git"],
                "forbidden_claims": ["Terraform", "AWS", "Kubernetes", "Python", "FastAPI", "MongoDB",
                                     "Kafka", "PyTorch", "TensorFlow"],
                "canonical_metrics": [
                    {"value": "3", "unit": "queued clicks", "context": "fenced mid-stream"},
                    {"value": "0", "unit": "stray clicks", "context": "mid-stream focus switch"},
                    {"value": "929", "unit": "ms p95", "context": "time-to-first-command (concurrent)"},
                    {"value": "974", "unit": "ms p95", "context": "time-to-first-command (sequential)"},
                    {"value": "19.0", "unit": "%", "context": "lower mean final-intent-to-action latency"},
                    {"value": "30", "unit": "paired trials", "context": "latency comparison"},
                    {"value": "30", "unit": "acknowledged clicks", "context": "allowlisted actions"},
                ],
                "must_include_when_relevant": ["3 queued clicks fenced mid-stream", "0 stray clicks",
                                               "929 ms p95 time-to-first-command"],
                "problem_one_liner": "Computer-use agent that fences stale actions the moment user intent changes.",
                "key_mechanism": "Four async loops, latest-frame backpressure, intent/UI fencing",
            },
        },
    },
}

FACTS = qa_writer.load_facts(REGRESSION_PROFILE)
JD = "We are hiring an AI Full-Stack Engineer Intern to build FastAPI + React products with PostgreSQL and LLM features."

# ---------------- the exact real-world bad samples ----------------

ASSETFLOW_BAD = (
    "I built AssetFlow as an enterprise resource planning application for tracking equipment. "
    "It runs on Amazon Web Services EC2 with backups stored in Amazon Simple Storage Service and restores in fourteen seconds. "
    "The backend is covered by four hundred fifty-one automated tests, and Terraform keeps the infrastructure reproducible, "
    "ensuring reliability across deploys. You can view the live project and documentation at https://bhaveshsabnani.tech/assetflow"
)

AUDITLENS_BAD = (
    "Building AI systems that prioritize audit precision over vague retrieval requires strict architectural constraints. "
    "I built AuditLens in Python with FastAPI, utilizing a Model Context Protocol server and pgvector retrieval so every finding cites verbatim evidence. "
    "The stack combines Python, FastAPI, and vector search to ground every response in verified documents."
)

CUEBOLT_BAD = (
    "Building CueBolt taught me that computer-use agents need guardrails. "
    "I implemented intent/UI fencing that fenced 3 queued clicks mid-stream with 0 stray clicks at 929 ms p95 time-to-first-command. "
    "Applying this background as an AI Full-Stack Engineer at FPA AI means I'll bring the same rigorous focus. "
    "You can inspect my work and projects at https://bhaveshsabnani.tech"
)

# ---------------- good rewrites (0 lint errors) ----------------

ASSETFLOW_GOOD = (
    "AssetFlow started with a failure mode: two bookings grabbing the same asset during a restore. "
    "I built it as a NestJS and PostgreSQL system on AWS EC2 with S3 backups, using row locks and a GiST exclusion constraint so conflicting allocations can't commit. "
    "A full restore re-fetches from S3 in 14 s and compares every table row by row, and 451 automated checks run in CI alongside 100 HTTP handlers. "
    "I'd rather show you the row-verified restore than claim it's reliable. Repo: https://github.com/BhaveshSab/assetflow"
)

AUDITLENS_GOOD = (
    "AuditLens refuses to answer when the evidence isn't there. "
    "It exposes 6 read-only MCP tools over a FastAPI and PostgreSQL/pgvector backend, and every claim in an answer carries a verbatim citation from the source document. "
    "On a 62-case harness with 3 live repeats, single-agent accuracy hit 88.2% and retrieval scored 0.796 recall@5. "
    "The refusal gate is the part I'm proudest of: 17 prompt-injection cases produced 0 wrong non-refusal verdicts. Repo: https://github.com/BhaveshSab/auditlens"
)

CUEBOLT_GOOD = (
    "CueBolt watches your screen and acts on it, so the hard part was cancelling stale actions when intent changes mid-stream. "
    "I wrote four async loops in TypeScript with latest-frame backpressure and intent/UI fencing. "
    "When focus switched mid-stream, 3 queued clicks were fenced mid-stream and there were 0 stray clicks across 30 paired trials. "
    "Time-to-first-command landed at 929 ms p95 with concurrent loops, and 30 acknowledged clicks all matched the allowlist. Repo: https://github.com/BhaveshSab/cuebolt"
)


# ---------------- helpers ----------------

def _codes(errs) -> set[str]:
    return {e.code for e in errs}


def _lint(text, *, ctx=None, question="", job_title="", maxlength=600, tier=None):
    tier = tier or qa_writer.pick_tier(maxlength, 4)
    return qa_writer.lint_structured(text, facts=FACTS, jd_excerpt=JD, tier=tier,
                                     ctx=ctx or qa_writer.FormContext(), question=question,
                                     job_title=job_title, maxlength=maxlength)


def _norm(text, question=""):
    return qa_writer.normalize_formatting(text, question=question)


def _field(ja_id, label, *, maxlength=600, rows=4):
    return Field(ja_id=ja_id, frame_url="https://forms.example.com/apply", in_shadow_dom=False,
                 tag="textarea", type="textarea", role="", label=label, required=True,
                 rows=rows, maxlength=maxlength)


def _perception(fields):
    return Perception(fields=fields, final_candidates=[], add_section_triggers=[], form_present=True,
                      aria_snapshot="", frames=[], password_present=False, unlabeled_ja_ids=[])


# ---------------- 1. AssetFlow bad draft ----------------

def test_assetflow_bad_draft_stage_b_catches_all_and_stage_a_preserves_facts():
    raw = ASSETFLOW_BAD
    raw_codes = _codes(_lint(raw, question="Describe a project you're proud of."))
    # Stage B on the raw draft must catch every surface-form and factual violation.
    assert {"EXPANDED_ACRONYM", "SPELLED_NUMBER", "AI_CLICHE", "FORBIDDEN_CLAIM",
            "LOGIN_WALLED_URL", "MISSING_REPO_URL", "ROBOTIC_LINK_INTRO"} <= raw_codes

    norm, applied = _norm(raw)
    rules = {a["rule"] for a in applied}
    assert {"acronym_contracted", "spelled_number_to_digits", "link_wrapper_tightened"} <= rules
    # deterministic Stage A normalization
    assert "an ERP" in norm and "enterprise resource planning" not in norm.lower()
    assert "AWS EC2" in norm and "Amazon Web Services" not in norm
    assert "S3" in norm and "Amazon Simple Storage Service" not in norm
    assert "14 seconds" in norm and "fourteen" not in norm.lower()
    assert "451 automated tests" in norm and "four hundred fifty-one" not in norm.lower()
    assert "Code and demo: https://bhaveshsabnani.tech/assetflow" in norm
    assert "You can view the live project and documentation at" not in norm

    norm_codes = _codes(_lint(norm, question="Describe a project you're proud of."))
    # factual errors survive Stage A: Terraform forbidden, 451 unit mismatch, login-walled URL, cliché
    assert "FORBIDDEN_CLAIM" in norm_codes
    assert "UNIT_MISMATCH" in norm_codes
    assert "LOGIN_WALLED_URL" in norm_codes
    assert "AI_CLICHE" in norm_codes
    assert "MISSING_REPO_URL" in norm_codes
    # Stage A actually fixed the surface forms
    assert "EXPANDED_ACRONYM" not in norm_codes
    assert "SPELLED_NUMBER" not in norm_codes
    # Stage A never erases factual claims
    assert "Terraform" in norm and "automated tests" in norm


# ---------------- 2. AuditLens bad draft ----------------

def test_auditlens_bad_draft_lint_codes():
    raw = AUDITLENS_BAD
    raw_codes = _codes(_lint(raw, question="Tell us about your most relevant technical project."))
    assert {"WEAK_OPENER", "AI_CLICHE", "EXPANDED_ACRONYM", "REDUNDANT_RECAP",
            "MISSING_REPO_URL"} <= raw_codes

    norm, applied = _norm(raw)
    assert any(a["before"] == "Model Context Protocol" and a["after"] == "MCP" for a in applied)
    norm_codes = _codes(_lint(norm, question="Tell us about your most relevant technical project."))
    assert {"WEAK_OPENER", "AI_CLICHE", "REDUNDANT_RECAP", "MISSING_REPO_URL"} <= norm_codes
    assert "EXPANDED_ACRONYM" not in norm_codes   # Stage A contracted it; Stage B still catches "utilizing"


# ---------------- 3. CueBolt / FPA AI bad draft following AuditLens ----------------

def test_cuebolt_fpa_bad_draft_repeats_opener_and_flags_title():
    ctx = qa_writer.FormContext()
    audit_norm, _ = _norm(AUDITLENS_BAD)
    qa_writer._record_use(ctx, "AuditLens", audit_norm, FACTS)

    question = "Why do you want to work at FPA AI?"
    job_title = "AI Full-Stack Engineer Intern"

    raw_codes = _codes(_lint(CUEBOLT_BAD, ctx=ctx, question=question, job_title=job_title))
    assert {"REPEATED_OPENER", "CANNED_CLOSER", "ROLE_TITLE_MISMATCH",
            "ROBOTIC_LINK_INTRO", "MISSING_REPO_URL"} <= raw_codes

    norm, applied = _norm(CUEBOLT_BAD)
    assert any(a["rule"] == "link_wrapper_tightened" and a["after"] == "Projects: https://bhaveshsabnani.tech"
               for a in applied)
    norm_codes = _codes(_lint(norm, ctx=ctx, question=question, job_title=job_title))
    assert {"REPEATED_OPENER", "CANNED_CLOSER", "ROLE_TITLE_MISMATCH"} <= norm_codes
    assert "ROBOTIC_LINK_INTRO" not in norm_codes
    # the inflated full-time title is caught, the intern title is not flagged
    ok = CUEBOLT_GOOD.replace("Repo: https://github.com/BhaveshSab/cuebolt",
                              "I'd bring the same focus as an AI Full-Stack Engineer Intern. Repo: https://github.com/BhaveshSab/cuebolt")
    assert "ROLE_TITLE_MISMATCH" not in _codes(_lint(ok, ctx=qa_writer.FormContext(), question=question, job_title=job_title))


# ---------------- 4. good rewrites pass sequentially on one FormDraftContext ----------------

def test_good_rewrites_pass_with_zero_errors_sequentially():
    ctx = qa_writer.FormContext(job_title="AI Full-Stack Engineer Intern")
    cases = [
        ("AssetFlow", ASSETFLOW_GOOD, "Describe a project you're proud of."),
        ("AuditLens", AUDITLENS_GOOD, "Tell us about your most relevant technical project."),
        ("CueBolt", CUEBOLT_GOOD, "Tell us about a hard problem you solved in a computer-use agent."),
    ]
    for name, text, question in cases:
        norm, applied = _norm(text, question=question)
        assert not applied, f"good fixture {name} needed Stage A normalization: {applied}"
        errs = _lint(norm, ctx=ctx, question=question, job_title="AI Full-Stack Engineer Intern")
        assert errs == [], f"{name} good fixture should have 0 errors, got {[(e.code, e.message) for e in errs]}"
        qa_writer._record_use(ctx, name, norm, FACTS)

    assert ctx.used_projects == ["AssetFlow", "AuditLens", "CueBolt"]
    # expected canonical tokens + repo links present, no em-dash, no canned closer
    for text, needles in [
        (ASSETFLOW_GOOD, ["AWS EC2", "S3", "14 s", "451 automated checks", "Repo: https://github.com/BhaveshSab/assetflow"]),
        (AUDITLENS_GOOD, ["MCP", "6 read-only MCP tools", "Repo: https://github.com/BhaveshSab/auditlens"]),
        (CUEBOLT_GOOD, ["3 queued clicks", "0 stray clicks", "929 ms p95", "Repo: https://github.com/BhaveshSab/cuebolt"]),
    ]:
        for n in needles:
            assert n in text, f"missing {n!r}"
        assert "—" not in text and "–" not in text
    # distinct openers
    openers = {qa_writer._first_sentence(t).split()[0] for t in (ASSETFLOW_GOOD, AUDITLENS_GOOD, CUEBOLT_GOOD)}
    assert len(openers) == 3


def test_stage_a_leaves_non_metric_words_and_preserves_values():
    txt = ("First, one example: two projects shipped. I built three queued clicks of latency buffer and "
           "four hundred fifty-one automated checks. It runs on an AWS EC2 box.")
    norm, applied = _norm(txt)
    assert norm.startswith("First, one example: two projects shipped.")
    assert "3 queued clicks" in norm
    assert "451 automated checks" in norm
    assert "an AWS EC2" in norm
    assert any(a["rule"] == "spelled_number_to_digits" for a in applied)


# ---------------- 5. end-to-end 3-box mocked form pass ----------------

def test_three_box_form_bad_draft_rewrite_clean_and_persistent_truth_failure():
    fields = [
        _field("ja-0001", "Describe a project you're proud of."),
        _field("ja-0002", "Tell us about a project where you used RAG or MCP tools."),
        _field("ja-0003", "Tell us about a hard problem you solved in a computer-use agent."),
        _field("ja-0004", "Tell us about a time you shipped something."),
    ]
    perception = _perception(fields)
    gemini = FakeGemini(responses=[
        # box 1: AssetFlow bad -> targeted rewrite -> clean
        {"answer": ASSETFLOW_BAD, "needs_human": False},
        {"answer": ASSETFLOW_GOOD, "needs_human": False},
        # box 2: AuditLens bad -> targeted rewrite -> clean
        {"answer": AUDITLENS_BAD, "needs_human": False},
        {"answer": AUDITLENS_GOOD, "needs_human": False},
        # box 3: CueBolt bad -> targeted rewrite -> clean
        {"answer": CUEBOLT_BAD, "needs_human": False},
        {"answer": CUEBOLT_GOOD, "needs_human": False},
        # box 4: persistent FACT_UNVERIFIED (invented number survives the rewrite)
        {"answer": "I cut deploy time by 87% on AssetFlow and shipped it solo.", "needs_human": False},
        {"answer": "I cut deploy time by 87% on AssetFlow and shipped it solo.", "needs_human": False},
    ])
    ctx = qa_writer.FormContext()
    actions, ctx, warnings = map_perception(
        perception, REGRESSION_PROFILE, client=gemini, jd_excerpt=JD, resume_path="",
        ctx=ctx, job_title="AI Full-Stack Engineer Intern")

    by_id = {a.ja_id: a for a in actions}
    # 3 boxes drafted -> rewritten once each -> clean fills
    assert [by_id[f"ja-000{i}"].action for i in (1, 2, 3)] == ["fill", "fill", "fill"]
    assert by_id["ja-0001"].value == ASSETFLOW_GOOD
    assert by_id["ja-0002"].value == AUDITLENS_GOOD
    assert by_id["ja-0003"].value == CUEBOLT_GOOD
    assert len(gemini.prompts) == 8

    # rewrite prompt #1 carries the exact linter codes + canonical facts for AssetFlow
    rw1 = gemini.prompts[1]
    assert "[FORBIDDEN_CLAIM]" in rw1 and "[LOGIN_WALLED_URL]" in rw1 and "[UNIT_MISMATCH]" in rw1
    assert "github.com/BhaveshSab/assetflow" in rw1
    assert "AI Full-Stack Engineer Intern" in rw1
    # rewrite prompt #2 (AuditLens) carries opener / cliché / recap / repo codes
    rw2 = gemini.prompts[3]
    assert "[WEAK_OPENER]" in rw2 and "[AI_CLICHE]" in rw2 and "[REDUNDANT_RECAP]" in rw2 and "[MISSING_REPO_URL]" in rw2
    # rewrite prompt #3 (CueBolt) carries canned closer + title mismatch + missing repo link
    rw3 = gemini.prompts[5]
    assert "[CANNED_CLOSER]" in rw3 and "[ROLE_TITLE_MISMATCH]" in rw3 and "[MISSING_REPO_URL]" in rw3

    # box 4: persistent FACT_UNVERIFIED after rewrite -> blank + needs_human + warnings populated
    bad = by_id["ja-0004"]
    assert bad.action == "skip" and bad.needs_human is True and bad.value == ""
    assert any("FACT_UNVERIFIED" in w and "87" in w for w in warnings)
    assert any("Tell us about a time" in w for w in warnings)
    # warnings from the clean rewrites record what was fixed
    assert sum(1 for w in warnings if "[REWRITE]" in w) == 3
    assert ctx.used_projects == ["AssetFlow", "AuditLens", "CueBolt"]
    assert ctx.job_title == "AI Full-Stack Engineer Intern"

    # compact lint summary for CLI / Telegram
    result = SimpleNamespace(filled=3, needs_review=1, qa_lint_warnings=warnings)
    line = telegram_cards.lint_summary(result)
    assert line.startswith("3 filled, 1 flagged for review [")
    assert "FACT_UNVERIFIED" in line


def test_persistent_forbidden_claim_after_rewrite_blanks_box():
    gemini = FakeGemini(responses=[
        {"answer": "AssetFlow runs on Terraform with AWS EC2 and 451 automated checks. Repo: https://github.com/BhaveshSab/assetflow",
         "needs_human": False},
        {"answer": "AssetFlow runs on Terraform with AWS EC2 and 451 automated checks. Repo: https://github.com/BhaveshSab/assetflow",
         "needs_human": False},
    ])
    res = qa_writer.write_answer(gemini, "Describe a project you're proud of.", facts=FACTS,
                                 jd_excerpt=JD, ctx=qa_writer.FormContext(),
                                 maxlength=600, rows=4, job_title="AI Full-Stack Engineer Intern")
    assert len(gemini.prompts) == 2
    assert res["needs_human"] is True and res["text"] == ""
    assert any("FORBIDDEN_CLAIM" in w and "Terraform" in w for w in res["warnings"])


def test_rewrite_uses_projects_named_in_draft():
    """The rewrite prompt must include the facts of the project the draft actually talks about."""
    gemini = FakeGemini(responses=[
        {"answer": ASSETFLOW_BAD, "needs_human": False},
        {"answer": ASSETFLOW_GOOD, "needs_human": False},
    ])
    res = qa_writer.write_answer(gemini, "Describe a project you're proud of.", facts=FACTS,
                                 jd_excerpt=JD, ctx=qa_writer.FormContext(), maxlength=600, rows=4)
    assert res["needs_human"] is False
    assert "AssetFlow" in gemini.prompts[1]
    assert "github.com/BhaveshSab/assetflow" in gemini.prompts[1]
    assert any("[REWRITE]" in w for w in res["warnings"])


# ---------------- job_title plumbing + overlay tooltip ----------------

class _FakePage:
    def __init__(self, h1="", title=""):
        self._h1, self._title = h1, title

    def inner_text(self, sel, timeout=0):
        if sel == "h1" and self._h1:
            return self._h1
        raise RuntimeError("no element")

    def title(self):
        return self._title


def test_capture_job_title_keeps_intern_suffix_and_falls_back_to_title():
    assert landing.capture_job_title(_FakePage(h1="AI Full-Stack Engineer Intern")) == "AI Full-Stack Engineer Intern"
    assert landing.capture_job_title(_FakePage(title="AI Full-Stack Engineer Intern | FPA AI")) == "AI Full-Stack Engineer Intern"
    assert landing.capture_job_title(_FakePage(title="Backend Intern - Acme Corp")) == "Backend Intern"
    assert landing.capture_job_title(_FakePage()) == ""


def test_landing_result_carries_job_title(monkeypatch):
    monkeypatch.setattr(landing, "_run_landing_core",
                        lambda page, cfg, jd_excerpt_out=None: landing.LandingResult("form", 0, "ok", "jd", "1"))
    res = landing.run_landing(_FakePage(h1="AI Full-Stack Engineer Intern"), object())
    assert res.status == "form" and res.job_title == "AI Full-Stack Engineer Intern"


def test_runner_uses_scraped_job_title_in_qa_context():
    """Sanity: the FormContext passed by runner carries job_title; mapper threads it into prompts."""
    gemini = FakeGemini(responses=[
        {"answer": CUEBOLT_BAD, "needs_human": False},
        {"answer": CUEBOLT_GOOD, "needs_human": False},
    ])
    ctx = qa_writer.FormContext()
    perception = _perception([_field("ja-0001", "Why do you want to work at FPA AI?")])
    actions, ctx, warnings = map_perception(
        perception, REGRESSION_PROFILE, client=gemini, jd_excerpt=JD, resume_path="",
        ctx=ctx, job_title="AI Full-Stack Engineer Intern")
    assert ctx.job_title == "AI Full-Stack Engineer Intern"
    assert "AI Full-Stack Engineer Intern" in gemini.prompts[0]
    assert "[ROLE_TITLE_MISMATCH]" in gemini.prompts[1]
    assert actions[0].action == "fill" and actions[0].value == CUEBOLT_GOOD
    assert any(w.startswith("Why do you want") and "[REWRITE]" in w for w in warnings)
