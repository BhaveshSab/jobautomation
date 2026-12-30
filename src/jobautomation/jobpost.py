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
    r"marketing|sales|operations|writer|editor|accountant|founder|co-founder|founding|"
    r"representative|coordinator|researcher|assistant|technician|officer)\b", re.I)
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
    r"(?:how to apply|to apply|apply now|application process|application instructions|ways to apply)(?!\s*\?)", re.I)
_SEND_RESUME_RE = re.compile(rf"\b(?:send|e-?mail|mail|share|attach|include|submit|forward|drop|upload)\b[^.\n]{{0,90}}\b{_RESUME_WORD}\b", re.I)
_RESUME_TO_EMAIL_RE = re.compile(rf"\b{_RESUME_WORD}\b[^.\n]{{0,60}}\b(?:to|at|via|on)\b[^.\n]{{0,40}}[\w.+-]+@[\w.-]+", re.I)
_ATTACH_RESUME_RE = re.compile(rf"\b(?:attach|enclose|upload)\s+(?:your\s+|a\s+)?{_RESUME_WORD}\b", re.I)
_RESUME_REQUIRED_RE = re.compile(rf"\b{_RESUME_WORD}\b\s+(?:is\s+|are\s+)?(?:required|mandatory|must)\b", re.I)
_LINKEDIN_PROFILE_RE = re.compile(r"\blinkedin\s+(?:profile|url|link|id|handle)\b", re.I)
_SCREENING_RE = re.compile(
    r"\bwith\s+((?:a\s+|the\s+)?(?:few|short|brief|small|couple\s+of)?\s*(?:lines|note|paragraph|answer|snippet|sentences?)[^.\n]{0,160})", re.I)
_SCREENING_ALT_RE = re.compile(r"\b(?:answer|tell us|explain|include|mention|write)\s+([^.\n]{12,160})", re.I)
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_RESUME_WORD_RE = re.compile(rf"\b{_RESUME_WORD}\b", re.I)
_ASK_LINKS_RE = re.compile(
    r"\b(?:github|gitlab|portfolio|personal\s+website|work\s+samples?|writing\s+samples?)\b[^.\n]{0,40}\blinks?\b"
    r"|\blinks?\b[^.\n]{0,40}\b(?:github|gitlab|portfolio|personal\s+website)\b", re.I)
# A pasted post that asks candidates to apply (button/link) without naming an address itself.
_APPLY_HINT_RE = re.compile(
    r"\b(?:apply\s+for\s+this\s+role|how\s+to\s+apply|to\s+apply|apply\s+now|apply\s+here|apply\s+by|"
    r"send\s+your\s+(?:cv|resume|r[eé]sum[eé])|answer\s+these|subject\s+line|we'?re\s+hiring|"
    r"open\s+(?:role|position)s?|job\s+opening|application\s+process)\b", re.I)
_QUESTIONS_HEADING_RE = re.compile(
    r"\b(?:answer|respond\s+to|reply\s+to)\s+(?:these|the\s+following|the\s+below|all(?:\s+of)?\s+the|a\s+few)\s*"
    r"(?:[a-z]+\s+){0,2}questions?\b"
    r"|\b(?:answer\s+these|answer\s+the\s+following|answer\s+the\s+below)\b"
    r"|\b(?:application|screening|pre-?screening|interview)\s+questions?\s*[:\-]"
    r"|\bquestions?\s+(?:to\s+answer|for\s+you|we(?:'d| would)\s+like\s+you\s+to\s+answer)\b",
    re.I)
# Section that ends the application-questions block on a careers page.
_QUESTIONS_END_RE = re.compile(
    r"\b\d+\s+openings?\b|\b(?:how\s+to\s+apply|apply\s+for\s+this\s+role|apply\s+now|links?\s+to\s+read|"
    r"next\s+steps|hiring\s+process|interview\s+process|benefits|perks|what\s+we\s+offer|compensation|"
    r"equal\s+opportunity|about\s+(?:us|the\s+company|the\s+team|the\s+role)|what'?s\s+already\s+built|"
    r"you'?ll\s+work\s+with|nice\s+to\s+have|what\s+you'?ll\s+do|what\s+we'?re\s+looking\s+for|"
    r"how\s+we\s+hire|our\s+process|apply\s+below)\b", re.I)
_Q_INSTRUCTION_RE = re.compile(
    r"^(?:read\b|please\s+read\b|a\s+few\s+(?:honest\s+)?(?:lines|sentences?|words|paragraphs?)\b|we\s+care\b|"
    r"we\s+read\b|keep\s+(?:your\s+)?answers?\b|no\s+more\s+than\b|limit\b|max(?:imum)?\b|note\b|tip\b|"
    r"these\s+are\b|there\s+are\s+no\s+right\b|don'?t\s+worry\b|be\s+honest\b|we\s+only\s+read\b|"
    r"you\s+can\s+answer\b|answers?\s+should\b)", re.I)
_Q_CONTINUATION_RE = re.compile(
    r"^(?:share|tell|explain|describe|give|list|walk|show|provide|write|mention|add|include|name|pick|"
    r"talk|outline|detail|use|keep|attach|link)\b", re.I)
_SUBJECT_LINE_RE = re.compile(r"\bsubject(?:\s+line)?\s*[:\-]\s*([^\n]{6,160})", re.I)
_SUBJECT_MAILTO_RE = re.compile(r"[?&]subject=([^&\s\"'<>]+)", re.I)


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


_ROLE_NOUN_RX = re.compile(
    r"\b(?:intern(?:ship)?|engineer(?:ing)?|developer|designer|analyst|scientist|architect|consultant|"
    r"specialist|associate|manager|programmer|trainee|apprentice|fellow|researcher|writer|marketer)\b", re.I)
# Trailing prose after the role noun in a pasted headline ("AI Intern to work directly with me & Dhruv")
# is not part of the title and must never be quoted as the role.
_ROLE_TAIL_CUT_RX = re.compile(
    r"\s+(?:to|with|who|that|where|which|for|at|in|on|from|working|responsible|joining|available|willing)\b", re.I)


def _trim_role_title(cand: str) -> str:
    """Cut explanatory prose after the role noun: 'AI Intern to work directly with me & Dhruv' -> 'AI Intern'."""
    s = (cand or "").strip(" -–—:|")
    m = _ROLE_NOUN_RX.search(s)
    if not m:
        return s
    cut = _ROLE_TAIL_CUT_RX.search(s, m.end())
    if cut:
        s = s[:cut.start()].strip(" -–—:|,;")
    return s


def extract_role_title(text: str) -> str:
    """Best-effort job title from the first lines of a pasted post."""
    t = text or ""
    lines = [ln.strip() for ln in t.splitlines() if ln.strip()]
    for ln in lines[:4]:
        clean = _clean_line(ln)
        if clean and 3 <= len(clean) <= 90 and looks_like_role_title(clean):
            m = re.match(r"(.+?)\s+at\s+[A-Z][\w&.'\- ]{1,40}$", clean)
            return _trim_role_title(m.group(1) if m else clean).strip(" -–—:|")[:90]
    m = _ROLE_LINE_RE.search(t)
    if m:
        cand = _clean_line(m.group(1))
        if cand:
            return _trim_role_title(_strip_leading_article(cand))[:90]
    m = _HIRING_TITLE_RE.search(t)
    if m:
        cand = _clean_line(m.group(1))
        if 2 < len(cand) <= 70:
            return _trim_role_title(_strip_leading_article(cand))[:90]
    return ""


def _strip_leading_article(s: str) -> str:
    """'a Full Stack Intern' (from 'We are hiring a Full Stack Intern') -> 'Full Stack Intern'."""
    return re.sub(r"^(?:a|an|the)\s+", "", (s or "").strip(), flags=re.I).strip()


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


def extract_application_questions(text: str) -> list[str]:
    """Questions a posting asks candidates to answer in their application.

    Handles both layouts seen in the wild:
      * pasted text with one question per line ("Answer these in your application" + 4 lines), and
      * strip_html() output where the whole careers page is a single line of sentences
        ("... What do you like about Supero, and what made you want to apply? In your own words, ...").
    A follow-up imperative sentence that belongs to the previous question ("What will you bring to the team?
    Share one thing you've built and what you learned from it.") is folded into that question.
    """
    t = text or ""
    m = _QUESTIONS_HEADING_RE.search(t)
    if not m:
        return []
    window = t[m.end(): m.end() + 2400]
    end = _QUESTIONS_END_RE.search(window)
    if end:
        window = window[:end.start()]

    questions: list[str] = []
    for raw_line in window.splitlines():
        line = _clean_line(raw_line)
        if not line:
            continue
        numbered = bool(re.match(r"^\d{1,2}[.)]\s+\S", line))
        parts = [p.strip() for p in re.split(r"(?<=[?])\s+|(?<=[.!])\s+(?=[A-Z0-9\u201c\"'])", line) if p.strip()]
        for part in parts:
            part = re.sub(r"^\d{1,2}[.)]\s+", "", part).strip()
            if not part or _Q_INSTRUCTION_RE.match(part):
                continue
            is_q = part.endswith("?") or numbered
            if is_q and 8 <= len(part) <= 400:
                questions.append(part)
                numbered = False
                if len(questions) >= 8:
                    break
                continue
            if questions and _Q_CONTINUATION_RE.match(part) and 8 <= len(part) <= 320:
                questions[-1] = f"{questions[-1]} {part}".strip()
                continue
            if questions:
                break  # first non-question sentence after the questions ends the block
        if len(questions) >= 8:
            break

    out: list[str] = []
    seen: set[str] = set()
    for q in questions:
        qq = re.sub(r"\s+", " ", q).strip(" -–—:|")
        if qq and qq.lower() not in seen:
            seen.add(qq.lower())
            out.append(qq[:300])
    return out[:8]


def _clean_subject(raw: str) -> str:
    s = re.sub(r"[*_`]+", "", raw or "").strip().strip("\"'“”‘’")
    s = re.split(r"\s+or\s+(?=(?:Application|Subject)\b)", s, maxsplit=1)[0]
    s = re.split(r"\.\s+[A-Z]", s, maxsplit=1)[0]
    return re.sub(r"\s+", " ", s).strip(" -–—:|.,;")


def extract_subject_line(text: str) -> str:
    """The exact subject line a posting asks candidates to use ("Subject line: Application: <role>")."""
    t = text or ""
    m = _SUBJECT_LINE_RE.search(t)
    if m:
        cand = _clean_subject(m.group(1))
        if 6 <= len(cand) <= 80 and re.search(r"[A-Za-z]", cand) and "—" not in cand:
            return cand
    m2 = _SUBJECT_MAILTO_RE.search(t)
    if m2:
        try:
            from urllib.parse import unquote_plus
            cand = _clean_subject(unquote_plus(m2.group(1)))
        except Exception:  # noqa: BLE001
            cand = ""
        if 6 <= len(cand) <= 80 and re.search(r"[A-Za-z]", cand) and "—" not in cand:
            return cand
    return ""


def application_instructions(text: str) -> dict:
    """Detect how the post asks candidates to apply (email address, CV/resume, requested note, questions, subject)."""
    t = text or ""
    emails = [e for e in (clean_email_address(x) for x in extract_emails(t)) if e]
    segs = _segments(t)
    seg_emails = [e for s in segs for e in extract_emails(s) if clean_email_address(e)]

    apply_email = ""
    apply_context = False
    apply_window = ""

    # 1) Explicit "How to apply" block — prefer the block that reads like real instructions
    #    (names a CV/resume, "email us", "subject line", "how to apply"), not an incidental "to apply" phrase.
    candidates: list[tuple[int, str, str]] = []
    for m_ctx in _APPLY_CONTEXT_RE.finditer(t):
        window = t[m_ctx.start(): m_ctx.start() + 900]
        if not apply_window:
            apply_window = window
        win_emails = [e for e in (clean_email_address(x) for x in extract_emails(window)) if e]
        if win_emails:
            score = 0
            if _RESUME_WORD_RE.search(window):
                score += 3
            if re.search(r"\b(?:email\s+us|e-?mail\s+your|subject\s+line|send\s+your|apply\s+by\s+email|write\s+to\s+us)\b", window, re.I):
                score += 2
            if re.search(r"\bhow\s+to\s+apply\b", window, re.I):
                score += 2
            candidates.append((score, window, win_emails[0]))
    if candidates:
        candidates.sort(key=lambda c: -c[0])  # stable: ties keep document order
        _, apply_window, apply_email = candidates[0]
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

    questions = extract_application_questions(t)
    subject_line = extract_subject_line(t)
    asks_links = bool(_ASK_LINKS_RE.search(t))
    asks_resume = bool(
        _SEND_RESUME_RE.search(t) or _RESUME_TO_EMAIL_RE.search(t) or _ATTACH_RESUME_RE.search(t)
        or _RESUME_REQUIRED_RE.search(t)
        # "How to apply ... Interns: your resume, a GitHub or portfolio link, and your answers ..."
        or bool(apply_window and _RESUME_WORD_RE.search(apply_window)))
    asks_linkedin_profile = bool(_LINKEDIN_PROFILE_RE.search(t))

    if questions or subject_line:
        apply_context = True
    if asks_resume and apply_email:
        apply_context = True

    screening_ask = ""
    if questions:
        # The explicit question list supersedes the generic "a few lines on why this role suits you" ask
        segs = []
    elif not (apply_context or asks_resume or asks_linkedin_profile):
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

    return {
        "emails": emails,
        "apply_email": apply_email,
        "asks_resume": asks_resume,
        "asks_linkedin_profile": asks_linkedin_profile,
        "screening_ask": screening_ask,
        "is_email_apply": bool(apply_email) and apply_context,
        "questions": questions,
        "subject_line": subject_line,
        "asks_links": asks_links,
    }


# ---------------- careers page (URL lane): pick the role the user linked to ----------------
_FIELD_LABEL_RE = re.compile(
    r"^(?:location|location type|type|job type|employment type|pay|salary|compensation|stipend|duration|"
    r"reports to|team|department|role|experience|start date|work mode|deadline|apply for this role|apply now|"
    r"about the role|what you'?ll do|responsibilities)\b", re.I)
_ROLE_META_LINE_RE = re.compile(r"[·•|]|\b\d+\s+openings?\b", re.I)
_APPLY_HEADING_RE = re.compile(
    r"^(?:how to apply|how to apply:|to apply|how do i apply|application process|application instructions|"
    r"ways to apply|ready to apply)\b", re.I)
_ROLE_LABEL_LINE_RE = re.compile(r"^([A-Z][A-Za-z][\w-]{2,24}?)s?:\s+\S")
_GENERIC_ROLE_LABELS = {"apply", "subject", "note", "email", "all", "please", "send", "include", "next", "tip"}
_ROLE_HEADING_META_RE = re.compile(r"^\d+\s+openings?\b", re.I)


def _stems(text: str) -> set[str]:
    return {w[:5] for w in re.findall(r"[a-z]{3,}", (text or "").lower())}


def _role_heading_indices(lines: list[str]) -> list[int]:
    """Line indices that read like a role heading on a careers page.

    A heading is a short role-title line whose next line is a field label ("Location", "Pay", ...) and whose
    previous line is not itself a field label (so "Reports to" / "VP of Engineering" is not mistaken for a
    heading), or a title repeated from the page's open-roles list, or one right after "N openings".
    """
    counts: dict[str, int] = {}
    for ln in lines:
        k = re.sub(r"\s+", " ", ln).strip().lower()
        if k:
            counts[k] = counts.get(k, 0) + 1
    out: list[int] = []
    for i, raw in enumerate(lines):
        ln = re.sub(r"\s+", " ", raw).strip()
        if not (3 <= len(ln) <= 90):
            continue
        if _ROLE_META_LINE_RE.search(ln) or ln.endswith((".", "?", "!", ":")):
            continue
        if not looks_like_role_title(ln):
            continue
        nxt = lines[i + 1].strip() if i + 1 < len(lines) else ""
        prev = lines[i - 1].strip() if i > 0 else ""
        next_is_label = bool(_FIELD_LABEL_RE.match(nxt)) and not _FIELD_LABEL_RE.match(prev)
        if next_is_label or counts.get(ln.lower(), 0) >= 2 or bool(_ROLE_HEADING_META_RE.match(prev)):
            out.append(i)
    return out


def _pick_role_heading(lines: list[str], headings: list[int], hint: str) -> int:
    titles = {i: re.sub(r"\s+", " ", lines[i]).strip() for i in headings}
    hint_stems = _stems(hint)
    if hint_stems:
        scored = [(len(hint_stems & _stems(titles[i])), -pos, i) for pos, i in enumerate(headings)]
        best = max(scored)
        if best[0] > 0:
            return best[2]
    # No hint match (e.g. link has no #fragment): prefer the entry-level role this bot applies to.
    for pref in ("inter", "junio", "gradu", "fres", "train"):
        for i in headings:
            if pref in titles[i].lower():
                return i
    return headings[0]


def _filter_role_label_lines(lines: list[str], role: str) -> list[str]:
    """Drop apply-block lines that belong to a different role on the same page ("Co-founder: your LinkedIn..."
    while the linked role is the intern role)."""
    role_stems = _stems(role)
    out: list[str] = []
    for ln in lines:
        m = _ROLE_LABEL_LINE_RE.match(ln)
        if m:
            label = m.group(1)
            if label.lower() not in _GENERIC_ROLE_LABELS and not (_stems(label) & role_stems):
                continue
        out.append(ln)
    return out


def slice_careers_page(lines: list[str], hint: str = "", max_role_chars: int = 4500,
                       max_apply_chars: int = 1800) -> dict:
    """Pick the role the user linked to from a careers page (line-preserved text).

    Returns {"role": title, "role_text": ..., "apply_text": ...}. apply_text is the page's shared
    "How to apply" block (apply email, requested attachments, subject line, questions pointer), trimmed of
    lines that clearly belong to another role. A single-role page / plain job post yields the whole page
    as role_text (apply block split off when a "How to apply" heading exists).
    """
    ls = [re.sub(r"\s+", " ", str(x)).strip() for x in (lines or []) if str(x).strip()]
    if not ls:
        return {"role": "", "role_text": "", "apply_text": ""}
    headings = _role_heading_indices(ls)
    apply_idx = next((i for i, ln in enumerate(ls) if _APPLY_HEADING_RE.match(ln)), -1)
    if not headings:
        body = ls if apply_idx < 0 else ls[:apply_idx]
        return {
            "role": extract_role_title("\n".join(ls)),
            "role_text": "\n".join(body)[:max_role_chars].strip(),
            "apply_text": ("\n".join(ls[apply_idx:])[:max_apply_chars].strip() if apply_idx >= 0 else ""),
        }
    pick = _pick_role_heading(ls, headings, hint)
    role = ls[pick][:90]
    later = [i for i in headings if i > pick]
    end = later[0] if later else len(ls)
    if apply_idx > pick:
        end = min(end, apply_idx)
    role_lines = ls[pick:end]
    # Drop the next role's meta line ("1 opening · USA only") that sits just above its heading.
    while len(role_lines) > 1 and (_ROLE_HEADING_META_RE.match(role_lines[-1])
                                   or re.match(r"^\d+\s+openings?\b.*openings?\b", role_lines[-1], re.I)):
        role_lines.pop()
    role_text = "\n".join(role_lines)[:max_role_chars].strip()
    apply_text = ""
    if apply_idx >= 0:
        tail = ls[apply_idx:]
        cut = len(tail)
        for j, ln in enumerate(tail[1:], start=1):
            if re.match(r"^(?:©|\(c\)\s*\d{4}|all rights reserved|cookie|privacy policy|terms of (?:service|use))\b",
                        ln, re.I):
                cut = j
                break
        apply_lines = _filter_role_label_lines(tail[:min(cut, 40)], role)
        apply_text = "\n".join(apply_lines)[:max_apply_chars].strip()
    return {"role": role, "role_text": role_text, "apply_text": apply_text}


def needs_apply_lookup(text: str) -> bool:
    """True for a pasted job post that asks candidates to apply but gives no usable instruction itself.

    Careers pages put "Apply for this role" behind a mailto/button, so a copy-paste often carries the role text
    and screening questions but not the "How to apply" block (apply email, subject line, attachments).
    """
    t = text or ""
    if not t.strip():
        return False
    info = application_instructions(t)
    if info.get("is_email_apply") and info.get("apply_email"):
        return False
    return bool(info.get("questions") or _APPLY_HINT_RE.search(t))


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
