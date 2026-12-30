# Manual steps only you can do (I can't create accounts or accept terms for you)

Do these top-to-bottom. `jobauto doctor` prints code/config health (exit 0 when code is healthy) and marks your remaining credential/PDF steps with `[!]`. ~30–40 minutes total.

## 0. Review & push the local changes
All changes from the refactor are committed **locally** in the repo. Review with `git log -p -1` (or `git diff HEAD~1`) and push yourself when ready:

```bash
git push origin main
```

Your existing local `jobautomation.db` upgrades automatically on first open (idempotent `ALTER TABLE` migrations + `manual_jobs` table; old unique `(domain, contact_email)` index dropped; no rows deleted).

## 1. Gemini free-tier key (classification + drafting)  [~2 min]
1. Go to https://aistudio.google.com/apikey → **Create API key** → copy it.
2. Copy `.env.example` to `.env` and set `GEMINI_API_KEY=AIza...`.
3. Default model is already `GEMINI_MODEL=gemini-3.5-flash-lite` (the retired Gemini 2.5 line is never used). Check https://aistudio.google.com → **Rate limits** if you want to adjust `GEMINI_MIN_INTERVAL_SECONDS` (default 4s between calls).
4. Verify: `jobauto doctor --ping`

## 2. Hunter.io free key (primary email finder)  [~2 min]
1. Sign up at https://hunter.io (free, no card) → dashboard → **API** → copy your key → `.env`: `HUNTER_API_KEY=...`
2. Free quota: 50 requests/month, hard-capped by `HUNTER_MONTHLY_CAP=50`.
3. **Credit hygiene built in:** Email Finder costs **1.0 credit total** — its built-in `verification.status` is used directly (`email_verifier='hunter_finder'`), and neither ZeroBounce nor Hunter Email Verifier is called on verified Finder hits. Hunter Verifier (0.5 credit, ledger `hunter_verify_YYYY-MM`) is now **only a fallback** when ZeroBounce is disabled, capped, or errors.

## 3. ZeroBounce (primary standalone email verifier — recommended)  [~2 min]
ZeroBounce validates inline/site emails first so your Hunter credits stay focused on finding emails.
1. Sign up at https://www.zerobounce.net (Free = 100 validations/month) → Dashboard → **API Keys** → copy key → `.env`:
   ```
   ZEROBOUNCE_API_KEY=your_zerobounce_key
   ZEROBOUNCE_MONTHLY_CAP=95
   ZEROBOUNCE_BASE_URL=https://api.zerobounce.net
   ```
2. `ZEROBOUNCE_MONTHLY_CAP=95` leaves a 5-credit cushion under the Free 100/mo limit. `jobauto doctor` checks `/v2/getcredits` balance and flags `Credits=-1` (invalid key) by disabling ZeroBounce immediately without retrying.
3. `ZEROBOUNCE_BASE_URL` can be switched to `https://api-us.zerobounce.net` or `https://api-eu.zerobounce.net`. `api_key` is sent in the POST form body only (never URL). `unknown` results cost **0 credits** and are never auto-sent. `/v2/guessformat` is never used.

## 3b. (Optional) Datagma secondary email finder (behind Hunter Finder)  [~2 min]
Datagma runs only when Hunter Finder misses, hits its monthly cap, or has no key (subject to `DATAGMA_FALLBACK_ON_MISS`).
1. Sign up at https://app.datagma.com (Free = 100 credits/mo, no card) → https://app.datagma.com/user-api → copy `apiId` → `.env`:
   ```
   DATAGMA_API_KEY=your_datagma_key
   DATAGMA_MONTHLY_CAP=90
   DATAGMA_FALLBACK_ON_MISS=1
   ```
2. Verified Datagma emails increment `datagma_YYYY-MM` by **+1** and are sendable. **"Most Probable" / catch-all** results increment **0** local credits and are held at `held_accept_all` (when `ALLOW_ACCEPT_ALL_SEND=0`). Empty/miss results cost **0**.
3. `DATAGMA_FALLBACK_ON_MISS=1` = fall back on Hunter miss OR cap; `0` = only after Hunter monthly cap. HTTP 401/403 disables Datagma for the rest of that run without retrying. Leave `DATAGMA_API_KEY` blank to disable cleanly.

## 4. Catch-all & strict verification policy (defaults keep you safe)
- `ALLOW_ACCEPT_ALL_SEND=0` (default): catch-all (`catch_all`, also legacy `accept_all` / `accept-all`) emails are saved with `status='held_accept_all'` — never auto-drafted or sent. Review them with `jobauto list --status held_accept_all`, then run `jobauto release-held <id>` (or add `--allow-catchall` if you explicitly want to permit sending to that one address).
- `ALLOW_MX_ONLY_SEND=0` (default): syntax+MX-only emails never get auto-sent.

## 5. Himalayas / Jina / Prospeo / JSearch (all optional)  [~2 min]
- **Himalayas:** works **keyless** (verified live). `HIMALAYAS_API_KEY` is optional for higher rate limits only.
- **Jina Reader:** `JINA_API_KEY` optional — direct HTTP fetch of startup sites is tried first; Jina is only a fallback.
- **Prospeo:** optional adapter — leave `PROSPEO_API_KEY` blank (unused on Free tier; `PROSPEO_VERIFY_URL` is harmless).
- **JSearch (`JSEARCH_API_KEY`, RapidAPI):** optional. If set, JSearch runs strictly in the **`apply_manual` track** → stored in `manual_jobs`, viewable via `jobauto manual-apply`. **Never** cold-emailed and uses **0** finder/verifier credits.

## 5b. (Optional) New source-lane keys & tweakables — all work KEYLESS without them  [~3 min]
Every new source below already works without any API key (`jobauto run --dry-run` tests them live with 0 credits):
- **Direct cold-polling lane (keyless, auto-enabled in `config/feeds.yaml`):** Product Hunt official Atom feeds (`artificial-intelligence`, `developer-tools`, `open-source` — invalid slugs auto-detected & skipped; PH product pages never scraped), Inc42 & YourStory (funding + non-funded AI-startup news cold signals), WeWorkRemotely RSS (`/categories/*.rss` verified URLs), HireDoor (`hiredoor.in` public HTML), Jobicy (≤1 poll/hour), Remotive (≤4 polls/day), RemoteOK, Arbeitnow, Himalayas, and ATS watchlist (6 formats: `greenhouse`, `lever`, `ashby`, `recruitee`, `smartrecruiters`, `workable`). Edit `config/feeds.yaml` and `config/watchlist.yaml` to tune or disable any block (`enabled: false`).
- **Bluesky:** default unauth search works keyless on `api.bsky.app` using `until` timestamp keyset (it never sends `cursor` unauth, which returns 403).
  - For more reliable rate limits & normal cursor paging, create a **free** Bluesky account → Settings → **App passwords** (`https://bsky.app/settings/app-passwords`) → create app password → `.env`:
    ```
    BLUESKY_HANDLE=yourhandle.bsky.social
    BLUESKY_APP_PASSWORD=xxxx-xxxx-xxxx-xxxx
    ```
  - These two values are masked in secret redaction and never logged. Both fields in `.env` are optional.
- **Bounty shortlist (GitHub + Algora signals — human-only action):** keyless GitHub Issue Search runs ≤4 queries per run (15-min interval guard between runs) and writes to `manual_jobs` ONLY. Optional `GITHUB_TOKEN` in `.env` (a fine-grained/classic token with **NO write permissions** — public read only) raises GitHub search limits from ~10 to 30 req/min.
  - **Important Algora note (verified Dec 2026):** Algora pivoted to engineering recruiting; its old public `/api/orgs/{org}/bounties` endpoints now 404 and its org pages show completed historical awards. So bounties (including Algora-funded ones) are found via GitHub Issue Search instead.
  - **Human-only:** jobauto NEVER posts `/attempt` comments, NEVER opens PRs and NEVER cold-emails bounty orgs. Open `jobauto manual-apply --source bounty`, manually confirm the issue is still open & unclaimed, inspect open/competing PRs, then comment and submit your PR yourself.
- **PrepNPlaced:** has no public API/RSS. A weekly reminder row is added automatically to `manual_jobs` so you check PrepNPlaced manually once a week (disable via `prepnplaced_reminder: false` in `config/feeds.yaml`). If you enable email alerts on PrepNPlaced, you can also ingest them via Gmail `Outreach/Alerts` (below).

## 6. Telegram approval bot (your phone approval gate)  [~5 min]
1. In Telegram, message **@BotFather** → `/newbot` → copy token → `.env`: `TELEGRAM_BOT_TOKEN=...`
2. Send **any message** (e.g. "hi") to your new bot in Telegram first (bots can't message you first).
3. Open `https://api.telegram.org/bot<YOUR_TOKEN>/getUpdates` in a browser → find `"chat":{"id":123456789,...}` → `.env`: `TELEGRAM_CHAT_ID=123456789`
4. Verify: `jobauto doctor --ping`
- Each card shows `email_provider`, `email_verifier`, `email_verification_status`, role, funding tier, draft and (when applicable) the verbatim application link. Buttons: **Approve**, **Skip**, **Regen**. Double-taps are blocked atomically.
- No Telegram token? `jobauto review --terminal` works in the terminal.

## 7. Gmail OAuth (sending / Gmail drafts + reply, bounce & OOO checks)  [~8 min]
1. https://console.cloud.google.com → create project → **APIs & Services → Library** → enable **Gmail API**.
2. **OAuth consent screen** → External → add yourself under **Test users**.
2a. **Data Access** (Google Auth Platform sidebar → **Data Access** → **Add or remove scopes**) — add EXACTLY these three (same as what the app requests at sign-in; do NOT add `gmail.modify` or `https://mail.google.com/` — the app never writes/deletes mail):
    - `https://www.googleapis.com/auth/gmail.send` — **Sensitive** — send mail as you, only after you tap Approve (`SEND_MODE=send`).
    - `https://www.googleapis.com/auth/gmail.compose` — **Restricted** — create/edit drafts (the default `SEND_MODE=draft` flow). Can also send; jobauto sends only on your explicit Approve.
    - `https://www.googleapis.com/auth/gmail.readonly` — **Restricted** — reply/bounce/OOO detection and the `Outreach/Alerts` digest lane. Read-only.
    You will see an "unverified app" warning: proceed via **Advanced → Go to <app> (unsafe)** — a single-user personal app with ≤100 users is expected to stay unverified; removing it requires Google's OAuth verification (and eventually a third-party security assessment for Restricted scopes), which is overkill for personal use.
2b. **Publish the app** (important!): **Audience / Publishing status** → **Publish app** → Confirm. In "Testing" mode Google expires refresh tokens after **7 days** and `jobauto` silently stops sending — you would have to re-run `jobauto gmail-auth` weekly. Publishing an unverified personal app keeps it working; you are the only user.
3. **Credentials → Create Credentials → OAuth client ID → Desktop app** → **Download JSON** → save to `~/.config/jobautomation/client_secret.json` (Windows: `C:\Users\<you>\.config\jobautomation\client_secret.json`).
4. Run `jobauto gmail-auth` → browser opens → sign in → allow → token saved (chmod 600 on POSIX).
5. **Draft mode (default, `SEND_MODE=draft`):** approving a card saves a Gmail *draft* and marks lead `status='gmail_draft'` (not sent). After you review and click Send in Gmail, the next `jobauto followups` or `jobauto check-replies` run detects it in your Sent folder and flips it to `status='sent'` with the **real send timestamp**.
6. **Direct send mode (`SEND_MODE=send`):** approving sends via Gmail API immediately — only to `valid` verified addresses (unless catch-all explicitly released) and only up to `DAILY_SEND_CAP=10`/day.
7. **Follow-ups are fail-closed:** without a valid Gmail token, `jobauto followups` **skips queueing** follow-ups (`unchecked` in output) rather than risk bumping someone who already replied or bounced. Always run `jobauto gmail-auth` before relying on automated follow-ups.

## 7b. Gmail digest lane — label `Outreach/Alerts` (manual application ONLY, never scraped)  [~10 min one-time]
This lane reads job-alert emails you already receive, extracts individual openings + apply links into `manual_jobs`, and never cold-emails them or spends finder/verifier/Gemini credits. **Indeed India is NEVER scraped** — it enters only through your own Gmail alerts.

1. **Run `jobauto gmail-auth` first** (Step 7 above — scopes include `gmail.readonly`).
2. **Create the label `Outreach/Alerts` in Gmail** (web UI → left sidebar → `More` → `Create new label`):
   - Name it `Outreach` and, if you want it nested, create a sublabel `Alerts` under `Outreach` (Gmail's API name for that nested label is `Outreach/Alerts`, which matches automatically). A top-level label literally named `Outreach/Alerts` also matches.
3. **Subscribe to alerts on each service's official website** (do this manually in your browser — these services have no public keyless feed):
   - **YC Work at a Startup:** https://www.workatastartup.com → build profile / create job alert subscriptions for remote internships.
   - **Wellfound:** https://wellfound.com → Saved searches / email alerts for remote software internships (compensation > $0 / paid).
   - **MyInternships.in:** https://myinternships.in → subscribe to their email alerts/newsletter if offered for your preferred stack.
   - **Instahyre:** https://instahyre.com → candidate profile job alerts (matches sent to your inbox).
   - **Indeed India (Remote filter) — HIGH VOLUME for small Indian product startups:** https://in.indeed.com → search e.g. `software intern` / `python developer intern` / `node react intern` / `AI intern` with **Remote** filter selected → click **Get new jobs for this search by email** (alerts arrive from `@indeed.com` / `alerts@indeed.com`). Create 2–3 stack variations.
   - **PrepNPlaced (optional email alerts):** turn on alert emails if their UI offers them (otherwise rely on the automatic weekly reminder row in `manual_jobs`).
4. **Add Gmail filters to auto-label `Outreach/Alerts`** (Gmail ⚙️ → See all settings → Filters and Blocked Addresses → Create a new filter):
   - Filter `from:` field with:
     ```
     from:(ycombinator.com OR workatastartup.com OR wellfound.com OR myinternships.in OR instahyre.com OR prepnplaced.com)
     ```
     → Create filter → check **Apply the label: Outreach/Alerts** (and optionally **Skip the Inbox (Archive it)** so alerts don't clutter your inbox) → Create filter (also tick **Also apply filter to matching conversations**).
   - Second filter for **Indeed remote alerts** (`from:indeed.com` — includes `alerts@indeed.com`): same steps → apply label `Outreach/Alerts`.
   - Optional LinkedIn job alerts (`from:linkedin.com` / `jobalerts-noreply@linkedin.com`) can also be labeled `Outreach/Alerts` (when label exists, **all** unread/new label messages are parsed, not just those senders).
5. **Run & view:**
   - Automatic on every `jobauto run` (non-dry-run), or on demand:
     ```bash
     jobauto manual-apply --refresh                 # pulls new Gmail digests + GitHub bounties + reminders now
     jobauto manual-apply --source gmail            # view only Gmail alert rows
     jobauto manual-apply --source gmail-indeed     # view only Indeed India remote alert jobs
     ```
   - What happens under the hood: code resolves label `Outreach/Alerts` via `GET /labels`, lists only that label's new messages (`labelIds` + incremental `after:` watermark in SQLite `kv`), makes **read-only** `GET` requests (never marks read, never modifies labels), dedupes jobs (`jk` for Indeed; tracking-stripped URL hash for others), and stores them in `manual_jobs` with verbatim apply links. You apply manually in your browser.
   - `jobauto doctor` prints a `[✓]` when `Outreach/Alerts` exists on your Gmail account (or `[!]` with a reminder when the sender-domain fallback is active).

## 8. Resumes (PDFs are not in the repo)  [~1 min]
Copy your two PDFs into `./resumes/` (or set `AI_RESUME_PATH` / `BACKEND_RESUME_PATH` in `.env` to full paths):
- `ai-resume.pdf` (leads with AuditLens + Cuebolt)
- `backend-resume.pdf` (leads with VendorBridge + AssetFlow)

Keep numbers in `config/profile.yaml` and your PDFs in sync. Cards and approval results warn you if the chosen resume PDF is missing on disk.

## 9. Watchlist & policies  [~5 min]
- `config/watchlist.yaml` now includes verified company `domain:` fields for the seed boards and deduplicates one slug per company. Supported `ats` values: `greenhouse`, `lever`, `ashby`, `recruitee` (slug = subdomain without `.recruitee.com`), `smartrecruiters` (slug = exact company identifier such as `SmartRecruiters` or `BoschGroup`), `workable` (slug = account subdomain/slug). Edit/add your dream startups (`ats`, `slug`, `name`, `domain`). Slugs returning 404 warn and skip cleanly.
- Review new `.env` policy knobs if you want stricter rules:
  - `REQUIRE_EXPLICIT_PAID_ON_JOBS=0` → set `1` to require explicit pay on job boards/ATS.
  - `PASTE_REQUIRE_STIPEND=0` → set `1` to require paid/stipend evidence on pasted LinkedIn/Wellfound posts (default uses Gemini `pay_status`, which already catches `"competitive stipend"`, `"₹25k/mo"`, etc.).
  - `PASTE_REQUIRE_EMAIL=1` (default) → set `0` to allow pasted posts that have a company domain or founder name instead of a written email.

## 10. LinkedIn / Wellfound lane (your "recent genuine posts" ask)
- Wellfound job URL: `jobauto add-url "https://wellfound.com/jobs/..."` — now parses the embedded JSON-LD `JobPosting` description, salary, and company `sameAs` website automatically (anonymous fetch only; if Wellfound blocks it, paste text).
- LinkedIn post URL: `jobauto add-url "https://www.linkedin.com/posts/..." --posted-date 2026-12-24`
- If LinkedIn shows a login wall: copy the post text → save to `post.txt` → `jobauto add-text --file post.txt --source-url "<url>"`. Obfuscated emails like `jane [at] startup [dot] io` or `jane at startup dot io` are de-obfuscated automatically.

## 11. Scheduling the daily run  [~2 min]
`JOB_AUTO_DB` resolves relative to the repository root, so Windows Task Scheduler can run from any directory:
- Program/script: `C:\path\to\jobautomation\.venv\Scripts\jobauto.exe`
- Arguments: `run`
- (Optional) Start in: `C:\path\to\jobautomation`

Second scheduled task (follow-ups, e.g. 10:00 AM): Arguments `followups`.

On Linux/macOS cron:
```cron
0 9 * * * cd /path/to/jobautomation && ./.venv/bin/jobauto run >> data/run.log 2>&1
30 9 * * * cd /path/to/jobautomation && ./.venv/bin/jobauto followups >> data/followups.log 2>&1
```
Docker note: if running via `docker compose`, set `JOB_AUTO_DB=/app/data/jobautomation.db` in `.env` (or compose environment) so the container writes inside the mounted `./data` volume. The compose file now also mounts `${JOB_AUTO_HOME:-~/.config/jobautomation}` read-only at `/root/.config/jobautomation` so the Gmail OAuth files are visible inside the container — previously the container could not see `client_secret.json`/`token.json` and OAuth could never complete there. Set `JOB_AUTO_HOME` if your config dir lives elsewhere.

## 12. When to flip to SEND_MODE=send
Only after a clean week in `SEND_MODE=draft` with low bounce rates. Keep `DAILY_SEND_CAP=10`. `jobauto check-replies` (or automatic pre-follow-up checks) marks `replied` / `bounced` and cancels pending follow-ups automatically.

## 13. Autofill (`jobauto fill`) — optional, ~10 min

Universal form autofiller for job-application pages. Opens a **visible** browser, fills what it can from verified facts, and **stops before the final submit — always** (it never clicks Submit/Apply/Confirm; a code-level guard blocks it).

1. Install the extra + browser:
   ```bash
   pip install -e '.[autofill]'
   python -m playwright install chromium   # or skip if you have Google Chrome (default channel=chrome)
   ```
2. On Windows: Google Chrome works out of the box (`AUTOFILL_CHROME_CHANNEL=chrome`, the default; legacy `msedge` values are normalised to Chrome). If Playwright can't find Chrome, set `AUTOFILL_CHROME_CHANNEL=` (empty) in `.env` to use Playwright's bundled Chromium instead. First run creates `./data/browser_profile/` (persistent cookies/SSO — gitignored). Don't delete it mid-flow; close the browser window when you're done reviewing.
3. **Fill in your real contact details** — they are intentionally blank in `config/profile.yaml` (`autofill.identity`): `email`, `phone`, `pincode`, and optional `linkedin_url`. Blank stays blank on forms (flagged for you); nothing is ever invented.
4. Optional knobs in the same `autofill:` section: `education.gpa` (blank → GPA is skipped), `work_preferences.sponsorship_needed` / `compensation_expectation` (null → skipped), `sensitive_eeo` (all null → EEO fields left blank, outlined red for you), `custom_qa_rules.mention_prior_employers`.
5. Set `AUTOFILL_RESUME_PATH` to your resume PDF (default `./resumes/ai-resume.pdf`) — used only for upload fields.
6. Smoke-test without touching any live form:
   ```bash
   jobauto fill --profile-check            # validates the autofill profile section
   jobauto fill <application-url> --dry-run   # computes the field map, types NOTHING
   jobauto fill <application-url>           # visible browser; fills; overlay; YOU submit
   ```
7. Telegram: `/fill <application-url>` (live progress + ✅ Mark Applied button). Apply-manually jobs with URLs get a 🤖 Autofill Form button (a separate local `jobauto autofill-worker` can also process the queued runs).
8. The browser is always left OPEN for your review. Resuming after a login/2FA/CAPTCHA pause: complete it in the window, then re-run the same `jobauto fill <url>` command (the persistent profile keeps you signed in).
9. Safety model: never auto-submits; never types passwords/OTPs; never solves CAPTCHAs; never accepts terms/NDAs; never invents facts/metrics (missing facts → blank + flagged); page content is treated as untrusted data (prompt-injection safe); browser-use fallback is disabled unless you opt in with `AUTOFILL_ENABLE_BROWSER_USE_FALLBACK=true` and `--agent`.
10. Tests: `pytest tests/test_autofill_unit.py` (no browser needed) and `pytest tests/test_autofill_browser.py` (needs Chrome/Chromium — integration fixtures, local HTML only, never a real submission).
## 14. Referral finder (`jobauto refer`) — optional, ~10 min

PEC-first referral discovery on LinkedIn. **Human-in-the-loop only**: the tool finds and ranks prospects, drafts connection notes / DMs / emails, and opens the LinkedIn Connect/Message flow for you — it NEVER clicks Send/Connect on your behalf. Sending is always your click (or a Gmail draft you review).

1. No new API keys are required for the core flow. Optional: keep your existing Hunter/Gmail keys (see steps 2, 3, 7) — `ref-email` does exactly ONE Hunter-family lookup and creates ONE Gmail **draft** (with your resume attached), never a send.
2. Make sure your `.env` has the `REFERRAL_*` block (see `.env.example`). Conservative defaults are pre-filled: `REFERRAL_QUEUE_SIZE=25`, `REFERRAL_DAILY_CONNECT_CAP=12` (per IST day, across all campaigns), `REFERRAL_MIN_ACTION_DELAY_SECONDS=45`, `REFERRAL_MAX_SEARCH_PAGES=4`, `REFERRAL_REVIEW_PORT=8765`.
3. Make sure `config/profile.yaml` has a `referrals:` section (it does — `primary_alumni_schools` lists PEC / PEC Chandigarh / PEC University of Technology). Edit `preferred_departments`, `target_role_keywords`, `avoid_role_keywords` to taste. The ranker is pure/deterministic — no LLM is ever called; nothing it scores is invented.
4. First run signs you into LinkedIn **manually** in a visible Chrome window using the persistent profile at `data/browser_profile/` (shared with autofill). The tool never types your password and never headless-drives it.
5. Typical flow:
   ```bash
   jobauto refer "<job-url>" --company "Acme Corp" --role "Backend Engineer, Platform"   # creates campaign + 60-search page budget
   jobauto ref-more [--campaign <id>]   # get the next batch (up to 25, PEC-first)
   jobauto ref-queue [--all]            # see the ranked queue (PEC-first) for the latest campaign
   jobauto ref-email <prospect-id>      # ONE finder lookup + ONE Gmail draft (resume attached; never sent)
   jobauto ref-sync [--deep]            # detect which requested prospects accepted (offline + deep check)
   jobauto ref-review                   # local dashboard on 127.0.0.1:8765 to edit drafts & Mark Sent
   jobauto ref-status                   # funnel: found → queued → requested → accepted → drafted → sent → referred
   ```
   Telegram equivalents: `/ref <url> [--company X] [--role Y] [--job-id Z]` (or `/refer <url> --company X …`), `/ref-review`, `/ref-status` (the plain `/refer <url>` command in Telegram is the built-in dry-run outreach). New-acceptance sync: `jobauto ref-sync` (CLI) or the “check acceptances” button.
6. Safety rails (non-negotiable, enforced in code):
   - **No auto-send anywhere**: a code-level guard blocks clicks/Enter on LinkedIn "Send"/"Send invitation"/"Send message" buttons and blocks Enter inside message composers. Gmail referral mail uses `draft_only=True`, which cannot call the send endpoint even with `SEND_MODE=send`.
   - **Circuit breaker**: if LinkedIn shows a login wall, checkpoint, weekly invitation limit, CAPTCHA or restriction, the campaign PAUSES automatically and saves its cursor. It resumes only when YOU run `jobauto ref-resume`. It never releases itself.
   - **Daily Connect cap**: at most `REFERRAL_DAILY_CONNECT_CAP` connects per IST day across all campaigns; actual sends are recorded only by your explicit "Mark Sent" action.
   - **Throttling**: every browser action waits ≥ `REFERRAL_MIN_ACTION_DELAY_SECONDS` (45s default) with jitter. Don't lower it.
   - `ref-import` can ingest your own CSV of prospects (columns: `name,linkedin_url,headline,school,graduation_year`); avoid-role keywords are excluded by default (the ranker is pure and deterministic).
7. Tests (all offline, zero live LinkedIn/Gmail): `pytest tests/test_referrals.py`.
