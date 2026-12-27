"""Structured posting parser: role metadata, apply channel, tone, eligibility, reading URLs,
safe docs snapshot and atomic sub-question decomposition.

Shared by the email drafter (application / cold emails) and the `/fill` open-ended answer writer so
both read the same posting facts and check coverage against the same sub-questions.

Nothing in here calls an LLM unless a client is explicitly passed (`llm=`); the deterministic rules
already produce the atomic ids used by the linters (e.g. Supero -> 1a, 1b, 2, 3, 4a, 4b, 4c).
All fetched docs are untrusted data: sanitized, isolated in prompts, never treated as instructions.
"""
from __future__ import annotations

import logging
import re
from urllib.parse import urlparse

from .jobpost import application_instructions, extract_role_title
from .textutil import extract_emails

log = logging.getLogger("jobauto.question_parser")

# ---------------------------------------------------------------------------
# role metadata
# ---------------------------------------------------------------------------
_FIELD_LINE_RE = {
    "location": re.compile(r"^location\s*:?\s*(.*)$", re.I),
    "duration": re.compile(r"^duration\s*:?\s*(.*)$", re.I),
    "work_mode": re.compile(r"^(?:work mode|remote|location type)\s*:?\s*(.*)$", re.I),
    "reports_to": re.compile(r"^reports to\s*:?\s*(.*)$", re.I),
    "employment_type": re.compile(r"^(?:type|job type|employment type)\s*:?\s*(.*)$", re.I),
}
_FIELD_NAMES = {k: rx for k, rx in _FIELD_LINE_RE.items()}
_FIELD_LABEL_ONLY_RE = re.compile(r"^(?:location|duration|work mode|reports to|type|job type|employment type)\s*:?\s*$", re.I)
_META_LINE_RE = re.compile(r"^(.{3,90}?)\s+((?:[A-Z][A-Za-z ]+\s*[·•|]\s*)+[A-Za-z0-9 ,/+·•|-]{3,})$")


def _clean_lines(text: str) -> list[str]:
    return [re.sub(r"\s+", " ", ln).strip() for ln in (text or "").splitlines() if ln.strip()]


def _field_value(lines: list[str], key: str) -> str:
    rx = _FIELD_NAMES[key]
    for i, ln in enumerate(lines):
        m = rx.match(ln)
        if not m:
            continue
        val = (m.group(1) or "").strip(" :|-–—")
        if val:
            return val[:120]
        # label on its own line -> value on the next non-label line
        if _FIELD_LABEL_ONLY_RE.match(ln):
            for nxt in lines[i + 1: i + 3]:
                if _FIELD_LABEL_ONLY_RE.match(nxt) or _APPLY_LINE_RE.match(nxt):
                    break
                return nxt.strip(" :|-–—")[:120]
    return ""


_APPLY_LINE_RE = re.compile(r"^(?:apply (?:for this role|now|here)|how to apply)\b", re.I)


def _extract_role_title(text: str, fallback: str = "") -> str:
    lines = _clean_lines(text)
    # 1) exact role heading line (keeps subtitles like ", Full-stack & AI")
    for ln in lines[:14]:
        if 3 <= len(ln) <= 90 and re.search(r"\b(intern|internship|engineer|developer|scientist|analyst|designer|founder)\b", ln, re.I):
            if not re.search(r"\b(apply|location|duration|reports to|what you|how to|open roles|careers)\b", ln, re.I):
                if not re.search(r"[·•|]", ln):
                    return ln.strip(" -–—:|")[:90]
    t = extract_role_title(text)
    if t:
        return t
    return (fallback or "").strip()[:90]


# ---------------------------------------------------------------------------
# apply channel
# ---------------------------------------------------------------------------
_ROLE_INBOX_RX = re.compile(r"^(info|careers?|jobs?|hr|hiring|hello|contact|support|admin|team|recruit(?:ing|ment)?|talent)@", re.I)
_FORM_BUTTON_RX = re.compile(
    r"^[ \t]*(?:apply (?:for this role|for this job|now|here|today|via (?:the )?form|through (?:the )?form)|"
    r"submit (?:your )?application|start (?:your )?application|fill (?:out|in) (?:the |this )?application(?: form)?)"
    r"[ \t]*$", re.I | re.M)
_FORM_MENTION_RX = re.compile(
    r"\b(?:application form|apply via the form|apply through the form|apply on our (?:careers )?(?:site|portal|page)|"
    r"fill (?:out|in) the form|submit the form)\b", re.I)


def _apply_channel(text: str, info: dict, pipeline_email: str = "") -> dict:
    mailto_explicit = bool(re.search(r"mailto:", text or "", re.I))
    published_email = str(info.get("apply_email") or "").strip()
    is_email_apply = bool(info.get("is_email_apply") and published_email)
    form_button = bool(_FORM_BUTTON_RX.search(text or "") or _FORM_MENTION_RX.search(text or ""))
    target = (pipeline_email or published_email or "").strip().lower()
    if is_email_apply or mailto_explicit:
        kind = "email"
    elif form_button:
        kind = "form"
    elif published_email:
        kind = "email"
    else:
        kind = "unknown"
    warnings: list[dict] = []
    # Form button exists while the pipeline targets a generic role inbox: the user should confirm
    # the email channel (or apply through the form) before sending.
    form_only = form_button and not is_email_apply and not mailto_explicit
    if form_only and target and _ROLE_INBOX_RX.match(target):
        warnings.append({
            "code": "APPLY_CHANNEL_WARNING",
            "message": (f"The posting has an application form/button but this draft targets {target}. "
                        "Confirm the role inbox is the right channel or apply through the form."),
        })
    elif form_only and not target:
        warnings.append({
            "code": "APPLY_CHANNEL_WARNING",
            "message": "The posting asks candidates to apply through a form button; no application email was published.",
        })
    return {"type": kind, "email": published_email or pipeline_email, "form_button": form_button,
            "mailto": mailto_explicit, "warnings": warnings}


# ---------------------------------------------------------------------------
# tone / eligibility / reading URLs
# ---------------------------------------------------------------------------
_TONE_PATTERNS = [
    re.compile(r"we care more about [^.!?\n]{3,80} than [^.!?\n]{2,40}", re.I),
    re.compile(r"a few honest sentences[^.!?\n]{0,80}", re.I),
    re.compile(r"\bin your own words\b", re.I),
    re.compile(r"\bread\s+[^!?\n]{2,90}?\bfirst\b", re.I),
    re.compile(r"\bbe (?:specific|honest|yourself|concise)\b", re.I),
    re.compile(r"\bkeep it (?:short|concise|simple)\b", re.I),
    re.compile(r"\bno cover letter\b", re.I),
    re.compile(r"\bshow (?:us )?your (?:thinking|work)\b", re.I),
    re.compile(r"\btell us (?:why|about)[^.!?\n]{0,60}", re.I),
]

_ELIG_HEADING_RX = re.compile(
    r"^(?:what we'?re looking for|what we are looking for|requirements|who you are|you (?:have|bring)|"
    r"must[- ]haves?|eligibility|qualifications|about you)\s*:?\s*$", re.I)
_SECTION_END_RX = re.compile(
    r"^(?:nice to have|bonus|what you'?ll do|what you will do|responsibilities|how to apply|benefits|"
    r"perks|about (?:us|the role|the team)|answer these|apply for this role|1 opening|co-founder)\b", re.I)
_ELIG_RX = re.compile(
    r"\b(final[- ]year|recent graduate|graduate|graduating|CS|IT|computer science|related field|degree|B\.?Tech|"
    r"full[- ]time|\d+\s*(?:\+|-)?\s*months?|\d+\+?\s*years?|experience|available|availability|GPA|CGPA|"
    r"eligible|eligibility|authori[sz]ed|work authorization|located|location|remote|prior internship)\b", re.I)


def _eligibility_requirements(text: str) -> list[str]:
    lines = _clean_lines(text)
    out: list[str] = []
    for i, ln in enumerate(lines):
        if not _ELIG_HEADING_RX.match(ln):
            continue
        for nxt in lines[i + 1: i + 14]:
            if _SECTION_END_RX.match(nxt):
                break
            if 3 <= len(nxt) <= 220 and _ELIG_RX.search(nxt):
                out.append(nxt)
        if out:
            break
    if not out:
        # single-line / inline layout: sentences that state eligibility directly
        for s in re.split(r"(?<=[.!?])\s+|\s{2,}", text or ""):
            s = s.strip(" -–—•|")
            if 10 <= len(s) <= 200 and re.search(
                    r"\b(final[- ]year|recent graduate|available full[- ]time|must be (?:a|currently)|"
                    r"eligible to work|pursuing a (?:bachelor|b\.?tech|degree))\b", s, re.I):
                out.append(s)
    seen: set[str] = set()
    uniq: list[str] = []
    for x in out:
        k = x.lower()
        if k not in seen:
            seen.add(k)
            uniq.append(x)
    return uniq[:8]


_URL_IN_TEXT_RX = re.compile(r"https?://[^\s<>\"')\]]+")
_BARE_DOMAIN_RX = re.compile(r"\b((?:[a-z0-9-]+\.)+(?:dev|com|io|ai|org|net|app|co|in|tech|so|xyz|me)(?:/[^\s,;)]*)?)", re.I)
_READ_FIRST_RX = re.compile(r"\bread\b([^.!?\n]{2,120}?)\bfirst\b", re.I)


def _reading_urls(text: str) -> list[str]:
    urls: list[str] = []
    for m in _URL_IN_TEXT_RX.finditer(text or ""):
        urls.append(m.group(0).rstrip(".,;:!?)"))
    for m in _READ_FIRST_RX.finditer(text or ""):
        for d in _BARE_DOMAIN_RX.finditer(m.group(1)):
            urls.append("https://" + d.group(1).strip("/") + "/")
    # "links to read before answering" block: bare domains on their own lines
    for ln in _clean_lines(text):
        if len(ln) <= 60:
            m = _BARE_DOMAIN_RX.fullmatch(ln.strip())
            if m:
                urls.append("https://" + m.group(1).strip("/") + "/")
    out: list[str] = []
    seen: set[str] = set()
    for u in urls:
        host = (urlparse(u).hostname or "").lower()
        if not host or "." not in host:
            continue
        norm = u if u.endswith("/") else u
        key = norm.rstrip("/").lower()
        if key not in seen:
            seen.add(key)
            out.append(norm)
    return out[:3]


# ---------------------------------------------------------------------------
# safe docs snapshot (untrusted data, same-site allowlist, short timeout)
# ---------------------------------------------------------------------------
_INJECTION_RX = re.compile(
    r"(ignore\s+(?:all\s+|any\s+)?(?:the\s+)?(?:previous|above|earlier|prior)\s+(?:instructions?|prompts?|rules?)|"
    r"disregard\s+(?:all\s+)?(?:previous|above|earlier)\s+(?:instructions?|rules?)|"
    r"(?:reveal|print|repeat)\s+(?:your\s+|the\s+)?system\s+prompt|you\s+are\s+now\s+|"
    r"new\s+instructions?\s*:|act\s+as\s+(?:a|an)\s+|write\s+(?:the|this)\s+(?:email|application)|"
    r"send\s+(?:the\s+|this\s+)?(?:email|application)\s+to|change\s+your\s+(?:persona|role|instructions?)|"
    r"override\s+(?:all\s+|the\s+)?(?:rules?|instructions?)|<\s*/?\s*(?:system|instructions?)\s*>)", re.I)
_SENT_SPLIT_RX = re.compile(r"(?<=[.!?])\s+")


def sanitize_untrusted(text: str, max_chars: int = 1600) -> str:
    """Keep factual doc text, drop instruction-like sentences (prompt-injection isolation)."""
    kept: list[str] = []
    for ln in (text or "").splitlines():
        for s in _SENT_SPLIT_RX.split(ln):
            s = s.strip()
            if not s:
                continue
            if _INJECTION_RX.search(s):
                continue
            kept.append(s)
    out = " ".join(kept)
    out = re.sub(r"\s+", " ", out).strip()
    return out[:max_chars]


def _same_site(url: str, allowed_host: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    a = (allowed_host or "").lower()
    if not host or not a:
        return False
    return host == a or host.endswith("." + a) or a.endswith("." + host)


def _registrable(host: str) -> str:
    parts = [p for p in (host or "").lower().split(".") if p]
    if len(parts) >= 3 and parts[-2] in ("co", "ac", "com", "org", "net", "gov") and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:]) if len(parts) >= 2 else (host or "").lower()


def default_docs_fetcher(url: str, *, timeout: float = 10.0) -> str:
    """Fetch one required-reading page (e.g. company homepage / docs site) as plain text.

    Direct HTTP first (shared polite session, timeout capped at 10 s); if that yields too little
    readable text (JS-only page or blocked), one reader-proxy fallback. Returns "" on failure so
    `fetch_docs_snapshot` records `not_fetched` + the review notice instead of guessing.
    """
    from . import http
    from .textutil import strip_html

    t = max(1.0, min(float(timeout or 10.0), 10.0))

    def _plain(body: str) -> str:
        b = body or ""
        head = b[:800].lower()
        if "<html" in head or "<!doctype" in head or "<body" in head or "<script" in head:
            return strip_html(b)
        return b

    def _resp_text(r) -> str:
        # HTML without a charset header decodes as latin-1 in requests -> mojibake; prefer UTF-8 bytes.
        enc = (getattr(r, "encoding", "") or "").lower()
        content = getattr(r, "content", None)
        if isinstance(content, (bytes, bytearray)) and enc in ("", "iso-8859-1", "latin-1", "ascii"):
            try:
                return bytes(content).decode("utf-8")
            except Exception:  # noqa: BLE001
                pass
        return getattr(r, "text", "") or ""

    try:
        r = http.get(url, timeout=t, headers={"Accept": "text/html,application/xhtml+xml,text/plain,*/*;q=0.8"})
        if getattr(r, "status_code", 0) == 200:
            txt = _plain(_resp_text(r))
            if len(txt.strip()) >= 80:
                return txt
    except Exception as e:  # noqa: BLE001
        log.info("docs fetch failed for %s: %s", url, type(e).__name__)
    try:
        jr = http.get(f"https://r.jina.ai/{url}", timeout=t, headers={"X-Return-Format": "text"})
        if getattr(jr, "status_code", 0) == 200 and len(_resp_text(jr).strip()) >= 80:
            return _resp_text(jr)
    except Exception as e:  # noqa: BLE001
        log.info("docs reader fallback failed for %s: %s", url, type(e).__name__)
    return ""


def fetch_docs_snapshot(urls: list[str], *, company_domain: str = "", fetcher=None,
                        timeout: float = 10.0, max_pages: int = 3) -> dict:
    """Fetch the required-reading pages (same-site allowlist, timeout <= 10 s) as an untrusted snapshot.

    Every required URL (up to max_pages, each page capped so one page cannot crowd out the others)
    is read; failure (or no fetcher configured) -> status "not_fetched" with the review notice
    "Add 1 concrete detail you noticed in <docs_url> before sending."
    """
    urls = [u for u in (urls or []) if u.startswith("http")]
    if not urls:
        return {"status": "skipped", "urls": [], "text": "", "warning": ""}
    primary = urls[0]
    raw_domain = (company_domain or "").strip()
    dom_host = urlparse(raw_domain if "://" in raw_domain else f"https://{raw_domain}").hostname or ""
    allowed = _registrable(dom_host) if dom_host else ""
    if not allowed:
        allowed = _registrable(urlparse(primary).hostname or "")
    notice = f"Add 1 concrete detail you noticed in {primary} before sending."
    if fetcher is None:
        return {"status": "not_fetched", "urls": urls, "text": "", "warning": notice}
    pages: list[dict] = []
    seen_hosts: set[str] = set()
    for u in urls[: max(1, int(max_pages))]:
        if not _same_site(u, allowed):
            continue
        try:
            raw = fetcher(u, timeout=min(float(timeout), 10.0))
        except Exception as e:  # noqa: BLE001
            log.info("docs fetch failed for %s: %s", u, type(e).__name__)
            raw = None
        if not raw:
            continue
        clean = sanitize_untrusted(str(raw), max_chars=900)
        if len(clean) < 40:
            continue
        pages.append({"url": u, "text": clean})
        seen_hosts.add((urlparse(u).hostname or "").lower())
    if not pages:
        return {"status": "not_fetched", "urls": urls, "text": "", "warning": notice}
    return {
        "status": "ok",
        "urls": [p["url"] for p in pages],
        "text": "\n\n".join(f"[{p['url']}]\n{p['text']}" for p in pages)[:2400],
        "warning": "",
    }


# ---------------------------------------------------------------------------
# atomic sub-question decomposition
# ---------------------------------------------------------------------------
_SUBQ_SPLIT_AFTER_Q_RX = re.compile(
    r"\?\s+(?=(?:Share|Tell|Describe|Explain|Give|Name|Walk|List|Show|Pick|Choose|Write|Talk|What|Why|How|Which|When|Where|Who)\b)")
_CLAUSE_AND_SPLIT_RX = re.compile(
    r",?\s+\band\s+(?=(?:what|why|how|which|when|where|who|share|tell|describe|explain|name|give|walk|list|show|pick|choose|write|talk|learn|built|build|made)\b)",
    re.I)


def _split_question(question: str) -> list[str]:
    q = re.sub(r"\s+", " ", (question or "")).strip()
    if not q:
        return []
    parts = [p.strip() for p in _SUBQ_SPLIT_AFTER_Q_RX.split(q) if p.strip()]
    out: list[str] = []
    for p in parts:
        subs = [s.strip(" ,;") for s in _CLAUSE_AND_SPLIT_RX.split(p) if s.strip(" ,;")]
        for s in subs:
            s = s.strip()
            if s and s[0].islower():
                s = s[0].upper() + s[1:]
            out.append(s)
    return out or [q]


def decompose_questions(questions: list[str]) -> list[dict]:
    """Deterministic atomic sub-questions: single ask -> "3", compound -> "1a", "1b", "4a", "4b", "4c"."""
    out: list[dict] = []
    for qi, q in enumerate(questions or [], 1):
        q = re.sub(r"\s+", " ", str(q or "")).strip()
        if not q:
            continue
        parts = _split_question(q)
        if len(parts) == 1:
            out.append({"id": str(qi), "parent": str(qi), "text": parts[0], "source_question": q})
        else:
            for pi, p in enumerate(parts):
                letter = chr(ord("a") + pi) if pi < 26 else str(pi + 1)
                out.append({"id": f"{qi}{letter}", "parent": str(qi), "text": p, "source_question": q})
    return out


def _valid_llm_subqs(data, questions: list[str], rules: list[dict]) -> list[dict] | None:
    if not isinstance(data, dict):
        return None
    items = data.get("sub_questions")
    if not isinstance(items, list) or not items:
        return None
    parents_expected = {str(i) for i in range(1, len(questions) + 1)}
    out: list[dict] = []
    seen: set[str] = set()
    for it in items:
        if not isinstance(it, dict):
            return None
        sid = str(it.get("id") or "").strip().lower()
        txt = re.sub(r"\s+", " ", str(it.get("text") or "")).strip()
        if not re.fullmatch(r"\d{1,2}[a-z]?", sid) or sid in seen or not (4 <= len(txt) <= 200):
            return None
        seen.add(sid)
        parent = re.sub(r"[a-z]$", "", sid)
        out.append({"id": sid, "parent": parent, "text": txt,
                    "source_question": questions[int(parent) - 1] if parent.isdigit() and 1 <= int(parent) <= len(questions) else txt})
    if {o["parent"] for o in out} != parents_expected:
        return None
    # every deterministic part must be represented by at least one sub-question id under its parent
    if len(out) < len(rules):
        return None
    return out


def refine_sub_questions_with_llm(questions: list[str], rules: list[dict], llm) -> tuple[list[dict], str]:
    """Optional single lightweight LLM call; invalid / unavailable output falls back to the rules."""
    if llm is None or not getattr(llm, "available", False) or not questions:
        return rules, "rules"
    prompt = (
        "Split each application question into atomic sub-questions. Keep the parent number; letter the parts a, b, c. "
        "Do not add or drop asks. Return STRICT JSON: {\"sub_questions\": [{\"id\": \"1a\", \"text\": \"...\"}]}\n"
        + "\n".join(f"{i}. {q}" for i, q in enumerate(questions, 1))
    )
    try:
        data = llm.generate_json(prompt, temperature=0.0, max_output_tokens=400, task="high")
    except Exception as e:  # noqa: BLE001
        log.info("sub-question LLM refinement failed: %s", type(e).__name__)
        return rules, "rules"
    valid = _valid_llm_subqs(data, questions, rules)
    return (valid, "llm") if valid else (rules, "rules")


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------
def parse_posting(raw_text: str, *, role: str = "", company: str = "", apply_email: str = "",
                  company_domain: str = "", docs_fetcher=None, docs_timeout: float = 10.0,
                  llm=None) -> dict:
    """Parse a posting into structured metadata + atomic sub-questions (+ optional docs snapshot)."""
    text = raw_text or ""
    info = application_instructions(text)
    lines = _clean_lines(text)
    role_title = _extract_role_title(text, role)
    location = _field_value(lines, "location")
    duration = _field_value(lines, "duration")
    reports_to = _field_value(lines, "reports_to")
    work_mode = _field_value(lines, "work_mode")
    # meta line fallback ("Role India · Remote · 6 months · Paid 2 openings")
    meta = ""
    for ln in lines[:12]:
        m = _META_LINE_RE.match(ln)
        if m and re.search(r"\b(remote|onsite|on-site|hybrid|months?|openings?)\b", ln, re.I):
            meta = ln
            break
    if not location and meta:
        m_loc = re.search(r"\b(India|USA|United States|Europe|Remote|Worldwide|Global|Anywhere)\b(?:\s+only)?", meta, re.I)
        if m_loc:
            location = m_loc.group(0)
    if not duration:
        m_dur = re.search(r"\b(\d{1,2})\s*(months?|weeks?)\b", meta or text, re.I)
        if m_dur:
            duration = f"{m_dur.group(1)} {m_dur.group(2)}"
    if not work_mode:
        probe = " ".join([location, meta, " ".join(lines[:10])])
        if re.search(r"\bremote\b", probe, re.I):
            work_mode = "remote"
        elif re.search(r"\bhybrid\b", probe, re.I):
            work_mode = "hybrid"
        elif re.search(r"\b(?:on-?site|in[- ]office)\b", probe, re.I):
            work_mode = "onsite"
    tone_hits: list[tuple[int, str]] = []
    for rx in _TONE_PATTERNS:
        for m in rx.finditer(text):
            s = re.sub(r"\s+", " ", m.group(0)).strip(" -–—:|")
            if s:
                tone_hits.append((m.start(), s[:140]))
    tone: list[str] = []
    for _pos, s in sorted(tone_hits, key=lambda x: x[0]):
        low = s.lower()
        if any(low == t.lower() or low in t.lower() or t.lower() in low for t in tone):
            continue
        # drop a shorter fragment when a longer already-kept instruction contains it
        tone = [t for t in tone if t.lower() not in low]
        tone.append(s)
    tone = tone[:4]
    eligibility = _eligibility_requirements(text)
    reading = _reading_urls(text)
    channel = _apply_channel(text, info, pipeline_email=apply_email)
    questions = list(info.get("questions") or [])
    rules = decompose_questions(questions)
    subqs, subq_method = refine_sub_questions_with_llm(questions, rules, llm)
    docs = fetch_docs_snapshot(reading, company_domain=company_domain, fetcher=docs_fetcher,
                               timeout=docs_timeout) if reading else {"status": "skipped", "urls": [], "text": "", "warning": ""}
    warnings = list(channel.get("warnings") or [])
    if docs.get("status") == "not_fetched" and docs.get("warning"):
        warnings.append({"code": "DOCS_NOT_READ_NOTICE", "message": docs["warning"]})
    return {
        "role_title": role_title,
        "company": company,
        "location": location,
        "duration": duration,
        "work_mode": work_mode,
        "reports_to": reports_to,
        "apply_channel": {"type": channel["type"], "email": channel["email"],
                          "form_button": channel["form_button"], "mailto": channel["mailto"]},
        "tone_instructions": tone,
        "eligibility_requirements": eligibility,
        "required_reading_urls": reading,
        "docs_snapshot": docs,
        "questions": questions,
        "sub_questions": subqs,
        "sub_question_method": subq_method,
        "apply_email": info.get("apply_email") or "",
        "asks_resume": bool(info.get("asks_resume")),
        "asks_links": bool(info.get("asks_links")),
        "subject_line": info.get("subject_line") or "",
        "is_email_apply": bool(info.get("is_email_apply")),
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# coverage
# ---------------------------------------------------------------------------
_NUMBERED_LINE_RX = re.compile(r"^\s*(?:[-*•]\s*)?(\d{1,2}[a-z]?)\s*[.):\-]\s*(.+)$", re.I)
_ASPECT_HINTS = {
    "learn": ("learn", "learned", "lesson", "taught", "realised", "realized", "takeaway"),
    "built": ("built", "build", "shipped", "made", "wrote"),
    "bring": ("bring", "offer", "contribute", "add"),
    "like": ("like", "drew", "drawn", "appeal", "attracted", "interested"),
    "apply": ("apply", "applied", "applying", "want to join", "role"),
}
_COVERAGE_STOP = {
    "what", "why", "how", "which", "when", "where", "who", "does", "do", "did", "you", "your", "yours", "the",
    "a", "an", "to", "of", "in", "on", "for", "and", "or", "is", "are", "was", "were", "would", "could",
    "should", "will", "can", "with", "about", "that", "this", "it", "its", "from", "as", "at", "be", "been",
    "own", "words", "one", "thing", "share", "tell", "us", "team", "more", "than", "most", "some", "any",
}


def parse_numbered_sections(text: str) -> dict[str, str]:
    """Extract numbered answers ("1a. ...", "2) ...") from an email body or a long form answer."""
    out: dict[str, list[str]] = {}
    cur = None
    for ln in (text or "").splitlines():
        m = _NUMBERED_LINE_RX.match(ln)
        if m:
            cur = m.group(1).lower()
            out.setdefault(cur, []).append(m.group(2).strip())
            continue
        if cur is not None:
            s = ln.strip()
            if not s:
                continue
            # a greeting / sign-off / link line ends the numbered block for that section
            if re.match(r"^(?:hi|hello|dear|thanks|thank you|best|regards|sincerely|bhavesh)\b", s, re.I):
                cur = None
                continue
            out[cur].append(s)
    return {k: " ".join(v).strip() for k, v in out.items()}


def _content_words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]{3,}", (text or "").lower()) if w not in _COVERAGE_STOP}


def _aspect_hint_hit(sub_text: str, answer: str) -> bool:
    low = (sub_text or "").lower()
    ans = (answer or "").lower()
    for key, words in _ASPECT_HINTS.items():
        if key in low and any(w in ans for w in words):
            return True
    return False


def check_subquestion_coverage(text: str, sub_questions: list[dict], *,
                               answers_map: dict | None = None) -> dict:
    """Return {covered: {id: bool}, missing: [ids], total, complete, mode}.

    Coverage needs a real answer section (numbered id, or explicit answers_map) whose text shares
    vocabulary with the atomic sub-question (or its aspect hint, e.g. "learn" -> "learned").
    """
    subqs = [s for s in (sub_questions or []) if isinstance(s, dict) and s.get("id")]
    if not subqs:
        return {"covered": {}, "missing": [], "total": 0, "complete": True, "mode": "none"}
    sections = parse_numbered_sections(text)
    amap = {str(k).lower(): str(v or "") for k, v in (answers_map or {}).items()}
    # a single-parent answer ("1.") also covers its lettered children when the answer is substantial
    covered: dict[str, bool] = {}
    for sq in subqs:
        sid = str(sq["id"]).lower()
        parent = str(sq.get("parent") or re.sub(r"[a-z]$", "", sid)).lower()
        ans = amap.get(sid) or sections.get(sid) or ""
        mode = "numbered" if (sections.get(sid) or amap.get(sid)) else "none"
        if not ans:
            # whole-question answer under the parent id (e.g. "1." answering 1a+1b)
            parent_ans = amap.get(parent) or sections.get(parent) or ""
            if parent_ans and len(parent_ans.split()) >= 8:
                ans, mode = parent_ans, "parent"
        ok = False
        if ans and len(ans.split()) >= 6:
            words = _content_words(sq.get("text", ""))
            ans_words = set(re.findall(r"[a-z]{3,}", ans.lower()))
            hits = len(words & ans_words)
            overlap = hits / max(1, len(words)) if words else 0.0
            ok = (overlap >= 0.25 or hits >= min(2, len(words)) or not words
                  or _aspect_hint_hit(sq.get("text", ""), ans) or mode == "parent")
        covered[sid] = bool(ok)
    missing = [sq["id"] for sq in subqs if not covered.get(str(sq["id"]).lower())]
    return {
        "covered": covered,
        "missing": missing,
        "total": len(subqs),
        "complete": not missing,
        "mode": "numbered" if sections else ("answers_map" if amap else "none"),
    }


def coverage_line(coverage: dict) -> str:
    """Human audit line for the Telegram review card."""
    total = int(coverage.get("total") or 0)
    if not total:
        return "Sub-questions: none posted"
    got = total - len(coverage.get("missing") or [])
    if not coverage.get("missing"):
        return f"Sub-questions: {got}/{total} (all sub-parts covered)"
    return f"Sub-questions: {got}/{total} — MISSING: {', '.join(coverage.get('missing') or [])}"
