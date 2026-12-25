"""Prompt builders: draft prompt (Bhavesh's templates), follow-up prompt."""
from __future__ import annotations


def build_draft_prompt(lead, profile: dict) -> str:
    facts = profile.get("resume_facts", "")
    templates = profile.get("templates", "")
    rules = profile.get("routing_rules", "")
    first = lead.contact_first or (lead.contact_name.split(" ")[0] if lead.contact_name else "") or "there"
    return f"""Write a sharp, grounded cold outreach email for Bhavesh Sabnani strictly matching his voice and templates below.

{facts}

{templates}

{rules}

STARTUP CONTEXT:
- Company: {lead.company} ({lead.domain})
- Contact: {lead.contact_name or first} ({lead.contact_role or 'founder/team'})
- Source: {lead.source} — {lead.source_url}
- Why now: {lead.funding_summary or '(not funding-related)'}
- Role in post/description: {lead.role}
- Post/article snippet: {(lead.raw_text or '')[:1600]}
- Stack signals spotted: {', '.join(lead.stack_hits) or 'unknown'}

EXTRA HARD RULES:
- The recipient's first name is "{first}" — greet them by it. If unknown, "Hey there," is acceptable but "Hi {first}," preferred.
- The email asks for a REMOTE internship (Summer 2027) or acknowledges a posted remote internship if one exists.
- 90–120 words in the body. Plain text. Sign off as "Bhavesh".
- Output STRICT JSON with exactly these keys: fit, subject, body, matched_project, resume_track (ai|backend), one_line_hook, reason.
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
- Day 1 follow-up: 2 short lines + ONE different project link than the first email led with (e.g. lead with AssetFlow/VendorBridge if the first email led with AuditLens, and vice versa). Include exactly one soft ask.
- Day 2 follow-up: 2 lines, polite close-the-loop, no links, wish them luck by product name.
- No flattery, no "just bumping this", no markdown, plain text, sign off as Bhavesh.
- Output STRICT JSON with keys: subject (plain, no "Re:"), body.
"""
