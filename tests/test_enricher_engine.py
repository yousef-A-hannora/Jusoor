"""The adaptive engine inside the enricher service: search and pages are stand-ins, the database is real.

    JUSOOR_TEST_PG_DSN=... python -m tests.test_enricher_engine       (an empty test database: it is wiped)"""

import asyncio
import os
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor

DSN = os.environ.get("JUSOOR_TEST_PG_DSN")
if not DSN:
    print("skip (set JUSOOR_TEST_PG_DSN to an empty test database)")
    sys.exit(0)
for name in ("OPENROUTER_API_KEY", "SOVEREIGNEG_API_KEY", "GROQ_API_KEY"):
    os.environ[name] = ""                       # no LLM in this test, whatever .env says
os.environ.pop("JUSOOR_ENRICHER_APPROVED", None)
os.environ["OUTPUT_DIR"] = tempfile.mkdtemp(prefix="jusoor_engine_test_")

from agents.enricher import service as enricher_service  # noqa: E402
from agents.enricher.tools.fetcher import FetchedPage, PoliteFetcher  # noqa: E402
from agents.enricher.tools.search import SearchHit, SearchResponse, SearxngSearchTool  # noqa: E402
from harness.collector import frontier, pipeline  # noqa: E402
from shared import mq, search_health  # noqa: E402
from shared.db.setup import connect, setup  # noqa: E402

conn = connect(DSN)
for schema in ("app", "work", "crawl", "staging", "core", "gold", "silver", "bronze", "analytics", "meta", "discovery"):
    conn.execute("DROP SCHEMA IF EXISTS " + schema + " CASCADE")
setup(conn)
opened, searched = [], []


def add(name, key):
    return conn.execute("""INSERT INTO core.companies (company_key, normalized_name, company_name, country, city, industry, data_level,
                           outreach_readiness) VALUES (%s, %s, %s, 'EG', 'Cairo', 'Industrial Machinery', 'bronze', 'seed')
                           RETURNING company_id""", (key, name.lower(), name)).fetchone()["company_id"]


def fake_search(self, query, language, page):
    searched.append(query)
    host = "nilevalves.com" if "Nile Valves" in query else "deltapumps.com"
    title = "Nile Valves" if "Nile Valves" in query else "Delta Pumps"
    return SearchResponse(query=query, hits=[SearchHit(f"https://{host}/", title + " | Cairo, Egypt", title + " in Cairo makes industrial parts.")])


def fake_fetch(self, domain, url, country, check_robots):
    opened.append(url)
    text = "Nile Valves, Cairo, Egypt. We make steel valves for water networks and refineries. Call +20223456780."
    return FetchedPage(url=url, final_url=url, status=200, html=PAGE, text=text, structured={
        "company_name": "Nile Valves", "phone": "+20223456780", "city": "Cairo",
        "description": "Nile Valves makes steel valves for water networks and refineries in Egypt."})


PAGE = """<html><script type="application/ld+json">{"@type":"Organization","name":"Nile Valves","url":"https://nilevalves.com",
"founder":{"@type":"Person","name":"Mona Adel","jobTitle":"Founder"}}</script></html>"""
SearxngSearchTool._search = fake_search
search_health.problem = lambda base: None
PoliteFetcher._fetch = fake_fetch
PoliteFetcher._allowed_by_robots = lambda self, url: "private" not in url


async def drain():
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(2))      # as on a small server: both slots busy
    service = enricher_service.make_service(None, DSN, slots=2, adaptive=True)
    await service.drain()
    service.conn.close()


nile, delta = add("Nile Valves", "n:1"), add("Delta Pumps", "n:2")
site = frontier.add_site(conn, "deltapumps.com", "company_site", "active", "test", "EG")
conn.execute("UPDATE crawl.sites SET status = 'blocked' WHERE site_id = %s", (site,))
mq.put_many(conn, "enrich", [(nile, 0), (delta, 0)])
asyncio.run(drain())

company = conn.execute("SELECT * FROM core.companies WHERE company_id = %s", (nile,)).fetchone()
assert searched and any("nilevalves.com" in url for url in opened)
assert company["data_level"] == "bronze" and company["phone"] is None, "the engine must not write to core.companies"
record = conn.execute("SELECT record FROM staging.records WHERE source = 'agent4_enrichment'").fetchall()
assert len(record) == 1 and record[0]["record"]["phone"] == "+20223456780" and record[0]["record"]["_company_id"] == nile, record
assert conn.execute("SELECT count(*) AS n FROM core.enrichments WHERE company_id = %s AND source_url LIKE 'https://nilevalves.com%%'",
                    (nile,)).fetchone()["n"] >= 2, "every value keeps its page"
assert pipeline.process(conn) == {}, "not approved: the records wait"
assert not any("deltapumps.com" in url for url in opened), "a site the collector knows as blocked is never opened"
assert conn.execute("SELECT pages_fetched AS n FROM crawl.sites WHERE domain = 'nilevalves.com'").fetchone()["n"] >= 1, "the shared pace"

os.environ["JUSOOR_ENRICHER_APPROVED"] = "1"
pipeline.process(conn)
company = conn.execute("SELECT * FROM core.companies WHERE company_id = %s", (nile,)).fetchone()
assert company["data_level"] == "gold" and company["domain"] == "nilevalves.com" and company["company_key"] == "n:1", dict(company)
assert conn.execute("SELECT count(*) AS n FROM core.companies").fetchone()["n"] == 2, "no second company"
owner = conn.execute("SELECT full_name, role_group, source, source_url FROM core.decision_makers WHERE company_key = 'n:1'").fetchall()
assert [(o["full_name"], o["role_group"], o["source"]) for o in owner] == [("Mona Adel", "owner", "agent4_enrichment")], owner
assert owner[0]["source_url"].startswith("https://nilevalves.com"), "with the page that names the person"
assert conn.execute("SELECT 1 FROM work.jobs WHERE kind = 'embed' AND key = %s", (str(nile),)).fetchone(), "next: check and vector"

# the web search is broken: a company whose website was read is finished, one without a website waits for the search
search_health.problem = lambda base: "unrelated results"
SearxngSearchTool._search = lambda self, query, language, page: SearchResponse(query=query, unavailable=True, error="broken")
PoliteFetcher._fetch = lambda self, domain, url, country, check_robots: FetchedPage(url=url, final_url=url, status=404, error="http_404")
read, waits = add("Sinai Gears", "n:3"), add("Luxor Motors", "n:4")
conn.execute("UPDATE core.companies SET website = 'https://sinaigears.com', domain = 'sinaigears.com' WHERE company_id = %s", (read,))
conn.execute("DELETE FROM work.jobs")
mq.put_many(conn, "enrich", [(read, 0), (waits, 0)])
asyncio.run(drain())
jobs = {row["key"]: row["state"] for row in conn.execute("SELECT key, state FROM work.jobs WHERE kind = 'enrich'")}
assert jobs == {str(read): "done", str(waits): "queued"}, jobs
state = conn.execute("SELECT result, next_try_at FROM core.enrichment_state WHERE company_id = %s", (read,)).fetchone()
assert state["result"] == "not_found" and state["next_try_at"], "it is tried again after RETRY_DAYS"
conn.close()
print("test_enricher_engine: ok")
