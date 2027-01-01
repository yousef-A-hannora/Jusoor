# Jusoor: fixes the existing system needs

Checked on 2026-12-31 against commit `4df5878`, then against the live server (`5474191`, read only).
This list covers what exists and is broken, unsafe or unfinished. New features are not in it.

**Status:** 1 to 7 are fixed on the branch `fix/p0-launch-blockers`, with tests (`tests/test_launch_blockers.py`). For 17 the
causes in the code are fixed; the service still has to be started. **Nothing is live yet.**

**What the live server showed**

- The website is already public over HTTPS, so 1 to 7 are urgent. `deploy/server/README.md` still says only SSH is open.
- Its proxy (Caddy) blocks `/leads/match`, `/demo` and `/compliance`, and `COMPLIANCE_API_KEY` is set. So 2 and 4 could not be used from outside.
- 10 accounts, 0 plans: all of them are without limits (1).
- 0 buying signals, 0 checks: the signal collector was never started (17).
- The `odoo` service has been stopped for 3 days, so leads are not sent and won/lost is not read. Not known if on purpose.

**How each item was checked**

- **Run**: I ran the project's own function and saw the result.
- **Code**: I read the code that causes it.
- **Measured**: from [`live-test-report-2026-12-28.md`](live-test-report-2026-12-28.md).
- **Plan**: from [`2026-12-29-data-trust-plan.md`](superpowers/plans/2026-12-29-data-trust-plan.md); I confirmed the code part only.

Items 8 to 28 were not checked again on the server, except 17 and 22.

**Effort** (an estimate, not a measurement): S = up to a day or two, M = several days, L = more than a week.

**Priority**

| Level | Meaning |
|---|---|
| P0 | Before the website is open to the public |
| P1 | Before paying clients: wrong results, or cost and load that grow with users |
| P2 | Soon after |

## Summary

| # | Fix | Priority | Effort | Status |
|---|---|---|---|---|
| 1 | New accounts have no plan and no limits | P0 | S | Fixed on the branch |
| 2 | `/leads/match` skips the plan limits: up to 150 LLM calls per request | P0 | S | Fixed on the branch |
| 3 | Cancelling a finished ticket gives the run back | P0 | S | Fixed on the branch |
| 4 | Any logged-in user can hide a company for everyone | P0 | S | Fixed on the branch |
| 5 | The enricher can be led to internal addresses (SSRF) | P0 | M | Fixed on the branch |
| 6 | Containers run as root and can write the code and `.env` | P0 | M | Fixed on the branch |
| 7 | The visitor's IP can be faked, so rate limits can be skipped | P0 | S | Fixed on the branch |
| 8 | The daily LLM budget can be passed | P1 | S | Open |
| 9 | The scorer makes LLM calls for one lead at a time | P1 | M | Open |
| 10 | The countries a client chooses are thrown away | P1 | S | Open |
| 11 | Arabic country names are not understood | P1 | S | Open |
| 12 | The saved business profile is never used again | P1 | M | Open |
| 13 | Old searches cannot be opened | P1 | S | Open |
| 14 | Competitors take places in the results | P1 | M | Open |
| 15 | WhatsApp button on every phone number | P1 | M | Open |
| 16 | No decision makers in the results | P1 | M | Code done: visible text |
| 17 | No buying signals reach the score, so no lead is hot | P1 | M | Code fixed; start it |
| 18 | A reported wrong number is not really checked again | P1 | M | Open |
| 19 | No connection pool; connections held during LLM calls | P1 | M | Open |
| 20 | The ticket worker's database lock is held during an embedding call | P1 | S | Open |
| 21 | Missing indexes | P1 | S | Open |
| 22 | The signal collector loads all gold and silver companies into memory | P1 | M | Partly: 936 to 380 MB |
| 23 | No monitoring or alerts | P1 | M | Open |
| 24 | CSV phones break in Excel | P2 | S | Open |
| 25 | Client feedback never changes the score weights | P2 | M | Open |
| 26 | The signals add-on is not enforced | P2 | S | Open |
| 27 | Company emails on free-mail domains are dropped | P2 | S | Open |
| 28 | Every deploy restarts the website and rebuilds a constraint | P2 | M | Open |

---

## P0: before opening to the public

### 1. New accounts have no plan and no limits
- **Done:** every account gets `free` when it registers; older accounts get it at their next use. `python -m shared.plans <email> <plan>` changes it. The preset says one country for `free`, but nothing chooses which, so all four are still allowed.
- **Problem:** registering does not create a row in `app.user_plans`, and a user without a row is treated as `unrestricted`. Nothing in the code creates that row. *Code*
- **Where:** `api/auth.py` `register`; `shared/plans.py` `get_plan_status` and `check_quota_and_countries`.
- **Fix:** create a `free` plan in the same transaction as the user. Treat a missing row as `free`, not `unrestricted`. Give existing users a row with one migration.
- **Done when:** a new account's fourth ticket in a month gets 402.

### 2. `/leads/match` skips the plan limits
- **Done:** the endpoint is removed.
- **Problem:** it only asks for a login. With 1,000 leads it sends 1,500 candidates to the LLM, 10 per call: 150 calls. *Run*
- **Where:** `api/routes.py:49`; `agents/identifier/matcher.py` `match`.
- **Fix:** remove the endpoint if the website does not need it (I found no use of it in `web/`). Otherwise count it as a run and cap `total_leads`.
- **Done when:** the endpoint is gone, or a user at the limit gets 402 from it.

### 3. Cancelling a finished ticket gives the run back
- **Done:** a cancelled search counts once it has a profile. Cancelling a finished one stays possible, to stop its follow-up.
- **Problem:** the monthly count leaves out cancelled tickets, and a ticket can be cancelled after it is `done`. Its leads stay readable by ID. A client can read the results, cancel, and run again without end. *Code; not in the audit report*
- **Where:** `shared/plans.py:50`; `shared/tickets.py:88` `cancel`.
- **Fix:** count every ticket that reached `matching`, cancelled or not. Do not allow cancelling a `done` ticket.
- **Done when:** a test that finishes, cancels and reopens still sees the run counted.

### 4. Any logged-in user can hide a company for everyone
- **Done:** only the key works. Without a key nobody can use it.
- **Problem:** when `COMPLIANCE_API_KEY` is not set, `POST /compliance/opt-out` accepts any user's token. The company then disappears from every client's results. *Code. Whether the server has the key: not checked*
- **Where:** `api/tickets.py` `compliance_caller`; `deploy/docker-compose.yml` (the default is empty).
- **Fix:** without the key, refuse the request. Save user requests as `pending` for a person to approve, and record who asked.
- **Done when:** a normal user's token gets 401 or 403, with or without the key.

### 5. The enricher can be led to internal addresses (SSRF)
- **Done:** the enricher, the robots.txt reader and the Odoo client check the connection itself (`shared/safe_http.py`, `harness/public_only.py`). **Correction:** the profiler and the collector's pages were already covered by Scrapling's own check. Still worth doing on the server: turn off IMDSv1 in Oracle.
- **Problem:** the enricher's default engine opens company websites and follows redirects without checking that the address is public. A website can redirect to an address inside the server's network, such as the cloud metadata service. The profiler, scorer and signal collector do check. The profiler looks the name up once to check and again to fetch, so the answer can change in between. *Code*
- **Where:** `agents/enricher/tools/fetcher.py` `_fetch` and `_allowed_by_robots` (`allow_redirects=True`); `agents/profiler/scraper.py` `_safe_get`. I found no address check in `agents/collector/harness/scrapling_mcp.py` either.
- **Fix:** one shared fetch guard for all agents: check every redirect, and connect to the address that was checked. On the server, block `169.254.169.254` for containers. `oracle-llm` needs it, so leave that one out. Turn off the old metadata version (IMDSv1) in Oracle.
- **Done when:** a test site that redirects to `127.0.0.1` and `169.254.169.254` is refused by every agent.

### 6. Containers run as root and can write the code and `.env`
- **Done:** user `app` (10001), the code's folders read only, `.env` not mounted, no extra rights.
- **Problem:** the Dockerfile has no `USER`. Every service mounts the whole repository with write access, including `deploy/.env`. One broken service exposes all keys. *Code*
- **Where:** `deploy/Dockerfile`; `deploy/docker-compose.yml:14`.
- **Fix:** add a normal user, copy the code into the image, or mount it `:ro`. Keep `.env` out of the mount. Give the collector and enricher their own writable folders. Add `cap_drop: [ALL]` and `no-new-privileges`.
- **Done when:** `id` in a container is not root, and writing to `/srv/jusoor` or reading `.env` fails.

### 7. The visitor's IP can be faked
- **Done:** only addresses of the local network count as the proxy; tries are counted in PostgreSQL: 30 per address and 10 wrong passwords per account in 15 minutes. Caddy already replaced the header, so this was not open from outside.
- **Problem:** `FORWARDED_ALLOW_IPS: "*"` makes uvicorn trust any `X-Forwarded-For`. If the proxy passes on what the visitor sent, each request can look like a new visitor, and the login limit (30) does not work. The counters are also in memory, so they reset on restart. *Code. The proxy's settings are not in the repository*
- **Where:** `deploy/docker-compose.yml:76`; `api/tickets.py` `_check_auth_rate_limit`; `api/demo.py`.
- **Fix:** trust only the proxy's address, make the proxy replace the header, and keep the counters in PostgreSQL. Limit by account too.
- **Done when:** 31 logins with 31 different fake headers are stopped.

---

## P1: money

### 8. The daily LLM budget can be passed
- **Problem:** `oracle-llm` reads what was spent, calls Oracle, and records the cost afterwards. Requests at the same moment all see the old amount and all go through. *Code*
- **Where:** `shared/llm_gateway.py` `complete`.
- **Fix:** reserve the highest possible cost first, in one SQL statement that fails above the limit. Correct it after the answer, and release it on an error.
- **Done when:** 50 requests at once near the limit never spend more than it.

The report also said the wrong services get the clients' share. I could not confirm that: `CLIENT_SIDE` matches the service names in `deploy/docker-compose.yml`.

### 9. The scorer makes LLM calls for one lead at a time
- **Problem:** the agent can judge 8 leads per call, but the service gives it one. The scorer uses about 95% of a ticket's tokens; a ticket costs about 2.67 EGP. *Code, Measured*
- **Where:** `agents/scorer/service.py` `score` and `handle`; the batch code is in `agents/scorer/agent.py`.
- **Fix:** first drop clear mismatches with the free rules. Then claim up to 8 `score` jobs of the same ticket together. Finish or retry each job on its own.
- **Done when:** tokens per ticket fall, and the scores of a saved test ticket stay close to today's.

The report calls this P0. I put it at P1, because the cost per ticket is small once fixes 1 to 3 are in.

---

## P1: what the client gets

### 10. The countries a client chooses are thrown away
- **Problem:** `POST /tickets` accepts `countries`, checks them against the plan, and does not save them. The search uses the countries the profiler guessed. *Code*
- **Where:** `api/tickets.py:145`; `shared/tickets.py:39` `create`; `workflow/ticket_worker.py` `match`.
- **Fix:** save them on the ticket and use them as the search countries. Add the choice to the chat page, which has none today.
- **Done when:** a ticket for Kuwait returns only Kuwaiti companies.

### 11. Arabic country names are not understood
- **Problem:** the profiler writes `geography_served` in Arabic by default, but the country list knows only English names. "مصر" and "السعودية" give an empty list. For a user without a plan, an empty list means a search in **all** countries. *Run*
- **Where:** `shared/db/duckdb_repository.py` `COUNTRY_NAME_TO_CODE`; `agents/identifier/search.py` `nearest`.
- **Fix:** add Arabic names and spellings, and let the profiler return country codes. When nothing is understood, use the client's own country or ask.
- **Done when:** "مصر", "المملكة العربية السعودية", "الإمارات" and "الكويت" give the right codes.

### 12. The saved business profile is never used again
- **What exists:** yes, there is a table: `app.profiles` (`shared/db/sql/app.sql:19`).

  | Column | Holds |
  |---|---|
  | `profile_id` | its ID; `app.tickets.profile_id` points to it |
  | `user_id` | the customer |
  | `version` | 1, 2, 3 ... per customer |
  | `profile` | the full profile (JSON): what they sell, buyers, markets |
  | `created_at` | when it was made |

  The ticket worker saves the profile when it is ready, in the same transaction that starts the search (`workflow/ticket_worker.py:90`). *Code*
- **Problem:** it is only read through its own ticket. Every new ticket reads the website and calls the LLM again, even for the same company, and adds one more version. There is no endpoint to get, correct or choose a profile. To fix one wrong detail, the client must describe the company again (`web/profile.html`).
- **Fix:**
  1. Keep the save as it is.
  2. Add `GET /profile` (the newest) and `PUT /profile` (the client's correction, saved as a new version).
  3. Let `POST /tickets` take a `profile_id`: skip the profiler and go straight to `match`. Check that it belongs to the user.
  4. In the website: "use my saved profile" or "update it".
  5. Add a company key, so that one customer can keep profiles of two companies apart.
- **Done when:** a second ticket with the saved profile makes no profiler call, and an edited profile is used by the next search.

### 13. Old searches cannot be opened
- **Problem:** old tickets stay in the database, but the API has no list of them and the website always opens the newest. For the client, a new search makes the old one disappear. *Code*
- **Where:** `api/tickets.py`; `web/app.js` `latestTicket`.
- **Fix:** add `GET /tickets` with pages, a "my searches" page, and the ticket ID in each page's address.
- **Done when:** the client can open the leads of any earlier search.

### 14. Competitors take places in the results
- **Problem:** in the normal mode (with an LLM) the search does not remove competitors. The scorer gives them zero later, but they have already used places among the 100 matches and 50 scored leads. In the test, 4 and 10 of 50 leads got zero (competitors or another kind of business). *Code, Measured*
- **Where:** `workflow/ticket_worker.py` `by_meaning` (`is_wrong`); `api/tickets.py` `show_matches`.
- **Fix:** remove the client's own kind of business and its `excluded_domains` during the search, and fill the empty places with the next companies. Hide leads that turn out to be competitors.
- **Done when:** the first 50 of the two test clients hold no competitor.

### 15. WhatsApp button on every phone number
- **Problem:** the button appears for any number of 7 to 15 digits, so also for landlines and switchboards. *Code*
- **Where:** `web/candidates.html` `whatsappLink`.
- **Fix:** save the number's type (mobile, landline, unknown). Show the button for mobiles, or when the company publishes a WhatsApp link. Call it "confirmed" only with proof.
- **Done when:** a Cairo landline (`+202...`) has no WhatsApp button.

### 16. No decision makers in the results
- **On the server (2026-12-31):** 104 people of 84 companies, none in procurement. In the live test 0 of 100 scored leads had one.
- **Cause:** people were read only from hidden structured data (JSON-LD). Under 3% of saved company pages have it.
- **Done:** the visible text is read too: a name beside a decision-making title, in English and Arabic (`harness/collector/people_text.py`). Privacy rules are the same (RULES.md rule 1). When it is not clear that the person belongs to this company, nothing is stored: clients' opinions, article authors, titles that name another company.
- **Measured** on 14,000 saved pages: 277 more pages with people, next to 378 with structured data. In a sample of 100 sites one of the listed answers was wrong, and it is fixed. This was a check by eye that the names and titles make sense, not against the companies themselves.
- **Limits:** still few pages name anyone, and few people have an email or phone. An invented person on an unfinished site cannot be recognised. The enricher's default engine (`adaptive`) does not collect people yet.
- **To do on the server:** read the pages that are already saved, without visiting the sites. First count, then save:
  `docker compose -f deploy/docker-compose.yml exec collector python -m harness.collector people-from-pages` and the same with `--save`.
- **Done when:** the share of leads with a named person is measured on a new live test.

### 17. No buying signals reach the score
- **On the server:** no signals at all. `analytics.fact_signal`, `signal_checks` and `signal_feed_state` are empty. Of 526 scored leads none is hot; the best has 55.
- **Main cause:** the service `signal-collector` was never started. `deploy.sh` updated only services that already ran, so a new one was never added. *Live*
- **It would have found little even when started** (*Run*, with real news of 2026-12-31):
  - 2 of the 8 news feeds answer 404.
  - News was matched to map entries such as "That", "Riyadh" and "Airport": 19 matches, almost all wrong.
  - Arabic titles from sitemaps stayed encoded (`%D8%B4...`), so Arabic names could not match.
  - All tender, job, exhibition and regulator feeds are off.
- **Fixed on the branch:** every deploy starts the service; the dead feeds are off; titles are decoded; news is matched only with gold companies and with silver ones that have a website.
- **The model is Oracle's `gpt-oss-120b`,** through `oracle-llm`. On the project's 60 test cases: precision 0.97, recall 1.00, for about 0.02 USD. *Run*
- **Result with the fixes:** one day of news (190 items) gave 8 signals, for about 0.02 USD. Example: Abu Auf invests 100 million EGP in 25 new branches. Not all are useful for sales (two are about a bank), and one company looks doubtful.
- **To do:**
  1. After the first deploy, start it once by hand: `docker compose -f deploy/docker-compose.yml up -d signal-collector`. That deploy still runs the old script.
  2. It checks 200 companies and then waits. Read those signals; set `JUSOOR_SIGNALS_APPROVED=1` only when at least 9 of 10 are right.
  3. Open tenders, jobs and exhibitions one at a time, only where robots.txt and the terms allow it. For Etimad, apply for the official API.
  4. Rename "later": it makes good buyers look bad.
- **Done when:** a lead with a real, dated, linked signal scores above 75.

### 18. A reported wrong number is not really checked again
- **Problem:** "wrong number" and "bounced" put the company in the enricher's queue. The default engine only looks for *empty* fields, so a full record is not opened and is marked `enriched` with no next check. The scan for old records (`enqueue_rechecks`) is called only by a test. *Code, Plan*
- **Where:** `agents/enricher/service.py` `make_handler` and `save_state`; `agents/enricher/checker.py:149`.
- **Fix:** give the job a reason. For a re-check, read the website again and compare the reported field; clear it when it cannot be proved. Run the scan every day with a small limit. Hide a reported number until then.
- **Done when:** after a report, the website is read and the number is confirmed, replaced or removed.

---

## P1: load and running

### 19. No connection pool
- **Problem:** every API request opens a new PostgreSQL connection. `/leads/match` keeps its connection for the whole request, LLM calls included. PostgreSQL allows 100 connections for everything. *Code*
- **Where:** `api/tickets.py` `database`; `api/demo.py` `database`; `shared/db/setup.py` `connect`.
- **Fix:** use `psycopg_pool` in the API and give the connection back before any outside call. Add a `statement_timeout`. PgBouncer is only needed when there are several API servers.
- **Done when:** 200 requests at once are served with a fixed, small number of connections.

### 20. The ticket worker's lock is held during an embedding call
- **Problem:** `by_meaning` runs inside `service.db`, which holds the service's only connection, and calls the embedding API there. While that API is slow, the other 3 slots of the process wait. *Code*
- **Where:** `workflow/ticket_worker.py:122`; `agents/identifier/search.py:40`.
- **Fix:** make the vectors first, outside `service.db`, then search with them.
- **Done when:** a slow embedding API does not delay another ticket.

### 21. Missing indexes
- **Problem:** *Code; confirm each with `EXPLAIN` on the real data first*

  | Query | Missing index |
  |---|---|
  | leads of one company (`refresh_leads_for_company`) | `app.ticket_leads (company_id)` |
  | opt-out looks up `lower(domain)`; the index is on `domain` | `core.companies (lower(domain))` |
  | silver search and the demo use `ILIKE` on names, industries and descriptions | `pg_trgm` GIN on the columns used |
  | feedback of a lead | `app.lead_feedback (lead_id)` |

- **Fix:** add them with `CREATE INDEX CONCURRENTLY`, outside the setup transaction.
- **Done when:** `EXPLAIN` shows no full scan of `core.companies` for these.

**HNSW is not a fix for now.** The report calls its removal on deploy critical. The code leaves it out on purpose: exact search is fast at about 33,500 gold companies. Add it near 100,000, and then remove the `DROP INDEX` line in `embeddings.sql`.

### 22. The signal collector loads all companies into memory
- **Problem:** the matcher reads every gold and silver company into Python and builds its indexes again when the copy is 10 minutes old. With all of them it took 936 MB. On the branch silver companies without a website are left out: 380 MB. The server has 16 GB, so it is not urgent. *Run*
- **Where:** `agents/signal_collector/matcher.py:271`; `service.py` `_get_matcher`.
- **Fix:** look names and domains up in PostgreSQL for each news item (with fix 21), or load only companies that can become leads. Set a memory limit for each container.
- **Done when:** memory stays flat when the number of companies doubles.

### 23. No monitoring or alerts
- **Problem:** I found only `/health/live`, logs and SQL tables. Nobody is told when the queue stops, a budget runs out or a backup fails. *Code*
- **Fix:** start small: one script every 5 minutes that checks the oldest waiting job, failed jobs, today's LLM cost, free disk and the last backup, and sends a Telegram message. Put `ticket_id` in every log line. Add Sentry, then Prometheus and Grafana when needed.
- **Done when:** stopping the scorer sends a message within 10 minutes.

---

## P2: soon after

### 24. CSV phones break in Excel
- **Problem:** the phone is written as `+201001234567`. Excel can read it as a number, drop the `+` and show `2.01E+11`. *Run (the file's content); not opened in Excel*
- **Where:** `integrations/csv_file.py`.
- **Fix:** keep the CSV as it is for CRM imports, and add an `.xlsx` download with the phone as text.

### 25. Client feedback never changes the score weights
- **Problem:** won, lost and feedback are saved, and the code that learns from them exists (`WeightCalibrator`). No service runs it, and the scorer always starts with the default weights. *Code*
- **Where:** `agents/scorer/feedback.py`; `agents/scorer/service.py:137`.
- **Fix:** run it on a schedule, save the weights per client with a version, and load them in the scorer. Use them only with enough results and when they do better on results they have not seen.

### 26. The signals add-on is not enforced
- **Problem:** plans have `signals_addon`, but it is only shown and never checked. *Code*
- **Fix:** decide what each plan includes, then check it in the leads answer and the scorer.

### 27. Company emails on free-mail domains are dropped
- **Problem:** every Gmail, Yahoo or similar address is dropped as possibly personal. Some small companies use one as their official address. *Code*
- **Where:** `agents/collector/harness/ingest.py:253`.
- **This is a privacy rule, so decide first.** One option: keep it only when the company publishes it on its own contact page, marked "general mailbox".

### 28. Every deploy restarts the website and rebuilds a constraint
- **Problem:** the deploy restarts all code services, so the website is away for a short time. Setup also drops and adds a check on `app.ticket_leads` each time, which locks the table while the old version is running. *Code*
- **Where:** `deploy/server/deploy.sh` `restart_code`; `shared/db/sql/app.sql`.
- **Fix:** use numbered migrations that run once. Start the new website, check it, then move the proxy to it.

---

## Suggested order

1. **Put the branch live:** 1 to 7, then start the signal collector (17)
2. **Budget:** 8
3. **Quick wins for clients:** 10, 11, 13, 20, 21
4. **Profile and lead quality:** 12, 14, 15, 18
5. **Growth:** 9, 19, 22, 23
6. **Depth:** 16, more signal sources (17), then P2

Write a failing test before each fix, and run the CI tests after it. Repeat the two-client live test after step 4 and compare it with 2026-12-28.

---

## Found while monitoring (2026-12-31)

### 29. The web search returned unrelated pages for days
- **On the server:** from the afternoon of 2026-12-29, 82 to 92 of 100 searches gave nothing useful (before: 7). Brave refuses us; Yahoo sends unrelated pages ("plastic factory Egypt" gave Microsoft help). The collector stored what it found, for example PETA as a plastics company in Kuwait. *Live*
- **Done:** `shared/search_health.py` asks for 10 companies whose website we know. Fewer than 6 found: no agent searches for an hour, and the log says `WEB SEARCH IS BROKEN`. A pass with 10 useless answers in a row also stops, and those queries run again later.
- **Still open:** the search itself. It needs a source that accepts us (an official API). About 14,000 searches a day is probably why Brave refuses.
- **Still open:** [`suspect-companies-2026-12-31.csv`](suspect-companies-2026-12-31.csv) lists what was stored in that time, with a proposed verdict. Nothing was deleted: a person decides.

### 30. What the merge of `observability` broke
- Its CI failed, so it never went live. It would have stopped sign-in, the enricher, the collector and the web search.
- **Done:** the requests of the agents use the code from before again (it already refuses internal addresses, item 5). `/leads/match` is gone again (item 2). Long client texts keep their lines. An LLM answer that is too long is cut, not refused.

### 31. No model call worked without Langfuse keys
- **On the server:** from the deploy of 2026-12-31 22:31 UTC the scorer, profiler, identifier and embedder sent `name` to the standard OpenAI client, which refuses it. At 00:00 UTC 50 leads were scored by the rules only. *Live*
- **Done:** `shared/tracing.py` `trace_call()` adds these arguments only when tracing is on. `tests/test_llm_calls.py` checks every model call in the code.

### 32. The enricher stopped behind companies that waited for the web search
- **On the server:** after its approval on 2027-01-01 it did 374 companies in six minutes and stopped. 126 waited for the broken search, and the planner adds work only when fewer than 100 wait. *Live*
- **Done:** a company whose website was read is finished without the search. Jobs put off until later no longer count as waiting, up to one batch.

### 33. Nobody measured if the results are right
- **Done:** `agents/judge` is a service that reads a random sample every day: 20 new results of the enricher and 20 signals. The model is Oracle's `llama-3.3-70b`, not the one that made them. It only reports: `python -m agents.judge report`.
- Three results that are known to be wrong are mixed into each sample. When the judge misses two of them, its numbers of that day are `untrusted`. Less than 90% right is `low`.
- **Measured** on 70 real results ([`judge-check-2027-01-01.csv`](judge-check-2027-01-01.csv)): it agreed with Claude's labels in all clear cases but one. One sentence of the prompt was changed after the first run on the same results. A person still has to fill `your_label`.
- **Cost:** about 0.02 USD a day.
- **Still open:** the collector and the scorer, and alerts.

### 34. Leads were scored before anybody asked for them
- **On the server:** every new gold company was added to all old searches that fit: 24,448 leads waited for a score on 2027-01-01, for three clients. *Live*
- **Done:** a search gives 20 companies, "more" the next 20, never one the client got before. They are scored at once and shown one by one over a WebSocket. The quota counts leads: 200 for a new client, once.

### 35. What the merge of `observability` (#8) broke
- Its CI failed, so it never went live. The compose files had the same keys twice, and `/leads/match` was back without its imports, so the API could not start.
- **Done:** both repaired. Monitoring is off until somebody starts it (`docker compose --profile monitoring up -d`). `/metrics` does not answer requests from the internet.

### 36. Every deploy left 2.5 GB on the disk
- **On the server:** 16 GB of Docker build cache on 2027-01-01, and the disk 64% full. A full disk stops the database. *Live*
- **Done:** `deploy.sh` keeps the newest 5 GB. It works from the deploy after the one that brings it.

### 37. The daily limit stopped the 24/7 agents every evening
- **On the server:** on 2027-01-01 the enricher used its part of the 7 USD by 19:15 UTC and waited for the next day.
- **Done:** no daily limit. The agents on the data have 150 USD in all (`LLM_DATA_USD`), everybody together 200 (`LLM_TOTAL_USD`), so at least 50 are left for the clients' side. The admin dashboard shows both.
- The free leads of a client and the size of a batch are settings of the admin dashboard (`shared/settings.py`).
- **Still open:** `LLM_LAST_DAY` is not set: the day the free credit ends is not known yet.

### 38. One slow answer took the LLM away from the enricher for five minutes
- **On the server:** after 30 seconds without an answer the enricher asked nothing for 300 seconds, twice in 20 minutes on 2027-01-01. Meanwhile companies were put off with "the LLM's limit is reached", or finished without the LLM. *Live*
- **Done:** it waits 90 seconds, like the gateway. A slow answer puts off one company; three in a row still stop the calls for five minutes. The log says it.
