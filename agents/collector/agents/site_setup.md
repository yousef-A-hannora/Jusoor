# Playbook: set up (or repair) a company directory as a source

For ANY agent and ANY model: Claude Code (Haiku subagent `jusoor-site-builder`), Devin, Antigravity,
Codex, or the open-model loop (`python -m harness.cli agent scraper`). Read `agents/RULES.md` first.

You only WRITE RULES. You never type company data, and you never edit files: the harness collects with
your rules, checks every value against the saved page, and a person approves before the full run.

## Your tools
Same names everywhere: MCP server `jusoor` (`python -m harness.server`), or the CLI for agents without MCP:
`python -m harness.cli tool <name> --args '<json>'` (run from `agents/collector/`, `PYTHONPATH=.`).

| Tool | What it does |
|---|---|
| `inspect_url(url)` | fetch one page (robots.txt checked, block detected), save it, return snapshot id + outline |
| `show_html(snapshot, css, snapshot_source)` | the REAL HTML of a saved page. Write selectors only from this |
| `test_extract(snapshot, url, rules_json)` | try list-page rules on a saved page |
| `test_detail(snapshot, url, fields_json)` | try company-page rules on a saved page |
| `save_rules(source_id, extract_json, urls_json, pagination_json, detail_json, contract, country, dedupe_key, title, signal, fetch)` | the ONLY way to change a source |
| `run_source(source_id)` | collect. Before approval: trial pages only (5 list pages, 10 company pages each) |
| `verify_source(source_id)` | checks every value against its saved pages |
| `field_coverage(source_id)` | how full each company field is + hints where a missing field may be |
| `read_rejected(source_id)` | rejected records with the reason |
| `source_health(source_id)` | last run vs the approved baseline; `needs_repair` when the site changed |
| `show_source`, `source_stats`, `list_sources`, `budget` | look-ups |

## Company fields (use exactly these names)
`company_name` (required), `country`, `city`, `address`, `lat`, `lon`, `industry`, `cr_or_700_number`,
`trade_license_no`, `website`, `domain`, `email`, `phone`, `company_stage`, `head_count`, `description`,
`source_record_id` (the site's own id for the company, if shown). `source_url` is set by the harness.
Plus one helper field for the company-page link (e.g. `detail_url`), named in `detail.link_field`.
Company fields only: never put a person's name, email or mobile in a rule. Decision makers are collected by code
from the companies' own sites (RULES.md rule 1), not by crawl rules.

## New site
1. `inspect_url` on the first list page.
   `blocked: true` or `robots_allowed: false` -> STOP and report. Never retry to get around it.
   Empty page that should have a list -> the site needs JavaScript: use `fetch: "browser"` in save_rules.
2. `show_html(snapshot, css="<one repeated card>")`. Find the card, the name, and the link to the company page.
3. `test_extract` with list rules until `count` matches the cards on the page and the fields hold the right values:
   `{"mode":"selectors","item_selector":"div.card","fields":{"company_name":"h3::text","city":".city::text",
   "detail_url":{"css":"a::attr(href)","absolute":true}},"required":["company_name"]}`
4. `inspect_url` on ONE company page (a `detail_url` from step 3). `show_html` on it. Find phone, email,
   website, category, description, address. `test_detail` with `{"phone": {"css":"a[href^='tel:']::attr(href)",
   "regex":"tel:(.+)"}, "industry": ".category::text", ...}` until the values are right.
   No link to a company page in the list, only an id, and the details load by script (the page says
   "loading" and a script calls a URL with the id)? Find that URL in the page's `<script>`, `inspect_url` it once,
   and use `"url_template": "https://site/path/{source_record_id}"` in place of `link_field`.
5. Find the pagination (next-page link or `?page=` in the URL) and the list of start URLs (cities, categories).
6. `save_rules` with `contract: "company"`, `country` (EG, SA, AE, KW ...), `dedupe_key` (the detail_url
   or the site's id), `detail_json: {"link_field":"detail_url","fields":{...}}`, title and signal.
7. `run_source`, then `verify_source`. Rejected records -> `read_rejected`, fix the rules, save, run again.
   Pages that time out are retried once by the harness. A site that often hangs: save_rules with `timeout`
   (e.g. 10 seconds). A run with no new companies on page 1 (already collected): `run_source` with `start_page`.
8. `field_coverage`. For each field under 50% that has a hint: `show_html(hint.snapshot, snapshot_source=
   hint.snapshot_source, css=...)` to see it, add a selector, `test_detail`, save, trial run again.
   Stop when coverage stops rising. A field the site does not show stays empty: never fill it in.
9. Report (below). A person reviews and runs `python -m harness.cli approve <source_id>`.

## Repair (source_health says needs_repair)
`source_health` (what broke) -> `read_rejected` -> `inspect_url` on the list page and one company page ->
`show_html` -> fix only what changed -> `test_extract` / `test_detail` -> `save_rules` -> trial run ->
`verify_source` + `field_coverage` -> report. A person approves again.

## Report (copy every number from a tool result)
Source id, start URLs, the rules you saved, trial run numbers (pages, records, company pages), verify
numbers, field coverage per field, fields the site does not show, problems (blocked pages, robots, errors).
