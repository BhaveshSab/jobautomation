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

## 6. Telegram approval bot (your phone approval gate)  [~5 min]
1. In Telegram, message **@BotFather** → `/newbot` → copy token → `.env`: `TELEGRAM_BOT_TOKEN=...`
2. Send **any message** (e.g. "hi") to your new bot in Telegram first (bots can't message you first).
3. Open `https://api.telegram.org/bot<YOUR_TOKEN>/getUpdates` in a browser → find `"chat":{"id":123456789,...}` → `.env`: `TELEGRAM_CHAT_ID=123456789`
4. Verify: `jobauto doctor --ping`
- Each card shows `email_provider`, `email_verifier`, `email_verification_status`, role, funding tier, draft and (when applicable) the verbatim application link. Buttons: **Approve**, **Skip**, **Regen**. Double-taps are blocked atomically.
- No Telegram token? `jobauto review --terminal` works in the terminal.

## 7. Gmail OAuth (sending / Gmail drafts + reply, bounce & OOO checks)  [~8 min]
1. https://console.cloud.google.com → create project → **APIs & Services → Library** → enable **Gmail API**.
2. **OAuth consent screen** → External → add yourself under **Test users** (scopes requested at sign-in: `gmail.send`, `gmail.compose`, `gmail.readonly`).
3. **Credentials → Create Credentials → OAuth client ID → Desktop app** → **Download JSON** → save to `~/.config/jobautomation/client_secret.json` (Windows: `C:\Users\<you>\.config\jobautomation\client_secret.json`).
4. Run `jobauto gmail-auth` → browser opens → sign in → allow → token saved (chmod 600 on POSIX).
5. **Draft mode (default, `SEND_MODE=draft`):** approving a card saves a Gmail *draft* and marks lead `status='gmail_draft'` (not sent). After you review and click Send in Gmail, the next `jobauto followups` or `jobauto check-replies` run detects it in your Sent folder and flips it to `status='sent'` with the **real send timestamp**.
6. **Direct send mode (`SEND_MODE=send`):** approving sends via Gmail API immediately — only to `valid` verified addresses (unless catch-all explicitly released) and only up to `DAILY_SEND_CAP=10`/day.
7. **Follow-ups are fail-closed:** without a valid Gmail token, `jobauto followups` **skips queueing** follow-ups (`unchecked` in output) rather than risk bumping someone who already replied or bounced. Always run `jobauto gmail-auth` before relying on automated follow-ups.

## 8. Resumes (PDFs are not in the repo)  [~1 min]
Copy your two PDFs into `./resumes/` (or set `AI_RESUME_PATH` / `BACKEND_RESUME_PATH` in `.env` to full paths):
- `ai-resume.pdf` (leads with AuditLens + Cuebolt)
- `backend-resume.pdf` (leads with VendorBridge + AssetFlow)

Keep numbers in `config/profile.yaml` and your PDFs in sync. Cards and approval results warn you if the chosen resume PDF is missing on disk.

## 9. Watchlist & policies  [~5 min]
- `config/watchlist.yaml` now includes verified company `domain:` fields for the 10 seed boards and deduplicates one slug per company. Edit/add your dream startups (`ats`, `slug`, `name`, `domain`). Slugs returning 404 warn and skip cleanly.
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
Docker note: if running via `docker compose`, set `JOB_AUTO_DB=/app/data/jobautomation.db` in `.env` (or compose environment) so the container writes inside the mounted `./data` volume.

## 12. When to flip to SEND_MODE=send
Only after a clean week in `SEND_MODE=draft` with low bounce rates. Keep `DAILY_SEND_CAP=10`. `jobauto check-replies` (or automatic pre-follow-up checks) marks `replied` / `bounced` and cancels pending follow-ups automatically.
