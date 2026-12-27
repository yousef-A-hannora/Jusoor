"""One worker: claim a URL (frontier), robots.txt, fetch in honest mode, extract, stage, queue the next URLs.

Page kinds
  home     a site found by discovery: a company's own site (generic extraction) or a directory
           (marked directory_candidate: it needs agent rules and a person's approval, nothing is crawled)
  contact  a contact / about page of a company site (at most 2 per site, plus one team page), merged by domain in the pipeline
  list     a list page of a rule source (sources.yaml / sources.agent.yaml); next pages queued
  detail   a company page of a rule source: fills the fields the card left empty
"""

import asyncio
import time
from urllib.parse import urlencode, urljoin

from harness import config, extract, robots, sources, storage
from harness.collector import fetcher, frontier, people, pipeline, structured
from harness.runner import detail_link, page_params

DISCOVERY_SOURCE = "web_discovery"


def empty(value):
    return value in (None, "", [])


def provenance(record, source, url, sha, page):
    record["_source"] = source
    record["_url"] = url
    record["_snapshot"] = sha
    record["_fetched_via"] = page.get("via", "")
    record["_collected_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    record.setdefault("source_url", url)
    return record


class Worker:
    def __init__(self, name, conn, client, browser, stats, rule_specs):
        self.name = name
        self.conn = conn
        self.client = client
        self.browser = browser
        self.stats = stats
        self.specs = rule_specs
        self.stop = asyncio.Event()

    def count(self, key, n=1):
        self.stats[key] = self.stats.get(key, 0) + n

    async def db(self, fn, *args):
        return await asyncio.to_thread(fn, self.conn, *args)

    async def loop(self):
        while not self.stop.is_set():
            try:
                item = await self.db(frontier.claim, self.browser)
            except Exception as error:                      # a database error must not kill the worker either
                self.db_error(error)
                await asyncio.sleep(5.0)
                continue
            if item is None:
                await asyncio.sleep(1.0)
                continue
            try:
                await self.handle(item)
            except storage.BudgetExceeded as error:
                await self.safe_finish(item, str(error))
                self.count("budget_stop")
                self.stats["budget_full"] = str(error)
                self.stop.set()
            except Exception as error:                      # one page must not kill the worker
                await self.safe_finish(item, repr(error))
                self.count("errors")

    def db_error(self, error):
        self.count("db_errors")
        self.stats["last_db_error"] = repr(error)[:300]
        if self.conn.closed or self.conn.broken:
            from harness.collector import db
            try:
                self.conn = db.connect()
            except Exception:
                pass

    async def safe_finish(self, item, error):
        try:
            await self.db(frontier.finish, item["item_id"], "failed", error[:500])
        except Exception as db_failure:
            self.db_error(db_failure)                       # the page stays "running"; the next run requeues it

    async def handle(self, item):
        site, url = item["site"], item["url"]
        allowed = await asyncio.to_thread(robots.allowed, url)
        if not allowed:
            await self.db(frontier.finish, item["item_id"], "skipped", "robots.txt disallows")
            self.count("robots_disallowed")
            return
        if site["pages_fetched"] <= 1:
            delay = await asyncio.to_thread(robots.crawl_delay, url)
            if delay:
                await self.db(frontier.set_delay, site["site_id"], delay)

        spec = self.specs.get(site.get("source_id") or "") or {}
        page = await fetcher.fetch(self.client, url, browser=self.browser, timeout=spec.get("timeout"))
        self.count("pages_browser" if self.browser else "pages_http")
        if page["blocked"]:
            await self.db(frontier.block_site, site["site_id"], "blocked at " + url + " (status " + str(page["status"]) + ")",
                          fetcher.block_kind(page), url, page.get("status"))
            await self.db(frontier.finish, item["item_id"], "failed", "blocked")
            self.count("sites_blocked")
            return
        if page["error"] or page["status"] != 200 or not page["html"]:
            reason = page["error"] or ("status " + str(page["status"]))
            # our own network was down for a moment (no answer from any server): not the page's fault, try more often
            tries = 10 if "could not resolve host" in str(page["error"]).lower() else 2
            if item["attempts"] < tries and not page["status"] in (404, 410):
                await self.db(frontier.requeue, item["item_id"])     # a slow site often answers later
            else:
                await self.db(frontier.finish, item["item_id"], "failed", reason)
                if item["kind"] == "home":
                    await self.db(frontier.set_site, site["site_id"], "rejected", reason)
            self.count("page_errors")
            return
        if not self.browser and fetcher.needs_js(page["html"]):
            await self.db(frontier.set_needs_browser, site["site_id"])
            await self.db(frontier.requeue, item["item_id"])
            self.count("needs_browser")
            return

        handler = {"home": self.on_home, "contact": self.on_contact, "list": self.on_list, "detail": self.on_detail}
        await handler[item["kind"]](item, site, url, page, spec)
        await self.db(frontier.finish, item["item_id"], "done")

    # ---------- company sites ----------
    async def on_home(self, item, site, url, page, spec):
        html = page["html"]
        if structured.looks_like_directory(html, url):
            await self.db(frontier.set_site, site["site_id"], "directory_candidate",
                          "many companies on one page: needs agent rules (agents/site_setup.md) and approval")
            await asyncio.to_thread(self.conn.execute, "UPDATE crawl.sites SET kind = 'directory' WHERE site_id = %s",
                                    (site["site_id"],))
            self.count("directories_found")
            return
        record = structured.extract_company(html, page.get("url") or url)
        if empty(record.get("company_name")):
            await self.db(frontier.set_site, site["site_id"], "rejected", "no company name on the home page")
            return
        sha = await asyncio.to_thread(storage.save_snapshot, DISCOVERY_SOURCE, url, html)
        record["_country_hint"] = site.get("country")
        record["source_record_id"] = site["domain"]
        if site.get("category") and empty(record.get("industry")):
            record["_category_hint"] = site["category"]   # the search category: kept apart, not a page value
        record["decision_makers"] = people.extract(html, page.get("url") or url)
        await self.db(pipeline.stage, DISCOVERY_SOURCE, site["site_id"], provenance(record, DISCOVERY_SOURCE, url, sha, page))
        self.count("records_staged")
        self.count("companies_found")
        links = structured.contact_links(html, url)
        links += [x for x in structured.contact_links(html, url, 1, structured.TEAM_WORDS) if x not in links]
        for link in links:
            await self.db(frontier.enqueue, site["site_id"], link, "contact", 1,
                          {"company_name": record["company_name"], "website": record.get("website")})

    async def on_contact(self, item, site, url, page, spec):
        meta = item.get("meta") or {}
        found = structured.extract_company(page["html"], url)
        record = {k: v for k, v in found.items() if k in ("phone", "email", "address", "city", "lat", "lon", "description")}
        team = people.extract(page["html"], page.get("url") or url)
        if team:
            record["decision_makers"] = team
        if not record:
            return
        record["company_name"] = meta.get("company_name")
        record["website"] = meta.get("website")
        record["_country_hint"] = site.get("country")
        record["source_record_id"] = site["domain"]
        record["_method"] = found.get("_method")
        sha = await asyncio.to_thread(storage.save_snapshot, DISCOVERY_SOURCE, url, page["html"])
        await self.db(pipeline.stage, DISCOVERY_SOURCE, site["site_id"], provenance(record, DISCOVERY_SOURCE, url, sha, page))
        self.count("records_staged")

    # ---------- rule sources (directories with rules) ----------
    async def on_list(self, item, site, url, page, spec):
        source_id = site["source_id"]
        meta = item.get("meta") or {}
        records = extract.extract(page["html"], url, spec["extract"])
        sha = await asyncio.to_thread(storage.save_snapshot, source_id, url, page["html"])
        trial = sources.trial_only(spec)
        detail = spec.get("detail")
        detail_limit = (detail or {}).get("max_per_page", 1000)
        if trial:
            detail_limit = min(detail_limit, config.AGENT_TRIAL_DETAILS)
        queued = 0
        for record in records:
            for name, value in (meta.get("context") or {}).items():
                record[name] = value
            if empty(record.get("country")) and spec.get("country"):
                record["country"] = spec["country"]
            provenance(record, source_id, url, sha, page)
            link = detail_link(detail, record) if detail else None
            if link and queued < detail_limit:
                if await self.db(frontier.enqueue, site["site_id"], urljoin(url, link), "detail", item["depth"] + 1, record):
                    queued += 1
                    continue
            await self.db(pipeline.stage, source_id, site["site_id"], record)
            self.count("records_staged")
        self.count("list_records", len(records))
        # next page
        pagination = spec.get("pagination") or {}
        number = int(meta.get("page", 0)) + 1
        max_pages = pagination.get("max_pages", 1)
        if trial:
            max_pages = min(max_pages, config.AGENT_MAX_PAGES)
        if records and pagination and number < max_pages:
            base = meta.get("base", url)
            params = page_params(pagination, number)
            next_url = base + ("&" if "?" in base else "?") + urlencode(params) if params else base
            await self.db(frontier.enqueue, site["site_id"], next_url, "list", item["depth"],
                          {"page": number, "base": base, "context": meta.get("context") or {}})

    async def on_detail(self, item, site, url, page, spec):
        source_id = site["source_id"]
        record = dict(item.get("meta") or {})
        found = extract.extract_detail(page["html"], url, spec["detail"]["fields"])
        filled = []
        for name, value in found.items():
            if empty(record.get(name)):
                record[name] = value
                filled.append(name)
        record["_detail_url"] = url
        record["_detail_snapshot"] = await asyncio.to_thread(storage.save_snapshot, source_id, url, page["html"])
        record["_detail_fields"] = filled
        record["source_url"] = url
        await self.db(pipeline.stage, source_id, site["site_id"], record)
        self.count("records_staged")
