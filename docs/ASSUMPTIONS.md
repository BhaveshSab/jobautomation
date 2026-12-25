# Assumptions I made — correct any of these and I'll adjust

## Environment & repo
1. **Your n8n blueprint (the one you pasted) was reimplemented as a local Python CLI instead of n8n.** Reasons: I could build, run and test it here (59 offline tests pass); it has zero server footprint beyond SQLite; you never used n8n; the Gemini-generated workflow JSON lived in a chat download I can't see. Everything in the blueprint survived the port: two lanes, Postgres→**SQLite**, Hunter/Prospeo waterfall, Gemini drafting, Telegram/terminal approval, Gmail sending, Day 4/10 follow-ups, 0–100 scoring, domain+email dedupe, credit caps. **If you want it as an importable n8n workflow instead (or too), say so — the pipeline maps 1:1.**
2. Repo was an empty `# jobautomation` README; I built on branch `arena/da3ffe09-jobautomation` and will push there.
3. This sandbox can only reach GitHub/PyPI, so **live sources were not exercised against the real internet here**; all network is behind fail-soft wrappers and everything testable offline is unit-tested. First `jobauto run` on your machine is the real smoke test — watch `logs` for per-source warnings.
4. Python 3.10+; no GPU; no paid services anywhere.

## Your identity, voice, and assets
5. I used the **Dec-25 metrics** from your Gemini export (VendorBridge 692 checks / 25-model schema, AssetFlow 451 checks / 12-job CI / 14s S3 restore, AuditLens 88.2% / $0.00169 / 0 wrong non-refusals / 153 injection rows, Cuebolt 929ms p95 / 19% faster). Your Drive resume (Dec-23) shows older numbers — **keep `config/profile.yaml` and the attached PDFs in sync.**
6. Emails ask for a **remote Summer 2027 internship** (aligns with your May 2028 graduation at PEC). Your prior remote Kagnus internship is mentioned in backend pitches only.
7. **No ML-claims** (you said don't) — drafter never claims model training/research; it positions you as AI/Backend + agents + RAG/MCP infra.
8. Two resume tracks: `ai` (AuditLens/Cuebolt) and `backend` (VendorBridge/AssetFlow + briefly AuditLens); hardware-fit startups route to `ai` track too with the ESP32/PZEM-004T monitor added as third bullet. Routing lives in `config/profile.yaml` → `routing_rules` — edit freely.
9. Emails sign off "Bhavesh" and link `bhaveshsabnani.tech` + project URL(s); **never the portfolio homepage and project link both for AI track when space is tight** (1–2 links max) — templates reflect this.
10. Naming: CLI is `jobauto`; DB file `./jobautomation.db` (gitignored); config dir `config/`.

## Scope of "check all platforms"
11. **YC**: pulled from `yc-oss.github.io/api/batches/<batch>.json` (free, full batches — ALL YC startups, not just funded headlines). Batch list editable in `config/feeds.yaml`. YC-backed counts as "funded" for scoring (they raised at least the YC deal); recency is unknown from that API so `+25` is applied optimistically — tighten by keeping only recent batches.
12. **Wellfound / AngelList**: there is **no public API** and logged-in scraping risks your account. So Wellfound works as Lane B: you paste a job URL (`jobauto add-url`) or the text (`add-text`). Anonymous fetch is attempted; on block you paste text. Same for **LinkedIn** — plus a zero-auth oEmbed attempt for author/title only. **No cookies, ever.**
13. **HN**: current month's "Who is hiring?" comments (Algolia API) — these literally contain many paid remote internships with raw emails in the text; Show HN used as fresh-launch signal. Both need no key.
14. **Boards**: Remotive (cap 2 req/min — code doesn't hammer), Jobicy, RemoteOK, Arbeitnow (EU), Himalayas (free key; **skipped silently if no key** — add `HIMALAYAS_API_KEY`).
15. **Funding RSS**: TechCrunch (2 feeds), Inc42, Entrackr, YourStory, EU-Startups, Sifted, Tech.eu, Crunchbase News, Product Hunt (AI + DevTools). Funding-regex filtered; startup domain = first outbound non-blocklisted link in article (heuristic — usually right, occasionally the investor/press link — **this is why everything queues for your review**).
16. **ATS watchlist**: Greenhouse / Lever / Ashby public JSON, filtered to remote + intern/entry-level. Seeded slugs are best-effort guesses — 404s warn and skip; replace with your verified dream-startup slugs.
17. **What I did NOT add:** Crunchbase API (paid), LinkedIn Talent APIs (paid/partner), Wellfound API (doesn't exist), Twitter/X (API paid, weak signal), Discord servers (manual). Global coverage comes from the above being worldwide feeds.

## Filtering & scoring
18. **Unpaid/volunteer/no-stipend ⇒ hard reject** (`REJECT_UNPAID=1`), always.
19. **Remote required** for job-like sources (boards/ATS/HN-hiring/paste lanes). **Funding/launch cold outreach (RSS/Show HN/YC) is NOT required to state remote** — the email *pitches* a remote internship. If you want even that blocked, tell me.
20. **Stipend handling**: paste lane (your curated picks) requires an explicit pay/stipend mention (`PASTE_REQUIRE_STIPEND=1`) and an email in the post (`PASTE_REQUIRE_EMAIL=1`). Job boards/ATS rarely state pay — I reject **explicit** unpaid but do **not** reject merely-silent-on-pay (would kill ~everything); salary keywords, when present, feed scoring (+stipend signal). Tighten with `PASTE_REQUIRE_STIPEND`/custom rules if you disagree.
21. Genuine-post filter: Gemini classifier (`is_genuine_job_post`, unpaid/stipend/remote/confidence) + heuristic fallback (length, link count, hiring language). Confidence isn't currently thresholded — classifier's boolean governs.
22. Scoring 0–100: remote +30 · fresh funding/launch (≤30d) +25 (stale +10) · stack match +25 · founder/CTO/Head-Eng contact +20 (personal mailbox +10) · internship wording +5; cap 100; **draft only ≥ `SCORE_THRESHOLD` (70)**. A pre-score gate (threshold − 20) skips enrichment before spending any Hunter/fetch credits.
23. Stack keywords: NestJS, Node, TS/JS, React/Next, PostgreSQL/Prisma, Redis, FastAPI, Python, Go/Rust, RAG/MCP/LLM/agents/LangChain, Docker/K8s, n8n, vector/pgvector, Supabase, AWS/GCP. Edit `STACK_KEYWORDS` in `textutil.py`.
24. Fresh = pub date ≤ 30 days. Sources without dates (YC) are treated as fresh.

## Email verification (your "verify before sending" rule)
25. Chain: syntax → disposable-domain blocklist → **Hunter verifier (0.5 credit, ledger-capped)** or Prospeo (optional) → **MX/A DNS lookup** → optional `SMTP_PROBE=1` (off by default; port 25 is blocked on most Indian residential ISPs and yields inconclusive results; also risks sender-IP reputation).
26. **Send gate is strict**: only `valid` or `accept_all` may send when `SEND_MODE=send`. `mx_ok` (syntax+DNS pass, unverified mailbox) **cannot** send unless you explicitly set `ALLOW_MX_ONLY_SEND=1`. Drafts (default `SEND_MODE=draft`) are never gated.
27. Hunter ledger counts verifies as 1 credit though they cost 0.5 — deliberately conservative so you never blow the 50/mo free tier.
28. Pattern-guessed addresses (first@, first.last@…) are always verified before use; catch-all domains are flagged `accept_all` (deliverable-ish, not guaranteed) — you'll see it on the card.

## Sending & approval
29. **Default is `SEND_MODE=draft`** — approving saves a Gmail draft; you hit send in Gmail. Flip to `send` only after a clean week. Caps: 10 drafts/day, 10 sends/day, randomized 45–65s spacing on real sends. Weekends included; no time-window logic (personal use, you run it when you want).
30. Human gate is unavoidable by design: Telegram inline buttons or terminal. No silent sends; follow-ups included. No "send all" button exists.
31. Gmail scopes: send + compose + readonly. **Not** modify/delete. Token stored chmod 600.
32. Cold-mail hygiene per your own Gemini chat conclusions: no Resend/SES (AUP/suspension), Gmail API only, plain text, minimal links, no tracking pixels, 10–20/day max. If volume grows, use a secondary outreach domain with SPF/DKIM/DMARC p=none — **not set up yet**; do this before >20/day.
33. Day-4 (2-line bump, different project angle) and Day-10 (close-the-loop) follow-ups are queued only for `sent` leads with no detected reply; both wait for your approval; reply detection via Gmail `from:(them) after:<sent date>`. If the token is missing, follow-up queueing proceeds but reply auto-cancel silently can't run either — `jobauto check-replies` is the manual fallback.

## Data & privacy
34. Everything stays local: SQLite `jobautomation.db`, resumes in `./resumes/` (gitignored), secrets in `.env` (gitignored). **Your profile (name, college, GPA, projects, certs) is committed in `config/profile.yaml`** — the repo is public. If that's uncomfortable, make the repo private (`gh repo edit BhaveshSab/jobautomation --visibility private`) — say the word and I'll do it.
35. ATS leads carry a job URL but no company domain (ATS JSON doesn't expose it reliably); I **do not guess domains** from slugs (would fabricate). Those leads need `jobauto set-email <id> you@found.com` by you, or they fail with `no_email_found` — expected, not a bug.
36. Wrong-domain risk from article-domain extraction (fig. 15) is unavoidable without paid data; mitigated by your review step.
37. Product Hunt category feed URLs and Entrackr's RSS path are best-guess public endpoints (`/rss`); if a feed 404s, delete it from `config/feeds.yaml`. Listed feeds worked as of late 2026 per your Dec-25 Gemini export; unverified from here.
38. Gemini free tier may train on prompts per Google's terms at some tiers; your outreach content is already public-resume-level. Don't paste anything personal beyond it.
39. `jobauto doctor --ping` makes real API calls (Gemini, Telegram). Plain `doctor` is offline.
40. Tests mock the network completely; they verify logic, parsers, gates, caps — not live deliverability. Your first real `jobauto run` is the true test; I could not do it from this sandbox.

## Not done / deliberately excluded
41. No LinkedIn auto-comment/DM (ban risk), no email open-tracking, no CRM kanban (SQLite + `jobauto list` is your CRM), no auto-resume-tailoring per job (single best track chosen), no A/B testing of subject lines (yet), no payment/stipend benchmarking.
42. `SENDING to unverified-but-MX-OK emails` is possible only via explicit `ALLOW_MX_ONLY_SEND=1` — your call; I left it off.
43. The Gemini export's n8n `startup-outreach-workflow.json` itself is **not** reproduced; only its logic. If you're attached to n8n, I can generate an equivalent importable workflow JSON next.
