# jobautomation

Personal, **$0/month**, **human-approved** cold-outreach automation. Finds recently funded startups, YC startups, Show HN launches and remote software internships that fit a developer in India, verifies the right person's email with minimal credits, drafts hyper-personalised emails with **Gemini's free tier** (`gemini-3.5-flash-lite`), and sends **only after you approve**. Built for one user: you.

No cloud bills, no SaaS subscriptions, no scraping logged-in sites, no auto-send. Everything runs locally.

**▶ Demo video (42 s):** [demo/jobauto-demo.mp4](demo/jobauto-demo.mp4) — source in [demo/demo-reel.html](demo/demo-reel.html), re-render with `python demo/record_demo.py`.

## Pipeline order (credit-first, global priority)

```
[Cold-outreach discovery (cron/daily)]        [Lane B: you paste LinkedIn/Wellfound URL/text]
YC active+hiring directory · HN Who-is-hiring ─┐  jobauto add-url <link> / jobauto add-text
(top-level comments only) · Show HN launches  ─┤           (never logs in behind auth)
Funding RSS (Inc42/YourStory/TC…) · Product   ─┤
Hunt official Atom feeds · ATS watchlist (6)  ─┤
Remotive/Jobicy/RemoteOK/Arbeitnow/Himalayas   ─┤
WeWorkRemotely RSS · HireDoor · Bluesky       ─┘
                     │
                     ▼
1. Canonical domain merge (across sources) ───┐
2. Minimal pre-AI filters (AI classifies       │ apply_manual + shortlist track (SEPARATE):
   work_mode/geo FIRST after site fetch):       │ JSearch · Gmail label Outreach/Alerts digests
   90d cooldown · age (jobs 30d, Summer intern  │ (YC, Wellfound, MyInternships.in, Instahyre,
   120d, posts 45d, funding 90d) · unpaid/       │  Indeed India Remote alerts, PrepNPlaced) ·
   volunteer · deterministic scam guard.        │ PrepNPlaced weekly reminder · GitHub/Algora
   Timezone mandates (EST±2h etc.) NOT rejected │ bounty shortlist → stored ONLY in manual_jobs
                                                │ → `jobauto manual-apply [--refresh] [--source X]`
                                                │ → 0 finder/verifier/Gemini credits, NEVER
                                                │   cold-emailed, NEVER drafted; bounties NEVER
                                                │   auto-commented (/attempt) or PR'd
3. Fetch site text for ALL survivors BEFORE any score drop
                     ▼
4. Hybrid classifier: Gemini gemini-3.5-flash-lite ONE structured JSON prompt
   work_mode (WFH/distributed/async/remote) · remote_india_eligible · pay_status +
   VERBATIM pay_evidence · funding_stage & funding_days_ago · grounded decision_makers
5. Lane gating (REJECT_UNPAID, REQUIRE_REMOTE w/ unclear-only funded exemption,
   India geo eligibility, REQUIRE_EXPLICIT_PAID_ON_JOBS, PASTE_REQUIRE_STIPEND)
   + 0–100 BALANCED score: funding bucket (recency ≤14d +25 / ≤45d +15 / ≤90d +8,
   pre_seed|seed +10, series_a +5, cap 35) and hiring bucket (role recency ≤7d +30 /
   ≤14d +25 / ≤30d +15 / ≤60d +8, undated +15, cap 30) combined with max(...) so a
   funded-only startup can no longer outrank an active hiring one; + intent (intern +10,
   remote +5), dual-signal +10, stack min(25, 10+5·hits), penalties (onsite −15,
   non-India-remote −25, unpaid −20, series_b+ −10); breakdown persisted in
   score_lane / score_breakdown
                     ▼
6. GLOBAL SORT before any paid call: two-lane company-level slot allocation —
   HIRING_DAILY_RESERVED_SLOTS (default 3) hiring companies + FUNDED_DAILY_RESERVED_SLOTS
   (default 2) funded companies, counted in COMPANIES, spillover fills remaining
   ceil(DAILY_DRAFT_CAP / MAX_CONTACTS_PER_COMPANY) capacity with the highest-scoring
   leftovers; selection summary logged (selected hiring/funded, spillover, dropped_below_threshold)
                     ▼
7. Enrich & verify from top of queue down (stops at DAILY_DRAFT_CAP / credit caps):
   Inline post/site emails: ZeroBounce `/v2/validate` PRIMARY (POST form, `unknown`=0 credits)
   → Hunter Email Verifier FALLBACK (0.5 credit, only if ZB disabled/capped/errors, MX free first)
   Missing emails: Hunter Email Finder (1.0 credit incl. verification → email_verifier='hunter_finder',
     skip ZB & Hunter Verifier on verified hits) → Datagma `/v6/findEmail` fallback
     (verified=+1 datagma_YYYY-MM; Most Probable/catch-all=0 and held) → inline role mailboxes
     → opt-in domain search / pattern verify → catch_all held at held_accept_all
                     ▼
8. Score ≥ threshold → Gemini draft with validation retry (enrichment NEVER lost on draft fail)
   → status='drafted' → HUMAN APPROVAL (Telegram inline buttons or terminal)
                     ▼
   SEND_MODE=draft (default): approve ⇒ Gmail draft (status='gmail_draft', sent_at empty
   until Gmail Sent folder confirms you hit Send).
   SEND_MODE=send: approve ⇒ sent via Gmail (verified emails only, atomic double-tap lock).

   Follow-ups: Day-4 / Day-10 measured from ORIGINAL sent_at, queued only after live
   Gmail thread inspection: human reply → replied + follow-ups cancelled; bounce →
   bounced + follow-ups cancelled; OOO → deferred; thread unchecked → fail closed.
```

## What this does NOT do (by design)

- **Never sends without your approval** — every cold email and every follow-up.
- **Never cold-emails apply_manual jobs** — JSearch, Gmail `Outreach/Alerts` digests (including Indeed India remote alerts), PrepNPlaced reminders and GitHub/Algora bounties go to `manual_jobs` only (`jobauto manual-apply`).
- **Never auto-acts on bounties** — bounty scout is discovery/shortlist ONLY: no automated `/attempt` comments, no pull requests, no cold emails. Humans check open PRs and submit work themselves.
- **Never scrapes Indeed or Gmail web UI, or LinkedIn/Wellfound login pages** — Indeed India (Remote) is ingested strictly via your Gmail alerts on label `Outreach/Alerts`; Gmail is read read-only via Gmail API.
- **Never treats job boards or ATS hosts as company domains** — `remotive.com`, `jobicy.com`, `weworkremotely.com`, `hiredoor.in`, `unstop.com`, `himalayas.app`, `bsky.app`, `greenhouse.io`, `recruitee.com`, `workable.com`, `smartrecruiters.com`, etc. are never pitched.
- **Never emails scams, MLM/pyramid chains, pay-to-apply or candidate-paid training/certificate programs, or "write/earn up to 10k per month" gig-bait** — both the Gemini classification prompt (before enrichment) and the pre-draft prompt explicitly check company legitimacy, plus a deterministic local pattern guard hard-rejects them as `rejected_hard` before spending any finder/verifier credits.
- **Never defaults unknown contact role to `"founder"`** and never gives decision-maker points to `info@`, `hr@`, `careers@`, `jobs@`, `hello@`, etc.
- **Never sends catch-all (`catch_all`) or MX-only (`mx_ok`) addresses by default** (`ALLOW_ACCEPT_ALL_SEND=0`, `ALLOW_MX_ONLY_SEND=0`).
- **No LinkedIn/Wellfound login automation** — Lane B is URL/text-triggered by you, fetched anonymously (Wellfound uses JSON-LD `JobPosting`), with manual text paste fallback.

## Three discovery lanes (source map)

| Lane | Sources | Where items land | Credits & action |
| --- | --- | --- | --- |
| **1. Direct API / RSS / keyless JSON polling** (`collect_all`) | YC directory, HN Who-is-Hiring, Show HN, funding RSS (TechCrunch, Inc42 + AI-startup news, Entrackr, YourStory + AI-startup news, EU-Startups, Sifted, Tech.eu, Crunchbase), **Product Hunt official Atom feeds** (base + verified `artificial-intelligence`, `developer-tools`, `open-source` categories), **ATS watchlist** (`greenhouse`, `lever`, `ashby`, `recruitee`, `smartrecruiters`, `workable`), **Remotive**, **Jobicy**, **RemoteOK**, **Arbeitnow**, **Himalayas**, **WeWorkRemotely RSS** (`/categories/*.rss`), **HireDoor** (`hiredoor.in`), **Bluesky `searchPosts`**, **GullyHire MCP** (`https://gullyhire.in/jobs-mcp`, `search_jobs(city="remote")` for Indian startup intern/fresher roles), **ATS slug discovery** (`site:jobs.ashbyhq.com` / `site:job-boards.greenhouse.io` via Google CSE → Brave → Bing, validated against the public ATS JSON APIs and merged into the watchlist) | Cold `leads` → hybrid Gemini classification → global sort → Hunter/Datagma + ZeroBounce waterfall → draft → your approval | Spends finder/verifier credits only after pre-filters, anti-scam guard, site fetch and score ranking; human approval before any email |
| **2. Gmail digest alerts** (`apply_manual` — never scraped) | Gmail label **`job-alerts`** (legacy alias `Outreach/Alerts`; sender-domain fallback until label exists): **YC Work at a Startup**, **Wellfound**, **MyInternships.in**, **Instahyre**, **Indeed India (Remote filter alerts)**, **HiringCafe**, **Cutshort**, **hirehire.in**, **Monster**, LinkedIn alerts + **PrepNPlaced** alert emails; plus JSearch (if key set), **PrepNPlaced / Rightfit / Peak XV weekly manual-check reminders** | **`manual_jobs` table ONLY** (`jobauto manual-apply --source gmail`) — except ATS slugs found in alert links (harvested into the watchlist) and an Indeed lead only when its company resolves to a real early-stage product domain | Read-only Gmail GET calls (never modifies labels/read state), incremental `after:` watermark, `0` finder/verifier/Gemini credits, never cold-emailed — apply manually yourself |

Manual-only by design (never automated, no scrapers): **Rightfit** (proof-of-work channel — you send a 2–3 line pitch with your top 3 links yourself), **Peak XV Careers** bookmark check (`https://careers.peakxv.com/jobs?remoteOnly=true&postedSince=P7D`, weekly reminder).

Cold-email link policy: drafts contain **GitHub links only** (`https://github.com/BhaveshSab` + project repos) and the exact phrase **“Demo video available here”** — live/deployed links (`bhaveshsabnani.tech`, `*.vercel.app`) are stripped and rejected by `validate_draft`.
| **3. Bounty shortlist (human-only action)** | **GitHub Issue Search** for open cash bounties (`label:bounty` + `$`/`USDC`/`USD`, Algora mentions, `TypeScript`/`Python`/`C++` stacks) filtered by low comment count (≤8 proxy), min bounty ($50), age ≤45d | **`manual_jobs` table ONLY** with `source = bounty:github` or `bounty:algora` (`jobauto manual-apply --source bounty`) | Optional `GITHUB_TOKEN` (public read only) raises search rate limits. **Never auto-comments `/attempt`, never opens PRs, never cold-emails.** Verify open/unclaimed status & competing PRs manually, then act manually |

Live-verified late-2026 source quirks handled automatically:
- **Product Hunt** feeds are Atom (50 items). Invalid category slugs silently fall back to the general feed — jobauto compares item-ID overlap against `producthunt.com/feed` and skips a category feed at ≥85% overlap. PH product/redirect pages 403 non-browsers, so they are **never scraped**; PH leads are `funded=False`, `funding_tier=0` cold pitches.
- **WeWorkRemotely** category RSS URLs **must** use `/categories/...rss` (bare `/remote-...rss` returns HTTP 500). WWR listing links are kept verbatim for attribution; senior titles filtered.
- **Jobicy** polls at most **once/hour** (persisted SQLite `kv` guard); `tag=internship` still leaks full-time roles so `jobTypeSlugs`/title must confirm intern; `0` salary is never pay evidence; Jobicy listing link preserved.
- **Remotive** free API is 24h delayed: local `remotive_calls_YYYY-MM-DD` ledger enforces **≤4 calls/day** plus a 31s interval guard; attribution to Remotive preserved. **Arbeitnow** `url` field used directly (no `/apply` 302 tricks).
- **RemoteOK** slices off the `data[0]` legal notice and never treats `salary_min=0` as paid; RemoteOK link preserved.
- **Bluesky:** unauthenticated `api.bsky.app` page 1 works (200) but `cursor` returns **403** → jobauto paginates unauth with **`until` timestamp keyset**. Set `BLUESKY_HANDLE` + `BLUESKY_APP_PASSWORD` (free account app password) for authenticated `bsky.social` session search with normal `cursor` paging. Secrets are never logged.
- **HireDoor** (`https://hiredoor.in`): `robots.txt` disallows `/api/`, so jobauto reads the allowed public `/jobs/remote?page=N` HTML and extracts its embedded Next.js RSC job JSON, filtering Remote + Internship + software/backend/DevOps/AI tech roles. Company domain comes from `companyWebsite` (never `hiredoor.in`/`unstop.com`), `applicationLink` kept verbatim.
- **Algora reality check (Dec 2026):** legacy unauth `/api/orgs/{org}/bounties` is retired (404) and Algora's public site pivoted to engineering recruiting — so open cash bounties are discovered via GitHub Issue Search (which surfaces Algora-funded issues too) instead of broken endpoints.
- **Bonus ATS endpoints:** Recruitee uses `https://{slug}.recruitee.com/api/offers` (**no trailing slash** — trailing slash 404s); SmartRecruiters needs the exact company identifier (`api.smartrecruiters.com/v1/companies/{slug}/postings`, detail fetch capped to intern matches); Workable uses one GET `apply.workable.com/api/v1/widget/accounts/{slug}?details=true` (v3 POST fallback).

## Quickstart

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate   (macOS/Linux: source .venv/bin/activate)
pip install -e ".[dev]"
cp .env.example .env          # then edit .env (see docs/MANUAL_STEPS.md)
jobauto doctor                # shows code health and your remaining manual credential steps
```

Drop your two resumes in `./resumes/` (`ai-resume.pdf`, `backend-resume.pdf`) — never committed.

```bash
jobauto run --dry-run         # live source collection counts — writes nothing, spends 0 credits
jobauto run                   # global pipeline: sort -> enrich -> verify -> draft up to 10
jobauto review                # approve / skip / regenerate (Telegram or terminal)
jobauto followups             # Day-4/10 follow-ups (checks replies/bounces/OOO first; fail-closed)
jobauto check-replies         # immediate reply/bounce scan (also syncs manually-sent Gmail drafts)
jobauto manual-apply          # view Gmail Outreach/Alerts digests, JSearch, PrepNPlaced & bounty shortlist
jobauto manual-apply --refresh --source bounty   # pull fresh shortlist/manual items on demand, filter by source
jobauto stats                 # granular status counts + Hunter, Datagma & ZeroBounce monthly ledgers
jobauto fill <application-url>   # open the form in a VISIBLE browser, fill known fields, STOP before submit
jobauto autofill-worker          # process queued autofill runs enqueued by the Telegram 🤖 Autofill Form button
jobauto discover-slugs [--max N] [--query "site:jobs.ashbyhq.com (...)"]   # find + validate new Ashby/Greenhouse/Lever slugs
jobauto gullyhire [--city remote] [--limit 20] [--max-jobs 40]            # GullyHire MCP: Indian startup intern/fresher roles
```

Per-post Lane B (LinkedIn/Wellfound flow):

```bash
jobauto add-url "https://www.wellfound.com/jobs/..." --posted-date 2026-12-24
jobauto add-url "https://www.linkedin.com/posts/..." --posted-date 2026-12-24
# if LinkedIn blocks the anonymous fetch:
jobauto add-text --file post.txt --source-url "https://www.linkedin.com/posts/..."
```

## Universal form autofill (`jobauto fill` / `/fill`) — never auto-submits

- Opens the application URL in a **visible** Chrome window with a dedicated persistent profile (`./data/browser_profile/`), reads the whole page (iframes, open shadow DOM, Google-Forms-style `role=listitem` layouts), and fills identity, education, links and open-ended answers from **verified facts only** (`config/profile.yaml` → `autofill:` — resume bank, no invented metrics, EEO stays blank unless you set it).
- Handles ATS landing flows: job-ID-matched **Apply** clicks (Similar-jobs cards are never clicked), Workday **Apply Manually** (never "Autofill with Resume"), cookie-consent banners (never terms/NDA), and stops dead on review/submit screens, login, 2FA or CAPTCHAs — those always pause for you. Slow JS-rendered boards (Ashby, Greenhouse) are waited on until real form controls paint; **invisible** reCAPTCHA iframes (`size=invisible`) are ignored (not a human challenge), visible challenge frames still pause.
- **Never clicks the final Submit/Apply/Confirm** — a code-level guard blocks it (plus `<form>` POSTs) until you take over the window; a non-blocking overlay marks green = filled, red = needs you.
- **The browser window stays open after the run** for your review: the session is retained (CLI: blocks until you close the window or press Enter in the terminal; `--no-hold` skips this; Telegram `/fill`: the daemon keeps the window open). You fill any flagged fields and click the final Submit yourself. A second run while a window is still open opens a new tab in that same browser (never navigates away from the form you are reviewing, and never re-arms the guard on your review tab). Whenever a run pauses or stops and hands the window to you (sign-in wall, one-click apply, already applied, landing failure), the submit guard is **released for the whole tab** — and stays released across pages you navigate to in that tab (e.g. the portal's login/registration screen) — so your own Apply clicks and login/registration form submits always work; it is only re-armed when the automation drives again.
- **Multi-page wizards** (Tally, Google Forms, Workday steps): after filling a page the runner clicks the safe **Next/Continue** button (a "Next"-labelled submit is allowed through the guard; final Submit/Apply/Confirm never is), waits for the next page's fields to render and keeps filling — page after page — until the final Submit page, where it stops for your review.
- **Smart field rules**: `Year of Study` ← `education.current_year`; `Role Applied For` dropdown ← `work_preferences.target_role` (picked from the real option list); `Relevant Skills` ← compact `skills_summary` (never an essay); `Weekly Availability` ← `work_preferences.weekly_availability`; phone/number inputs that reformat while typing (`+91 96643 20613`) still verify as filled; "Why <company>?" questions are drafted from the target role + verified projects without inventing company facts.
- **Big-portal landing pages & auth-gated portals**: the Apply scan looks at *every* visible control on the page (not just the first 80 — mega-menu/footer links like "Apply before the gate shuts" are ignored as chrome, and links carrying a different job ID are skipped as similar cards), so the real **Apply for this role** link is found even when it sits deep in the DOM. If Apply leads to the portal's account login/registration page, the run pauses with a clear "sign-in required" note (passwords/2FA are never typed; the session is kept in the browser profile, so re-running `/fill` after signing in works). If the portal's Apply button is an **instant one-click submit** ("One click · your profile is sent as it is today") it is **never clicked** — the run pauses with the button in view for you to press; "already applied" / "applications closed" pages are reported as such instead of failing.
- **One bot daemon only**: `jobauto bot` takes an OS file lock (`data/bot.lock`); double-clicking `JobAutoTelegramBot.cmd` again **replaces any older bot daemon** (only processes whose command line is `-m jobautomation.cli bot` are stopped) so a launcher restart always loads the latest code instead of silently exiting on the lock. If a leftover browser from an older process still locks the autofill profile ("Opening in existing browser session"), the launcher closes only the Chrome processes started with our profile dir and retries once.
- **Pasted job posts follow the post's own application instructions** (`jobpost.py`): when you paste a job post as text, the bot reads the company, role title and the "How to apply" section instead of using the first line as the company. If the post says "email your CV/resume to careers@company.com, with a few lines on why this role suits you", the draft goes to that address as a direct application email (not a generic cold pitch), has the matching resume PDF **attached** (`attach_resume=true`, body says the CV is attached), and answers the requested note using only verified skills/projects. A draft body that offers to send the resume "on reply" for such a post is rejected and retried. Generic cold outreach still never attaches the resume.
- **LinkedIn / pasted posts without an email address**: the bot resolves the company website, looks up the post author first (name from the post), and if that misses it searches the company domain for **any member** (Snov/Tomba/SalesQL domain search) before falling back to role mailboxes — so the draft is addressed to the author or a company member instead of sitting with a blank To:. If no company/domain can be confirmed at all, the Telegram receipt says so explicitly and tells you the draft has a blank To: to fill in Gmail.
- Open-ended answers are written from your verified project bank (word-tiered, cross-field rotation) through a **two-stage QA pipeline**: Stage A safely contracts textbook expansions (`enterprise resource planning` → `ERP`, `fourteen seconds` → `14 s`, `Model Context Protocol` → `MCP`), tightens robotic link wrappers and logs every change; Stage B is a strict structured linter (`EXPANDED_ACRONYM`, `SPELLED_NUMBER`, `AI_CLICHE`, `WEAK_OPENER`, `CANNED_CLOSER`, `REDUNDANT_RECAP`, `REPEATED_OPENER`/`LEAD_PROJECT`/`CLOSER`/`LINK`, `FACT_UNVERIFIED`, `FORBIDDEN_CLAIM`, `UNIT_MISMATCH`, `LOGIN_WALLED_URL`, `MISSING_REPO_URL`, `ROLE_TITLE_MISMATCH`, `EM_DASH`, `LENGTH_OVERFLOW`, `MISSING_CONTRACTIONS`). Violations trigger one targeted rewrite; a fact/truth error that survives leaves the box blank, flags it red with the reason as tooltip and records it in `qa_lint_warnings` (compact summary in CLI and Telegram). Answers link the project's public GitHub repo (never a login-walled live URL), use only that project's `stack_exact` and `canonical_metrics`, and keep the scraped posting title verbatim (an internship is never inflated to a full-time title).
- Telegram: `/fill <url>` runs it with live progress + a **✅ Mark Applied** button (SQLite `autofill_runs`). Apply-manually jobs with URLs get a **🤖 Autofill Form** button.
- Optional, off by default: `--agent` browser-use fallback (`AUTOFILL_ENABLE_BROWSER_USE_FALLBACK=true`, `browser-use==1.0.12`).
- Setup: `pip install -e '.[autofill]' && python -m playwright install chromium` (Chrome is the default browser; legacy `msedge` values are normalised to Chrome). See MANUAL_STEPS.md §13.

## Referral finder (`jobauto refer` / `/ref` in Telegram) — assist-only, never auto-sends

- PEC-first referral discovery on LinkedIn for a specific job posting: give it the job URL (Workday/Greenhouse/Lever/Ashby/SmartRecruiters/Google Careers…), and it builds a campaign, fast-tracks your **1st-degree connections** at that company (drafted DM, zero LinkedIn actions), then searches people across the company (up to 4 result pages per batch) and queues **ranked batches of 25** — ALL PEC Chandigarh alumni first (Tier 1), then other engineering-college prospects matching engineering roles (Tier 2), then relevant peers (Tier 3). The ranker is pure and deterministic (no LLM); avoid-role keywords (sales/marketing/HR/leadership…) are excluded by default.
- **Nothing is ever sent by the tool**: connection notes, DMs and referral emails are drafted only; a code-level guard blocks clicks/Enter on LinkedIn Send/Send-invitation/Send-message buttons and Enter inside composers; Gmail referral mail uses `draft_only=True` (a draft, never a message — even with `SEND_MODE=send`). The human clicks Send, always.
- Search page budget per batch: Tier-1-first ordering across passes — `connections/1st` pass 0 (fast track), PEC-alumni pass 1, broader engineering pass 2; empty pages short-circuit. State (pass, page, slug seen) is persisted, so `ref-more` ("Get Next 25") resumes exactly where the last batch stopped and never re-queues the same person twice.
- `ref-sync` detects which requested prospects accepted (recent-connections scan + weekly deep re-check of stale requested rows) and drafts their DMs; `ref-email <id>` does exactly ONE Hunter-family finder lookup (your configured finder order, no fail-over to extra lookups) and creates ONE Gmail draft with the matching resume attached; `ref-review` opens a loopback DM-review dashboard (edit drafts, lint badge, Mark Sent); `ref-status` shows the funnel and today's Connect count vs the **daily cap of 12 per IST day** (shared across campaigns); a **circuit breaker** pauses the campaign and saves its cursor on any login wall/checkpoint/weekly-limit/CAPTCHA/restriction signal — it resumes only via `jobauto ref-resume`.
- Telegram: `/ref <job-url> [--company X] [--role Y] [--job-id Z]` (or `/refer <url> --flags…`), `/ref-review`, `/ref-status` (cards include per-prospect buttons and "Open Queue"/"Get Next 25"; new-acceptance sync: `jobauto ref-sync` CLI or the card button). `/refer` without `--` flags belongs to the built-in dry-run outreach command.
- Setup: `REFERRAL_*` knobs are in `.env.example` (queue 25, cap 12/IST-day, 45 s min delay, review port 8765); resumes for `ref-email` come from your existing `resumes/*.pdf`; see MANUAL_STEPS.md §14. Tests: `pytest tests/test_referrals.py` (offline).

## Commands

| Command | What it does |
| --- | --- |
| `jobauto run [--limit N] [--dry-run]` | Global cold pipeline (`--dry-run` only collects & prints source counts, writes nothing) |
| `jobauto add-url <url>` | Inject a LinkedIn/Wellfound post URL (JSON-LD for Wellfound, oEmbed for LinkedIn) |
| `jobauto add-text [--file f]` | Inject raw post text (de-obfuscates `name [at] company [dot] com` automatically) |
| `jobauto review [--terminal] [--no-watch]` | Your approval gate (cards show `email_provider`, `email_verifier` and `email_verification_status`) |
| `jobauto release-held <id> [--allow-catchall]` | Review a `held_accept_all` lead and draft it for approval |
| `jobauto manual-apply [--limit N] [--refresh] [--source s]` | List manual-only items grouped into Gmail digests, JSearch/PrepNPlaced reminders, shortlist-only bounties, plus cold leads' verbatim `application_link`s with attribution. `--refresh` fetches now (0 credits) |
| `jobauto regen <id> [--note "shorter"]` | Regenerate a draft with optional instruction |
| `jobauto set-email <id> <email>` | Manually set/verify an email (MX-first verification) |
| `jobauto draft-pending` | Draft previously enriched leads that were parked (0 enrichment credits) |
| `jobauto rescore [--dry-run] [--limit N]` | Re-score un-drafted/pending leads (new, discovered, enriched, verified, pending, failed_fetch) with the current balanced score model; prints before/after lane counts above `SCORE_THRESHOLD`; never touches drafted/sent/rejected rows |
| `jobauto followups [--dry-run] [--no-check]` | Queue Day-4/10 follow-ups (default: inspect Gmail thread, fail closed) |
| `jobauto check-replies` | Mark leads `replied`/`bounced`, cancel follow-ups, sync sent Gmail drafts |
| `jobauto list / show <id> / stats / doctor [--ping]` | Introspection & setup checks |
| `jobauto gmail-auth` | One-time Gmail OAuth (scopes: gmail.send, gmail.compose, gmail.readonly) |
| `jobauto discover-slugs [--max N] [--query Q]` | Run ATS slug discovery now (Google CSE / Brave / Bing `site:` queries, validated via public ATS JSON) and store new slugs in `ats_discovered` |
| `jobauto gullyhire [--city remote] [--limit N] [--max-jobs N]` | Pull GullyHire MCP (`search_jobs`) startup roles for Indian interns/freshers |
| `jobauto fill <url> [--dry-run] [--no-hold]` | Google Chrome visible autofill (`AUTOFILL_CHROME_CHANNEL=chrome` is the default; set it empty to use Playwright's bundled Chromium); fills known fields, never submits; keeps the window open until you close it (or press Enter) so you can review and submit |
| `jobauto refer <job-url> [--company X] [--role Y]` / `ref-more` / `ref-queue` / `ref-email <id>` / `ref-sync` / `ref-review` / `ref-status` / `ref-import` | LinkedIn referral finder — PEC-first ranked batches, drafted-only connection notes/DMs/emails (Gmail draft), daily Connect cap, circuit breaker, loopback review dashboard; never auto-sends |

## Granular lifecycle states & migrations

`new` → `rejected_hard` | `failed_fetch` (retryable up to `MAX_FETCH_RETRIES=3`) | `rejected_score`
→ `enriched` (sendable email verified, ready for draft) | `held_accept_all` (manual review only)
→ `drafted` (awaiting your approval; legacy `pending_approval` also accepted) → `approved` → `sent` (or `gmail_draft`) → `replied` | `bounced` (plus `skipped`).

Every lead stores `company_domain` (canonical root domain), `first_seen_at` (local first-seen timestamp), `retry_count`, `drafted_at`, `verified_at`, `email_provider` (`post_inline`/`site_inline`/`hunter`/`datagma`/`manual`), `email_verifier` (`hunter_finder`/`zerobounce`/`hunter_verifier`/`datagma`/`mx_only`/`none`), `email_verification_status` (`valid`, `invalid`, `catch_all`, `unknown`, `spamtrap`, `abuse`, `do_not_mail`, …), `work_mode`, `remote_india_eligible`, `pay_status`, `pay_evidence`, `funding_stage`, `funding_days_ago`, `funding_tier`, and `application_link`.

Schema upgrades are **idempotent**: opening an existing `jobautomation.db` adds missing columns via `ALTER TABLE`, backfills `company_domain`/`first_seen_at`/`sources`, drops the old broken unique `(domain, contact_email)` index, and creates `manual_jobs` — **without losing any history**. `JOB_AUTO_DB` relative paths always resolve against the repository root, so Windows Task Scheduler or cron launched from another directory never opens an empty database.

## Backup LLM APIs — Groq (best live model first) + NVIDIA NIM + OpenRouter (automatic early failover)

Gemini stays first. When Gemini is failing (429/503/timeout/non-JSON/bad key), `GeminiClient.generate_json()` counts the failures and **switches to the backup providers after `LLM_BACKUP_AFTER_FAILURES` (default 3) failed Gemini attempts** instead of grinding through every Gemini key+model combination first; if all backups also fail it keeps trying the remaining Gemini candidates. Providers are tried in `LLM_BACKUP_ORDER` (default `groq,nvidia,openrouter`):

| Provider | Env keys | Default model | Notes |
| --- | --- | --- | --- |
| Groq | `GROQ_API_KEY`, `GROQ_API_KEY2`, `GROQ_API_KEY3` | `openai/gpt-oss-120b` | Strongest verified live model and fastest (≈1 s); fallbacks `qwen/qwen3.8-27b`, `openai/gpt-oss-20b`; a 429/bad key on one key tries the next key for the same model before switching models |
| NVIDIA NIM | `NVIDIA_API_KEY` | `qwen/qwen4-35b-a3b` | `build.nvidia.com` endpoint `https://integrate.api.nvidia.com/v1/chat/completions` (override via `NVIDIA_BASE_URL`); fallback `nvidia/nemotron-3-nano-omni-30b-a3b-reasoning` (retired `deepseek-ai/deepseek-v3.1` / `meta/llama-3.3-70b-instruct` removed — they return 404/410) |
| OpenRouter | `OPENROUTER_API_KEY` | `openrouter/free` | Routes each request to a currently available free model (free tier is heavily rate-limited: `google/gemma-4-*:free`, `z-ai/glm-5.3:free` return 429); fallbacks `prime-intellect/intellect-4:free`, `recursive/flint-v1.1:free` |

- **Drafting emails** (`task="draft"`: cold emails, LinkedIn replies, follow-ups) requests the strongest model configured: Gemini draft chain first (`GEMINI_DRAFT_MODEL` → fallbacks), then the backup chain above (Groq `openai/gpt-oss-120b` first); `*_DRAFT_MODEL` env vars override the draft model per provider.
- Failover rules: 401/402/403 disables that **key** for 10 min (next Groq key is tried); 429 cools down only that key+model for 30 s; 404/5xx/non-JSON moves to the next model; any 400 on JSON mode retries once without `response_format` (Groq `gpt-oss` returns 400 `json_validate_failed` on small token budgets); timeouts move to the next provider. `gemini.last_used_model` / `last_used_key_label` record which provider+model+key answered (e.g. `groq:openai/gpt-oss-120b`, `groq#key2`).
- `jobauto doctor --ping` checks all backup keys and reports which provider answered. Keys are optional and read from `.env` only — add them yourself.

## Free-tier stack (₹0)

| Piece | Service | Allowance & credit hygiene |
| --- | --- | --- |
| Hybrid classification + drafting | Gemini free tier (`gemini-3.5-flash-lite` default) → Groq `openai/gpt-oss-120b` → NVIDIA `qwen/qwen4-35b-a3b` → OpenRouter free | Paced by `GEMINI_MIN_INTERVAL_SECONDS`, 429/503 backoff, dynamic 404 fallback to live Gemini 3 models; backups take over after 3 failed Gemini attempts (`LLM_BACKUP_AFTER_FAILURES`) |
| Primary email finder | Hunter Email Finder | `HUNTER_MONTHLY_CAP=50`; **1.0 credit includes verification** (`email_verifier='hunter_finder'`; ZB & Email Verifier skipped on verified hits) |
| Secondary email finder | Datagma `/v6/findEmail` | `DATAGMA_MONTHLY_CAP=90` cushion under Free 100/mo; `datagma_YYYY-MM` ledger; verified=+1, Most Probable/catch-all=0 & held; never calls `/v2/guessformat` |
| Primary email verifier (inline / non-Finder emails) | ZeroBounce `/v2/validate` | `ZEROBOUNCE_MONTHLY_CAP=95` cushion under Free 100/mo; POST form body (key never in URL); `unknown` costs 0 credits and is not sendable |
| Fallback email verifier | Hunter Email Verifier | 0.5 credit (`hunter_verify_YYYY-MM`), ONLY when ZeroBounce disabled/capped or errors; free MX/A checked first (`mx_only` label, blocked from auto-send when `ALLOW_MX_ONLY_SEND=0`) |
| Boards, YC, HN, RSS, ATS (6), HireDoor, WWR, Bluesky | Public APIs / RSS / public HTML | Free & keyless (Himalayas & unauth Bluesky work keyless; optional Bluesky app password & `GITHUB_TOKEN` read-only token only raise limits) |
| Sending | Gmail API (your account) | Human-tapped only, ≤10/day |

## Tests

```bash
pip install -e ".[dev]" && pytest -q    # offline test suite — network & APIs mocked
```

## Daily scheduling (cron / Windows Task Scheduler)

Because paths resolve against `REPO_ROOT`, Task Scheduler can run `"C:\path\to\jobautomation\.venv\Scripts\jobauto.exe" run` from any working directory. On Linux/macOS cron:

```cron
0 9 * * * cd /path/to/jobautomation && ./.venv/bin/jobauto run >> data/run.log 2>&1
30 9 * * * cd /path/to/jobautomation && ./.venv/bin/jobauto followups >> data/followups.log 2>&1
```

See `docs/MANUAL_STEPS.md` for the one-time setup you must do yourself (API keys for Gemini, Hunter, Datagma, ZeroBounce, Gmail OAuth, resume PDFs) and `docs/ASSUMPTIONS.md` for every assumption made.
