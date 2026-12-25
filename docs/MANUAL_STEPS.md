# Manual steps only you can do (I can't create accounts or accept terms for you)

Do these top-to-bottom. `jobauto doctor` re-checks each one. ~30–40 minutes total.

## 1. Gemini free-tier key (drafting)  [~2 min]
1. Go to https://aistudio.google.com/apikey → **Create API key** → copy it.
2. Open `.env`, set `GEMINI_API_KEY=AIza...`.
3. Check which free model is currently best for you at https://aistudio.google.com → **Rate limits** (or try the model in AI Studio chat). As of writing, `gemini-2.5-flash` is a solid free choice and is the default; if AI Studio shows a newer free Flash (e.g. a Gemini 3 Flash line), paste its exact model ID into `GEMINI_MODEL`.
4. Verify: `jobauto doctor --ping`

## 2. Hunter.io free key (email verification — required for actual sending)  [~2 min]
1. Sign up at https://hunter.io (free, no card) → dashboard → **API** → copy your key.
2. `.env`: `HUNTER_API_KEY=...`
3. Free quota: 50 requests/month, renewed monthly. This app hard-caps itself (`HUNTER_MONTHLY_CAP=50`, `HUNTER_VERIFY_MONTHLY_CAP=40`) and counts usage in `jobauto stats`. Finder = 1 credit when found, verifier = 0.5 (counted as 1 conservatively).
4. Leave `HUNTER_DOMAIN_SEARCH=0` — it costs 1 credit per address; pattern-guess + verify is cheaper.

## 3. (Optional) Himalayas remote-internship feed  [~1 min]
Free key at https://himalayas.app → set `HIMALAYAS_API_KEY=...`. Without it, that one source is skipped; everything else works.

## 4. (Optional) Jina Reader for cleaner site text  [~1 min]
Free key at https://jina.ai → `JINA_API_KEY=...`. Keyless reader works at low rate; a key raises it.

## 5. (Optional) Prospeo as second verifier  [~2 min]
Free 100 credits/mo at https://prospeo.io → `PROSPEO_API_KEY=...`. The adapter is marked experimental; check their current docs for the verifier endpoint and set `PROSPEO_VERIFY_URL` if it differs.

## 6. Telegram approval bot (your "verify by me" gate on your phone)  [~5 min]
1. In Telegram, message **@BotFather** → `/newbot` → pick a name/username → copy the bot token → `.env`: `TELEGRAM_BOT_TOKEN=...`
2. Send **any message** to your new bot (e.g. "hi").
3. Get your chat id: open `https://api.telegram.org/bot<YOUR_TOKEN>/getUpdates` in a browser → find `"chat":{"id":123456789,...}` → `.env`: `TELEGRAM_CHAT_ID=123456789`
4. Verify: `jobauto doctor --ping`

## 7. Gmail OAuth (so approved mails go out / land in Drafts)  [~8 min]
1. https://console.cloud.google.com → create project (e.g. "jobauto") → **APIs & Services → Library** → enable **Gmail API**.
2. **OAuth consent screen** → External → fill app name/email; **Test users** → add your own Gmail → Save. Scopes: skip (the app requests only gmail.send, gmail.compose, gmail.readonly at sign-in).
3. **Credentials → Create Credentials → OAuth client ID → Desktop app** → **Download JSON** → save as `~/.config/jobautomation/client_secret.json` (or set `GMAIL_CLIENT_SECRET`).
4. Run `jobauto gmail-auth` → browser opens → sign in → allow → token saved to `~/.config/jobautomation/token.json` (chmod 600).
5. In **draft mode** (default), approving a card creates a Gmail *draft* you review and send yourself — zero risk.
   To actually send on tap: `.env` → `SEND_MODE=send`. Sending still requires a verified address (valid/accept_all). Rate: ≤ `DAILY_SEND_CAP` (10)/day with randomized spacing.

## 8. Resumes  [~1 min]
Copy your two PDFs into `./resumes/`:
- `ai-resume.pdf` (leads with AuditLens + Cuebolt)
- `backend-resume.pdf` (leads with VendorBridge + AssetFlow)

The email metrics in `config/profile.yaml` match your Dec-25 numbers (VendorBridge 692 checks, AssetFlow 451 checks / 12-job CI / 14s restore). If you regenerate resumes with new numbers, update `config/profile.yaml` too so the email matches the PDF.

## 9. Watchlist (your dream startups)  [~10 min]
`config/watchlist.yaml` ships with 10 popular public ATS boards — some slugs may be stale (404s are skipped with a warning; nothing crashes).
1. For each dream startup, open their careers page and find the board URL:
   - `boards.greenhouse.io/<slug>` → `ats: greenhouse, slug: <slug>`
   - `jobs.lever.co/<slug>` → `ats: lever, slug: <slug>`
   - `jobs.ashbyhq.com/<slug>` → `ats: ashby, slug: <slug>`
2. Add them under `watchlist:`. While browsing Wellfound for internships, paste interesting posts into the bot flow instead (§10) — don't scrape Wellfound with a logged-in session.

## 10. LinkedIn / Wellfound lane (your "recent genuine posts" ask)
- Genuine post found? → `jobauto add-url "<post url>" --posted-date 2026-12-24`
- LinkedIn blocks anonymous fetch (usually does)? → copy the post text → `pbpaste | jobauto add-text` (or save to a file and pass `--file`).
- Hard requirements enforced in this lane: post is recent (`MAX_POST_AGE_DAYS`, default 45), genuine (Gemini classifier + heuristics), **remote**, **mentions pay/stipend** (`PASTE_REQUIRE_STIPEND=1`), and **contains an email** (`PASTE_REQUIRE_EMAIL=1`). Unpaid/volunteer posts are rejected outright. Relax via `.env` if you want.
- You always approve the draft before it goes anywhere.

## 11. Scheduling the daily run  [~2 min]
```cron
0 9 * * * cd /path/to/jobautomation && ./.venv/bin/jobauto run >> data/run.log 2>&1
30 9 * * * cd /path/to/jobautomation && ./.venv/bin/jobauto followups >> data/followups.log 2>&1
```
or Docker: `docker compose run --rm jobauto run` (compose mounts `./data` for SQLite and `./resumes` read-only).

## 12. When to flip to SEND_MODE=send
Only after you've watched it behave for a week in draft mode and your bounce rate is clean. Keep `DAILY_SEND_CAP=10`. If a reply lands, the sequence auto-stops (`jobauto check-replies`).
