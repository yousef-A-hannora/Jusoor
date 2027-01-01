"""Connects the adaptive pipeline (search, identity, extraction) to the service: the same evidence search, but through the
project's one queue, one pace per website and one writer.

The pipeline runs in a thread. Its searches and page visits wait for the shared turn in the database, a site the collector
knows as blocked is never opened, and the result goes back to service.py, which stages it for a person's approval and the
collector's pipeline. Nothing here writes to core.companies.

Facebook pages stay off: that tool reads them without looking at robots.txt, which agents/collector/agents/RULES.md forbids."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from agents.enricher.adaptive import AdaptivePipeline
from agents.enricher.config import get_enricher_settings
from agents.enricher.enricher import Found, site_turn
from agents.enricher.extractor import LLMFieldExtractor
from agents.enricher.tools.fetcher import FetchedPage, PoliteFetcher
from agents.enricher.tools.normalize import normalize_domain
from agents.enricher.tools.search import SearchResponse, SearxngSearchTool, SqliteQueryCache
from agents.enricher.tools.social import FacebookLookupTool
from agents.enricher.tools.writer import DryRunWriter
from shared import search_health
from shared.schemas.enrichment_schemas import ENRICHABLE_FIELDS, EnrichmentJob
from shared.service import Later

STATUS = {"enriched": "enriched", "partial": "partial", "not_found": "not_found", "ambiguous": "ambiguous"}


class SharedFetcher(PoliteFetcher):
    """Waits for the site's turn in crawl.sites, so the collector and the enricher together keep its pace."""

    def __init__(self, turn, blocked, **options):
        super().__init__(**options)
        self.turn, self.blocked = turn, blocked

    def _fetch(self, domain, url, country, check_robots):
        if not self._allowed_by_robots(url):
            return FetchedPage(url=url, final_url=url, status=0, blocked=True, error="disallowed by robots.txt")
        if not self.turn(domain, country):
            return FetchedPage(url=url, final_url=url, status=0, blocked=True, error="blocked before")
        page = super()._fetch(domain, url, country, True)
        if page.blocked and page.status in (401, 403, 429):
            self.blocked(domain, country, url, page.status)
        return page


class SharedSearch(SearxngSearchTool):
    def __init__(self, turn, **options):
        super().__init__(pause_seconds=0, **options)
        self.turn = turn

    def _search(self, query, language, page):
        if self.cache is None or self.cache.get(self._cache_key(query, language, page)) is None:
            trouble = search_health.problem(self.base_url)
            if trouble:
                return SearchResponse(query=query, unavailable=True, error=trouble)
            self.turn()
        return super()._search(query, language, page)


class Engine:
    """One per service. enrich(company) -> Found, like enricher.enrich."""

    def __init__(self, service, cache_dir=None):
        self.service, self.loop = service, asyncio.get_running_loop()
        # Its own threads: a company waits in its thread for the database, which works in the shared ones. When the
        # companies took all of those (a server with few CPUs), everything waited for ever.
        self.threads = ThreadPoolExecutor(service.slots, "enrich")
        cfg = get_enricher_settings()
        folder = Path(cache_dir or cfg.output_dir)      # OUTPUT_DIR
        search = SharedSearch(self._search_turn, base_url=cfg.jusoor_searxng_url, timeout=cfg.request_timeout,
                              cache=SqliteQueryCache(folder / "query_cache.sqlite"))
        fetcher = SharedFetcher(self._site_turn, self._block, user_agent=cfg.user_agent, timeout=cfg.request_timeout,
                                site_delay_seconds=0, max_bytes=cfg.max_response_bytes)
        key, base_url, model = cfg.llm_credentials()
        extractor = LLMFieldExtractor(api_key=key, base_url=base_url, model=model)
        extractor.session.cache_path, extractor.session.cache_ttl = folder / "evidence.sqlite", cfg.enricher_cache_ttl_seconds
        self.pipeline = AdaptivePipeline(
            search_tool=search, fetcher=fetcher, extractor=extractor, writer=DryRunWriter(),
            social_tool=FacebookLookupTool(search_tool=search, fetcher=fetcher, enabled=False),
            max_pages_per_site=cfg.max_pages_per_site, max_queries_per_lead=cfg.max_queries_per_lead)

    def _wait(self, coroutine):
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result()

    def _search_turn(self):
        self._wait(self.service.turn("search"))

    def _site_turn(self, domain, country):
        async def turn():
            found = await self.service.db(site_turn, domain, country)
            if found is None:
                return False
            await asyncio.sleep(found[0])
            return True
        return self._wait(turn())

    def _block(self, domain, country, url, status):
        from harness.collector import frontier

        def save(conn):
            site_id = frontier.add_site(conn, domain, "company_site", "active", "enricher", country)
            frontier.block_site(conn, site_id, f"blocked at {url} (status {status})", "http_" + str(status), url, status)
        self._wait(self.service.db(save))

    async def enrich(self, company):
        known = {f: company[f] for f in ("company_name", "country", *ENRICHABLE_FIELDS) if company.get(f)}
        job = EnrichmentJob(company_id=company["company_id"], company_key=company["company_key"],
                            company_name=company["company_name"], country=company["country"], city=company["city"], known=known,
                            missing_fields=[f for f in ENRICHABLE_FIELDS if not company.get(f)], tier=company["data_level"],
                            dry_run=True)
        result = await self.loop.run_in_executor(self.threads, self.pipeline.enrich, job)
        self.last = result
        # Without a website only the search can help, so the company waits. With one its pages were read: it is finished
        # (and tried again after RETRY_DAYS), else it would read the same website again and again while the search is broken.
        if not result.filled and "search_unavailable" in result.notes and not company.get("website"):
            raise Later("the web search is not available", 6 * 3600)
        if "llm_rate_limited" in result.notes and result.new_level != "gold":
            raise Later("no answer from the LLM: its limit is reached, or it was too slow", 600)
        # two sources that disagree about an empty field: the pipeline already took the better one or none, never a guess
        values = {name: (item.value, item.source_url, item.snippet or item.value, item.confidence)
                  for name, item in result.filled.items() if name != "domain"}       # the pipeline makes it from the website
        return Found(STATUS[result.status], values)
