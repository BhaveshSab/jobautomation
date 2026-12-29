"""Offline regression tests for the outreach upgrade spec (new linter rules, dynamic project ordering,
regenerate-drafts safety guarantees). All network access is mocked/blocked."""
from __future__ import annotations

import base64
import email
import json

import pytest

from jobautomation.autofill.qa_writer import lint_structured, load_facts
from jobautomation.db import Database
from jobautomation.draft_rules import INTRO_LINE, RESUME_SHARE_LINE
from jobautomation.models import Lead
from jobautomation.profile import load_profile
from jobautomation import project_ranker


def _facts():
    return load_facts(load_profile())


def _codes(errs, severity="hard"):
    return {e.code for e in errs if e.severity == severity}


def _lint(body, *, subject="Payment webhooks + backend intern", role="Order state + payment webhooks (intern)",
          email_meta=None, attach_resume=False, company_text="", jd_excerpt="", job_title=None):
    meta = {
        "kind": "cold",
        "role_title": role,
        "greeting": "Hi Joe,",
        "featured_project": "VendorBridge",
        "recipient_email": "joe@goldbelly.com",
        "recipient_role": "CEO",
        "recipient_first": "Joe",
        "company": "Goldbelly",
    }
    if email_meta:
        meta.update(email_meta)
    return lint_structured(
        body, facts=_facts(), jd_excerpt=jd_excerpt or role, tier=("email", 0, 500),
        job_title=role if job_title is None else job_title, mode="email", email_meta=meta,
        attach_resume=attach_resume, company_text=company_text, subject=subject)


def _cold_body(*, greeting="Hi Joe,", opener=None, project_para=None, closer=None, resume_line=True,
               links=None, signoff="Thanks,\nBhavesh Sabnani", intro=True):
    opener = opener or ("Duplicate webhooks can double-credit an invoice, which is close to what I have built.")
    intro_part = (" " + INTRO_LINE) if intro else ""
    project_para = project_para or (
        "In VendorBridge I built an append-only double-entry AP ledger on PostgreSQL and Prisma with row locks, "
        "signed Stripe webhook settlement, and 692 automated checks. I also built AssetFlow in NestJS with "
        "451 automated checks and a 14 s row-verified S3 restore.")
    closer = closer if closer is not None else "I'd be glad to pick up one concrete backend or infra task and run with it."
    links = links or (
        "VendorBridge: https://github.com/BhaveshSab/VendorBridge-kagnus (demo in README)\n"
        "AssetFlow: https://github.com/BhaveshSab/assetflow (demo in README)\n"
        "Portfolio: https://bhaveshsabnani.tech")
    parts = [greeting, opener + intro_part + " " + project_para]
    if closer:
        parts.append(closer)
    if resume_line:
        parts.append(RESUME_SHARE_LINE)
    parts.append(links)
    parts.append(signoff)
    return "\n\n".join(parts)


# 1) COMPANY_SUMMARY_OPENER
def test_company_summary_opener_rejected_and_problem_opener_accepted():
    bad = _cold_body(opener="Goldbelly sells gift cards, monthly subscriptions and limited drops like the Christmas PieCaken.")
    codes = _codes(_lint(bad, company_text="Goldbelly sells gift cards, monthly subscriptions and limited drops."))
    assert "COMPANY_SUMMARY_OPENER" in codes
    good = _cold_body()
    codes_good = _codes(_lint(good, company_text="Goldbelly sells gift cards, monthly subscriptions and limited drops."))
    assert "COMPANY_SUMMARY_OPENER" not in codes_good
    assert "MISSING_INTRO_LINE" not in codes_good


# 2) MISSING_INTRO_LINE
def test_missing_intro_line_caught():
    bad = _cold_body(intro=False)
    assert "MISSING_INTRO_LINE" in _codes(_lint(bad))
    good = _cold_body()
    assert "MISSING_INTRO_LINE" not in _codes(_lint(good))


# 3) dynamic project ordering
def test_dynamic_project_ordering_fixtures():
    prof = load_profile()
    # Goldbelly: webhooks / payments -> VendorBridge before AssetFlow
    assert project_ranker.expected_order(profile=prof, company="Goldbelly",
                                         role="Order state + payment webhooks (intern)",
                                         subject="Order state + payment webhooks (intern)",
                                         jd_text="order state, payment webhooks, checkout, subscriptions") == \
        ["VendorBridge", "AssetFlow"]
    # Bitmovin: Docker / K8s / Terraform -> AssetFlow before VendorBridge
    assert project_ranker.expected_order(profile=prof, company="Bitmovin",
                                         role="Docker + Kubernetes encoding stack (intern)",
                                         subject="Docker + Kubernetes encoding stack (intern)",
                                         jd_text="Docker, Kubernetes, Terraform, AWS, CI/CD, backups") == \
        ["AssetFlow", "VendorBridge"]
    # Scale AI: prompt-injection / evals / agent -> AuditLens before CueBolt
    assert project_ranker.expected_order(profile=prof, company="Scale AI",
                                         role="Prompt-injection evals + agent intern",
                                         subject="Prompt-injection evals + agent intern",
                                         jd_text="prompt-injection evals, agents, Python") == \
        ["AuditLens", "CueBolt"]
    # LamaxAI: RAG / FastAPI / pgvector -> AuditLens before CueBolt
    assert project_ranker.expected_order(profile=prof, company="LamaxAI",
                                         role="AI backend intern",
                                         subject="RAG + FastAPI backend intern",
                                         jd_text="Build RAG pipelines with FastAPI, pgvector and MCP tools") == \
        ["AuditLens", "CueBolt"]
    # AlgoUniversity: Teaching & Software Engineering Intern -> Teaching kept in subject + DSA/C++/LeetCode surfaced
    # + AssetFlow before VendorBridge
    from jobautomation.prompts import build_draft_prompt
    order = project_ranker.expected_order(profile=prof, company="AlgoUniversity",
                                          role="Teaching & Software Engineering Intern",
                                          subject="Application: Teaching & Software Engineering Intern",
                                          jd_text="DSA, C++, algorithms")
    assert order == ["AssetFlow", "VendorBridge"]
    prompt = build_draft_prompt(
        Lead(company="AlgoUniversity", domain="algouniversity.com", role="Teaching & Software Engineering Intern",
             source="paste", raw_text="Role: Teaching & Software Engineering Intern. Skills: C++, DSA, algorithms."),
        prof)
    assert "Project #1 (LEAD" in prompt and "AssetFlow" in prompt.split("Project #1 (LEAD")[1].splitlines()[0]
    for token in ("Teaching", "C++", "250+ LeetCode", "Codeforces"):
        assert token in prompt


# 4) DANGLING_DEMO_TEXT
def test_dangling_demo_text_lint():
    bad = _cold_body(links=(
        "VendorBridge: https://github.com/BhaveshSab/VendorBridge-kagnus (Demo video available here)\n"
        "AssetFlow: https://github.com/BhaveshSab/assetflow\n"
        "Portfolio: https://bhaveshsabnani.tech"))
    # "(Demo video available here)" with no URL directly after it is dangling
    assert "DANGLING_DEMO_TEXT" in _codes(_lint(bad))
    ok_readme = _cold_body(links=(
        "VendorBridge: https://github.com/BhaveshSab/VendorBridge-kagnus (demo in README)\n"
        "AssetFlow: https://github.com/BhaveshSab/assetflow (demo in README)\n"
        "Portfolio: https://bhaveshsabnani.tech"))
    assert "DANGLING_DEMO_TEXT" not in _codes(_lint(ok_readme))
    ok_demo = _cold_body(links=(
        "CueBolt: https://github.com/BhaveshSab/cuebolt demo: https://bhaveshsab.github.io/Cuebolt/demo/\n"
        "AssetFlow: https://github.com/BhaveshSab/assetflow (demo in README)\n"
        "Portfolio: https://bhaveshsabnani.tech"))
    assert "DANGLING_DEMO_TEXT" not in _codes(_lint(ok_demo, subject="Computer-use agent intern",
                                                   role="Computer-use agent intern"))


# 5) REDUNDANT_PROFILE_LINK
def test_redundant_profile_link_and_generic_labels_rejected():
    with_profile = _cold_body(links=(
        "VendorBridge: https://github.com/BhaveshSab/VendorBridge-kagnus (demo in README)\n"
        "AssetFlow: https://github.com/BhaveshSab/assetflow (demo in README)\n"
        "Portfolio: https://bhaveshsabnani.tech\nGitHub: https://github.com/BhaveshSab"))
    assert "REDUNDANT_PROFILE_LINK" in _codes(_lint(with_profile))
    generic = _cold_body(links=(
        "Project: https://github.com/BhaveshSab/VendorBridge-kagnus (demo in README)\n"
        "Second project: https://github.com/BhaveshSab/assetflow (demo in README)\n"
        "Portfolio: https://bhaveshsabnani.tech"))
    assert "REDUNDANT_PROFILE_LINK" in _codes(_lint(generic))
    clean = _cold_body()
    assert "REDUNDANT_PROFILE_LINK" not in _codes(_lint(clean))


# 6) GENERIC_GREETING_WHEN_NAMED
def test_generic_greeting_when_named_rejected():
    meta = {"recipient_email": "shravan@neuracamp.com", "recipient_first": "Shravan",
            "recipient_role": "Founder", "company": "NeuraCamp", "greeting": "Hi Shravan,"}
    bad = _cold_body(greeting="Hi team,")
    assert "GENERIC_GREETING_WHEN_NAMED" in _codes(_lint(bad, email_meta=meta, subject="Frontend intern",
                                                        role="Frontend Intern"))
    good = _cold_body(greeting="Hi Shravan,")
    assert "GENERIC_GREETING_WHEN_NAMED" not in _codes(_lint(good, email_meta=meta, subject="Frontend intern",
                                                            role="Frontend Intern"))


# 7) MISSING_SIGN_OFF
def test_strict_signoff_requires_thanks_and_full_name():
    bare = _cold_body(signoff="Bhavesh")
    assert "MISSING_SIGN_OFF" in _codes(_lint(bare))
    no_thanks = _cold_body(signoff="Bhavesh Sabnani")
    assert "MISSING_SIGN_OFF" in _codes(_lint(no_thanks))
    good = _cold_body(signoff="Thanks,\nBhavesh Sabnani")
    assert "MISSING_SIGN_OFF" not in _codes(_lint(good))


# 8) WRONG_RECIPIENT_CTA
def test_wrong_recipient_cta_for_non_engineering_recipient():
    meta = {"recipient_email": "anuja.vagh@bitmovin.com", "recipient_first": "Anuja",
            "recipient_role": "Senior Director of Strategic Accounts", "company": "Bitmovin",
            "greeting": "Hi Anuja,"}
    bad = _cold_body(
        greeting="Hi Anuja,",
        opener="Encoding jobs that stall on retries can pile up stale artifacts, which is close to the recovery work I have done.",
        project_para=("In AssetFlow I built a NestJS and PostgreSQL ERP with Terraform on AWS EC2, 451 automated checks "
                      "and a 14 s row-verified S3 restore. I also built VendorBridge with a row-locked double-entry ledger."),
        closer="Happy to take something scoped like encoding work off your plate as a remote intern.",
        links=("AssetFlow: https://github.com/BhaveshSab/assetflow (demo in README)\n"
               "VendorBridge: https://github.com/BhaveshSab/VendorBridge-kagnus (demo in README)\n"
               "Portfolio: https://bhaveshsabnani.tech"))
    errs = _lint(bad, subject="Docker + Kubernetes encoding stack (intern)",
                 role="Docker + Kubernetes encoding stack (intern)", email_meta=meta)
    assert "WRONG_RECIPIENT_CTA" in _codes(errs)
    good = _cold_body(
        greeting="Hi Anuja,",
        opener="Encoding jobs that stall on retries can pile up stale artifacts, which is close to the recovery work I have done.",
        project_para=("In AssetFlow I built a NestJS and PostgreSQL ERP with Terraform on AWS EC2, 451 automated checks "
                      "and a 14 s row-verified S3 restore. I also built VendorBridge with a row-locked double-entry ledger."),
        closer="Since you're in strategic accounts, could you point me to who owns backend or infra engineering, or forward my resume?",
        links=("AssetFlow: https://github.com/BhaveshSab/assetflow (demo in README)\n"
               "VendorBridge: https://github.com/BhaveshSab/VendorBridge-kagnus (demo in README)\n"
               "Portfolio: https://bhaveshsabnani.tech"))
    errs_good = _lint(good, subject="Docker + Kubernetes encoding stack (intern)",
                      role="Docker + Kubernetes encoding stack (intern)", email_meta=meta)
    assert "WRONG_RECIPIENT_CTA" not in _codes(errs_good)


# 9) SUSPECT_ATTACHMENT_PDF + FALSE_ATTACHMENT_CLAIM
def test_suspect_small_pdf_and_false_attachment_claim():
    body = _cold_body(resume_line=True).replace(RESUME_SHARE_LINE, "My CV is attached.")
    meta = {"attachment_size_bytes": 9000}
    errs = _lint(body, email_meta=meta, attach_resume=True)
    assert "SUSPECT_ATTACHMENT_PDF" in _codes(errs, "warn")
    body_false = _cold_body(resume_line=True).replace(RESUME_SHARE_LINE, "My resume is attached.")
    errs_false = _lint(body_false, attach_resume=False)
    assert "FALSE_ATTACHMENT_CLAIM" in _codes(errs_false, "hard")


# 10) regenerate-drafts integration test (mocked SQLite + Gmail)
class _FakeGemini:
    def draft_email(self, prompt):
        return {
            "fit": "backend",
            "subject": "Payment webhooks + backend intern",
            "body": ("Hi Ada,\n\n"
                     "Duplicate webhook retries on billing events can double-credit an invoice, which is close to what I have built. "
                     "In VendorBridge I built an append-only double-entry AP ledger on PostgreSQL and Prisma with row locks, "
                     "signed Stripe webhook settlement, and 692 automated checks. I also built AssetFlow in NestJS with "
                     "451 automated checks and a 14 s row-verified S3 restore.\n\n"
                     "I'd be glad to pick up one concrete backend or infra task and run with it.\n\n"
                     "Thanks,\nBhavesh Sabnani"),
            "resume_track": "backend",
            "matched_project": "VendorBridge",
            "one_line_hook": "webhooks",
            "personalization_evidence": "webhooks",
        }


def _raw_with_attachment(body_text="old body", subject="Old subject"):
    from email.mime.base import MIMEBase
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText
    from email import encoders
    msg = MIMEMultipart()
    msg["From"] = "Bhavesh Sabnani <bhavesh@example.com>"
    msg["To"] = "ada@example.com"
    msg["Subject"] = subject
    msg.attach(MIMEText(body_text, "plain", "utf-8"))
    part = MIMEBase("application", "pdf")
    part.set_payload(b"%PDF-1.4 fake resume bytes " * 400)
    encoders.encode_base64(part)
    part.add_header("Content-Disposition", "attachment", filename="resume.pdf")
    msg.attach(part)
    return base64.urlsafe_b64encode(msg.as_bytes()).decode().rstrip("=")


def test_gmail_update_draft_preserves_attachments(settings, monkeypatch):
    import jobautomation.gmail as gm

    monkeypatch.setattr(gm, "_access_token", lambda s: "tok")
    raw = _raw_with_attachment()
    calls = {}

    class _Resp:
        def __init__(self, status, payload):
            self.status_code = status
            self._payload = payload
            self.text = json.dumps(payload)

        def json(self):
            return self._payload

    class _Requests:
        @staticmethod
        def get(url, headers=None, params=None, timeout=None):
            if "/drafts/d1" in url:
                return _Resp(200, {"id": "d1", "message": {"id": "m1", "threadId": "t1"}})
            if "/messages/m1" in url:
                return _Resp(200, {"id": "m1", "raw": raw})
            raise AssertionError(f"unexpected GET {url}")

        @staticmethod
        def put(url, headers=None, json=None, timeout=None):
            calls["url"] = url
            calls["json"] = json
            return _Resp(200, {"id": "d1", "message": {"id": "m1", "threadId": "t1"}})

    import requests
    monkeypatch.setattr(requests, "get", _Requests.get)
    monkeypatch.setattr(requests, "put", _Requests.put)
    res = gm.update_draft(settings, "d1", subject="New subject", body="New body text", to_addr="ada@example.com")
    assert res["id"] == "d1" and calls["url"].endswith("/drafts/d1")
    sent_raw = calls["json"]["message"]["raw"]
    parsed = email.message_from_bytes(base64.urlsafe_b64decode(sent_raw + "=" * (-len(sent_raw) % 4)))
    assert parsed["Subject"] == "New subject"
    text_parts = [p.get_payload(decode=True).decode() for p in parsed.walk()
                  if p.get_content_type() == "text/plain"]
    assert any("New body text" in t for t in text_parts)
    atts = [(p.get_filename(), p.get_payload(decode=True)) for p in parsed.walk() if p.get_filename()]
    assert atts and atts[0][0] == "resume.pdf" and atts[0][1].startswith(b"%PDF-1.4 fake resume bytes")


def test_regenerate_drafts_integration(settings, db, monkeypatch):
    import jobautomation.gmail as gm
    import jobautomation.regenerate as regen

    # 6 unsent drafts + 1 already-sent row (must never be touched)
    unsent_ids = []
    for i in range(6):
        lead = Lead(
            company=f"Company {i}", domain=f"c{i}.com", source="rss:Inc42", role="Order state + payment webhooks (intern)",
            contact_name="Ada Lovelace", contact_first="Ada", contact_role="CTO", contact_email=f"ada@c{i}.com",
            subject="Old payment subject", body="Hi team,\n\nOld body.\n\nBhavesh",
            resume_track="backend", status="gmail_draft", gmail_draft_id=f"d{i}", attach_resume=False,
            raw_text="Hiring backend intern for payments, webhooks and order state.")
        lid = db.insert_lead(lead)
        unsent_ids.append(lid)
    sent_id = db.insert_lead(Lead(
        company="SentCo", domain="sent.com", source="rss:Inc42", role="Backend intern",
        contact_name="Old Recipient", contact_first="Old", contact_role="CTO", contact_email="old@sent.com",
        subject="Sent subject", body="Already sent body", resume_track="backend", status="sent",
        gmail_draft_id="dsent", raw_text="old"))
    sent_before = dict(db.get_lead(sent_id))

    update_calls = []
    create_calls = []

    def fake_get_draft(settings_, draft_id):
        if draft_id == "dsent":
            raise AssertionError("sent row draft must never be inspected")
        return {"id": draft_id, "attachments": [{"filename": "resume.pdf", "size": 9000}]}

    def fake_update_draft(settings_, draft_id, *, subject, body, to_addr="", attachment_path=None):
        update_calls.append({"draft_id": draft_id, "subject": subject, "body": body, "to_addr": to_addr,
                             "attachment_path": attachment_path})
        return {"id": draft_id, "message_id": f"m-{draft_id}", "threadId": f"t-{draft_id}",
                "attachments": [{"filename": "resume.pdf", "size": 9000}]}

    def fake_create_draft(*a, **k):
        create_calls.append((a, k))
        raise AssertionError("no duplicate drafts.create expected when drafts.update succeeds")

    def forbidden_send(*a, **k):
        raise AssertionError("emails must never be sent by regenerate-drafts")

    monkeypatch.setattr(gm, "get_draft", fake_get_draft)
    monkeypatch.setattr(gm, "update_draft", fake_update_draft)
    monkeypatch.setattr(gm, "create_draft", fake_create_draft)
    monkeypatch.setattr(gm, "send_or_draft", forbidden_send)
    monkeypatch.setattr(gm, "delete_draft", forbidden_send)
    monkeypatch.setattr(regen.gmail, "get_draft", fake_get_draft)
    monkeypatch.setattr(regen.gmail, "update_draft", fake_update_draft)
    monkeypatch.setattr(regen.gmail, "create_draft", fake_create_draft)
    monkeypatch.setattr(regen.gmail, "send_or_draft", forbidden_send)
    monkeypatch.setattr(regen.gmail, "delete_draft", forbidden_send)

    out_lines = []
    res = regen.regenerate_drafts(settings, db, dry_run=False, apply=True, gemini=_FakeGemini(),
                                  profile=load_profile(), out=out_lines.append)
    assert res["selected"] == 6
    assert res["updated"] == 6
    assert res["discovery_calls"] == 0 and res["email_lookup_calls"] == 0 and res["emails_sent"] == 0
    assert len(update_calls) == 6 and len(create_calls) == 0
    assert {c["draft_id"] for c in update_calls} == {f"d{i}" for i in range(6)}
    from jobautomation.draft_rules import COLD_INTERNSHIP_LINE, COLD_OPENING_PREFIX
    for c in update_calls:
        assert INTRO_LINE in c["body"]
        assert COLD_INTERNSHIP_LINE in c["body"] and "I've attached my resume" in c["body"]
        assert "I've been following your work" not in c["body"]
        assert "Recently, I worked on" not in c["body"] and "which taught me how to" not in c["body"]
        assert c["body"].endswith("Thanks,\nBhavesh Sabnani")
        assert "VendorBridge: https://github.com/BhaveshSab/VendorBridge-kagnus (demo in README)" in c["body"]
        assert "GitHub: https://github.com/BhaveshSab" not in c["body"]
        assert "VendorBridge" in c["body"].split("AssetFlow")[0]  # payments -> VendorBridge leads
    # sent row untouched
    sent_after = dict(db.get_lead(sent_id))
    assert sent_after["status"] == "sent" and sent_after["body"] == sent_before["body"]
    assert sent_after["subject"] == sent_before["subject"]
    # attachments preserved flag from existing Gmail draft
    for lid in unsent_ids:
        row = db.get_lead(lid)
        assert row["status"] == "gmail_draft"
        assert row["gmail_draft_id"] == f"d{unsent_ids.index(lid)}"
        assert row["attach_resume"] == 1
        assert INTRO_LINE in row["body"]
