"""Parse a pasted job post / LinkedIn post: company, role and the application instructions it gives.

Real example (MAGDOX):
    "Software Engineer Intern (Full Stack) ... About MAGDOX ... MAGDOX Private Limited is an early-stage
     cybersecurity startup ... How to apply: 1 Email us — Send your CV or LinkedIn profile to
     careers@magdox.io, with a few lines on why this role suits you."

The old paste path used the first line as the company name and always wrote a generic cold pitch.
These helpers are pure (no network / LLM) so both the paste builder and the draft prompt can rely on them.
"""
from __future__ import annotations

import re

from .textutil import canonical_company_domain, clean_email_address, extract_emails, is_blocked_domain, is_freemail

_ROLE_WORDS_RE = re.compile(
    r"\b(?:intern|interns|internship|engineer|engineering|developer|designer|analyst|manager|architect|"
    r"scientist|consultant|specialist|executive|associate|trainee|recruiter|sde|swe|qa|devops|"
    r"frontend|front[- ]end|backend|back[- ]end|full[- ]?stack|data scientist|machine learning|"
    r"marketing|sales|operations|writer|editor|accountant)\b", re.I)
_HIRING_PHRASE_RE = re.compile(
    r"\b(?:we'?re hiring|we are hiring|now hiring|hiring|job opening|open role|open position|apply now|walk[- ]in)\b", re.I)
_COMPANY_SUFFIX_WORDS = re.compile(
    r"\b(?:private\s+limited|pvt\.?\s*ltd\.?|private\s+ltd\.?|limited|ltd\.?|llc|l\.l\.c\.?|llp|inc\.?|"
    r"incorporated|corp\.?|corporation|technologies|solutions|systems|labs?|infotech|software|industries)\b", re.I)

_ABOUT_HEADING_RE = re.compile(
    r"^[ \t]*About\s+(?:the\s+)?([A-Za-z][A-Za-z0-9&.'\-]*(?:[ \t]+[A-Za-z0-9&.'\-]+){0,3})[ \t]*$", re.M)
_ABOUT_SKIP = {
    "the role", "the company", "the team", "the job", "the position", "the internship", "the opportunity",
    "our team", "us", "you", "this role", "this job", "role", "company", "job", "position", "opportunity",
    "the organisation", "the organization", "the process", "the hiring process", "the work", "the product",
}
_COMPANY_LINE_RE = re.compile(r"^[ \t]*(?:Company|Organisation|Organization|Employer)[ \t]*[:\-][ \t]*(.+?)[ \t]*$", re.M | re.I)
_COMPANY_SUFFIX_RE = re.compile(
    r"\b([A-Z][A-Za-z0-9&.'\-]*(?:[ \t]+[A-Z][A-Za-z0-9&.'\-]*){0,3})[ \t]+"
    r"(?:Private[ \t]+Limited|Pvt\.?[ \t]*Ltd\.?|Private[ \t]+Ltd\.?|Limited|LLC|L\.L\.C\.?|LLP|Inc\.?|"
    r"Incorporated|Corporation|Corp\.?)\b")
_COMPANY_IS_RE = re.compile(
    r"^[ \t]*([A-Z][A-Za-z0-9&.'\-]{1,30}(?:[ \t]+[A-Z][A-Za-z0-9&.'\-]{1,30}){0,2})[ \t]+"
    r"(?:is|builds|makes|provides|helps|offers)[ \t]+(?:an?|the)[ \t]+", re.M)
_ROLE_LINE_RE = re.compile(r"^[ \t]*(?:Role|Position|Job Title|Title|Opening|Designation)[ \t]*[:\-][ \t]*(.+?)[ \t]*$", re.M | re.I)
_AT_COMPANY_RE = re.compile(
    r"\bat\s+([A-Z][A-Za-z0-9&.'\-]+(?:[ \t]+[A-Z][A-Za-z0-9&.'\-]+){0,2})\b")
_AT_COMPANY_SKIP = {
    "remote", "india", "the", "our", "we", "apply", "work", "location", "office", "anywhere", "home",
    "least", "this", "that", "your", "you", "us", "a", "an", "full", "part", "time", "internship",
}
_SHORTENER_DOMAINS = {
    "lnkd.in", "linktr.ee", "forms.gle", "tinyurl.com", "goo.gl", "rb.gy", "cutt.ly", "bit.do",
    "shorturl.at", "t.me", "wa.me", "whatsapp.com", "telegram.me", "telegram.org", "discord.gg",
    "discord.com", "calendly.com", "docs.google.com", "drive.google.com", "notion.so", "notion.site",
}
_HIRING_TITLE_RE = re.compile(
    r"(?:we'?re hiring|we are hiring|now hiring|hiring)[ \t]*[:\-–—]?[ \t]*([A-Za-z][A-Za-z0-9 /+&()\-]{2,60}?)(?:[ \t]*[!.\n(]|$)", re.I)

_APPLY_VERB = r"(?:send|e-?mail|mail|share|attach|include|submit|apply|write|reach out|contact|forward|drop|dm|message|ping)"
_RESUME_WORD = r"(?:cv|resume|r[eé]sum[eé]|biodata|curriculum vitae)"
_APPLY_VERB_RE = re.compile(rf"\b{_APPLY_VERB}\b", re.I)
_APPLY_CONTEXT_RE = re.compile(
    r"(?:how to apply|to apply|apply now|application process|application instructions|ways to apply)", re.I)
_SEND_RESUME_RE = re.compile(rf"\b(?:send|e-?mail|mail|share|attach|include|submit|forward|drop|upload)\b[^.\n]{{0,90}}\b{_RESUME_WORD}\b", re.I)
_RESUME_TO_EMAIL_RE = re.compile(rf"\b{_RESUME_WORD}\b[^.\n]{{0,60}}\b(?:to|at|via|on)\b[^.\n]{{0,40}}[\w.+-]+@[\w.-]+", re.I)
_ATTACH_RESUME_RE = re.compile(rf"\b(?:attach|enclose|upload)\s+(?:your\s+|a\s+)?{_RESUME_WORD}\b", re.I)
_RESUME_REQUIRED_RE = re.compile(rf"\b{_RESUME_WORD}\b\s+(?:is\s+|are\s+)?(?:required|mandatory|must)\b", re.I)
_LINKEDIN_PROFILE_RE = re.compile(r"\blinkedin\s+(?:profile|url|link|id|handle)\b", re.I)
_SCREENING_RE = re.compile(
    r"\bwith\s+((?:a\s+|the\s+)?(?:few|short|brief|small|couple\s+of)?\s*(?:lines|note|paragraph|answer|snippet|sentences?)[^.\n]{0,160})", re.I)
_SCREENING_ALT_RE = re.compile(r"\b(?:answer|tell us|explain|include|mention|write)\s+([^.\n]{12,160})", re.I)
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def _clean_line(line: str) -> str:
    s = line or ""
    s = re.sub(r"^[\s•·●▪◦\-–—*►✅🔹📩🚀]+", "", s)
    s = re.sub(r"[#\U0001F300-\U0001FAFF\u2600-\u27BF]+", " ", s)
    return re.sub(r"\s+", " ", s).strip(" -–—:|")


def looks_like_role_title(text: str) -> bool:
    """True when a string reads like a job title / hiring headline (never a company name)."""
    s = (text or "").strip()
    if not s or len(s) > 110:
        return False
    if _HIRING_PHRASE_RE.search(s):
        return True
    if _COMPANY_SUFFIX_WORDS.search(s) and not _ROLE_WORDS_RE.search(s):
        return False
    return bool(_ROLE_WORDS_RE.search(s))


def company_from_domain(domain: str) -> str:
    """'magdox.io' -> 'Magdox'. Empty for free-mail / blocked / junk domains."""
    d = (domain or "").strip().lower()
    d = re.sub(r"^https?://", "", d).split("/")[0].split(":")[0]
    if d.startswith("www."):
        d = d[4:]
    if not d:
        return ""
    root = canonical_company_domain(d) or d
    if not root or is_blocked_domain(root) or is_freemail(root) or root in _SHORTENER_DOMAINS:
        return ""
    label = root.split(".")[0]
    if not label:
        return ""
    return " ".join(p[:1].upper() + p[1:] for p in re.split(r"[-_]+", label) if p)


def _clean_company_name(raw: str) -> str:
    s = re.sub(r"\s+", " ", (raw or "")).strip(" -–—:|.,")
    s = re.sub(r",?\s*(?:private\s+limited|pvt\.?\s*ltd\.?|private\s+ltd\.?|limited|ltd\.?|llc|llp|inc\.?|incorporated|corp\.?|corporation)\s*$", "", s, flags=re.I)
    return s.strip(" -–—:|.,")[:80]


def extract_company(text: str, domain: str = "") -> str:
    """Best-effort company name from a pasted job post (never returns a job-title line)."""
    t = text or ""
    for m in _COMPANY_LINE_RE.finditer(t):
        cand = _clean_company_name(m.group(1))
        if cand and cand.lower() not in _ABOUT_SKIP and not looks_like_role_title(cand):
            return cand
    for m in _ABOUT_HEADING_RE.finditer(t):
        raw = m.group(1).strip()
        if raw.lower() in _ABOUT_SKIP or looks_like_role_title(raw):
            continue
        cand = _clean_company_name(raw)
        if len(cand) >= 2:
            return cand
    for m in _COMPANY_SUFFIX_RE.finditer(t):
        cand = _clean_company_name(m.group(1))
        if len(cand) >= 2 and cand.lower() not in _ABOUT_SKIP and not looks_like_role_title(cand):
            return cand
    for m in _COMPANY_IS_RE.finditer(t):
        cand = _clean_company_name(m.group(1))
        if len(cand) >= 2 and cand.lower() not in _ABOUT_SKIP and not looks_like_role_title(cand):
            return cand
    # Headline style: "Hiring Full Stack Engineer Intern at VoiceDots Infotech ..." (first lines only)
    head = "\n".join([ln for ln in t.splitlines() if ln.strip()][:3])
    for m in _AT_COMPANY_RE.finditer(head):
        cand = _clean_company_name(m.group(1))
        if (len(cand) >= 2 and cand.lower() not in _AT_COMPANY_SKIP
                and not looks_like_role_title(cand)):
            return cand
    return company_from_domain(domain) if domain else ""


def extract_role_title(text: str) -> str:
    """Best-effort job title from the first lines of a pasted post."""
    t = text or ""
    lines = [ln.strip() for ln in t.splitlines() if ln.strip()]
    for ln in lines[:4]:
        clean = _clean_line(ln)
        if clean and 3 <= len(clean) <= 90 and looks_like_role_title(clean):
            m = re.match(r"(.+?)\s+at\s+[A-Z][\w&.'\- ]{1,40}$", clean)
            return (m.group(1) if m else clean).strip(" -–—:|")[:90]
    m = _ROLE_LINE_RE.search(t)
    if m:
        cand = _clean_line(m.group(1))
        if cand:
            return cand[:90]
    m = _HIRING_TITLE_RE.search(t)
    if m:
        cand = _clean_line(m.group(1))
        if 2 < len(cand) <= 70:
            return cand[:90]
    return ""


def _segments(text: str) -> list[str]:
    """Split into lines/sentences without breaking email addresses."""
    out: list[str] = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        for seg in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\u201c\"'])", line):
            seg = seg.strip()
            if seg:
                out.append(seg)
    return out


def application_instructions(text: str) -> dict:
    """Detect how the post asks candidates to apply (email address, CV/resume, requested note)."""
    t = text or ""
    emails = [e for e in (clean_email_address(x) for x in extract_emails(t)) if e]
    segs = _segments(t)
    seg_emails = [e for s in segs for e in extract_emails(s) if clean_email_address(e)]

    apply_email = ""
    apply_context = False

    # 1) Explicit "How to apply" block
    m_ctx = _APPLY_CONTEXT_RE.search(t)
    if m_ctx:
        window = t[m_ctx.start(): m_ctx.start() + 700]
        win_emails = [e for e in (clean_email_address(x) for x in extract_emails(window)) if e]
        if win_emails:
            apply_email = win_emails[0]
            apply_context = True

    # 2) Sentence that names an email together with an application verb
    if not apply_email:
        for s in segs:
            s_emails = [e for e in (clean_email_address(x) for x in extract_emails(s)) if e]
            if s_emails and _APPLY_VERB_RE.search(s):
                apply_email = s_emails[0]
                apply_context = True
                break

    # 3) Any email in the post (the paste lane is user-supplied, so the first address is still the best target)
    if not apply_email and emails:
        apply_email = emails[0]
    if not apply_email and seg_emails:
        apply_email = clean_email_address(seg_emails[0]) or ""

    asks_resume = bool(
        _SEND_RESUME_RE.search(t) or _RESUME_TO_EMAIL_RE.search(t) or _ATTACH_RESUME_RE.search(t)
        or _RESUME_REQUIRED_RE.search(t))
    asks_linkedin_profile = bool(_LINKEDIN_PROFILE_RE.search(t))

    screening_ask = ""
    if not (apply_context or asks_resume or asks_linkedin_profile):
        # No email/application instruction in the post: do not guess a screening ask from random lines
        segs = []
    # Prefer the explicit "with a few lines on why this role suits you" style ask in the apply instruction
    for s in segs:
        m = _SCREENING_RE.search(s)
        if m:
            cand = re.sub(r"\s+", " ", m.group(1)).strip(" -–—:|.,;")
            if 6 <= len(cand) <= 180:
                screening_ask = cand
                break
    if not screening_ask:
        # Fallback: an "answer / tell us / explain" ask, but only inside an application sentence
        for s in segs:
            if not (extract_emails(s) or _APPLY_VERB_RE.search(s)):
                continue
            m = _SCREENING_ALT_RE.search(s)
            if m:
                cand = re.sub(r"\s+", " ", m.group(1)).strip(" -–—:|.,;")
                if 6 <= len(cand) <= 180:
                    screening_ask = cand
                    break

    if asks_resume and apply_email:
        apply_context = True

    return {
        "emails": emails,
        "apply_email": apply_email,
        "asks_resume": asks_resume,
        "asks_linkedin_profile": asks_linkedin_profile,
        "screening_ask": screening_ask,
        "is_email_apply": bool(apply_email) and apply_context,
    }


def looks_like_post_prose(line: str) -> bool:
    """True for a sentence-like first line (never a company name)."""
    s = (line or "").strip()
    if not s:
        return False
    if len(s) > 70:
        return True
    if s.endswith((".", "!", "?")):
        return True
    return bool(re.search(r"\b(we|we're|our|you|your|hiring|apply|role|internship|opportunity|candidates?)\b", s, re.I))
