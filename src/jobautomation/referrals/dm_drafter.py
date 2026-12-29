"""Referral DM drafter — canonical templates only, no cold-open, no AI fluff.

Every draft passes through qa_writer's shared linter (zero em-dashes, AI-cliché
list, verified-number truth gate with the job_id treated as JD context).
One targeted rewrite is attempted on lint failure; surviving hard failures
flag needs_human=true and are never auto-sent anywhere (all channels are
human-in-the-loop by construction).
"""
from __future__ import annotations

import logging
import re

from ..autofill.qa_writer import facts_allow_urls, load_facts, lint_structured
from ..draft_rules import classify_role_kind, intro_line

log = logging.getLogger("jobauto.referrals.dm")

# ---------------- canonical templates (spec §3.7 + Addendum) ----------------
DM_NEW_PEC = (
    "Hi {first_name}, thanks for connecting! Fellow PEC Chandigarh student here (3rd-year B.Tech EE). "
    "I saw you're on the engineering side at {company}, and I'm applying for {role_title} (ID: {job_id}): {job_url}.\n\n"
    "Quick proof of my work: I built {project_name} ({project_github_url}), {one_verified_proof_line}. "
    "Portfolio: https://bhaveshsabnani.tech.\n\n"
    "If it looks like a fit, would you be open to referring me? Happy to drop my PDF resume right here. Thanks either way!"
)
DM_NEW_OTHER = (
    "Hi {first_name}, thanks for connecting! I'm a 3rd-year B.Tech EE student at PEC Chandigarh applying for "
    "{role_title} at {company} (ID: {job_id}): {job_url}.\n\n"
    "Relevant work: I built {project_name} ({project_github_url}), {one_verified_proof_line}. "
    "Portfolio: https://bhaveshsabnani.tech.\n\n"
    "If you have a minute and think I'm a fit, I'd really appreciate a referral. Happy to send my resume PDF "
    "here. No worries if you're busy!"
)
DM_CONN_PEC = (
    "Hi {first_name}, hope you're doing well! Fellow PEC Chandigarh student here (3rd-year B.Tech EE). "
    "I noticed you're at {company}, and I'm applying for {role_title} (ID: {job_id}): {job_url}.\n\n"
    "Quick proof of my work: I built {project_name} ({project_github_url}), {one_verified_proof_line}. "
    "Portfolio: https://bhaveshsabnani.tech.\n\n"
    "If it looks like a fit, would you be open to referring me? Happy to send my PDF resume right here. "
    "No worries if you're busy!"
)
DM_CONN_OTHER = (
    "Hi {first_name}, hope you're doing well! I'm a 3rd-year B.Tech EE student at PEC Chandigarh applying for "
    "{role_title} at {company} (ID: {job_id}): {job_url}.\n\n"
    "Relevant work: I built {project_name} ({project_github_url}), {one_verified_proof_line}. "
    "Portfolio: https://bhaveshsabnani.tech.\n\n"
    "If you have a minute and think I'm a fit, I'd really appreciate a referral. Happy to drop my resume PDF "
    "here. No worries if you're swamped!"
)
NOTE_PEC = (
    "Hi {first_name}, fellow PEC Chandigarh student (3rd-yr EE) applying for {role_title} at {company}. "
    "Would love to connect!"
)
NOTE_OTHER = (
    "Hi {first_name}, I'm a 3rd-yr EE student shipping {primary_domain} projects and applying to {company}. "
    "Would love to connect!"
)
FOLLOWUP = (
    "Hi {first_name}, just bubbling this up in case it got buried. Totally fine if you're swamped, and thanks "
    "again for connecting! Here's the role again if you get a sec: {job_url}"
)

_dm_tier = ("dm", 65, 115)


def first_name_of(full_name: str) -> str:
    parts = (full_name or "").strip().split()
    return parts[0] if parts else "there"


def _facts(profile: dict | None):
    profile = profile or {}
    return load_facts(profile)


def _featured(profile: dict, facts, jd_excerpt: str) -> str:
    jd = jd_excerpt or ""
    try:
        match = facts.match_role(jd)
        feat = (match or {}).get("featured_project") or ""
        if feat:
            return feat
    except Exception:
        pass
    bank = facts.project_bank
    return next(iter(bank), "AssetFlow")


def _proof_line(facts, project: str, jd_excerpt: str) -> str:
    bank = facts.project_bank
    p = bank.get(project) or {}
    caps = [str(c) for c in (p.get("capabilities") or []) if str(c).strip()]
    metrics = [str(m) for m in (p.get("verified_metrics") or []) if str(m).strip()]
    # prefer an evidence line whose numbers are JD-verified (they all are canonical)
    descriptor = ("a " + caps[0]) if caps else f"the {project} project"
    if metrics:
        proof = f"{descriptor} with {metrics[0]}" + (f" and {metrics[1]}" if len(metrics) > 1 else "")
    else:
        proof = descriptor
    return proof[:220]


def _one_verified_proof_line(facts, project: str, jd_excerpt: str) -> str:
    return _proof_line(facts, project, jd_excerpt)


def _prospect_email(prospect) -> str:
    try:
        if hasattr(prospect, "keys"):
            return str(prospect.get("email") or "").strip()
        return str(getattr(prospect, "email", "") or "").strip()
    except Exception:
        return ""


def _clean_company(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "")).strip()[:80]


def build_dm(profile: dict | None, prospect, campaign, *, client=None, jd_excerpt: str = "",
             facts=None) -> dict:
    """Assemble a referral DM. Returns {text, template_variant, needs_human, lint_warnings,
    project, project_github_url}."""
    profile = profile or {}
    facts = facts or _facts(profile)
    ref_cfg = ((profile or {}).get("referrals") or {})
    # Templates never carry employer names or live-demo URLs (by construction); the
    # proof line always quotes the project's verified GitHub repo from the proof bank.
    _ = bool(ref_cfg.get("omit_former_employer", True))

    jd = jd_excerpt or str(campaign["jd_excerpt"] if hasattr(campaign, "keys") else getattr(campaign, "jd_excerpt", "") or "")
    role_title = str((campaign["role_title"] if hasattr(campaign, "keys") else getattr(campaign, "role_title", "")) or "").strip()
    company = _clean_company((campaign["company_name"] if hasattr(campaign, "keys") else getattr(campaign, "company_name", "")))
    job_id = str((campaign["job_id"] if hasattr(campaign, "keys") else getattr(campaign, "job_id", "")) or "").strip()
    job_url = str((campaign["job_url"] if hasattr(campaign, "keys") else getattr(campaign, "job_url", "")) or "").strip()

    tier = str((prospect["tier"] if hasattr(prospect, "keys") else getattr(prospect, "tier", "")) or "")
    is_existing = bool((prospect["is_existing_connection"] if hasattr(prospect, "keys")
                        else getattr(prospect, "is_existing_connection", 0)))
    full_name = str((prospect["full_name"] if hasattr(prospect, "keys") else getattr(prospect, "full_name", "")))
    first = first_name_of(full_name)

    project = _featured(profile, facts, jd)
    pbank = facts.project_bank.get(project) or {}
    github_url = str(pbank.get("github_url") or pbank.get("url") or "").strip()
    proof = _one_verified_proof_line(facts, project, jd)

    if is_existing:
        template = DM_CONN_PEC if tier == "0_connected_pec" else DM_CONN_OTHER
        variant = "existing_connection"
    else:
        template = DM_NEW_PEC if tier == "1_pec" else DM_NEW_OTHER
        variant = "newly_accepted"

    text = template.format(first_name=first, company=company, role_title=role_title, job_id=job_id,
                           job_url=job_url, project_name=project, project_github_url=github_url,
                           one_verified_proof_line=proof)

    lint_jd = f"{jd} {job_id} {role_title} {company} {job_url}"
    lint_facts = facts_allow_urls(facts, [job_url] if job_url else [])
    lint_to = _prospect_email(prospect)
    errs = lint_structured(text, facts=lint_facts, jd_excerpt=lint_jd, tier=_dm_tier,
                           question="referral dm", job_title=role_title, recipient_email=lint_to or None)
    hard = [e for e in errs if e.severity == "hard"]
    needs_human = bool(hard)
    warnings = [e.message for e in errs]

    if hard and client is not None:
        try:
            rewrite = client.generate_json(
                "Rewrite this LinkedIn referral DM fixing ONLY these issues, keeping every fact, URL, "
                f"number, name, job_id and company exactly as-is; zero em-dashes; keep 65-110 words; "
                "same tone and structure:\nISSUES: " + "; ".join(e.message for e in hard) + "\n\nDM:\n" + text,
                temperature=0.2, max_output_tokens=400, task="rewrite")
            candidate = str((rewrite or {}).get("answer") or (rewrite or {}).get("text") or "").strip()
            if candidate:
                errs2 = lint_structured(candidate, facts=lint_facts, jd_excerpt=lint_jd, tier=_dm_tier,
                                        question="referral dm", job_title=role_title, recipient_email=lint_to or None)
                hard2 = [e for e in errs2 if e.severity == "hard"]
                if not hard2:
                    text, errs, hard = candidate, errs2, []
                    needs_human = False
                    warnings = [e.message for e in errs2]
        except Exception as e:  # noqa: BLE001
            log.info("dm rewrite attempt failed (%s)", type(e).__name__)

    return {"text": text, "template_variant": variant, "needs_human": needs_human,
            "lint_warnings": warnings, "project": project, "project_github_url": github_url}


def build_note(profile: dict | None, prospect, campaign, *, primary_domain: str = "backend") -> str:
    """Connection note for REFERRAL_NOTE_MODE=draft (<=200 chars)."""
    peak = ""
    tier = str((prospect["tier"] if hasattr(prospect, "keys") else getattr(prospect, "tier", "")) or "")
    full_name = str((prospect["full_name"] if hasattr(prospect, "keys") else getattr(prospect, "full_name", "")))
    role_title = str((campaign["role_title"] if hasattr(campaign, "keys") else getattr(campaign, "role_title", "")) or "")
    company = _clean_company((campaign["company_name"] if hasattr(campaign, "keys") else getattr(campaign, "company_name", "")))
    first = first_name_of(full_name)
    if tier in ("1_pec", "0_connected_pec"):
        note = NOTE_PEC.format(first_name=first, role_title=role_title[:60], company=company[:40])
    else:
        note = NOTE_OTHER.format(first_name=first, primary_domain=primary_domain, company=company[:40])
    return note[:200]


def build_followup(prospect, campaign, *, client=None, facts=None, jd_excerpt: str = "") -> dict:
    """One gentle bump (manual trigger only). ~35-60 words, zero guilt."""
    full_name = str((prospect["full_name"] if hasattr(prospect, "keys") else getattr(prospect, "full_name", "")))
    job_url = str((campaign["job_url"] if hasattr(campaign, "keys") else getattr(campaign, "job_url", "")) or "")
    text = FOLLOWUP.format(first_name=first_name_of(full_name), job_url=job_url)
    warnings: list[str] = []
    needs_human = False
    try:
        facts = facts or _facts({})
        errs = lint_structured(text, facts=facts, jd_excerpt=job_url, tier=("note", 25, 70),
                               question="referral followup")
        hard = [e for e in errs if e.severity == "hard"]
        needs_human = bool(hard)
        warnings = [e.message for e in errs]
    except Exception:
        pass
    return {"text": text, "needs_human": needs_human, "lint_warnings": warnings}


def build_email(profile: dict | None, prospect, campaign, *, client=None, jd_excerpt: str = "",
                has_attachment: bool = True) -> dict:
    """70-120 word referral email for on-demand /ref-email. Gmail DRAFT only.

    has_attachment=True  -> body says "My CV is attached." and the Gmail draft carries the PDF.
    has_attachment=False -> body offers the CV on reply instead; never claims an attachment."""
    profile = profile or {}
    facts = _facts(profile)
    jd = jd_excerpt or str((campaign["jd_excerpt"] if hasattr(campaign, "keys") else getattr(campaign, "jd_excerpt", "")) or "")
    role_title = str((campaign["role_title"] if hasattr(campaign, "keys") else getattr(campaign, "role_title", "")) or "")
    company = _clean_company((campaign["company_name"] if hasattr(campaign, "keys") else getattr(campaign, "company_name", "")))
    job_id = str((campaign["job_id"] if hasattr(campaign, "keys") else getattr(campaign, "job_id", "")) or "")
    job_url = str((campaign["job_url"] if hasattr(campaign, "keys") else getattr(campaign, "job_url", "")) or "")
    project = _featured(profile, facts, jd)
    bank = facts.project_bank.get(project) or {}
    github_url = str(bank.get("github_url") or "")
    proof = _one_verified_proof_line(facts, project, jd)
    first = first_name_of(str((prospect["full_name"] if hasattr(prospect, "keys") else getattr(prospect, "full_name", ""))))

    is_pec = str((prospect["tier"] if hasattr(prospect, "keys") else getattr(prospect, "tier", "")) or "").startswith(("1_", "0_connected_pec"))
    hook = ("I came across your profile and noticed the fellow PEC connection"
            if is_pec else "I came across your profile while looking at {co}".replace("{co}", company))
    cv_line = "My CV is attached." if has_attachment else "I can send my CV over if useful."
    # Shared availability-line helper (Part B): role-aware intro sentence that satisfies the shared linter.
    intro = intro_line(classify_role_kind(role_title=role_title, raw_text=jd), "both")
    body = (
        f"Hi {first},\n\n"
        f"{intro} {hook} and wanted to reach out directly about {role_title} at {company} (ID: {job_id}): {job_url}.\n\n"
        f"Quick proof of my work: I built {project} ({github_url}), {proof}. "
        f"Portfolio: https://bhaveshsabnani.tech.\n\n"
        f"If it looks like a fit, would you be open to referring me? {cv_line} "
        f"Happy to answer any questions here.\n\n"
        f"Thanks,\nBhavesh Sabnani"
    )
    lint_jd = f"{jd} {job_id} {role_title} {company} {job_url}"
    lint_facts = facts_allow_urls(facts, [job_url] if job_url else [])
    lint_to = _prospect_email(prospect)
    errs = lint_structured(body, facts=lint_facts, jd_excerpt=lint_jd, tier=("email", 70, 125),
                           question="referral email", job_title=role_title,
                           attach_resume=has_attachment, mode="email", recipient_email=lint_to or None)
    hard = [e for e in errs if e.severity == "hard"]
    return {"text": body, "subject": f"Referral for {role_title[:48]} ({job_id})".strip(),
            "needs_human": bool(hard), "lint_warnings": [e.message for e in errs],
            "project": project, "project_github_url": github_url}
