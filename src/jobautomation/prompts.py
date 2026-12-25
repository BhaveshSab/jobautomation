"""Prompt builders: cold outreach prompt (Bhavesh's lane templates + LinkedIn from-scratch), follow-up prompt."""
from __future__ import annotations

_JOB_SOURCES = {
    "remotive", "jobicy", "remoteok", "arbeitnow", "himalayas", "hn-whohiring",
    "weworkremotely", "hiredoor", "bluesky", "gmail-alert",
}


def _is_linkedin_lead(lead) -> bool:
    s = (getattr(lead, "source", "") or "").lower()
    u = (getattr(lead, "source_url", "") or "").lower()
    return s == "linkedin" or "linkedin.com" in u


def _draft_mode_for(lead) -> tuple[str, str]:
    """Return (mode_key, platform_label) for routing a lead to the right template family."""
    if _is_linkedin_lead(lead):
        return "linkedin_scratch", ""
    s = lead.source or ""
    if s.startswith("rss:") and bool(lead.funded):
        return "funding", ""
    if s.startswith("launch:"):
        return "launch", "Product Hunt"
    if s == "show-hn":
        return "launch", "Show HN"
    if s in _JOB_SOURCES or s.startswith("ats"):
        return "role", ""
    # Cold startup pitches (YC directory, non-funding AI startup RSS news) without a specific posted role
    if (lead.role or "").strip() and not (s == "yc" or s.startswith("rss:")):
        return "role", ""
    return "startup_pitch", ""


_LINKEDIN_RULES = """MODE: LINKEDIN POST — WRITE THIS EMAIL FROM SCRATCH ACCORDING TO THE POST (DO NOT use Templates 1/2/3).
- Read the LinkedIn post in 'Post/article snippet' and 'Role in post/description' carefully. Identify what the poster actually wants: specific internship/job title, project or task brief, tech stack, deliverables, duration, stipend, and application/contact ask.
- Answer the poster's EXACT application ask: if the post asks you to include a specific answer, question, GitHub link, or task idea (e.g. "answer: what problem excites you?"), answer it directly, briefly, and concretely in the body.
- Greeting: address the poster personally with the exact greeting specified in HARD RULES below (Hi <poster first name>, — never "Hi there," when a poster name is given).
- Write a fresh, natural email from scratch addressed directly to THAT post's details. NEVER claim they raised a funding round, NEVER say they launched on Product Hunt, and NEVER reuse Template 1/2/3 boilerplate openings.
- Human voice, NOT template-sounding: write like a real student developer writing a short thoughtful note to a founder. NO robotic track labels ("For my backend track, I built...", "For my AI track, I built..."), NO generic self-praise ("I build production-grade web systems", "I am passionate"). Use natural contractions ("I'm", "I'd love to", "I've").
- Connect 1–2 of Bhavesh's real projects (matching stack and resume_track below) directly to what the poster asked for, naming the project explicitly (e.g. VendorBridge—..., AuditLens—...) and citing real metrics/facts only.
- NEVER mention timezone numbers or UTC offsets like "(UTC+05:30)" or "UTC+5:30". NEVER use stiff AI closers like "Open to a quick 10-minute chat?", "10-minute call", "let's hop on a call", "touch base", or "circle back".
- Close naturally in 1 line tailored to this post — e.g. mention the resume PDF is attached along with the GitHub link the post asked for, and offer a small trial task or code walkthrough if helpful (vary the wording naturally, don't use a canned line). Sign off "Bhavesh Sabnani".
- If the post itself has no software/internship angle, or fails the legitimacy check below, return fit="skip".
"""


def build_draft_prompt(lead, profile: dict) -> str:
    facts = profile.get("resume_facts", "")
    templates = profile.get("templates", "")
    rules = profile.get("routing_rules", "")
    contact_name = (lead.contact_name or "").strip()
    first = lead.contact_first or (contact_name.split(" ")[0] if contact_name else "")
    greeting_rule = f"Hi {first}," if first else "Hi there,"
    role_label = lead.contact_role if lead.contact_role and lead.contact_role not in ("unknown", "generic") else "team / hiring"
    domain = lead.company_domain or lead.domain
    sources = lead.sources or lead.source
    site_excerpt = (getattr(lead, "site_text", "") or "")[:1500]
    pay_line = f"{lead.pay_status}" + (f" (verbatim evidence: \"{lead.pay_evidence}\")" if lead.pay_evidence else "")
    funding_line = lead.funding_summary or "(not a funding announcement — do not invent one)"
    if lead.funding_stage and lead.funding_stage not in ("unknown", "none"):
        funding_line += f" | Round stage: {lead.funding_stage}"

    mode, platform = _draft_mode_for(lead)
    if mode == "linkedin_scratch":
        mode_block = _LINKEDIN_RULES
    elif mode == "funding":
        mode_block = (
            "Use TEMPLATE 1 (Recently Funded Startup) strictly — this lead is a dated funding announcement. "
            "Mirror this exact structure and tone verbatim (single line breaks between the 6 lines, NO extra paragraphs, "
            "NO blank-line stretching):\n"
            "Hi <first>,\n"
            "Saw <Company>'s <round amount, e.g. Rs 22 crore> round led by <lead investor> to <specific mission/problem from facts>.\n"
            "I'm a 3rd-year EE student at PEC Chandigarh (previously a remote backend intern at Kagnus). For similar <relevant problem quality>, "
            "I built <ProjectName>—<verified one-liner with real metrics> (ALWAYS put the real project name right before the em-dash, e.g. VendorBridge—a ..., AuditLens—an ...).\n"
            "If you're opening a paid remote intern slot as engineering scales, I'd love to help ship <2–3 concrete things relevant to them>. "
            "Live build: <full https:// link of matched project>\n"
            "Open to a quick chat—or want me to send my resume PDF over?\n"
            "Bhavesh Sabnani\n"
            "Rules: Ground round amount, investor, and mission ONLY in the facts above (never invent amounts or investors; if lead investor "
            "is not stated, drop 'led by ...' naturally: 'Saw <Company>'s <round> to <mission>.'). Use the em-dash '—' with NO spaces in "
            "'<Project>—<one-liner>' and 'chat—or', and use em-dash '—' (or hyphen) cleanly without awkward spacing. "
            "Output 'Live build: https://...' EXACTLY as above (use 'Code: https://github.com/...' only if linking a GitHub repo instead of a live site) "
            "and the EXACT CTA 'Open to a quick chat—or want me to send my resume PDF over?' verbatim (even though a PDF is also attached). "
            "Body must be 80–115 words. For non-backend roles/tracks (ai/devops/frontend), you may adapt '(previously a remote backend intern at Kagnus)' "
            "to '(previously a remote intern at Kagnus)' and 'backend intern' accordingly, keeping the exact layout."
        )
    elif mode == "launch":
        mode_block = (
            f"Use TEMPLATE 2 (Product Hunt / Show HN Launch) strictly — platform name is \"{platform}\". "
            "The specific page detail you cite MUST come from the snippet or company site excerpt above (never invent a feature)."
        )
    elif mode == "role":
        mode_block = (
            f"Use TEMPLATE 3 (Open Remote Role) strictly — this lead is an open role posting (HN Who's Hiring / ATS / job board). "
            f"Acknowledge the posted role ({lead.role or 'the posted role'}) and cite stack/requirements from the post. "
            "For Summer internship postings, keep the Summer term in role_short (e.g. 'Summer 2027 SWE')."
        )
    else:  # startup_pitch
        mode_block = (
            "Cold startup pitch (company directory / non-funding product news — NOT a confirmed funding round and NOT a "
            "Product Hunt/Show HN launch, and NOT a confirmed open role). Adapt TEMPLATE 2's structure WITHOUT claiming a "
            "PH/Show HN launch: open with 'Just checked out <Company> product — <one specific detail read on their page>' "
            "(replace angle brackets with real names/details, never output angle brackets). Keep the rest of Template 2's "
            "structure: matched project one-liner, availability for a paid remote SWE/AI internship (Summer 2027), single link."
        )

    if mode == "funding":
        length_and_cta_rules = (
            "- LENGTH & HOOK FOR TEMPLATE 1: 80–115 words total, exact 6 single-newline lines shown in the template mode block above. "
            "Line 2 ('Saw ...') is the hook — specific round amount + lead investor + mission in one tight sentence, no filler."
        )
    else:
        length_and_cta_rules = (
            "- RESUME ATTACHMENT NOTE: the role-matched resume PDF is ALREADY ATTACHED to this email. Where a template says 'Happy to send my resume PDF' or 'want me to send my resume PDF over?', keep the natural template spirit but phrase it so it also makes sense with the PDF attached (e.g. 'I've attached my resume PDF, and you can see my work at <link>').\n"
            "- LENGTH, LINE BREAKS & HOOK (IMPORTANT): Body MUST be 115–170 words, formatted as 10–14 short, punchy lines separated by newlines (use a blank line between short 1–2 line paragraphs so it breathes on mobile and desktop — never one dense wall of text). Plain text only, no markdown asterisks or bullets.\n"
            "- HOOK HARD RULE: the very first line right after the greeting must hook the reader immediately — combine a concrete, non-generic detail from their launch / post / role with the most relevant outcome Bhavesh has built (using a real metric from facts above). Then expand the template's middle section with 3–5 concrete, high-signal lines (what Bhavesh already built that maps to their exact problem, 2–3 specific things he could ship for them in the first 2–4 weeks, and why his remote setup from India + college schedule fits the role). Never pad with filler, fake praise, or generic self-descriptions; every line must carry new information. Never mention UTC offsets like (UTC+05:30) and NEVER use 'quick 10-minute chat' or '10-minute call' — close with a natural, specific line tailored to their role before the sign-off."
        )

    common_rules = f"""
PRE-DRAFT LEGITIMACY CHECK (MANDATORY — DO THIS BEFORE WRITING ANY EMAIL):
- First, silently verify from the snippet and company site excerpt above that this company is a real software/product startup and the opportunity is a genuine role — NOT a scam, MLM/pyramid/referral-chain scheme, pay-to-apply scheme, candidate-paid training/course/certificate program disguised as an internship, unpaid internship, or gig-bait promising things like "write up to 10k per month", "earn up to ₹X/month from your phone", typing/ad-click tasks, or crypto deposit-to-earn tasks.
- If ANY of those scam / paid-program / explicit-unpaid red flags apply (or pay_status above is 'unpaid' or 'equity_only'), DO NOT write an outreach pitch: return fit: "skip" (i.e. fit="skip"), empty subject and body, and explain why in reason.

FILLING PLACEHOLDERS & HARD RULES:
- NEVER leave any template placeholders (curly braces) or square-bracketed placeholders in the final subject or body — fill every one with real, grounded text from the facts/context above.
- Greeting must be exactly: '{greeting_rule}'
- Pick resume_track from the 4 tailored resumes (each attaches its own PDF on approval):
  - "ai": AI / LLM / agent / RAG / evals / voice / ML application roles or AI startups -> AuditLens or Cuebolt one-liner.
  - "backend": backend / API / fintech / payments / ERP / database / distributed-systems roles or B2B SaaS startups -> VendorBridge or AssetFlow one-liner.
  - "devops": DevOps / SRE / cloud / platform / infra / CI-CD roles or dev-infra startups -> AssetFlow infra one-liner.
  - "frontend": frontend / React / TypeScript UI roles or UI devtool startups -> VendorBridge UI or AssetFlow UI one-liner.
  Use ONLY facts and metrics from the profile facts / one-liner library above — NEVER invent metrics, customers, or numbers. NEVER claim traditional ML model-training experience.
- Use ONE real link matching the project you lead with (https://bhaveshsabnani.tech/auditlens for AuditLens, https://vendor-bridge-kagnus.vercel.app for VendorBridge, https://github.com/BhaveshSab/assetflow for AssetFlow, https://github.com/BhaveshSab for Cuebolt/general) wherever the template calls for a single link (full https:// URL). Put NO other links or site footers in the email — just that one link plus the sign-off. Sign off EXACTLY as 'Bhavesh Sabnani' (no extra links after it).
{length_and_cta_rules}
- Subject under 50 characters (absolute max 58), written in proper Title Case / natural capitalization — ALWAYS capitalize the first letter of the subject, the company name, project names, and role keywords (e.g. 'Backend Engineering Intern', 'SWE Intern', 'AI Intern', 'Seed'). NEVER output an all-lowercase subject like 'wealthq seed — backend engineering intern'. Good examples: 'WealthQ Seed — Backend Intern', 'Full Stack AI Intern — AuditLens'. No 'Re:' prefix, no exclamation marks, no ALL-CAPS words.
- Output "fit": match the chosen track ("ai", "backend", "devops", or "frontend"), or "skip" if legitimacy check failed or non-software/non-fit.
- Output STRICT JSON with exactly these keys: fit, subject, body, matched_project, resume_track (ai|backend|devops|frontend), one_line_hook, reason.
"""
    return f"""Write a sharp, grounded cold outreach email for Bhavesh Sabnani using his exact templates and lane routing below.

CANDIDATE FACTS & PROJECT ONE-LINER LIBRARY:
{facts}

EXACT TEMPLATES (cold lanes 1–3):
{templates}

ROUTING & QUALITY RULES:
{rules}

STARTUP & OPPORTUNITY CONTEXT:
- Company: {lead.company} ({domain})
- Contact: {contact_name or '(name not in post)'} ({role_label})
- Source lane(s): {sources} — {lead.source_url}
- Work mode: {lead.work_mode or ('remote' if lead.remote else 'unclear')} | Pay status: {pay_line}
- Funding / why-now context: {funding_line}
- Role in post/description: {lead.role}
- Post/article snippet: {(lead.raw_text or '')[:2000]}
{f'- Company site excerpt: {site_excerpt}' if site_excerpt else ''}
- Stack signals spotted: {', '.join(lead.stack_hits) or 'unknown'}
- Template mode for this lead: {mode}

TEMPLATE SELECTION FOR THIS LEAD (FOLLOW EXACTLY):
{mode_block}

{common_rules}"""


def build_followup_prompt(lead, which: int, profile: dict) -> str:
    facts_followup = profile.get("followup_templates", "")
    day = 4 if which == 1 else 10
    contact = (lead.contact_name or "").strip()
    first = lead.contact_first or (contact.split(" ")[0] if contact and contact != "?" else "")
    greeting_rule = f"Hi {first}," if first else "Hi there,"
    return f"""Write a follow-up email for Bhavesh Sabnani.

FOLLOW-UP TEMPLATES:
{facts_followup}

CONTEXT (original outreach):
- Company: {lead.company} ({lead.domain})
- Contact first name: {first or 'unknown'}
- Original matched project: {lead.matched_project or 'the project from the first email'}
- Original role / why now: {lead.role or lead.funding_summary or 'remote internship'}
- Original subject: {lead.subject}
- Original body: {lead.body}

RULES:
- This is day {day} after the first email; the thread has received NO reply. Plain text, NO markdown, never leave curly-brace or bracketed placeholders in output.
- Day-4 follow-up (stage 1): use TEMPLATE 4 closely — greeting '{greeting_rule}', then a line like 'Floating this back up in case launch/hiring week buried it—still keen to contribute remotely to <specific product/feature/role area from context> at {lead.company}.' followed by 'No worries if timing isn't right; if it is, happy to send a short breakdown of {lead.matched_project or 'my matched project'} or my resume.' and sign off 'Bhavesh'. Replace angle brackets with the concrete area from context, never output literal angle brackets.
- Day-10 follow-up (stage 2): polite close-the-loop, 2 short lines, no links, wish them luck by company/product name, sign off 'Bhavesh'.
- No flattery, no "just bumping this", no "hope this email finds you well".
- Subject: exact original subject text without adding 'Re:' — same-thread reply subject: {lead.subject}
- Output STRICT JSON with keys: subject, body.
"""
