# jobautomation

Personal, **$0/month**, **human-approved** outreach automation. Finds recent remote, **paid** internship/job opportunities across YC, Hacker News, remote job boards, funded startups and a dream-startup ATS watchlist — plus LinkedIn/Wellfound posts you feed it — verifies every email, drafts hyper-personalised emails with **Gemini's free tier**, and sends **only after you approve**. Built for one user: you.

No cloud bills, no SaaS subscriptions, no scraping logged-in sites, no auto-send. Everything runs locally.

```
[Lane A: Auto-discovery (cron/daily)]          [Lane B: LinkedIn / Wellfound (your tap)]
YC batches (all, not just funded) ─┐           you paste a post URL or text:
HN "Who is hiring?" + Show HN    ─┤           jobauto add-url <link>  (oEmbed / public HTML,
Remote boards (Remotive, Jobicy,  ─┤           best-effort)  or  jobauto add-text < post.txt
RemoteOK, Arbeitnow, Himalayas)  ─┤           (zero-cookie fallback — always works)
Funding RSS (TechCrunch, Inc42,   ─┤                    │
EU-Startups, Sifted, Tech.eu…)   ─┤                    ▼
ATS watchlist (Greenhouse /      ─┘        Gemini genuineness filter
Lever / Ashby, remote+intern)             (scam/shill/engagement-bait ➜ dropped)
                └───────────────────────────┬───────────────────────────┘
                                            ▼
        Policy gate: remote-only (jobs) · paid/stipend only (posts) · unpaid REJECTED
                                            ▼
        Pre-score gate (0–100, < threshold-20 ⇒ skipped, zero credits spent)
                                            ▼
        Enrichment waterfall (credit-aware):
        in-post/site email → Gemini founder-name extraction → pattern guess
        (first@, first.last@…) → Hunter finder (50 free/mo, capped) → Prospeo (optional)
                                            ▼
        MANDATORY email verification:
        syntax → disposable-domain → Hunter verifier (0.5 credit, capped) / Prospeo
        → MX/A DNS lookup (+ optional SMTP probe)
                                            ▼
        Lead score ≥ 70 → Gemini draft (90–120 words, your templates, 1 project)
                                            ▼
        HUMAN APPROVAL GATE — Telegram inline buttons or terminal:
        [✅ Approve]  [⏭ Skip]  [🔁 Regen]
                                            ▼
        SEND_MODE=draft (default): approve ⇒ saved as Gmail *draft* you send yourself.
        SEND_MODE=send: approve ⇒ sent via Gmail API, 10/day cap, spacing delay —
        and ONLY if the address verified (valid / accept_all). No override switch exists.
                                            ▼
        Day-4 / Day-10 follow-ups queued (still behind your approval).
        Reply detected via Gmail ⇒ sequence auto-stops. Never looks robotic.
```

## What this does NOT do (by design)

- **Never sends without your approval** — every draft, every follow-up.
- **Never sends to an unverified email** in strict mode (`ALLOW_MX_ONLY_SEND=0`, default). Gmail drafts are safe to create for any draft.
- **No LinkedIn/Wellfound login automation** — that gets accounts restricted. Lane B is URL/text-triggered by you, fetched anonymously, with a paste fallback.
- **Not Resend / AWS SES for cold mail** — they suspend accounts for cold outreach (SES at 0.10% complaints). Sends go through the **Gmail API** from your own account (or drafts).
- **Never claims you have ML experience** — the drafting prompt forbids it.

## Quickstart

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e .[dev]
cp .env.example .env          # then edit .env (see MANUAL_STEPS.md)
jobauto doctor                # tells you exactly what's missing
```

Drop your two resumes in `./resumes/` (`ai-resume.pdf`, `backend-resume.pdf`) — never committed.
Then, when your keys are in:

```bash
jobauto run --dry-run         # see what sources collect today (writes nothing)
jobauto run                   # discover → draft up to 10 (your daily cap)
jobauto review                # approve / skip / regenerate each draft
jobauto followups             # Day-4/10 follow-ups when due (auto-stops on reply)
jobauto stats                 # pipeline counts + Hunter credit usage
```

Per-post Lane B (the LinkedIn/Wellfound flow you asked for):

```bash
jobauto add-url "https://www.linkedin.com/posts/…" --posted-date 2026-12-24
# if LinkedIn blocks the anonymous fetch:
pbpaste | jobauto add-text --source-url "https://www.linkedin.com/posts/…"
```

## Commands

| Command | What it does |
| --- | --- |
| `jobauto run [--limit N] [--dry-run]` | Daily pipeline across all sources |
| `jobauto add-url <url>` | Inject a LinkedIn/Wellfound post URL (oEmbed/public fetch; falls back to paste) |
| `jobauto add-text [--file f]` | Inject raw post text (stdin) — zero account risk |
| `jobauto review [--terminal] [--no-watch]` | Your approval gate (Telegram if configured, else terminal) |
| `jobauto regen <id> [--note "shorter"]` | Regenerate a draft with optional instruction |
| `jobauto set-email <id> <email>` | Manually set/verify an email (e.g. ATS leads) |
| `jobauto draft-pending` | Draft leads that were verified but parked (missing key/cap) |
| `jobauto followups [--dry-run]` | Queue Day-4/10 follow-ups (pending your approval) |
| `jobauto check-replies` | Mark leads as replied; stops follow-ups |
| `jobauto list / show <id> / stats / doctor [--ping]` | Introspection |
| `jobauto gmail-auth` | One-time Gmail OAuth (opens browser) |

## Free-tier stack (costs you ₹0)

| Piece | Service | Free allowance |
| --- | --- | --- |
| Drafting | Gemini free tier (`GEMINI_MODEL`, default `gemini-2.5-flash`) | ~10 RPM / ~250 RPD on Flash |
| Email find+verify | Hunter.io | 50 req/mo (finder 1, verify 0.5) — tracked in-app, hard-capped |
| Email verify (optional) | Prospeo | 100 credits/mo (experimental adapter) |
| YC data | yc-oss static JSON | free, no key |
| HN data | Algolia HN API | free, no key |
| Job boards | Remotive / Jobicy / RemoteOK / Arbeitnow / Himalayas | free (Himalayas: free key for full access) |
| Funding news | RSS feeds (TechCrunch, Inc42, YourStory, EU-Startups, Sifted, Tech.eu, Crunchbase News, PH) | free, no key |
| ATS boards | Greenhouse / Lever / Ashby public APIs | free, no key |
| Sending | Gmail API (your account) | 500/day web cap; we use ≤10 |
| Notifications | Telegram Bot API | free |
| Storage | local SQLite | free |

## Tests

```bash
pip install -e .[dev] && pytest -q    # 59 tests, no network required
```

## Daily use

```cron
# crontab -e  (9:00 AM IST daily)
0 9 * * * cd /path/to/jobautomation && docker compose run --rm jobauto run >> data/jobauto.log 2>&1
0 10 * * * cd /path/to/jobautomation && ./.venv/bin/jobauto followups >> data/followups.log 2>&1
```

When you get my card in Telegram: tap **Approve** → Gmail draft appears (default) — or it sends (if you set `SEND_MODE=send`). Tap **Skip** → gone. Tap **Regen** → fresh draft. See `docs/MANUAL_STEPS.md` for the one-time setup you must do yourself, and `docs/ASSUMPTIONS.md` for every assumption made (please correct what's wrong).

## Layout

```
src/jobautomation/     CLI, pipeline, sources (yc/hn/boards/rss/ats/paste), enrich, verify,
                       score, draft/validation, Gmail, Telegram, follow-ups, SQLite
config/                profile.yaml (your real resume facts & templates), feeds.yaml, watchlist.yaml
tests/                 offline test-suite (network fully mocked)
docs/                  MANUAL_STEPS.md (your to-do list), ASSUMPTIONS.md
```
