# jobautomation

Personal, **$0/month**, **human-approved** cold-outreach automation. Finds recently funded startups, YC startups, Show HN launches and remote software internships that fit a developer in India, verifies the right person's email with minimal credits, drafts hyper-personalised emails with **Gemini's free tier** (`gemini-3.5-flash-lite`), and sends **only after you approve**. Built for one user: you.

No cloud bills, no SaaS subscriptions, no scraping logged-in sites, no auto-send. Everything runs locally.

## Pipeline order (credit-first, global priority)

```
[Cold-outreach discovery (cron/daily)]        [Lane B: you paste LinkedIn/Wellfound URL/text]
YC active+hiring directory · HN Who-is-hiring ─┐  jobauto add-url <link> / jobauto add-text
(top-level comments only) · Show HN launches  ─┤           (never logs in behind auth)
Funding RSS · Product Hunt launches · ATS     ─┤
watchlist · Remotive/Jobicy/RemoteOK/Arbeitnow ─┤
· Himalayas (keyless, intern+UTC+05:30)       ─┘
                     │
                     ▼
1. Canonical domain merge (across sources) ───┐
2. Fast unambiguous pre-filters:               │ apply_manual track (SEPARATE):
   90d company cooldown · age limits (jobs 30d │ JSearch + Gmail job-alert digests
   posts 45d funding 90d, local first_seen_at   │ → stored ONLY in manual_jobs table
   vs updated_at) · negation-aware unpaid/      │ → `jobauto manual-apply`
   volunteer/certificate-only · PASTE_REQUIRE_  │ → 0 finder/verifier credits, NEVER
   EMAIL                                        │   cold-emailed, NEVER drafted
3. Fetch site text for ALL survivors BEFORE any score drop
                     ▼
4. Hybrid classifier: Gemini gemini-3.5-flash-lite ONE structured JSON prompt
   work_mode (WFH/distributed/async/remote) · remote_india_eligible · pay_status +
   VERBATIM pay_evidence · funding_stage & funding_days_ago · grounded decision_makers
5. Lane gating (REJECT_UNPAID, REQUIRE_REMOTE w/ unclear-only funded exemption,
   India geo eligibility, REQUIRE_EXPLICIT_PAID_ON_JOBS, PASTE_REQUIRE_STIPEND)
   + 0–100 scoring (funding tiers +35/+20/+10, stage boost/penalty, stack, DM role)
                     ▼
6. GLOBAL SORT before any paid call: (funding_tier DESC, score DESC, signal_date DESC)
   + FUNDED_DAILY_RESERVED_SLOTS first claim for recently funded startups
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
- **Never cold-emails apply_manual jobs** — JSearch and Gmail digest alerts go to `manual_jobs` only (`jobauto manual-apply`).
- **Never treats job boards or ATS hosts as company domains** — `remotive.com`, `himalayas.app`, `greenhouse.io`, etc. are never pitched.
- **Never emails scams, MLM/pyramid chains, pay-to-apply or candidate-paid training/certificate programs, or "write/earn up to 10k per month" gig-bait** — both the Gemini classification prompt (before enrichment) and the pre-draft prompt explicitly check company legitimacy, plus a deterministic local pattern guard hard-rejects them as `rejected_hard` before spending any finder/verifier credits.
- **Never defaults unknown contact role to `"founder"`** and never gives decision-maker points to `info@`, `hr@`, `careers@`, `jobs@`, `hello@`, etc.
- **Never sends catch-all (`catch_all`) or MX-only (`mx_ok`) addresses by default** (`ALLOW_ACCEPT_ALL_SEND=0`, `ALLOW_MX_ONLY_SEND=0`).
- **No LinkedIn/Wellfound login automation** — Lane B is URL/text-triggered by you, fetched anonymously (Wellfound uses JSON-LD `JobPosting`), with manual text paste fallback.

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
jobauto manual-apply          # view JSearch / Gmail digest / Himalayas verbatim application links
jobauto stats                 # granular status counts + Hunter, Datagma & ZeroBounce monthly ledgers
```

Per-post Lane B (LinkedIn/Wellfound flow):

```bash
jobauto add-url "https://www.wellfound.com/jobs/..." --posted-date 2026-12-24
jobauto add-url "https://www.linkedin.com/posts/..." --posted-date 2026-12-24
# if LinkedIn blocks the anonymous fetch:
jobauto add-text --file post.txt --source-url "https://www.linkedin.com/posts/..."
```

## Commands

| Command | What it does |
| --- | --- |
| `jobauto run [--limit N] [--dry-run]` | Global cold pipeline (`--dry-run` only collects & prints source counts, writes nothing) |
| `jobauto add-url <url>` | Inject a LinkedIn/Wellfound post URL (JSON-LD for Wellfound, oEmbed for LinkedIn) |
| `jobauto add-text [--file f]` | Inject raw post text (de-obfuscates `name [at] company [dot] com` automatically) |
| `jobauto review [--terminal] [--no-watch]` | Your approval gate (cards show `email_provider`, `email_verifier` and `email_verification_status`) |
| `jobauto release-held <id> [--allow-catchall]` | Review a `held_accept_all` lead and draft it for approval |
| `jobauto manual-apply [--limit N]` | List `apply_manual` jobs + verbatim Himalayas `applicationLink`s with attribution |
| `jobauto regen <id> [--note "shorter"]` | Regenerate a draft with optional instruction |
| `jobauto set-email <id> <email>` | Manually set/verify an email (MX-first verification) |
| `jobauto draft-pending` | Draft previously enriched leads that were parked (0 enrichment credits) |
| `jobauto followups [--dry-run] [--no-check]` | Queue Day-4/10 follow-ups (default: inspect Gmail thread, fail closed) |
| `jobauto check-replies` | Mark leads `replied`/`bounced`, cancel follow-ups, sync sent Gmail drafts |
| `jobauto list / show <id> / stats / doctor [--ping]` | Introspection & setup checks |
| `jobauto gmail-auth` | One-time Gmail OAuth (scopes: gmail.send, gmail.compose, gmail.readonly) |

## Granular lifecycle states & migrations

`new` → `rejected_hard` | `failed_fetch` (retryable up to `MAX_FETCH_RETRIES=3`) | `rejected_score`
→ `enriched` (sendable email verified, ready for draft) | `held_accept_all` (manual review only)
→ `drafted` (awaiting your approval; legacy `pending_approval` also accepted) → `approved` → `sent` (or `gmail_draft`) → `replied` | `bounced` (plus `skipped`).

Every lead stores `company_domain` (canonical root domain), `first_seen_at` (local first-seen timestamp), `retry_count`, `drafted_at`, `verified_at`, `email_provider` (`post_inline`/`site_inline`/`hunter`/`datagma`/`manual`), `email_verifier` (`hunter_finder`/`zerobounce`/`hunter_verifier`/`datagma`/`mx_only`/`none`), `email_verification_status` (`valid`, `invalid`, `catch_all`, `unknown`, `spamtrap`, `abuse`, `do_not_mail`, …), `work_mode`, `remote_india_eligible`, `pay_status`, `pay_evidence`, `funding_stage`, `funding_days_ago`, `funding_tier`, and `application_link`.

Schema upgrades are **idempotent**: opening an existing `jobautomation.db` adds missing columns via `ALTER TABLE`, backfills `company_domain`/`first_seen_at`/`sources`, drops the old broken unique `(domain, contact_email)` index, and creates `manual_jobs` — **without losing any history**. `JOB_AUTO_DB` relative paths always resolve against the repository root, so Windows Task Scheduler or cron launched from another directory never opens an empty database.

## Free-tier stack (₹0)

| Piece | Service | Allowance & credit hygiene |
| --- | --- | --- |
| Hybrid classification + drafting | Gemini free tier (`gemini-3.5-flash-lite` default) | Paced by `GEMINI_MIN_INTERVAL_SECONDS`, 429/503 backoff, dynamic 404 fallback to live Gemini 3 models |
| Primary email finder | Hunter Email Finder | `HUNTER_MONTHLY_CAP=50`; **1.0 credit includes verification** (`email_verifier='hunter_finder'`; ZB & Email Verifier skipped on verified hits) |
| Secondary email finder | Datagma `/v6/findEmail` | `DATAGMA_MONTHLY_CAP=90` cushion under Free 100/mo; `datagma_YYYY-MM` ledger; verified=+1, Most Probable/catch-all=0 & held; never calls `/v2/guessformat` |
| Primary email verifier (inline / non-Finder emails) | ZeroBounce `/v2/validate` | `ZEROBOUNCE_MONTHLY_CAP=95` cushion under Free 100/mo; POST form body (key never in URL); `unknown` costs 0 credits and is not sendable |
| Fallback email verifier | Hunter Email Verifier | 0.5 credit (`hunter_verify_YYYY-MM`), ONLY when ZeroBounce disabled/capped or errors; free MX/A checked first (`mx_only` label, blocked from auto-send when `ALLOW_MX_ONLY_SEND=0`) |
| Boards, YC, HN, RSS, ATS | Public APIs / RSS | Free & keyless (Himalayas works keyless) |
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
