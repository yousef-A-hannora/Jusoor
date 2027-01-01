"""Agent 3 -> agent 1: ask the collector for more companies when a client gets too few leads."""

import sys
import time

import psycopg
from psycopg.rows import dict_row

from agents.profiler.offline import COUNTRY_WORDS
from shared.config import COLLECTOR_DIR


def feed_collector(dsn, profile, response, total, log):
    """Too few leads for a buyer category: search for more company sites (SearXNG, honest) and queue the new ones
    in the collector's frontier, so the running collector crawls them in its next pass."""
    if str(COLLECTOR_DIR) not in sys.path:
        sys.path.append(str(COLLECTOR_DIR))          # the collector is its own project: package `harness`
    try:
        from harness.collector import discovery
    except Exception as error:
        return {"error": "collector not importable: " + repr(error)}
    if not discovery.searxng_up():
        return {"skipped": "the web search is not reachable or gives unrelated results"}
    countries = [c for c in ([profile.country] if profile.country else []) + profile.geography_served
                 if c in COUNTRY_WORDS] or ["Egypt"]
    segments = [s for s in profile.target_buyer_segments if s.isascii()][:4]
    queries = [seg + " company " + countries[0] for seg in segments]
    added, ran = 0, []
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as conn:
        for q in queries:
            urls, error = discovery.searxng_search(q, term=q.split(" company ")[0])
            new = 0 if error else discovery.add_candidates(conn, urls, "workflow", None, None)
            discovery.log_query(conn, "searxng", q, None, None, len(urls), error)
            ran.append({"query": q, "results": len(urls), "new_sites_queued": new, "error": error})
            added += new
            time.sleep(1.0)
    log("  collector: " + str(added) + " new company sites queued for crawling from " + str(len(queries)) + " searches")
    return {"reason": "only " + str(response.total_returned) + " of " + str(total) + " leads", "searches": ran,
            "new_sites_queued": added}
