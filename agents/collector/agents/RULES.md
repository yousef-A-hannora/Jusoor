# Jusoor harness rules (apply to every agent and every source)

## Data rules
1. Company data, plus the company's decision makers. Nothing about anyone else.
   Company: name, website, generic emails (info@, sales@ ...), company phone on a public listing.
   Decision makers: owners, founders, executives, directors, department heads, and procurement staff.
   - Only: full name, job title, work email on the company's domain, the phone the company publishes for them,
     a public profile link the company publishes.
   - Only from a page where the company itself names the person, and always with that page's `source_url`.
   - Never: other employees, personal or free-mail addresses, guessed emails, home addresses, private details.
     Never fetch LinkedIn or other people's profiles; the link is stored, not opened.
   - They are stored only in `core.decision_makers`, by `harness/collector/people.py`. Never put a person in a company
     field, a crawl rule (`save_rules`) or a description.
   - A person who asks to be removed: `python -m harness.collector forget-person` deletes them and blocks them for good.
2. News: headline + teaser (max 500 chars) + link only. Never the full article.
3. Every record keeps provenance: `_source`, `_url`, `_snapshot`, `_fetched_via`, `_collected_at`.
4. Raw stays raw: no cleaning, merging or guessing in the collectors. Cleaning happens in the warehouse.

## Fetching rules
5. All web pages go through the Scrapling MCP server (`make_request`; `browser_fetch_once` only for JavaScript pages).
6. Honest mode: our own User-Agent, no fake browser identity, at least 2 s between requests to one site.
7. robots.txt is checked before every page. Disallowed = skipped and reported.
8. Blocked (401/403/429, CAPTCHA, Cloudflare challenge) = stop that source and report it. Never try to bypass.
9. The data budget (default 5000 MB, `JUSOOR_BUDGET_MB`) is a hard stop.

## Truth rules (against hallucination)
10. Write selectors only from HTML you saw with `html` / `show_html`. Never from memory of a site.
11. Report numbers only from tool output (`run`, `verify`, `stats`). Never estimate or round up.
12. Every web source must pass `verify` before it counts. Records that are not found in their saved page are rejected.
13. If something did not work, say so plainly. An empty source with a clear reason is better than invented data.
