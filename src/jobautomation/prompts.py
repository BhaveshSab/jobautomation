"""Prompt builders: draft prompt (Bhavesh's templates), follow-up prompt."""
from __future__ import annotations


def build_draft_prompt(lead, profile: dict) -> str:
    facts = profile.get("resume_facts", "")
    templates = profile.get("templates", "")
    rules = profile.get("routing_rules", "")
    contact_name = (lead.contact_name or "").strip()
    first = lead.contact_first or (contact_name.split(" ")[0] if contact_name else "") or "there"
    role_label = lead.contact_role if lead.contact_role and lead.contact_role not in ("unknown", "generic") else "team / hiring"
    domain = lead.company_domain or lead.domain
    sources = lead.sources or lead.source
    site_excerpt = (getattr(lead, "site_text", "") or "")[:1500]
    pay_line = f"{lead.pay_status}" + (f" (verbatim evidence: \"{lead.pay_evidence}\")" if lead.pay_evidence else "")
    funding_line = lead.funding_summary or "(not a funding announcement — do not invent one)"
    if lead.funding_stage and lead.funding_stage not in ("unknown", "none"):
        funding_line += f" | Round stage: {lead.funding_stage}"

    return f"""Write a sharp, grounded cold outreach email for Bhavesh Sabnani strictly matching his voice and templates below.

{facts}

{templates}

{rules}

STARTUP & OPPORTUNITY CONTEXT:
- Company: {lead.company} ({domain})
- Contact: {contact_name or first} ({role_label})
- Source lane(s): {sources} — {lead.source_url}
- Work mode: {lead.work_mode or ('remote' if lead.remote else 'unclear')} | Pay status: {pay_line}
- Funding / why-now context: {funding_line}
- Role in post/description: {lead.role}
- Post/article snippet: {(lead.raw_text or '')[:1800]}
{f'- Company site excerpt: {site_excerpt}' if site_excerpt else ''}
- Stack signals spotted: {', '.join(lead.stack_hits) or 'unknown'}

PRE-DRAFT LEGITIMACY CHECK (MANDATORY — DO THIS BEFORE WRITING ANY EMAIL):
- First, silently verify from the snippet and company site excerpt above that this company is a real software/product startup and the opportunity is a genuine role — NOT a scam, MLM/pyramid/referral-chain scheme, pay-to-apply scheme, candidate-paid training/course/certificate program disguised as an internship, or gig-bait promising things like "write up to 10k per month", "earn up to ₹X/month from your phone", typing/ad-click tasks, or crypto deposit-to-earn tasks.
- Pay special attention to pay status: an "earn/write up to 10k/mo" earnings claim or a program charging the candidate a fee is NEVER a real stipend. Never congratulate or praise a funding round unless the funding facts above explicitly describe a real round.
- If ANY of those scam / paid-program red flags apply (or `pay_evidence` itself is such a claim), DO NOT write an outreach pitch: return `fit: "skip"`, empty subject/body, and explain the scam/paid-program red flag in `reason`.

EXTRA HARD RULES:
- The recipient's first name is "{first}" — greet them by it if not "there", otherwise "Hey there,".
- If this lead came from a job/internship posting, acknowledge that specific posted role. If it is explicitly a SUMMER internship posting (e.g. "Summer 2027 Software Engineering Intern", "Summer Intern"), apply specifically for THAT Summer internship term using the exact year/term stated in the post (default to Summer 2027 only if no year is stated). For non-summer job postings or cold startup pitches (YC, Show HN, funding news), pitch a REMOTE Summer 2027 internship or part-time remote internship alongside college — NEVER pretend they posted a job when they didn't, and never invent a funding round.
- Never say "Congrats on the funding" or use any fake praise. Reference one concrete, specific thing the startup actually builds (from the snippet/site excerpt above) and connect it to ONE matching Bhavesh project (AssetFlow, VendorBridge, AuditLens, or Cuebolt per routing rules).
- Choose resume_track (must be one of the 4 tailored resumes — match it to the role's primary discipline):
  - "ai": AI / LLM / agent / RAG / evals / voice / ML application roles -> lead with AuditLens / Cuebolt (AI resume).
  - "backend": backend / API / fintech / payments / ERP / database / distributed-systems roles -> lead with VendorBridge / AssetFlow (Backend resume).
  - "devops": DevOps / SRE / cloud / platform / infrastructure / CI-CD / Docker / Kubernetes / AWS / observability / deployment roles -> lead with AssetFlow infra & CI/CD + reliability proof (DevOps resume).
  - "frontend": frontend / React / Next.js / TypeScript UI / web application / UI-engineering roles -> lead with VendorBridge React 19 + TypeScript UI & Cuebolt real-time WebRTC UI (Frontend resume).
- Output "fit": match the chosen track ("ai", "backend", "devops", or "frontend"; or "hw_ai" with resume_track="ai" only for robotics/EV/IoT hardware-AI pitches). Use "skip" if the startup is genuinely non-technical / non-software with no software internship fit, OR if the pre-draft legitimacy check flagged a scam or paid-program scheme.
- 80–115 words in the body. Plain text. Sign off as "Bhavesh". Subject < 50 characters, no "Re:" prefix, no exclamation marks.
- Output STRICT JSON with exactly these keys: fit, subject, body, matched_project, resume_track (ai|backend|devops|frontend), one_line_hook, reason.
"""


def build_followup_prompt(lead, which: int, profile: dict) -> str:
    facts_followup = profile.get("followup_templates", "")
    day = 4 if which == 1 else 10
    first = lead.contact_first or (lead.contact_name.split(" ")[0] if lead.contact_name else "there")
    return f"""Write a follow-up email for Bhavesh Sabnani.

{facts_followup}

CONTEXT (original outreach):
- Company: {lead.company} ({lead.domain})
- Contact first name: {first}
- Original subject: {lead.subject}
- Original body: {lead.body}
- Why now: {lead.funding_summary or lead.role}

RULES:
- This is day {day} after the first email; the thread has received NO reply.
- Day-4 follow-up (stage 1): 2 short lines + ONE different project link than the first email led with (e.g. lead with AssetFlow/VendorBridge if the first email led with AuditLens, and vice versa). Include exactly one soft ask.
- Day-10 follow-up (stage 2): 2 lines, polite close-the-loop, no links, wish them luck by product name.
- No flattery, no "just bumping this", no markdown, plain text, sign off as Bhavesh.
- Output STRICT JSON with keys: subject (plain, no "Re:"), body.
"""
