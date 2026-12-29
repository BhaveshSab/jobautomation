"""Text/regex utilities: emails, domains, funding & negation-aware pay signals. Pure functions, no I/O."""
from __future__ import annotations

import html as _html
import re
from urllib.parse import urlparse

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9][A-Za-z0-9.\-]*\.[A-Za-z]{2,24}")
# Assets & junk addresses we never want to email (images, fonts, tracking pixels, generators)
_BAD_EMAIL_DOMAINS = {
    "example.com", "example.org", "example.net", "sentry.io", "wixpress.com", "wix.com", "schema.org",
    "w3.org", "gstatic.com", "googleusercontent.com", "gravatar.com", "sentry-cdn.com",
    "cloudflare.com", "jsdelivr.net", "unpkg.com", "googleapis.com",
}
_BAD_EMAIL_LOCALPARTS = {"noreply", "no-reply", "donotreply", "mailer-daemon", "postmaster"}
PLACEHOLDER_EMAILS = {"email_not_unlocked@domain.com"}
_PLACEHOLDER_LOCALS = {
    "email_not_unlocked", "yourname", "youremail", "your_email", "firstname", "lastname",
    "firstname.lastname", "username", "example", "sample", "test",
}
_BAD_EMAIL_TLDS = {
    "png", "jpg", "jpeg", "gif", "webp", "svg", "css", "js", "ico", "xml", "html", "json", "pdf", "mp4", "woff", "woff2",
}

FUNDING_RE = re.compile(
    r"\b(rais(?:e|ed|es|ing)|funding|pre[- ]seed|seed\s+round|series\s+[a-f]\b|secures?|bags?|"
    r"closes?\s+\$?[0-9]|snags?|lands?\s+\$?[0-9]|investment\s+of|backed\s+by|funding\s+round)\b", re.I)

# Legacy regexes kept exported for callers that import them; logic uses negation-aware functions below.
UNPAID_RE = re.compile(r"\b(unpaid|un[- ]paid|no\s+stipend|without\s+pay|without\s+any\s+pay|not\s+paid|non[- ]paid|equity[- ]only)\b", re.I)
PAID_RE = re.compile(
    r"\b(stipend|paid\b|paid\s+intern|paid\s+position|compensation|salary|remuneration|market\s+comp|"
    r"₹\s?\d|rs\.?\s?\d|inr\s?\d|\$\s?\d[\d,]*|\d[\d,]*\s?(?:per\s+month|/month|/mo|pcm|p\.m\.|per\s+week|/week|per\s+hour|/hour)|"
    r"\d+(?:\.\d+)?\s*k\s*(?:/|per\s+)(?:mo|month)|lpa|per\s+annum|per\s+year)\b", re.I)
REMOTE_RE = re.compile(
    r"\b(remote|remote[- ]first|remote[- ]friendly|worldwide|work\s*[- ]\s*from\s*[- ]\s*home|wfh|"
    r"anywhere|distributed|async(?:[- ]first|chronous)?|utc\s*\+?\s*0?5:?30|gmt\s*\+?\s*0?5:?30)\b", re.I)
INTERN_RE = re.compile(r"\b(intern(ship)?s?|summer\s+intern)\b", re.I)
SUMMER_INTERN_RE = re.compile(
    r"\bsummer\b[^.\n;|]{0,60}?\bintern(?:ship)?s?\b|\bintern(?:ship)?s?\b[^.\n;|]{0,40}?\bfor\s+summer\b",
    re.I,
)


def is_summer_intern_text(text: str) -> bool:
    """True when a role/post explicitly targets a Summer internship (e.g. 'Summer 2027 Intern', 'Summer Internship')."""
    return bool(SUMMER_INTERN_RE.search(str(text or "")))

STACK_KEYWORDS = [
    "nestjs", "node.js", "nodejs", "node js", "typescript", "javascript", "react", "next.js",
    "postgresql", "postgres", "prisma", "redis", "fastapi", "python", "django", "flask",
    "rag", "mcp", "llm", "agent", "docker", "kubernetes", "n8n", "langchain", "langgraph",
    "vector", "pgvector", "graphql", "aws", "gcp", "express", "go", "rust", "supabase",
]

_LINKEDIN_POST_RE = re.compile(r"linkedin\.com/(posts|pulse|in|company|jobs/view)/", re.I)
_WELLFOUND_RE = re.compile(r"(wellfound\.com|angel\.co)", re.I)

FREEMAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "yahoo.com", "yahoo.co.in",
    "proton.me", "protonmail.com", "icloud.com", "aol.com", "zoho.com", "yandex.com", "mail.com",
    "gmx.com", "live.com",
}

BLOCKED_DOMAINS = {
    # News / media
    "techcrunch.com", "inc42.com", "entrackr.com", "yourstory.com", "vccircle.com",
    "economictimes.indiatimes.com", "indiatimes.com", "livemint.com", "moneycontrol.com",
    "businessinsider.com", "forbes.com", "reuters.com", "bloomberg.com", "wsj.com", "ft.com",
    "cnbc.com", "axios.com", "venturebeat.com", "theinformation.com", "crunchbase.com",
    "sifted.eu", "eu-startups.com", "tech.eu", "producthunt.com", "prnewswire.com",
    "businesswire.com", "globenewswire.com", "news.ycombinator.com",
    # Social / platforms / directories
    "twitter.com", "x.com", "linkedin.com", "facebook.com", "instagram.com", "youtube.com",
    "medium.com", "github.com", "gitlab.com", "wikipedia.org", "google.com", "t.co",
    "wellfound.com", "angel.co", "substack.com", "bit.ly", "ycombinator.com", "workatastartup.com",
    # Job boards / aggregators / alert senders (NEVER treat a job board as the employer's domain)
    "remotive.com", "jobicy.com", "remoteok.com", "arbeitnow.com", "himalayas.app",
    "weworkremotely.com", "we-work-remotely.com", "imgix.net", "hiredoor.in", "unstop.com",
    "cutshort.io", "myinternships.in", "instahyre.com", "prepnplaced.com", "tryremote.com",
    "algora.io", "indeed.com", "indeed.co.in", "glassdoor.com", "ziprecruiter.com", "monster.com", "naukri.com",
    "internshala.com", "simplyhired.com", "dice.com", "jobs2careers.com",
    "alerts-monster.com", "joveo.com", "foundit.in", "shine.com", "timesjobs.com", "hirect.in",
    # Social share / analytics / data-provider links in news articles (never the startup's site)
    "whatsapp.com", "wa.me", "t.me", "telegram.me", "telegram.org", "threads.net",
    "pinterest.com", "reddit.com", "quora.com", "thekredible.com", "tracxn.com",
    "pitchbook.com", "cbinsights.com", "owler.com", "zoominfo.com", "apollo.io",
    "rocketreach.co", "lusha.co", "signalhire.com", "zaubacorp.com", "tofler.in",
    "instafinancials.com", "gstatic.com", "googleusercontent.com",
    "googletagmanager.com", "doubleclick.net", "ampproject.org", "publive.online",
    # Bluesky social hosts (permalink host != employer domain)
    "bsky.app", "bsky.social",
    # ATS hosts (board host != company domain)
    "greenhouse.io", "lever.co", "ashbyhq.com", "workable.com", "smartrecruiters.com",
    "icims.com", "myworkdayjobs.com", "bamboohr.com", "recruitee.com", "jazzhr.com",
    # Big VCs (outbound link in an article is often an investor, not the startup)
    "sequoiacap.com", "a16z.com", "accel.com", "peakxv.com", "blume.vc", "lightspeedvp.com",
    "lsvp.com", "greylock.com", "benchmark.com", "kleinerperkins.com", "generalcatalyst.com",
    "foundersfund.com", "indexventures.com", "tigerglobal.com", "khoslaventures.com",
    "bessemervp.com", "bvp.com", "insightpartners.com", "coatue.com", "matrixpartners.com",
    "firstround.com", "antler.co", "softbank.com", "pg", "ycombinator.com",
}
# remove accidental bare 'pg'
BLOCKED_DOMAINS.discard("pg")

BAD_EXT_RE = re.compile(r"\.(jpg|jpeg|png|gif|webp|svg|pdf|css|js|xml|rss|ico|woff2?|mp4|zip|tar|gz)(\?|$)", re.I)

# Multi-part country suffixes so canonical root domain extraction works properly
_TWO_PART_SUFFIXES = {
    "co.in", "co.uk", "co.jp", "co.kr", "co.nz", "co.za", "com.au", "com.br", "com.cn",
    "com.sg", "com.mx", "co.il", "org.uk", "net.in", "org.in", "gen.in", "firm.in", "ind.in",
    "com.tr", "com.hk", "com.tw", "co.th", "com.vn", "com.ar", "com.co", "co.id", "com.ph",
}
# Hosted app subdomains: keep the full host so different startups aren't merged together
_HOSTED_PLATFORM_SUFFIXES = {
    "vercel.app", "netlify.app", "github.io", "herokuapp.com", "web.app", "firebaseapp.com",
    "onrender.com", "railway.app", "fly.dev", "pages.dev", "workers.dev", "streamlit.app",
    "replit.app", "glitch.me",
}


def normalize_domain(host_or_url: str) -> str:
    """Normalize to bare host: strip scheme, path, user, port, leading www., query/UTM params."""
    s = (host_or_url or "").strip().lower()
    if not s:
        return ""
    if s.startswith("mailto:"):
        s = s[len("mailto:"):]
    if "://" in s:
        s = urlparse(s).netloc or s
    s = s.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    s = s.split("@")[-1].split(":")[0]
    if s.startswith("www."):
        s = s[4:]
    return s.strip(".")


def canonical_company_domain(host_or_url: str) -> str:
    """Canonical company domain for dedup/cooldown (bare root domain, keeping hosted subdomains intact)."""
    d = normalize_domain(host_or_url)
    if not d or "." not in d:
        return ""
    for suffix in _HOSTED_PLATFORM_SUFFIXES:
        if d == suffix:
            return d
        if d.endswith("." + suffix):
            return d
    parts = d.split(".")
    if len(parts) >= 3 and ".".join(parts[-2:]) in _TWO_PART_SUFFIXES:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def is_blocked_domain(domain: str) -> bool:
    d = normalize_domain(domain)
    if not d or "." not in d:
        return True
    for blocked in BLOCKED_DOMAINS:
        if d == blocked or d.endswith("." + blocked):
            return True
    return False


def deobfuscate(text: str) -> str:
    """Turn name [at] acme [dot] io / jane(at)x.io / jane at x dot io into plain emails safely."""
    s = _html.unescape(str(text or ""))
    s = re.sub(r"\s*(?:\[|\(|\{)\s*at\s*(?:\]|\)|\})\s*", "@", s, flags=re.I)
    s = re.sub(r"\s*(?:\[|\(|\{)\s*dot\s*(?:\]|\)|\})\s*", ".", s, flags=re.I)

    # "jane at acme dot io" (explicit 'dot' token -> unambiguous)
    def _dot_words(m):
        dom = re.sub(r"\s+dot\s+", ".", m.group(2), flags=re.I)
        return f"{m.group(1)}@{dom}"

    s = re.sub(
        r"\b([A-Za-z0-9._%+\-]{1,64})\s+at\s+([A-Za-z0-9\-]+(?:\s+dot\s+[A-Za-z0-9\-]+)+)\b",
        _dot_words, s, flags=re.I,
    )

    # "jane at acme.com" only when 'at' isn't an ordinary preposition phrase ("apply at acme.com", "meet at acme.com")
    stop_prefix = {"to", "for", "meet", "look", "see", "join", "work", "working", "apply", "applying",
                   "arrive", "come", "visit", "located", "based", "starts", "stay", "be", "is", "are"}

    def _bare_at(m):
        prefix = s[max(0, m.start() - 30):m.start()].strip()
        prev_word = re.split(r"[^a-zA-Z]+", prefix)[-1].lower() if prefix else ""
        if prev_word in stop_prefix:
            return m.group(0)
        return f"{m.group(1)}@{m.group(2)}"

    s = re.sub(r"\b([A-Za-z0-9._%+\-]{2,64})\s+at\s+([A-Za-z0-9\-]+\.(?:com|io|ai|co|in|net|org|dev|app)\b)",
               _bare_at, s, flags=re.I)
    return s


def clean_email_address(e: str) -> str | None:
    e = (e or "").strip().strip("<>\"'").rstrip(".,;:!?)]}").lower()
    if not e or e.count("@") != 1 or len(e) > 254:
        return None
    local, domain = e.rsplit("@", 1)
    if len(local) > 64 or not domain or ".." in domain:
        return None
    tld = domain.rsplit(".", 1)[-1]
    if tld in _BAD_EMAIL_TLDS:
        return None
    if domain in _BAD_EMAIL_DOMAINS or is_blocked_domain(domain):
        return None
    if e in PLACEHOLDER_EMAILS or local in _PLACEHOLDER_LOCALS or local.startswith("email_not_unlocked"):
        return None
    if local in _BAD_EMAIL_LOCALPARTS or local.startswith(("noreply", "no-reply", "donotreply")):
        return None
    if local.startswith(("image", "banner", "logo", "font", "pixel", "track")) and "." not in local:
        # keep human names like imageb? filter only obvious asset words
        if local in ("image", "images", "banner", "banners", "logo", "logos", "font", "fonts", "pixel", "track", "tracking"):
            return None
    return e


def extract_emails(text: str) -> list[str]:
    """Extract plausible contact emails (with de-obfuscation), dropping assets/placeholders/noreply."""
    if not text:
        return []
    s = deobfuscate(text)
    found, seen = [], set()
    for m in EMAIL_RE.finditer(s):
        e = clean_email_address(m.group(0))
        if e and e not in seen:
            seen.add(e)
            found.append(e)
    return found


_UNPAID_MASKS = [
    # Negated unpaid ("not unpaid", "isn't unpaid", 'not "unpaid"') must NEVER trigger rejection
    (re.compile(r"\b(?:not|isn'?t|never)\s+[\"'`]?unpaid[\"'`]?\b", re.I), " zznegzz "),
]
_VOLUNTEER_PRODUCT_MASK = re.compile(
    r"\bvolunteer[- ](?:matching|management|engagement|coordination|scheduling|recruitment\s+platform)\b"
    r"|\b(?:built|build|building|created|create|make|made|develop(?:ed|ing)?)\s+(?:an?\s+)?"
    r"volunteer[- ](?:app|platform|tool|software|website|marketplace)\b", re.I)

_UNPAID_PATTERNS = [
    (re.compile(r"\bun[- ]?paid\b|\bunpaid\b", re.I), "unpaid"),
    (re.compile(r"\bnon[- ]paid\b", re.I), "non-paid"),
    (re.compile(r"\bno\s+stipend\b|\bstipend[- ]less\b", re.I), "no stipend"),
    (re.compile(r"\bwithout\s+(?:any\s+)?pay\b|\bno\s+pay\b", re.I), "no pay"),
    (re.compile(r"\bnot\s+paid\b", re.I), "not paid"),
    (re.compile(r"\buncompensated\b|\bfree\s+(?:internship|labor|labour)\b", re.I), "uncompensated/free work"),
    (re.compile(r"\bequity[- ]only\b|\bequity\s+only\b", re.I), "equity only"),
]

_VOLUNTEER_ROLE_RE = re.compile(
    r"\bvolunteer\s+(?:intern(?:ship)?s?|role|position|opportunit(?:y|ies)|program|work\s+for\s+us|helper)\b"
    r"|\b(?:looking\s+for|need|needed)\s+volunteers\b", re.I)
_CERT_ONLY_RE = re.compile(r"\bcertificate(?:s)?[- ]only\b|\bonly\s+(?:a\s+|an\s+)?certificate\b|\bjust\s+(?:a\s+)?certificate\b", re.I)


def unpaid_reason(text: str) -> str | None:
    s = str(text or "")
    for pat, repl in _UNPAID_MASKS:
        s = pat.sub(repl, s)
    for pat, label in _UNPAID_PATTERNS:
        if pat.search(s):
            return label
    masked = _VOLUNTEER_PRODUCT_MASK.sub(" zzproductzz ", s)
    if _VOLUNTEER_ROLE_RE.search(masked):
        return "volunteer role"
    return None


def is_unpaid(text: str) -> bool:
    return unpaid_reason(text) is not None


def hard_reject_reason(text: str) -> str | None:
    """Fast, unambiguous local rejection reason (negations- and product-context-aware)."""
    u = unpaid_reason(text)
    if u:
        return u
    s = str(text or "")
    if _CERT_ONLY_RE.search(s):
        return "certificate only"
    return None


# ---------------- scam / MLM / paid-program / gig-bait guards ----------------
_SCAM_MASKS = [
    # Explicit safety statements ("we never ask for fees", "free to apply") must NOT trigger fee scams
    (re.compile(r"\b(?:never|don'?t|do\s+not|no)\s+(?:charge|ask|pay|collect|require)[\w\s'-]{0,30}\b(?:fee|fees|money|deposit)\b", re.I), " zzsafefeezz "),
    (re.compile(r"\b(?:no|zero)\s+(?:registration|training|application|course|program|enrollment)\s+fee\b", re.I), " zzsafefeezz "),
    (re.compile(r"\bfree\s+to\s+apply\b", re.I), " zzsafefeezz "),
    # Product/startup software that mentions building referral or payment software (not MLM)
    (re.compile(r"\b(?:build(?:ing)?|built)\s+(?:a\s+|an\s+)?referral\s+(?:software|platform|api|sdk)\b", re.I), " zzrefsoftwarezz "),
]

_SCAM_PATTERNS = [
    (re.compile(r"\b(?:pay\s+to\s+(?:apply|work|intern|join|start|get\s+(?:hired|placed)))", re.I), "pay-to-apply/work scheme"),
    (re.compile(r"\b(?:registration|training|course|program|placement|enrol(?:lment)?|onboarding)\s+fee\s+(?:of|is|:)?\s*(?:₹|rs\.?|inr|\$)?\s?\d", re.I), "candidate must pay registration/training/program fee"),
    (re.compile(r"\b(?:pay|deposit)\s+(?:a\s+|an\s+)?(?:refundable\s+)?(?:security\s+)?deposit\b|\brefundable\s+(?:security\s+)?deposit\s+(?:required|needed|of)\b", re.I), "security deposit demanded from candidate"),
    (re.compile(r"\b(?:paid\s+training|paid\s+certification|paid\s+bootcamp|paid\s+program)\s+(?:program\s+)?(?:is\s+|costs\s+|fee\s+)?(?:mandatory|required)\b", re.I), "mandatory paid training/program instead of a real job"),
    (re.compile(r"\b(?:multi[- ]level\s+marketing|pyramid\s+(?:scheme|plan)|mlm\s+(?:plan|business|scheme)|downline\s+commission|matrix\s+(?:plan|scheme))\b", re.I), "MLM / pyramid / downline scheme"),
    (re.compile(r"\b(?:refer\s+(?:and\s+earn|at\s+least\s+\d+|\d+\s+(?:people|friends))|recruit\s+\d+\s+(?:people|members|downlines)\s+to\s+earn)\b", re.I), "recruit-to-earn chain scheme"),
    (re.compile(r"\b(?:write|earn|make|get)\s+(?:up\s+to|upto)\s*(?:₹|rs\.?|inr|\$)?\s?\d[\d,.]*\s*(?:k|thousand|lakh|lakhs)?\s*(?:per\s+month|/month|/mo|a\s+month|per\s+week|weekly)", re.I), "gig-bait earnings claim ('up to 10k per month' style)"),
    (re.compile(r"\b(?:earn|make)\s+(?:₹|rs\.?|inr|\$)?\s?\d[\d,.]*\s*(?:k)?\s*(?:per\s+(?:day|week)|/day|daily|weekly)\s+(?:from\s+(?:home|your\s+phone|mobile)|working\s+(?:1|2|one|two)\s+hours)", re.I), "unrealistic daily/weekly phone-work earnings bait"),
    (re.compile(r"\b(?:simple\s+)?(?:typing|ad\s+clicking|watching\s+videos?)\s+(?:job|jobs|work|tasks?)\b[^.]{0,60}\b(?:₹|\$)\s?\d", re.I), "typing/ad-clicking paid-task scam bait"),
    (re.compile(r"\b(?:send|deposit)\s+(?:₹|\$|\d+)?\s?[\d.,]+\s+(?:in\s+)?(?:crypto|usdt|bitcoin|btc)\b[^.]{0,40}\b(?:earn|profit|double|task)", re.I), "crypto task/deposit fraud pattern"),
]


def scam_or_paid_program_reason(text: str) -> str | None:
    """Detect scam startups / pay-to-work schemes / MLM / paid training programs / 'write up to 10k/mo' gig-bait.

    Deterministic and conservative; used BOTH as a fast pre-filter and alongside Gemini's
    `is_scam_or_paid_program` verdict before any outreach email is drafted.
    """
    s = str(text or "")
    if not s.strip():
        return None
    for pat, repl in _SCAM_MASKS:
        s = pat.sub(repl, s)
    for pat, label in _SCAM_PATTERNS:
        if pat.search(s):
            return label
    return None


def looks_paid(text: str) -> bool:
    return bool(PAID_RE.search(str(text or "")))


def find_paid_evidence(text: str) -> str:
    """Return a verbatim snippet from text that indicates pay (never fabricated)."""
    s = str(text or "")
    if not s:
        return ""
    m = re.search(
        r"(?:competitive\s+stipend|stipend[^.;|\n]{0,40}|paid\s+(?:internship|role|position|job|intern)|"
        r"market\s+comp|salary[^.;|\n]{0,40}|remuneration[^.;|\n]{0,40}|"
        r"(?:₹|rs\.?|inr|\$|€|£)\s?\d[\d,.]*\s?(?:k)?(?:\s?[/per]+\s?(?:month|mo|week|hour|hr|year|yr))?|"
        r"\d[\d,]*\s?(?:per\s+month|/mo|/month|pcm|lpa))",
        s, re.I,
    )
    return m.group(0).strip()[:120] if m else ""


def looks_remote(text: str) -> bool:
    return bool(REMOTE_RE.search(str(text or "")))


def looks_onsite(text: str) -> bool:
    s = str(text or "")
    return bool(re.search(
        r"\b(on[- ]?site[- ]only|in[- ]person\s+only|in\s+the\s+office\s+(?:only|5\s*days?)|"
        r"on[- ]?site\s+(?:only|\d+\s*days?(?:\s*/\s*week)?))\b", s, re.I,
    )) and not re.search(r"\bremote\b.{0,20}\b(?:flexible|optional|ok)\b", s, re.I)


def looks_hybrid(text: str) -> bool:
    s = str(text or "")
    return bool(re.search(r"\bhybrid\b", s, re.I)) and not re.search(r"\b(?:not|no)\s+hybrid\b", s, re.I)


def india_geo_local(text: str) -> bool | None:
    """Deterministic local fallback check of explicit geo restrictions: False = India excluded, True = allowed, None = unclear.

    Timezone overlap windows (e.g. "EST ± 2 hrs", "PST overlap required") are NEVER treated as exclusions.
    Used only as a heuristic fallback when Gemini classification has not already supplied remote_india_eligible.
    """
    s = str(text or "")
    s_clean = re.sub(r"\b(?:not|never|no)\s+(?:restricted\s+to\s+)?(?:us[- ]only|usa[- ]only)\b", "", s, flags=re.I)
    s_clean = re.sub(r"\bwe\s+(?:do\s+not|don't)\s+(?:limit|restrict)\s+to\s+us\s+only\b", "", s_clean, flags=re.I)

    india_friendly = re.search(
        r"\b(worldwide|anywhere\s+(?:in\s+the\s+world)?|global\s+remote|remote\s*\(\s*worldwide\s*\)|"
        r"remote\s+-\s+worldwide|india(?:\s+only|\s+remote)?|anywhere\s+in\s+india|ist\b|utc\s*\+?\s*0?5:?30|gmt\s*\+?\s*0?5:?30|"
        r"apac|asia(?:\s+remote)?)\b", s_clean, re.I)
    us_only = re.search(
        r"\bremote\s*\(\s*(?:us|usa|united\s+states)\s+only\s*\)|\bremote\s*[-:]\s*(?:us|usa)\s+only\b|"
        r"\b(?:us|usa|united\s+states)\s+only\b|\bus[- ]only\s+remote\b|\bremote\s*\(\s*(?:us|usa)\s*\)|"
        r"\bus\s+work\s+authori[sz]ation\s+(?:is\s+)?required\b|\bmust\s+(?:be\s+based|reside|live)\s+in\s+the\s+(?:us|usa|united\s+states)\b",
        s_clean, re.I)
    eu_only = re.search(
        r"\bremote\s*\(\s*(?:eu|europe|emea|uk)\s+only\s*\)|\b(?:eu|emea|uk)\s+only\b|\beurope\s+only\b", s_clean, re.I)
    if us_only or eu_only:
        return False
    if india_friendly:
        return True
    return None


def looks_intern(text: str) -> bool:
    return bool(INTERN_RE.search(str(text or "")))


def is_funding_news(text: str) -> bool:
    return bool(FUNDING_RE.search(str(text or "")))


def parse_funding_stage_local(text: str) -> str:
    s = str(text or "")
    if re.search(r"\bseries\s+[b-f]\b|\bseries\s*b\+?\b", s, re.I):
        return "series_b_plus"
    if re.search(r"\bseries\s*a\b", s, re.I):
        return "series_a"
    if re.search(r"\bpre[- ]seed\b", s, re.I):
        return "pre_seed"
    if re.search(r"\bseed\s+(?:round|funding)|\brais(?:e|ed|es)\b.{0,30}\bseed\b|\bseed\s+(?:of|led)\b", s, re.I):
        return "seed"
    return "unknown"


def stack_hits(text: str) -> list[str]:
    t = (text or "").lower()
    hits = []
    for kw in STACK_KEYWORDS:
        if re.search(rf"(^|[^a-z]){re.escape(kw)}($|[^a-z])", t):
            hits.append(kw)
    return hits


def is_linkedin_url(url: str) -> bool:
    return bool(url and _LINKEDIN_POST_RE.search(url))


def is_wellfound_url(url: str) -> bool:
    return bool(url and _WELLFOUND_RE.search(url))


_CF_HEX_HREF_RE = re.compile(r"/cdn-cgi/l/email-protection#([0-9a-fA-F]{4,})")
_CF_ATTR_RE = re.compile(r'(<[^>]*?\bdata-cfemail=")([0-9a-fA-F]{4,})("[^>]*>)(.*?)(</(?:span|a)>)', re.S)
_CF_ANCHOR_RE = re.compile(
    r'(<a\b[^>]*?)(/cdn-cgi/l/email-protection#([0-9a-fA-F]{4,}))([^>]*>)(.*?)(</a>)', re.S | re.I)


def _decode_cf_hex(hexstr: str) -> str:
    """Cloudflare email obfuscation: first byte is the XOR key, the rest is the address (may carry ?subject=)."""
    try:
        raw = bytes.fromhex(hexstr or "")
        if len(raw) < 2:
            return ""
        key = raw[0]
        return bytes(b ^ key for b in raw[1:]).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return ""


def decode_cloudflare_emails(html: str) -> str:
    """Decode Cloudflare 'Email Address Obfuscation' markup (data-cfemail / /cdn-cgi/l/email-protection#hex).

    Careers pages behind Cloudflare ship apply emails only as hex; strip_html() would otherwise yield the
    useless text '[email protected]' and the posting's apply address would be lost.
    """
    h = html or ""
    if "data-cfemail" not in h and "email-protection#" not in h:
        return h
    h = _CF_ATTR_RE.sub(
        lambda m: m.group(1) + m.group(2) + m.group(3) + _html.escape(_decode_cf_hex(m.group(2))) + m.group(5), h)

    def _anchor(m):
        dec = _decode_cf_hex(m.group(3))
        return f"{m.group(1)}mailto:{dec}{m.group(4)}{m.group(5)} {dec.split('?')[0]}{m.group(6)}"

    h = _CF_ANCHOR_RE.sub(_anchor, h)
    h = _CF_HEX_HREF_RE.sub(lambda m: "mailto:" + _decode_cf_hex(m.group(1)), h)
    return h


def strip_html(html: str) -> str:
    html = decode_cloudflare_emails(html)
    html = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", html or "")
    html = re.sub(r"(?s)<!--.*?-->", " ", html)
    html = re.sub(r"(?s)<[^>]+>", " ", html)
    return re.sub(r"\s+", " ", _html.unescape(html)).strip()


_BLOCK_TAGS = (
    "p|div|section|article|main|header|footer|nav|aside|h[1-6]|li|ul|ol|tr|td|th|table|dt|dd|dl|"
    "blockquote|pre|figure|figcaption|form|fieldset|button"
)


def html_to_text_lines(html: str) -> list[str]:
    """HTML -> text with block boundaries kept as separate lines (Cloudflare-obfuscated emails decoded).

    strip_html() flattens a page to one long line, which is fine for the draft prompt but loses the structure a
    careers page needs: role headings, the role's own block (location / pay / questions) and the shared
    "How to apply" block. Keeping lines lets the bot pick the role the user linked to.
    """
    h = decode_cloudflare_emails(html or "")
    h = re.sub(r"(?is)<(script|style|noscript|svg|template)[^>]*>.*?</\1>", " ", h)
    h = re.sub(r"(?s)<!--.*?-->", " ", h)
    h = re.sub(r"(?i)<br\s*/?>", "\n", h)
    h = re.sub(rf"(?i)</(?:{_BLOCK_TAGS})>", "\n", h)
    h = re.sub(rf"(?i)<(?:{_BLOCK_TAGS})(?:\s[^>]*)?>", "\n", h)
    h = re.sub(r"(?s)<[^>]+>", " ", h)
    h = _html.unescape(h)
    out: list[str] = []
    for ln in h.split("\n"):
        ln = re.sub(r"[ \t\r\f\v\u00a0]+", " ", ln).strip()
        if ln:
            out.append(ln)
    return out


def extract_outbound_domain(article_html: str, own_domain: str = "") -> str | None:
    """First external, non-blocked http(s) link in <article> (or body) — startup's site heuristic."""
    raw = article_html or ""
    art = re.search(r"(?is)<article\b[^>]*>(.*?)</article>", raw)
    scope = art.group(1) if art else raw
    hrefs = re.findall(r'href=["\'](https?://[^"\'<>\s]+)["\']', scope, re.I) or \
        re.findall(r'href=["\'](https?://[^"\'<>\s]+)["\']', raw, re.I)
    own = canonical_company_domain(own_domain)
    for h in hrefs:
        d = normalize_domain(h)
        if not d or (own and canonical_company_domain(d) == own) or is_blocked_domain(d):
            continue
        low = h.lower()
        if BAD_EXT_RE.search(low) or any(x in low for x in ("cdn.", "fonts.", "wp-content", "gravatar", "share?", "sharer", "intent/tweet")):
            continue
        try:
            path = urlparse(h).path.strip("/")
            if path and len(path.split("/")) > 3:
                continue
        except Exception:  # noqa: BLE001
            pass
        return canonical_company_domain(d) or d
    return None


def email_domain(email: str) -> str:
    return (email or "").split("@")[-1].strip().lower() if "@" in (email or "") else ""


def guess_patterns(first: str, last: str, domain: str) -> list[str]:
    first = re.sub(r"[^a-z]", "", (first or "").lower())
    last = re.sub(r"[^a-z]", "", (last or "").lower())
    domain = normalize_domain(domain)
    if not first or not domain:
        return []
    cands = [f"{first}@{domain}"]
    if last:
        # Standard 3 patterns first: first@, first.last@, f.last@
        cands += [f"{first}.{last}@{domain}", f"{first[0]}{last}@{domain}",
                  f"{first}{last[0]}@{domain}", f"{first}_{last}@{domain}"]
    out, seen = [], set()
    for c in cands:
        if c not in seen:
            seen.add(c)
            out.append(c)
    return out


def is_freemail(domain: str) -> bool:
    d = normalize_domain(domain)
    return d in FREEMAIL_DOMAINS
