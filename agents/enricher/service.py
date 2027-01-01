"""Service `enricher`: works 24/7 on the database, beside the collector and away from the clients' tickets.

    python -m agents.enricher.service

JUSOOR_PG_DSN; OPENROUTER_API_KEY for industries and descriptions the page does not state; ENRICHER_SLOTS (default 10).
It searches the web for a company, checks that a page is about it, and takes what the page proves (engine.py). With
ENRICHER_ENGINE=site it only reads the website we already have.
It starts as a trial: ENRICHER_TRIAL companies (default 200), whose records wait in staging.records. A person checks
them and sets JUSOOR_ENRICHER_APPROVED=1 for the enricher and the collector (its pipeline) to go on with all.
"""

import asyncio
import os

from agents.enricher import backlog, enricher
from agents.scorer.evidence import _UnsafeUrl, _assert_public_url
from shared.config import use_collector
from shared.service import Service, start
from shared.tickets import OPT_OUT_FILTER
from shared.tracing import company_trace_session

use_collector()
from harness import robots  # noqa: E402
from harness.collector import fetcher, frontier, pipeline  # noqa: E402

RETRY_DAYS = 90


def load(conn, company_id):
    return conn.execute(
        """SELECT c.*, (SELECT s.source_url FROM analytics.company_sources s
                        WHERE s.company_key = c.company_key AND s.source_url <> '' LIMIT 1) AS source_url
           FROM core.companies c WHERE c.company_id = %s """ + OPT_OUT_FILTER, (company_id,)).fetchone()


def page_reader(service, company, client):
    """Reads one page of the company's site: SSRF check, robots.txt, the shared pace, and a block stops the site."""
    async def get_page(url):
        try:
            await asyncio.to_thread(_assert_public_url, url)
        except _UnsafeUrl:
            return None
        turn = await service.db(enricher.site_turn, frontier.domain_of(url), company["country"])
        if turn is None or not await asyncio.to_thread(robots.allowed, url):
            return None
        wait, site_id = turn
        delay = await asyncio.to_thread(robots.crawl_delay, url)
        if delay:
            await service.db(frontier.set_delay, site_id, delay)
        await asyncio.sleep(wait)
        page = await fetcher.fetch(client, url)
        if page["blocked"]:
            await service.db(frontier.block_site, site_id, "blocked at " + url + " (status " + str(page["status"]) + ")",
                             fetcher.block_kind(page), url, page.get("status"))
        return page
    return get_page


def save_state(conn, company_id, result):
    conn.execute(
        """INSERT INTO core.enrichment_state (company_id, result, next_try_at)
           VALUES (%s, %s, CASE WHEN %s <> 'enriched' THEN now() + make_interval(days => %s) END)
           ON CONFLICT (company_id) DO UPDATE SET result = EXCLUDED.result, last_try_at = now(),
                                                  next_try_at = EXCLUDED.next_try_at""",
        (company_id, result, result, RETRY_DAYS))


def make_handler(client, adaptive):
    engines = []

    @company_trace_session
    async def handle(job, service):
        company = await service.db(load, int(job["key"]))
        if company is None:
            return None
        if adaptive and enricher.missing(company) != ["industry"]:
            if not engines:
                from agents.enricher.engine import Engine
                engines.append(Engine(service))
            found = await engines[0].enrich(company)
        else:
            found = await enricher.enrich(company, page_reader(service, company, client), service.turn)

        def save(conn):
            for name, (value, url, snippet, confidence) in found.values.items():
                same = not company[name] or str(company[name]).strip().lower() == value.strip().lower()
                conn.execute(
                    """INSERT INTO core.enrichments (company_id, field, value, source_url, snippet, confidence, status)
                       VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                    (company["company_id"], name, value, url, snippet, confidence, "accepted" if same else "conflict"))
            record = enricher.record_of(company, found)
            if record:
                pipeline.stage(conn, enricher.SOURCE, None, record)
            save_state(conn, company["company_id"], found.result)

        return save
    return handle


def give_up(conn, job, error):
    save_state(conn, int(job["key"]), "not_found")


def make_service(client, dsn=None, slots=None, adaptive=False):
    return Service("enricher", {"enrich": make_handler(client, adaptive)}, on_failed={"enrich": give_up},
                   every=[(60, backlog.top_up)], slots=slots or int(os.environ.get("ENRICHER_SLOTS", "10")), dsn=dsn)


async def main():
    from harness.scrapling_mcp import ScraplingClient
    async with ScraplingClient() as client:
        await make_service(client, adaptive=os.environ.get("ENRICHER_ENGINE", "adaptive") != "site").run()


if __name__ == "__main__":
    start(main())
