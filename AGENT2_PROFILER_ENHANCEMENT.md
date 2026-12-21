# Agent 2: Business Profiler, enhancement plan

The profiler (`src/agents/profiler/`) turns a client's website and/or description into a `CompanyProfile`:

```
website -> ScraplingWebsiteScraper (scraper.py): up to 12 pages, 7,000 characters each
        -> ProfileExtractor (extractor.py): one LLM call with all pages + the JSON schema -> CompanyProfileDraft
        -> CompanyProfilerAgent (agent.py): asks the client for missing fields, then CompanyProfile
```

This plan covers two areas: **A. the data the scraper collects** and **B. the LLM extraction**. The findings come from
reading the code and from running the scraper on four real sites (Elsewedy Electric, Almarai, Nile Code, Kuwait
Finance House). The LLM step was reviewed from the code only (no OpenRouter key on the test machine).

## A. Quality of the data the scraper collects

### A1. Repeated navigation fills half of the text

**Found:** on elsewedyelectric.com about 41,000 of the 74,000 characters collected were the same menu, footer and
contact lines repeated on every page. The first 400 characters of the home page are all menu items. Because each page is
cut at 7,000 characters, 5 of the 12 pages were cut before their own content.

**Change:**
- Drop `nav`, `header`, `footer`, `aside`, `form` and cookie banners before taking the text
  (`get_all_text(ignore_tags=...)`).
- After all pages are fetched, remove lines that appear on more than half of the pages, but keep them once in a
  "site-wide" document (it holds the phone, email and address).
- Take the 7,000 characters from the cleaned text, so the limit is spent on each page's own content.

**Measure:** share of repeated text (target: under 10%) and pages cut at the limit.

### A2. Pages are visited in the order they are found, not by importance

**Found:** the queue is first-in, first-out; links are ranked only inside the page that contains them. On kfh.com all
12 pages were personal-banking pages (currency rates, a Quran app, ATM guides); no corporate or business page was
reached. The keyword "services" gave all of them a positive score.

**Change:**
- One priority queue for the whole site (`heapq`), so the best page found so far is always fetched next.
- Read `sitemap.xml` first when it exists (it does on elsewedyelectric.com) and rank all its URLs before fetching.
- Score paths by type: about / products / solutions / industries / clients first; contact once; generic pages
  (tools, calculators, rates, downloads) last.
- Recognise B2B sections ("corporate", "business", "wholesale", "B2B", "الشركات", "قطاع الأعمال") and prefer them
  over "personal" / "individuals" / "أفراد".

**Measure:** for each test site, how many of the 12 pages are about products, services, industries served or the
company (a person marks them once).

### A3. Structured data on the page is not read

**Found:** elsewedyelectric.com has a JSON-LD block and `og:description`; the scraper reads only
`meta name="description"`.

**Change:** reuse the collector's extractor (`jusoor_harness/harness/collector/structured.py`): schema.org
`Organization` / `LocalBusiness` (name, address, phone, email, sameAs), `og:site_name`, `og:description`. Put the
result at the top of the source documents as a short "structured data" document, with its URL as evidence. It is
exact, cheap and often holds the official name and country.

### A4. The same content in two languages

**Found:** on almarai.com the home page was read twice (`/` and `/ar`), and the rest of the site was read in Arabic only.

**Change:** detect language versions (`hreflang`, `/ar/`, `/en/` paths). Crawl one main language (English when it
exists, since agent 3 searches mostly English categories), and add at most 2 pages of the other language for the Arabic
name and Arabic terms. Treat `/` and `/en` as the same page.

### A5. Pages about people

**Found:** on almarai.com 2 of the 12 pages were `board-of-directors` and `senior-management` (names and roles of
people). They add nothing to a company profile and are personal data.

**Change:** add `board`, `management`, `leadership`, `team`, `our-people`, `founder`, `مجلس الإدارة`, `الإدارة التنفيذية`,
`فريق العمل` to `KeywordsEnums.EXCLUDED_KEYWORDS`.

### A6. Request pace

**Found:** `request_delay` is 0.4 seconds; the project rule is at least 2 seconds per site.

**Change:** default `request_delay = 2.0`. The 12 pages then take about 25 to 45 seconds, which is acceptable for a
one-off client profile.

### A7. Sites built with JavaScript

**Found:** the scraper reads the HTML as served. A site that builds its content in the browser returns almost no
text, and nothing tells the client why the profile is weak.

**Change:** when the home page has less than about 300 characters of text but many `<script>` tags, add a clear
warning ("the website needs JavaScript; please add a short description") and ask for a description instead of
continuing with an empty page.

## B. Extraction with the LLM

### B1. No retry and no fallback

**Found:** `extract()` makes one call and runs `CompanyProfileDraft.model_validate_json(content)`. If the model returns
invalid or partial JSON, the exception stops the whole run. The identifier, by contrast, retries and falls back to
deterministic scores.

**Change:**
- Retry once with the validation error sent back to the model ("your JSON failed: <error>; return the corrected
  object").
- Strip `<think>` blocks and code fences before parsing (the collector's agent already does this).
- If it still fails, fall back to the offline extractor (`workflow/run_workflow.py: OfflineProfileExtractor`) and mark
  the profile with a warning, instead of failing.

### B2. A model chosen at random

**Found:** the default model is `openrouter/free`, which routes to any free model, so two runs on the same client can
give different profiles. Not every free model supports `response_format: json_object`.

**Change:** a fixed default model, named in `.env.example` (`PROFILE_MODEL`), tested once on the four test clients.
Keep `json_object` only for models that support it; otherwise rely on B1's parsing and retry.

### B3. Evidence is not checked

**Found:** the prompt says "do not invent source URLs or fabricated quotations", but the code never checks it.

**Change:** after validation, for every `offering.evidence`:
- `source_url` must be one of the fetched page URLs or a `user_input://` source; otherwise the evidence is removed.
- `snippet` must be found in that source's text (after normalising spaces and case); otherwise it is removed.
- An offering left with no evidence is kept but listed in `gaps` as "not supported by the sources".

The same check is applied to `stated_customers` and `geography_served`: a value with no supporting text moves to `gaps`.

### B4. The request is large

**Found:** the payload can reach about 84,000 characters (12 pages x 7,000) plus the full JSON schema, and much of it
is the repeated navigation from A1. This is heavy for free models and can be cut by their context limits.

**Change:**
- A1 removes most of the repetition.
- Send a short field list with types instead of the full `model_json_schema()` output.
- Order the documents by value (structured data, about, products, industries, contact) so that, if the model reads only
  the start, it reads the best part.

**Measure:** characters sent per client before and after.

### B5. Confidence set by the model itself

**Found:** `confidence` is whatever the model writes.

**Change:** compute it in code from the evidence: share of required fields with checked evidence (B3), number of
useful pages fetched, and whether the client's own text agrees with the website. Keep the model's value only as one
input.

## Order of work

1. A5 and A6 (personal pages and pace): small changes, project rules.
2. A1 and A2 (clean text, priority queue + sitemap): the biggest gain in quality.
3. B1 and B3 (retry/fallback and evidence check): no more failed runs and no invented evidence.
4. A3, B4 (structured data, smaller payload), then B2 (fixed model) once a key is available.
5. A4, A7 and B5.

## How to measure

The same four test clients used in `tests/test_workflow.py` plus the four sites above, with and without an LLM:

- share of repeated text and pages cut (A1);
- useful pages out of 12 (A2);
- profile fields filled, and fields with checked evidence (B3);
- runs that fail (target 0) and seconds per client;
- the identifier's precision@20 on the resulting profiles, since a better profile should give better leads.
