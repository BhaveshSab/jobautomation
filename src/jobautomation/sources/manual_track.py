"""apply_manual track: JSearch (RapidAPI), Gmail 'Outreach/Alerts' digests, GitHub/Algora bounties & PrepNPlaced weekly reminder.

CRITICAL ISOLATION:
- NEVER returned to the cold-outreach pipeline (`collect_all`).
- Stored ONLY in the `manual_jobs` SQLite table for manual applying / shortlist action.
- Spend ZERO Hunter / Datagma / ZeroBounce / Gemini credits and are NEVER cold-emailed.
- Indeed India (Remote filter) is read ONLY via Gmail alerts here — NEVER scraped on indeed.com.
"""
from __future__ import annotations

import base64
import hashlib
import html as _html
import logging
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from .. import http
from ..textutil import strip_html

log = logging.getLogger("jobauto.sources.manual")

GMAIL_ALERTS_LABEL = "Outreach/Alerts"
DEFAULT_LABEL = "Outreach/Alerts"

# Sender/query source families for Gmail alerts (Gmail alert lane only — NEVER scraped)
GMAIL_SENDER_FALLBACK = (
    "linkedin.com", "indeed.com", "indeed.co.in", "wellfound.com", "ycombinator.com",
    "workatastartup.com", "myinternships.in", "instahyre.com", "prepnplaced.com",
    "hiring.cafe", "cutshort.io", "cutshort.com", "hirehire.in", "monsterindia.com", "monster.com",
)
_NAV_LINK_TEXTS = {
    "home", "login", "log in", "sign in", "sign up", "dashboard", "my jobs", "profile", "settings",
    "view all", "see all jobs", "browse all", "read more", "unsubscribe", "manage preferences",
}
_GENERIC_CTA_TEXTS = {"apply", "apply now", "view job", "view job", "view", "apply here", "click here", "job link"}


def collect_jsearch(settings) -> list[dict]:
    key = getattr(settings, "jsearch_api_key", "") or ""
    if not key:
        return []
    rows: list[dict] = []
    from .. import eligibility
    try:
        r = http.get(
            "https://jsearch.p.rapidapi.com/search",
            params={"query": eligibility.jsearch_query("software engineer internship"), "page": "1", "num_pages": "1",
                    "country": (str(os.environ.get("JSEARCH_COUNTRY", "") or "").strip().lower()
                                or eligibility.jsearch_country()), "date_posted": "month"},
            headers={"X-RapidAPI-Key": key, "X-RapidAPI-Host": "jsearch.p.rapidapi.com"},
            timeout=25,
        )
        if r.status_code != 200:
            log.warning("JSearch HTTP %s (manual-apply track skipped)", r.status_code)
            return []
        jobs = (r.json() or {}).get("data") or []
    except Exception as e:  # noqa: BLE001
        log.warning("JSearch failed: %s", type(e).__name__)
        return []

    for j in jobs[:30]:
        if not isinstance(j, dict):
            continue
        jid = str(j.get("job_id") or "")
        if not jid:
            continue
        apply_link = str(j.get("job_apply_link") or j.get("job_google_link") or "")  # verbatim
        desc = re.sub(r"<[^>]+>", " ", str(j.get("job_description") or ""))
        rows.append({
            "dedupe_key": f"jsearch:{jid}",
            "title": str(j.get("job_title") or ""),
            "company": str(j.get("employer_name") or ""),
            "source": "jsearch",
            "source_url": str(j.get("job_google_link") or apply_link),
            "application_link": apply_link,
            "raw_text": f"{j.get('job_title', '')} at {j.get('employer_name', '')}. {desc[:1800]}".strip(),
            "pub_date": str(j.get("job_posted_at_datetime_utc") or ""),
        })
    return rows


def _extract_bodies(payload: dict) -> str:
    out = []
    body = payload.get("body") or {}
    data = body.get("data")
    if data:
        try:
            out.append(base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", errors="ignore"))
        except Exception:  # noqa: BLE001
            pass
    for part in payload.get("parts") or []:
        out.append(_extract_bodies(part))
    return "\n".join(out)


def _hdrs(payload: dict) -> dict[str, str]:
    return {str(h.get("name", "")).lower(): str(h.get("value", ""))
            for h in (payload.get("headers") or []) if isinstance(h, dict)}


def _resolve_gmail_label_id(headers: dict, label_name: str = DEFAULT_LABEL) -> str:
    try:
        import requests
        from .. import gmail
        r = requests.get(f"{gmail.API}/labels", headers=headers, timeout=20)
        if r.status_code != 200:
            return ""
        labels = (r.json() or {}).get("labels") or []
        targets: list[str] = []
        for part in str(label_name or "").split(","):
            p = part.strip().lower()
            if p and p not in targets:
                targets.append(p)
        # Common aliases: the user's Gmail label may be 'job-alerts' or the legacy 'Outreach/Alerts'.
        for alias in ("job-alerts", "outreach/alerts"):
            if alias not in targets:
                targets.append(alias)
        by_name = {}
        for lab in labels:
            nm = str(lab.get("name") or "").lower().strip().replace(" / ", "/")
            by_name.setdefault(nm, str(lab.get("id") or ""))
        for target in targets:
            compact = target.replace(" / ", "/")
            if compact in by_name:
                return by_name[compact]
    except Exception:  # noqa: BLE001
        pass
    return ""


def _provider_for_message(from_addr: str, subject: str, label_matched: bool, link_domains: list[str]) -> str:
    blob = f"{from_addr} {subject} {' '.join(link_domains)}".lower()
    if "indeed." in blob:
        return "gmail-indeed"
    if "hiring.cafe" in blob:
        return "gmail-hiringcafe"
    if "cutshort." in blob:
        return "gmail-cutshort"
    if "hirehire.in" in blob:
        return "gmail-hirehire"
    if "monsterindia.com" in blob or "monster.com" in blob:
        return "gmail-monster"
    if "workatastartup.com" in blob or "ycombinator.com" in blob or "work at a startup" in blob:
        return "gmail-yc"
    if "wellfound.com" in blob:
        return "gmail-wellfound"
    if "myinternships.in" in blob:
        return "gmail-myinternships"
    if "instahyre.com" in blob:
        return "gmail-instahyre"
    if "prepnplaced.com" in blob:
        return "gmail-prepnplaced"
    if "linkedin.com" in blob:
        return "gmail-linkedin"
    return "gmail-digest"


def _is_bad_digest_link(url: str) -> bool:
    low = (url or "").lower()
    if not low.startswith("http"):
        return True
    if re.search(r"unsubscribe|optout|manage[_-]?preferences|preferences|/privacy|/terms|mailto:|"
                 r"\.(?:png|jpg|jpeg|gif|svg|webp|ico|css|js)(?:\?|$)|/settings(?:/|$)|/account(?:/|$)|"
                 r"linkedin\.com/(?:in|company|school)/|play\.google\.com|apps\.apple\.com", low):
        return True
    return False


def _indeed_jk(url: str) -> str:
    try:
        qs = parse_qs(urlparse(url).query)
        jk = (qs.get("jk") or [""])[0]
        return str(jk or "")
    except Exception:  # noqa: BLE001
        return ""


def _canonical_job_fingerprint(url: str) -> str:
    """Strip volatile tracking params to dedupe the same job across multiple digest emails (link kept verbatim)."""
    try:
        u = urlparse(url)
        qs = parse_qs(u.query)
        keep = {k: v for k, v in qs.items()
                if not k.lower().startswith("utm_") and k.lower() not in ("trk", "trkinfo", "mc_cid", "mc_eid", "refid", "cmp", "trackingid", "tc")}
        clean_qs = urlencode(keep, doseq=True)
        # Indeed: keep jk only so click tracking noise doesn't split identity
        if "indeed." in u.netloc.lower() and "jk" in keep:
            clean_qs = urlencode({"jk": qs["jk"][0]})
        norm = urlunparse((u.scheme.lower(), u.netloc.lower(), u.path.rstrip("/"), "", clean_qs, ""))
        return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]
    except Exception:  # noqa: BLE001
        return hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]


def _title_company_from_anchor(anchor_text: str, subj: str) -> tuple[str, str]:
    t = re.sub(r"\s+", " ", (anchor_text or "")).strip(" -–—|•\n\t")
    t = re.sub(r"\s*\((?:Rs\.?|₹|\$)[^)]*\)\s*$", "", t)  # strip trailing inline stipend pill, raw_text keeps details
    company = ""
    m = re.match(r"^(.+?)\s+(?:at|@)\s+([A-Za-z0-9][A-Za-z0-9&., _-]{1,50})$", t)
    if m:
        t, company = m.group(1).strip(), m.group(2).strip()
    elif " — " in t:
        a, b = t.split(" — ", 1)
        if len(a.strip()) >= 4 and len(b.strip()) <= 60:
            t, company = a.strip(), b.strip()
    return (t[:200] if t else (subj or "Job alert digest")[:200]), company[:100]


def _is_job_url_for_provider(url: str, anchor_text: str, provider: str) -> bool:
    low = url.lower()
    at_low = anchor_text.lower().strip()
    if _is_bad_digest_link(url) or at_low in _NAV_LINK_TEXTS:
        return False
    if provider == "gmail-indeed":
        if _indeed_jk(url) or "/viewjob" in low or "/rc/clk" in low or "click.indeed." in low or "/jobs/" in low:
            return True
        return False
    if provider == "gmail-yc":
        if "workatastartup.com/jobs" in low or "workatastartup.com/r/" in low or "/jobs/" in low or "links.ycombinator" in low:
            return True
        if ("workatastartup.com" in low or "ycombinator.com" in low) and len(anchor_text.strip()) >= 8:
            return True
        return False
    if provider == "gmail-wellfound":
        return "wellfound.com" in low and any(p in low for p in ("/jobs/", "/l/", "/r/")) and at_low not in _NAV_LINK_TEXTS
    if provider == "gmail-hiringcafe":
        return "hiring.cafe" in low and at_low not in _NAV_LINK_TEXTS and len(anchor_text.strip()) >= 4
    if provider == "gmail-cutshort":
        return "cutshort." in low and at_low not in _NAV_LINK_TEXTS and len(anchor_text.strip()) >= 4
    if provider == "gmail-hirehire":
        return "hirehire.in" in low and at_low not in _NAV_LINK_TEXTS and len(anchor_text.strip()) >= 4
    if provider == "gmail-monster":
        return (("monsterindia.com" in low or "monster.com" in low) and at_low not in _NAV_LINK_TEXTS
                and (any(p in low for p in ("/job", "/jobs", "/viewjob", "/job-openings")) or len(anchor_text.strip()) >= 8))
    if provider in ("gmail-myinternships", "gmail-instahyre", "gmail-prepnplaced"):
        host_hint = {"gmail-myinternships": "myinternships.in", "gmail-instahyre": "instahyre.com", "gmail-prepnplaced": "prepnplaced.com"}[provider]
        return host_hint in low and len(anchor_text.strip()) >= 4 and at_low not in _NAV_LINK_TEXTS
    # Generic label member / linkedin alerts
    return bool(re.search(r"linkedin\.com/(?:jobs/view/|comm/jobs/)|/jobs?/|/internship|jk=", low)) and len(anchor_text.strip()) >= 4


def _parse_digest_message(msg: dict, mid: str, label_matched: bool, max_jobs_per_msg: int = 8) -> tuple[list[dict], int]:
    payload = msg.get("payload") or {}
    hdrs = _hdrs(payload)
    subj = hdrs.get("subject", "")[:200]
    from_addr = hdrs.get("from", "")
    snippet = _html.unescape(str(msg.get("snippet") or "")).strip()
    internal_ms = int(msg.get("internalDate") or 0) if str(msg.get("internalDate") or "").isdigit() else 0
    pub_date = datetime.fromtimestamp(internal_ms / 1000, tz=timezone.utc).isoformat(timespec="seconds") if internal_ms else ""

    bodies = _extract_bodies(payload)
    raw_anchors = re.findall(r"(?is)<a\b[^>]*href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", bodies or "")
    anchors = [(_html.unescape(u).strip(), strip_html(_html.unescape(t)).strip()) for u, t in raw_anchors]
    if not anchors and bodies:
        anchors = [(u.rstrip(".,;)"), "") for u in re.findall(r"https?://[^\s\"'<>]+", bodies)]

    link_domains = []
    for u, _ in anchors:
        try:
            link_domains.append(urlparse(u).netloc.lower())
        except Exception:  # noqa: BLE001
            pass

    source = _provider_for_message(from_addr, subj, label_matched, link_domains)
    gmail_url = f"https://mail.google.com/mail/u/0/#inbox/{mid}"

    chosen: list[tuple[str, str, str]] = []  # (identity_key, url, anchor_text)
    seen_keys: set[str] = set()
    cta_only_fallback: list[tuple[str, str]] = []
    first_clean_link = ""
    for u, atxt in anchors:
        if not u.startswith("http") or _is_bad_digest_link(u):
            continue
        if not first_clean_link:
            first_clean_link = u
        # Generic CTA buttons ('Apply', 'View job') may have a sibling titled anchor — hold for fallback
        if atxt.lower().strip() in _GENERIC_CTA_TEXTS and not _indeed_jk(u):
            cta_only_fallback.append((u, atxt))
            continue
        if not _is_job_url_for_provider(u, atxt, source):
            continue
        jk = _indeed_jk(u)
        ident = f"jk:{jk}" if jk else f"fp:{_canonical_job_fingerprint(u)}"
        if ident in seen_keys:
            continue
        seen_keys.add(ident)
        chosen.append((ident, u, atxt))
        if len(chosen) >= max_jobs_per_msg:
            break

    # If titled anchors missed but CTA links exist, attach the subject context to top CTA links
    if not chosen and cta_only_fallback and source in (
            "gmail-indeed", "gmail-yc", "gmail-wellfound", "gmail-hiringcafe", "gmail-cutshort",
            "gmail-hirehire", "gmail-monster"):
        for u, _ in cta_only_fallback[:3]:
            jk = _indeed_jk(u)
            ident = f"jk:{jk}" if jk else f"fp:{_canonical_job_fingerprint(u)}"
            if ident in seen_keys:
                continue
            seen_keys.add(ident)
            chosen.append((ident, u, subj))

    rows: list[dict] = []
    clean_body_text = re.sub(r"\s+", " ", strip_html(bodies))[:1200]
    for ident, url, atxt in chosen:
        title, company = _title_company_from_anchor(atxt, subj)
        if title.lower().strip() in _GENERIC_CTA_TEXTS:
            title = subj or "Job alert opening"
        if ident.startswith("jk:"):
            dedupe = f"gmail-indeed:{ident}"  # same Indeed job across multiple alerts dedupes globally
        else:
            dedupe = f"{source}:{ident}"
        rows.append({
            "dedupe_key": dedupe,
            "title": title,
            "company": company,
            "source": source,
            "source_url": gmail_url,
            "application_link": url,  # verbatim link (never strip Indeed tracking that routes to apply page)
            "raw_text": f"{subj}\nFrom: {from_addr}\n{title}\n{snippet}\nDigest context: {clean_body_text[:500]}".strip(),
            "pub_date": pub_date,
        })

    if not rows:
        # Never silently drop a message that reached the alert label — keep one digest card with context
        rows.append({
            "dedupe_key": f"gmail-digest:{mid}",
            "title": subj or "Job alert digest",
            "company": "",
            "source": source if source != "gmail-digest" else ("gmail-digest" if not label_matched else "gmail-label"),
            "source_url": gmail_url,
            "application_link": first_clean_link or gmail_url,
            "raw_text": f"{subj}\n{snippet}\n{clean_body_text[:500]}".strip(),
            "pub_date": pub_date,
        })
    return rows, internal_ms


def collect_gmail_digests(settings, db=None, max_messages: int = 25, label_name: str = DEFAULT_LABEL) -> list[dict]:
    """Read job-alert digest emails (label Outreach/Alerts preferred, else sender fallback) read-only.

    - Zero web scraping of LinkedIn/Indeed/Wellfound/YC — Gmail API read-only GET calls only.
    - Uses labelIds filter when label 'Outreach/Alerts' exists; incremental lookback via kv watermark (else 14d).
    - Spends ZERO finder/verifier/Gemini credits and writes ONLY to manual_jobs via run_manual_track.
    """
    tok_path = Path(os.path.expanduser(getattr(settings, "gmail_token", "") or ""))
    if not tok_path.exists():
        return []
    rows: list[dict] = []
    try:
        import requests
        from .. import gmail
        token = gmail._access_token(settings)
        headers = {"Authorization": f"Bearer {token}"}

        after_q = "newer_than:14d"
        if db is not None:
            last_ms = db.kv_get("gmail_digest:last_internal_ms", "")
            if last_ms and str(last_ms).isdigit() and int(last_ms) > 0:
                # 1-day overlap for Gmail whole-day after: granularity; dedupe_key makes repeats idempotent
                after_q = f"after:{time.strftime('%Y/%m/%d', time.gmtime(int(last_ms) / 1000 - 86400))}"

        label_id = _resolve_gmail_label_id(headers, label_name)
        list_params: dict = {"q": after_q, "maxResults": int(max_messages)}
        if label_id:
            list_params["labelIds"] = label_id
        else:
            senders = " OR ".join(GMAIL_SENDER_FALLBACK)
            list_params["q"] = f"from:({senders}) {after_q}"
            log.info("Gmail label '%s' not found — using sender-domain fallback. Create label + filters (see MANUAL_STEPS.md).",
                     label_name)

        r = requests.get(f"{gmail.API}/messages", headers=headers, params=list_params, timeout=20)
        if r.status_code != 200:
            log.info("Gmail digest list HTTP %s — skipped", r.status_code)
            return []

        max_internal_ms = 0
        for m in (r.json() or {}).get("messages") or []:
            mid = m.get("id")
            if not mid:
                continue
            mr = requests.get(f"{gmail.API}/messages/{mid}",
                              headers=headers, params={"format": "full"}, timeout=20)
            if mr.status_code != 200:
                continue
            msg_rows, internal_ms = _parse_digest_message(mr.json() or {}, mid, bool(label_id))
            rows.extend(msg_rows)
            max_internal_ms = max(max_internal_ms, internal_ms)

        if db is not None and max_internal_ms > 0:
            prev = db.kv_get("gmail_digest:last_internal_ms", "")
            if not (prev and prev.isdigit() and int(prev) >= max_internal_ms):
                db.kv_set("gmail_digest:last_internal_ms", str(max_internal_ms))
    except SystemExit as e:
        log.info("Gmail digest skipped: %s", e)
    except Exception as e:  # noqa: BLE001
        log.info("Gmail digest collection failed: %s", type(e).__name__)
    return rows


def collect_prepnplaced_reminder() -> list[dict]:
    """PrepNPlaced has no public API/RSS -> one weekly manual-check reminder row (deduped by ISO week)."""
    iso_year, iso_week, _ = datetime.now(timezone.utc).isocalendar()
    return [{
        "dedupe_key": f"prepnplaced-weekly:{iso_year}-W{iso_week:02d}",
        "title": "Weekly manual check — PrepNPlaced (no public API/RSS; also ingest alert emails if added to Outreach/Alerts)",
        "company": "PrepNPlaced",
        "source": "prepnplaced",
        "source_url": "https://prepnplaced.com",
        "application_link": "https://prepnplaced.com",
        "raw_text": (
            "PrepNPlaced has no public keyless API or RSS feed. Once a week, open PrepNPlaced manually and check "
            "remote/paid internships. Optional: create an email alert at PrepNPlaced and add a Gmail filter applying "
            "label 'Outreach/Alerts' from:prepnplaced.com so future alerts are parsed into manual_jobs automatically. "
            "NEVER cold-emailed by jobautomation."
        ),
        "pub_date": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }]


def _weekly_reminder(dedupe_prefix: str, title: str, company: str, source: str, url: str,
                     raw_text: str) -> list[dict]:
    iso_year, iso_week, _ = datetime.now(timezone.utc).isocalendar()
    return [{
        "dedupe_key": f"{dedupe_prefix}:{iso_year}-W{iso_week:02d}",
        "title": title,
        "company": company,
        "source": source,
        "source_url": url,
        "application_link": url,
        "raw_text": raw_text,
        "pub_date": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }]


def collect_rightfit_reminder() -> list[dict]:
    """Rightfit is a MANUAL proof-of-work channel only — never automated by jobautomation."""
    return _weekly_reminder(
        "rightfit-weekly",
        "Weekly manual check — Rightfit (proof-of-work channel; NEVER cold-emailed or automated)",
        "Rightfit",
        "rightfit",
        "https://www.rightfit.ai",
        ("Rightfit is strictly a manual proof-of-work channel and stays OUT of jobautomation automation. "
         "Do NOT send resumes, generic copy-paste messages, or cold DMs with no matching open role. "
         "Join the Rightfit community job board group and when a fitting AI/SaaS role pops up, manually send "
         "a 2-3 line pitch with your top 3 live/deployed links (AssetFlow, VendorBridge, AuditLens / CueBolt). "
         "Never cold-emailed by jobautomation."),
    )


def collect_peakxv_reminder() -> list[dict]:
    """Peak XV Careers is a quick weekly bookmark check (Consider board) — no brittle scraper."""
    url = "https://careers.peakxv.com/jobs?remoteOnly=true&postedSince=P7D"
    return _weekly_reminder(
        "peakxv-weekly",
        "Weekly manual check — Peak XV Careers (Consider board; bookmark only, no scraper)",
        "Peak XV Partners",
        "peakxv",
        url,
        ("Peak XV's board is powered by Consider. Once a week, open this bookmark and skim remote roles "
         "posted in the last 7 days: " + url + " — apply manually. No scraper is maintained. "
         "Never cold-emailed by jobautomation."),
    )


def run_manual_track(settings, db, cfg: dict | None = None) -> dict:
    """Persist apply_manual / shortlist items into manual_jobs ONLY. Never touches cold leads or finder credits."""
    if cfg is None:
        try:
            from . import _load_yaml
            cfg = _load_yaml("feeds.yaml")
        except Exception:  # noqa: BLE001
            cfg = {}
    cfg = cfg or {}
    counts = {"jsearch": 0, "gmail_digest": 0, "bounties": 0, "prepnplaced": 0, "rightfit": 0, "peakxv": 0}
    try:
        for r in collect_jsearch(settings):
            if db.insert_manual_job(**r):
                counts["jsearch"] += 1
    except Exception as e:  # noqa: BLE001
        log.warning("manual track JSearch store failed: %s", type(e).__name__)
    try:
        gcfg = cfg.get("gmail_alerts", {}) or {}
        max_msgs = int(gcfg.get("max_messages", 25) or 25)
        label_nm = str(gcfg.get("label") or DEFAULT_LABEL)
        for r in collect_gmail_digests(settings, db=db, max_messages=max_msgs, label_name=label_nm):
            if db.insert_manual_job(**r):
                counts["gmail_digest"] += 1
            # Free ATS slug discovery: Greenhouse/Ashby links in alert emails feed the watchlist.
            try:
                from .. import ats_discovery
                ats_discovery.harvest_slugs_from_urls(
                    [r.get("application_link"), r.get("source_url")], db, source=r.get("source", "gmail-alert"))
            except Exception:  # noqa: BLE001
                pass
    except Exception as e:  # noqa: BLE001
        log.warning("manual track Gmail digest store failed: %s", type(e).__name__)
    try:
        from .bounties import collect_bounty_shortlist
        for r in collect_bounty_shortlist(settings, cfg.get("bounties", {}) or {}, db=db):
            if db.insert_manual_job(**r):
                counts["bounties"] += 1
    except Exception as e:  # noqa: BLE001
        log.warning("manual track bounty shortlist store failed: %s", type(e).__name__)
    try:
        if cfg.get("prepnplaced_reminder", True):
            for r in collect_prepnplaced_reminder():
                if db.insert_manual_job(**r):
                    counts["prepnplaced"] += 1
    except Exception as e:  # noqa: BLE001
        log.warning("manual track PrepNPlaced reminder store failed: %s", type(e).__name__)
    try:
        if cfg.get("rightfit_reminder", True):
            for r in collect_rightfit_reminder():
                if db.insert_manual_job(**r):
                    counts["rightfit"] += 1
    except Exception as e:  # noqa: BLE001
        log.warning("manual track Rightfit reminder store failed: %s", type(e).__name__)
    try:
        if cfg.get("peakxv_reminder", True):
            for r in collect_peakxv_reminder():
                if db.insert_manual_job(**r):
                    counts["peakxv"] += 1
    except Exception as e:  # noqa: BLE001
        log.warning("manual track Peak XV reminder store failed: %s", type(e).__name__)
    return counts
