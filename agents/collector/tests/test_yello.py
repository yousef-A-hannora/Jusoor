"""Yello crawl: pages the site does not have (404) never stop the crawl; real failures still do. No internet.

    python -m tests.test_yello
"""

import asyncio
from unittest import mock

from harness.collectors import yello

BASE = "https://www.yello.ae"


def crawl(bad_status):
    """Pages 2-4 of dubai answer bad_status; page 5 and sharjah are fine. Returns (summary, finished pages)."""
    finished = []

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def fetch(self, url):
            bad = url in [BASE + "/location/dubai/" + str(n) for n in (2, 3, 4)]
            return {"url": url, "status": bad_status if bad else 200, "html": "<html></html>", "error": None, "via": "test"}

    with mock.patch.multiple(yello, ScraplingClient=Client, load_done=lambda c: set(),
                             city_slugs=lambda html: ["dubai", "sharjah"], is_blocked=lambda page: False,
                             last_page=lambda html, slug: 5 if slug == "dubai" else 1,
                             parse_cards=lambda *a: [], listings_fragment=lambda html: html,
                             mark_done=lambda country, key: finished.append(key)), \
            mock.patch.object(yello.robots, "allowed", lambda url: True), \
            mock.patch.multiple(yello.storage, read_records=lambda s: [], save_snapshot=lambda *a: "sha",
                                save_records=lambda *a: 0):
        summary = asyncio.run(yello.run_async("AE", stop_after_failures=3))
    return summary, finished


summary, finished = crawl(404)
assert summary["errors"] == [] and len(summary["failed"]) == 3, summary
assert finished == ["dubai|1", "dubai|5", "sharjah|1", "sharjah|all"], finished

summary, finished = crawl(500)
assert summary["errors"] == ["stopped: 3 failed pages in a row"], summary
assert finished == ["dubai|1"], finished
print("ok")
